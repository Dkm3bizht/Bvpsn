import json
import logging
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from PyQt5.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QCloseEvent
from PyQt5.QtWidgets import (
    QAction,
    QApplication,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QStyle,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

try:
    import win32gui
except ImportError:
    win32gui = None

try:
    from flask import Flask, jsonify
    from werkzeug.serving import make_server
except ImportError:
    Flask = None
    jsonify = None
    make_server = None


def resolve_app_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = resolve_app_dir()
CONFIG_PATH = APP_DIR / "config.json"
ERROR_LOG_PATH = APP_DIR / "client_error.log"
ULTRAVIEWER_PATH = Path(r"C:\Program Files (x86)\UltraViewer\UltraViewer_Desktop.exe")
STARTUP_REGISTRY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_REGISTRY_NAME = "PyQt5UltraViewerClientAgent"
SEND_INTERVAL_SECONDS = 30
ULTRAVIEWER_POLL_INTERVAL_MS = 10000
CONTROL_PORT = 5055

DEFAULT_CONFIG = {
    "server_ip": "",
    "uv_id": "",
    "password": "",
    "send_interval_seconds": SEND_INTERVAL_SECONDS,
    "control_port": CONTROL_PORT,
}


def log_error(message):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with ERROR_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"[{timestamp}] {message}\n")
    except OSError:
        pass


def safe_write_json(path, data):
    try:
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as exc:
        log_error(f"Failed to write {path.name}: {exc}")


class ConfigManager:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()

    def load(self):
        with self._lock:
            if not self.path.exists():
                safe_write_json(self.path, DEFAULT_CONFIG)
                return dict(DEFAULT_CONFIG)

            try:
                raw_data = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                log_error(f"Invalid config.json, resetting to defaults: {exc}")
                safe_write_json(self.path, DEFAULT_CONFIG)
                return dict(DEFAULT_CONFIG)

            if not isinstance(raw_data, dict):
                log_error("config.json is not an object, resetting to defaults")
                safe_write_json(self.path, DEFAULT_CONFIG)
                return dict(DEFAULT_CONFIG)

            merged = dict(DEFAULT_CONFIG)
            merged.update(raw_data)
            safe_write_json(self.path, merged)
            return merged

    def save(self, config_data):
        with self._lock:
            payload = dict(DEFAULT_CONFIG)
            payload.update(config_data)
            safe_write_json(self.path, payload)


class StartupManager:
    @staticmethod
    def ensure_startup_enabled():
        if sys.platform != "win32":
            return

        try:
            import winreg

            if getattr(sys, "frozen", False):
                command = f'"{sys.executable}"'
            else:
                command = f'"{sys.executable}" "{Path(__file__).resolve()}"'

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                STARTUP_REGISTRY_PATH,
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.SetValueEx(key, STARTUP_REGISTRY_NAME, 0, winreg.REG_SZ, command)
        except Exception as exc:
            log_error(f"Failed to enable startup registration: {exc}")


def get_hostname():
    return socket.gethostname()


def get_local_ip():
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return probe.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        probe.close()


def normalize_server_base(server_ip):
    raw_value = server_ip.strip()
    if not raw_value:
        return ""
    if not raw_value.startswith(("http://", "https://")):
        raw_value = f"http://{raw_value}"
    return raw_value.rstrip("/")


def build_update_url(server_ip):
    base_url = normalize_server_base(server_ip)
    if not base_url:
        return ""
    return f"{base_url}/update"


@dataclass
class UltraViewerSnapshot:
    running: bool = False
    uv_id: str = ""
    password: str = ""
    title: str = ""


class UltraViewerMonitor:
    WINDOW_KEYWORD = "ultraviewer"
    ID_PATTERNS = (
        re.compile(r"(?:partner\s*id|your\s*id|id)\s*[:=\-]?\s*([0-9 ][0-9 ]{5,20})", re.IGNORECASE),
        re.compile(r"(?:ultraviewer)\D+([0-9 ][0-9 ]{5,20})", re.IGNORECASE),
    )
    PASSWORD_PATTERNS = (
        re.compile(r"(?:password|pass|pwd)\s*[:=\-]?\s*([A-Za-z0-9]{4,24})", re.IGNORECASE),
    )

    @classmethod
    def read_snapshot(cls, last_id="", last_password=""):
        title = cls._find_best_window_title()
        running = bool(title) or cls._process_is_running()
        uv_id = last_id
        password = last_password

        if title:
            detected_id, detected_password = cls._extract_credentials(title)
            if detected_id:
                uv_id = detected_id
            if detected_password:
                password = detected_password

        return UltraViewerSnapshot(
            running=running,
            uv_id=uv_id,
            password=password,
            title=title,
        )

    @classmethod
    def _find_best_window_title(cls):
        if win32gui is None or sys.platform != "win32":
            return ""

        titles = []

        def callback(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd).strip()
            if cls.WINDOW_KEYWORD in title.lower():
                titles.append(title)
            return True

        try:
            win32gui.EnumWindows(callback, None)
        except Exception as exc:
            log_error(f"Failed to enumerate UltraViewer windows: {exc}")
            return ""

        if not titles:
            return ""
        return max(titles, key=len)

    @classmethod
    def _extract_credentials(cls, title):
        cleaned_title = " ".join(title.split())
        uv_id = ""
        password = ""

        for pattern in cls.ID_PATTERNS:
            match = pattern.search(cleaned_title)
            if match:
                candidate = re.sub(r"\D", "", match.group(1))
                if len(candidate) >= 6:
                    uv_id = candidate
                    break

        for pattern in cls.PASSWORD_PATTERNS:
            match = pattern.search(cleaned_title)
            if match:
                password = match.group(1).strip()
                break

        if not uv_id or not password:
            numeric_tokens = [re.sub(r"\D", "", token) for token in re.findall(r"\d[\d ]{3,}", cleaned_title)]
            numeric_tokens = [token for token in numeric_tokens if token]

            if not uv_id:
                for token in numeric_tokens:
                    if len(token) >= 6:
                        uv_id = token
                        break

            if not password:
                for token in numeric_tokens:
                    if token != uv_id and len(token) >= 4:
                        password = token
                        break

        return uv_id, password

    @classmethod
    def _process_is_running(cls):
        if sys.platform != "win32":
            return False

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = subprocess.run(
                [
                    "tasklist",
                    "/FI",
                    f"IMAGENAME eq {ULTRAVIEWER_PATH.name}",
                    "/FO",
                    "CSV",
                    "/NH",
                ],
                capture_output=True,
                text=True,
                creationflags=creationflags,
                check=False,
            )
        except OSError as exc:
            log_error(f"Failed to query UltraViewer process state: {exc}")
            return False

        output = (result.stdout or "").strip().lower()
        return ULTRAVIEWER_PATH.name.lower() in output


class SharedState:
    def __init__(self, config_data):
        self._lock = threading.Lock()
        self._data = {
            "server_ip": config_data.get("server_ip", ""),
            "uv_id": config_data.get("uv_id", ""),
            "password": config_data.get("password", ""),
            "send_interval_seconds": int(config_data.get("send_interval_seconds", SEND_INTERVAL_SECONDS)),
            "control_port": int(config_data.get("control_port", CONTROL_PORT)),
            "ultraviewer_running": False,
            "ultraviewer_title": "",
            "last_sent_at": "",
        }

    def apply_ui_values(self, server_ip, uv_id, password):
        with self._lock:
            self._data["server_ip"] = server_ip.strip()
            self._data["uv_id"] = uv_id.strip()
            self._data["password"] = password.strip()

    def apply_ultraviewer_snapshot(self, snapshot):
        with self._lock:
            self._data["ultraviewer_running"] = bool(snapshot.running)
            self._data["ultraviewer_title"] = snapshot.title
            if snapshot.uv_id:
                self._data["uv_id"] = snapshot.uv_id
            if snapshot.password:
                self._data["password"] = snapshot.password

    def mark_sent(self):
        with self._lock:
            self._data["last_sent_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    def snapshot(self):
        with self._lock:
            return dict(self._data)

    def config_payload(self):
        with self._lock:
            return {
                "server_ip": self._data["server_ip"],
                "uv_id": self._data["uv_id"],
                "password": self._data["password"],
                "send_interval_seconds": self._data["send_interval_seconds"],
                "control_port": self._data["control_port"],
            }


class SignalBus(QObject):
    statusChanged = pyqtSignal(str)
    credentialsChanged = pyqtSignal(str, str, bool)
    sentAtChanged = pyqtSignal(str)


class SenderWorker(threading.Thread):
    def __init__(self, state, signal_bus):
        super().__init__(daemon=True)
        self.state = state
        self.signal_bus = signal_bus
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()

    def trigger_send(self):
        self._wake_event.set()

    def stop(self):
        self._stop_event.set()
        self._wake_event.set()

    def run(self):
        self.trigger_send()
        while not self._stop_event.is_set():
            interval = max(30, int(self.state.snapshot().get("send_interval_seconds", SEND_INTERVAL_SECONDS)))
            self._wake_event.wait(interval)
            self._wake_event.clear()

            if self._stop_event.is_set():
                break

            try:
                self._send_payload()
            except Exception as exc:
                log_error(f"Sender thread crashed: {exc}\n{traceback.format_exc()}")
                self.signal_bus.statusChanged.emit(f"Send failed: {exc}")

    def _send_payload(self):
        snapshot = self.state.snapshot()
        server_ip = snapshot.get("server_ip", "")
        update_url = build_update_url(server_ip)

        if not update_url:
            self.signal_bus.statusChanged.emit("Server IP is empty. Save config before sending.")
            return

        payload = {
            "hostname": get_hostname(),
            "ip": get_local_ip(),
            "uv_id": snapshot.get("uv_id", ""),
            "password": snapshot.get("password", ""),
            "last_seen": time.time(),
            "status": "online",
            "control_port": snapshot.get("control_port", CONTROL_PORT),
        }

        request = urllib.request.Request(
            update_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                response.read()
                status_code = getattr(response, "status", 200)
        except urllib.error.URLError as exc:
            self.signal_bus.statusChanged.emit(f"Send failed: {exc}")
            return

        self.state.mark_sent()
        sent_at = self.state.snapshot().get("last_sent_at", "")
        self.signal_bus.sentAtChanged.emit(sent_at)
        self.signal_bus.statusChanged.emit(f"Sent to {update_url} ({status_code})")


class RemoteControlServer(threading.Thread):
    def __init__(self, port, signal_bus):
        super().__init__(daemon=True)
        self.port = port
        self.signal_bus = signal_bus
        self._server = None
        self._app = None

    def run(self):
        if Flask is None or make_server is None:
            log_error("Flask is not installed. Remote control API is disabled.")
            self.signal_bus.statusChanged.emit("Flask is missing. Remote control API disabled.")
            return

        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        self._app = Flask(__name__)
        self._register_routes()

        try:
            self._server = make_server("0.0.0.0", self.port, self._app, threaded=True)
            self._server.serve_forever()
        except Exception as exc:
            log_error(f"Flask server failed: {exc}\n{traceback.format_exc()}")
            self.signal_bus.statusChanged.emit(f"Remote API failed: {exc}")

    def stop(self):
        if self._server is not None:
            try:
                self._server.shutdown()
            except Exception as exc:
                log_error(f"Failed to stop Flask server: {exc}")

    def _register_routes(self):
        @self._app.route("/restart", methods=["POST"])
        def restart_system():
            self.signal_bus.statusChanged.emit("Remote API requested restart.")
            threading.Thread(
                target=self._run_system_command,
                args=(["shutdown", "/r", "/t", "0"],),
                daemon=True,
            ).start()
            return jsonify({"ok": True, "action": "restart"}), 202

        @self._app.route("/shutdown", methods=["POST"])
        def shutdown_system():
            self.signal_bus.statusChanged.emit("Remote API requested shutdown.")
            threading.Thread(
                target=self._run_system_command,
                args=(["shutdown", "/s", "/t", "0"],),
                daemon=True,
            ).start()
            return jsonify({"ok": True, "action": "shutdown"}), 202

    @staticmethod
    def _run_system_command(command):
        time.sleep(1.0)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.Popen(command, creationflags=creationflags)
        except OSError as exc:
            log_error(f"Failed to run system command {command}: {exc}")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Client Agent")
        self.setMinimumWidth(420)

        self.config_manager = ConfigManager(CONFIG_PATH)
        self.config_data = self.config_manager.load()
        self.state = SharedState(self.config_data)
        self.signal_bus = SignalBus()

        self._allow_close = False
        self._tray_available = QSystemTrayIcon.isSystemTrayAvailable()

        self.server_ip_input = None
        self.uv_id_input = None
        self.password_input = None
        self.uv_status_label = None
        self.last_sent_label = None
        self.status_label = None
        self.tray_icon = None

        self._build_ui()
        self._build_tray()
        self._connect_signals()
        self._load_config_into_fields()

        self.sender_worker = SenderWorker(self.state, self.signal_bus)
        self.remote_server = RemoteControlServer(
            port=int(self.state.snapshot().get("control_port", CONTROL_PORT)),
            signal_bus=self.signal_bus,
        )

        self.uv_timer = QTimer(self)
        self.uv_timer.timeout.connect(self.refresh_ultraviewer_credentials)
        self.uv_timer.start(ULTRAVIEWER_POLL_INTERVAL_MS)

        StartupManager.ensure_startup_enabled()
        self.remote_server.start()
        self.sender_worker.start()
        self.refresh_ultraviewer_credentials()

        if not self._tray_available:
            self.show_main_window()

    def _build_ui(self):
        central_widget = QWidget()
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(16, 16, 16, 16)
        main_layout.setSpacing(12)

        description = QLabel("Windows client agent for UltraViewer reporting.")
        description.setWordWrap(True)
        main_layout.addWidget(description)

        form_layout = QFormLayout()
        form_layout.setLabelAlignment(Qt.AlignLeft)
        form_layout.setFormAlignment(Qt.AlignTop)
        form_layout.setHorizontalSpacing(12)
        form_layout.setVerticalSpacing(10)

        self.server_ip_input = QLineEdit()
        self.server_ip_input.setPlaceholderText("192.168.1.10:5000 or http://192.168.1.10:5000")

        self.uv_id_input = QLineEdit()
        self.uv_id_input.setPlaceholderText("Auto-detected from UltraViewer")

        self.password_input = QLineEdit()
        self.password_input.setPlaceholderText("Auto-detected from UltraViewer")

        form_layout.addRow("Server IP", self.server_ip_input)
        form_layout.addRow("UltraViewer ID", self.uv_id_input)
        form_layout.addRow("Password", self.password_input)
        main_layout.addLayout(form_layout)

        button_layout = QHBoxLayout()
        button_layout.setSpacing(10)

        save_button = QPushButton("Save")
        save_button.clicked.connect(self.save_config)

        send_button = QPushButton("Send now")
        send_button.clicked.connect(self.send_now)

        button_layout.addWidget(save_button)
        button_layout.addWidget(send_button)
        main_layout.addLayout(button_layout)

        self.uv_status_label = QLabel("UltraViewer: unknown")
        self.last_sent_label = QLabel("Last sent: never")
        self.status_label = QLabel("Ready")
        self.status_label.setWordWrap(True)

        main_layout.addWidget(self.uv_status_label)
        main_layout.addWidget(self.last_sent_label)
        main_layout.addWidget(self.status_label)
        main_layout.addStretch(1)

        self.setCentralWidget(central_widget)

    def _build_tray(self):
        if not self._tray_available:
            return

        tray_icon = self.style().standardIcon(QStyle.SP_ComputerIcon)
        tray_menu = QMenu(self)

        open_action = QAction("Open", self)
        open_action.triggered.connect(self.show_main_window)

        send_action = QAction("Send now", self)
        send_action.triggered.connect(self.send_now)

        exit_action = QAction("Exit", self)
        exit_action.triggered.connect(self.quit_application)

        tray_menu.addAction(open_action)
        tray_menu.addAction(send_action)
        tray_menu.addSeparator()
        tray_menu.addAction(exit_action)

        self.tray_icon = QSystemTrayIcon(tray_icon, self)
        self.tray_icon.setToolTip("UltraViewer Client Agent")
        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self._handle_tray_activated)
        self.tray_icon.show()

    def _connect_signals(self):
        self.signal_bus.statusChanged.connect(self._set_status)
        self.signal_bus.credentialsChanged.connect(self._apply_detected_credentials_to_ui)
        self.signal_bus.sentAtChanged.connect(self._update_last_sent_label)

    def _load_config_into_fields(self):
        snapshot = self.state.snapshot()
        self.server_ip_input.setText(snapshot.get("server_ip", ""))
        self.uv_id_input.setText(snapshot.get("uv_id", ""))
        self.password_input.setText(snapshot.get("password", ""))
        if snapshot.get("last_sent_at"):
            self.last_sent_label.setText(f"Last sent: {snapshot['last_sent_at']}")

    def _handle_tray_activated(self, reason):
        if reason == QSystemTrayIcon.DoubleClick:
            self.show_main_window()

    def _apply_ui_values_to_state(self):
        self.state.apply_ui_values(
            self.server_ip_input.text(),
            self.uv_id_input.text(),
            self.password_input.text(),
        )

    def save_config(self):
        self._apply_ui_values_to_state()
        self.config_manager.save(self.state.config_payload())
        self._set_status("Config saved.")

    def send_now(self):
        self._apply_ui_values_to_state()
        self.config_manager.save(self.state.config_payload())
        self.sender_worker.trigger_send()
        if self.tray_icon is not None:
            self.tray_icon.showMessage(
                "Client Agent",
                "Sending current UltraViewer ID to server.",
                QSystemTrayIcon.Information,
                2000,
            )
        self._set_status("Manual send requested.")

    def refresh_ultraviewer_credentials(self):
        snapshot = self.state.snapshot()
        uv_snapshot = UltraViewerMonitor.read_snapshot(
            last_id=snapshot.get("uv_id", ""),
            last_password=snapshot.get("password", ""),
        )
        self.state.apply_ultraviewer_snapshot(uv_snapshot)
        self.signal_bus.credentialsChanged.emit(
            uv_snapshot.uv_id,
            uv_snapshot.password,
            uv_snapshot.running,
        )
        self.config_manager.save(self.state.config_payload())

    def _apply_detected_credentials_to_ui(self, uv_id, password, running):
        if uv_id and self.uv_id_input.text() != uv_id:
            self.uv_id_input.setText(uv_id)
        if password and self.password_input.text() != password:
            self.password_input.setText(password)

        status_text = "running" if running else "not detected"
        path_text = str(ULTRAVIEWER_PATH)
        self.uv_status_label.setText(f"UltraViewer: {status_text} | {path_text}")

    def _update_last_sent_label(self, sent_at):
        if not sent_at:
            self.last_sent_label.setText("Last sent: never")
            return
        self.last_sent_label.setText(f"Last sent: {sent_at}")

    def _set_status(self, message):
        self.status_label.setText(message)

    def show_main_window(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event: QCloseEvent):
        if self._allow_close:
            super().closeEvent(event)
            return

        event.ignore()
        self.hide()
        if self.tray_icon is not None:
            self.tray_icon.showMessage(
                "Client Agent",
                "Application is still running in the system tray.",
                QSystemTrayIcon.Information,
                2000,
            )

    def quit_application(self):
        self._allow_close = True
        self.uv_timer.stop()
        self.sender_worker.stop()
        self.remote_server.stop()
        self.sender_worker.join(timeout=2.0)
        self.remote_server.join(timeout=2.0)
        if self.tray_icon is not None:
            self.tray_icon.hide()
        QApplication.instance().quit()


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    window = MainWindow()
    return app.exec_()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log_error(f"Unhandled client startup error: {exc}\n{traceback.format_exc()}")
        raise
