import json
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from PyQt5.QtCore import QPoint, QEvent, QSize, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QScrollArea,
    QStyle,
    QVBoxLayout,
    QWidget,
)

try:
    import pyautogui
except ImportError:
    pyautogui = None

try:
    import win32con
    import win32gui
except ImportError:
    win32con = None
    win32gui = None


APP_DIR = Path(__file__).resolve().parent
CLIENTS_PATH = APP_DIR / "clients.json"
ERROR_LOG_PATH = APP_DIR / "main_error.log"
ULTRAVIEWER_PATH = Path(r"C:\Program Files (x86)\UltraViewer\UltraViewer_Desktop.exe")
CONTROL_PORT = 5055
REFRESH_INTERVAL_MS = 60000
OFFLINE_TIMEOUT_SECONDS = 90


def log_error(message):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with ERROR_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"[{timestamp}] {message}\n")
    except OSError:
        pass


def safe_write_json(path, data):
    temp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        temp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temp_path.replace(path)
    except OSError as exc:
        log_error(f"Failed to write {path.name}: {exc}")


def safe_load_json(path, default_data):
    if not path.exists():
        safe_write_json(path, default_data)
        return default_data

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log_error(f"Resetting {path.name} after read failure: {exc}")
        safe_write_json(path, default_data)
        return default_data


def parse_timestamp(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def normalize_control_port(value):
    try:
        port = int(value)
    except (TypeError, ValueError):
        return CONTROL_PORT
    if 1 <= port <= 65535:
        return port
    return CONTROL_PORT


@dataclass
class ClientRecord:
    hostname: str
    ip: str
    room: str
    uv_id: str
    password: str
    last_seen: float
    online: bool
    control_port: int

    @property
    def status_text(self):
        return "Online" if self.online else "Offline"

    @property
    def status_key(self):
        return "online" if self.online else "offline"


def load_clients():
    raw_data = safe_load_json(CLIENTS_PATH, {})
    if isinstance(raw_data, dict):
        entries = raw_data.values()
    elif isinstance(raw_data, list):
        entries = raw_data
    else:
        safe_write_json(CLIENTS_PATH, {})
        entries = []

    now = time.time()
    clients = {}

    for entry in entries:
        if not isinstance(entry, dict):
            continue

        hostname = str(entry.get("hostname") or entry.get("name") or "").strip()
        if not hostname:
            continue

        last_seen = parse_timestamp(entry.get("last_seen"))
        online = last_seen > 0 and (now - last_seen) <= OFFLINE_TIMEOUT_SECONDS
        ip_address = str(entry.get("ip") or entry.get("ip_address") or "").strip()
        room = str(entry.get("room") or "Unassigned").strip() or "Unassigned"
        uv_id = str(entry.get("uv_id") or entry.get("ultraviewer_id") or "").strip()
        password = str(entry.get("password") or entry.get("ultraviewer_password") or "").strip()

        clients[hostname] = ClientRecord(
            hostname=hostname,
            ip=ip_address,
            room=room,
            uv_id=uv_id,
            password=password,
            last_seen=last_seen,
            online=online,
            control_port=normalize_control_port(entry.get("control_port")),
        )

    return clients


class UltraViewerController:
    WINDOW_KEYWORD = "ultraviewer"
    CONNECT_KEYWORDS = ("connect", "remote", "control", "start", "kết", "ket")

    @classmethod
    def launch_and_connect(cls, partner_id, password):
        if sys.platform != "win32":
            raise RuntimeError("UltraViewer automation requires Windows")
        if pyautogui is None or win32gui is None:
            raise RuntimeError("pyautogui and pywin32 are required for UltraViewer automation")
        if not ULTRAVIEWER_PATH.exists():
            raise FileNotFoundError(f"UltraViewer executable not found at {ULTRAVIEWER_PATH}")
        if not partner_id or not password:
            raise ValueError("UltraViewer ID and password are required")

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            [str(ULTRAVIEWER_PATH)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )

        main_hwnd = cls._wait_for_main_window(timeout_seconds=15.0)
        if main_hwnd is None:
            raise RuntimeError("UltraViewer main window was not found")

        cls._activate_window(main_hwnd)
        time.sleep(0.8)

        edit_rects = cls._find_edit_rects(main_hwnd)
        if len(edit_rects) < 2:
            raise RuntimeError("Could not locate the UltraViewer ID and password fields")

        pyautogui.FAILSAFE = False
        cls._click_and_write(edit_rects[0], partner_id)
        cls._click_and_write(edit_rects[1], password)

        connect_rect = cls._find_connect_button_rect(main_hwnd)
        if connect_rect is not None:
            pyautogui.click(*cls._rect_center(connect_rect))
        else:
            pyautogui.press("enter")

    @classmethod
    def _click_and_write(cls, rect, text):
        pyautogui.click(*cls._rect_center(rect))
        time.sleep(0.1)
        pyautogui.hotkey("ctrl", "a")
        pyautogui.press("backspace")
        pyautogui.write(str(text), interval=0.02)
        time.sleep(0.1)

    @classmethod
    def _rect_center(cls, rect):
        left, top, right, bottom = rect
        return ((left + right) // 2, (top + bottom) // 2)

    @classmethod
    def _wait_for_main_window(cls, timeout_seconds):
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            hwnd = cls._find_main_window()
            if hwnd is not None:
                return hwnd
            time.sleep(0.25)
        return None

    @classmethod
    def _find_main_window(cls):
        if win32gui is None:
            return None

        candidates = []

        def callback(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd).strip()
            if cls.WINDOW_KEYWORD in title.lower():
                rect = win32gui.GetWindowRect(hwnd)
                area = max(0, rect[2] - rect[0]) * max(0, rect[3] - rect[1])
                candidates.append((area, hwnd))
            return True

        win32gui.EnumWindows(callback, None)
        if not candidates:
            return None
        return max(candidates, key=lambda item: item[0])[1]

    @classmethod
    def _activate_window(cls, hwnd):
        if win32gui is None:
            return
        try:
            if win32con is not None:
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            else:
                win32gui.ShowWindow(hwnd, 9)
            win32gui.SetForegroundWindow(hwnd)
        except Exception as exc:
            log_error(f"Failed to activate UltraViewer window: {exc}")

    @classmethod
    def _find_edit_rects(cls, parent_hwnd):
        if win32gui is None:
            return []

        rects = []

        def callback(hwnd, _):
            try:
                class_name = win32gui.GetClassName(hwnd).lower()
            except Exception:
                return True
            if "edit" not in class_name:
                return True
            if not win32gui.IsWindowVisible(hwnd):
                return True
            rects.append(win32gui.GetWindowRect(hwnd))
            return True

        win32gui.EnumChildWindows(parent_hwnd, callback, None)
        rects.sort(key=lambda rect: (rect[1], rect[0]))
        return rects

    @classmethod
    def _find_connect_button_rect(cls, parent_hwnd):
        if win32gui is None:
            return None

        button_rects = []

        def callback(hwnd, _):
            try:
                class_name = win32gui.GetClassName(hwnd).lower()
            except Exception:
                return True
            if "button" not in class_name:
                return True
            title = win32gui.GetWindowText(hwnd).strip().lower()
            if title and any(keyword in title for keyword in cls.CONNECT_KEYWORDS):
                button_rects.append(win32gui.GetWindowRect(hwnd))
            return True

        win32gui.EnumChildWindows(parent_hwnd, callback, None)
        if button_rects:
            return button_rects[0]
        return None


class UltraViewerWorker(QThread):
    statusChanged = pyqtSignal(str)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client

    def run(self):
        try:
            self.statusChanged.emit(f"Connecting UltraViewer to {self.client.hostname}")
            UltraViewerController.launch_and_connect(self.client.uv_id, self.client.password)
            self.statusChanged.emit(f"UltraViewer launched for {self.client.hostname}")
        except Exception as exc:
            self.statusChanged.emit(f"UltraViewer failed for {self.client.hostname}: {exc}")
            log_error(f"UltraViewer launch failed for {self.client.hostname}: {exc}")


class ClientCommandWorker(QThread):
    statusChanged = pyqtSignal(str)

    def __init__(self, client, action, parent=None):
        super().__init__(parent)
        self.client = client
        self.action = action

    def run(self):
        if not self.client.ip:
            self.statusChanged.emit(f"{self.client.hostname} has no IP address")
            return

        url = f"http://{self.client.ip}:{self.client.control_port}/{self.action}"
        request = urllib.request.Request(url, method="POST")

        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                response.read()
            self.statusChanged.emit(f"{self.action.title()} sent to {self.client.hostname}")
        except urllib.error.URLError as exc:
            self.statusChanged.emit(f"{self.action.title()} failed for {self.client.hostname}: {exc}")
            log_error(f"{self.action.title()} request failed for {self.client.hostname}: {exc}")


class CardWidget(QFrame):
    CARD_SIZE = QSize(290, 240)

    clicked = pyqtSignal(str, int)
    doubleClicked = pyqtSignal(str)
    menuRequested = pyqtSignal(str, QPoint)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client
        self._selected = False
        self._hovered = False

        self.setObjectName("cardContainer")
        self.setFixedSize(self.CARD_SIZE)
        self.setAttribute(Qt.WA_StyledBackground, True)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(24)
        shadow.setOffset(0, 8)
        shadow.setColor(QColor(0, 0, 0, 140))
        self.setGraphicsEffect(shadow)

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)

        self.cardFrame = QFrame()
        self.cardFrame.setObjectName("cardFrame")
        outer_layout.addWidget(self.cardFrame)

        layout = QVBoxLayout(self.cardFrame)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        header_layout = QHBoxLayout()
        header_layout.setSpacing(10)

        self.iconLabel = QLabel()
        self.iconLabel.setObjectName("cardIcon")
        self.iconLabel.setPixmap(self.style().standardIcon(QStyle.SP_ComputerIcon).pixmap(24, 24))
        self.iconLabel.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        header_layout.addWidget(self.iconLabel, 0, Qt.AlignTop)

        title_layout = QVBoxLayout()
        title_layout.setSpacing(2)

        self.hostnameLabel = QLabel()
        self.hostnameLabel.setObjectName("hostnameLabel")
        self.hostnameLabel.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        title_layout.addWidget(self.hostnameLabel)

        self.statusLabel = QLabel()
        self.statusLabel.setObjectName("statusPill")
        self.statusLabel.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        title_layout.addWidget(self.statusLabel, 0, Qt.AlignLeft)
        header_layout.addLayout(title_layout, 1)

        self.selectionLabel = QLabel("Selected")
        self.selectionLabel.setObjectName("selectionBadge")
        self.selectionLabel.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.selectionLabel.setVisible(False)
        header_layout.addWidget(self.selectionLabel, 0, Qt.AlignTop)
        layout.addLayout(header_layout)

        self.detailsFrame = QFrame()
        self.detailsFrame.setObjectName("detailsFrame")
        details_layout = QVBoxLayout(self.detailsFrame)
        details_layout.setContentsMargins(12, 12, 12, 12)
        details_layout.setSpacing(8)

        self.ipValue = self._add_info_row(details_layout, "IP")
        self.roomValue = self._add_info_row(details_layout, "Room")
        self.uvIdValue = self._add_info_row(details_layout, "UltraViewer ID")
        self.passwordValue = self._add_info_row(details_layout, "Password")
        layout.addWidget(self.detailsFrame, 1)

        self.hintLabel = QLabel("Double click to connect. Right click for actions.")
        self.hintLabel.setObjectName("cardHint")
        self.hintLabel.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        layout.addWidget(self.hintLabel)

        self.update_client(client)

    def _add_info_row(self, layout, key_text):
        row = QFrame()
        row.setObjectName("infoRow")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(10)

        key_label = QLabel(key_text)
        key_label.setObjectName("infoKey")
        key_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        row_layout.addWidget(key_label)

        value_label = QLabel()
        value_label.setObjectName("infoValue")
        value_label.setWordWrap(True)
        value_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        row_layout.addWidget(value_label, 1)

        layout.addWidget(row)
        return value_label

    def update_client(self, client, status_only=False):
        self.client = client
        self.cardFrame.setProperty("status", client.status_key)
        self.statusLabel.setProperty("status", client.status_key)
        self.statusLabel.setText(client.status_text)

        if not status_only:
            self.hostnameLabel.setText(client.hostname)
            self.ipValue.setText(client.ip or "-")
            self.roomValue.setText(client.room or "-")
            self.uvIdValue.setText(client.uv_id or "-")
            self.passwordValue.setText(client.password or "-")

        self._refresh_styles()

    def set_selected(self, selected):
        self._selected = bool(selected)
        self.cardFrame.setProperty("selected", self._selected)
        self.selectionLabel.setVisible(self._selected)
        self._refresh_styles()

    def sizeHint(self):
        return self.CARD_SIZE

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.client.hostname, int(event.modifiers()))
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.doubleClicked.emit(self.client.hostname)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        self.menuRequested.emit(self.client.hostname, event.globalPos())
        event.accept()

    def enterEvent(self, event):
        self._hovered = True
        self.cardFrame.setProperty("hovered", True)
        self._refresh_styles()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.cardFrame.setProperty("hovered", False)
        self._refresh_styles()
        super().leaveEvent(event)

    def _refresh_styles(self):
        for widget in (self.cardFrame, self.statusLabel):
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            widget.update()


class PlaceholderCardWidget(QFrame):
    CARD_SIZE = QSize(420, 220)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("placeholderCard")
        self.setFixedSize(self.CARD_SIZE)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(20)
        shadow.setOffset(0, 8)
        shadow.setColor(QColor(0, 0, 0, 120))
        self.setGraphicsEffect(shadow)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)

        icon_label = QLabel()
        icon_label.setPixmap(self.style().standardIcon(QStyle.SP_ComputerIcon).pixmap(28, 28))
        layout.addWidget(icon_label, 0, Qt.AlignLeft)

        title = QLabel("No clients connected")
        title.setObjectName("placeholderTitle")
        layout.addWidget(title)

        message = QLabel("The dashboard is running safely. Clients will appear here when they report in.")
        message.setObjectName("placeholderMessage")
        message.setWordWrap(True)
        layout.addWidget(message)
        layout.addStretch(1)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Server Classroom Dashboard")
        self.resize(1500, 960)

        self.cards = {}
        self.clients = {}
        self.visible_hostnames = []
        self.selected_hostnames = set()
        self.room_names = ["All Rooms"]
        self.active_room = "All Rooms"
        self.structure_signature = ()
        self.is_refreshing = False
        self.remote_workers = []
        self.command_workers = []

        self.room_buttons = {}
        self.placeholder_card = PlaceholderCardWidget()

        self.refreshButton = None
        self.remoteButton = None
        self.restartButton = None
        self.shutdownButton = None
        self.roomButtonsLayout = None
        self.totalCountLabel = None
        self.onlineCountLabel = None
        self.offlineCountLabel = None
        self.selectionLabel = None
        self.actionLabel = None
        self.filterLabel = None
        self.roomBadge = None
        self.panelSubtitle = None
        self.scrollArea = None
        self.gridContainer = None
        self.gridLayout = None

        self._build_ui()
        self.setStyleSheet(self._stylesheet())

        initial_clients = load_clients()
        self.refresh_ui(initial_clients, force_relayout=True)

        self.refreshTimer = QTimer(self)
        self.refreshTimer.setInterval(REFRESH_INTERVAL_MS)
        self.refreshTimer.timeout.connect(self.safe_refresh)
        self.refreshTimer.start()

    def _build_ui(self):
        root = QWidget()
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(18, 18, 18, 18)
        root_layout.setSpacing(14)

        root_layout.addWidget(self._build_toolbar())

        content_layout = QHBoxLayout()
        content_layout.setSpacing(14)
        content_layout.addWidget(self._build_sidebar())
        content_layout.addWidget(self._build_center_panel(), 1)
        root_layout.addLayout(content_layout, 1)

        root_layout.addWidget(self._build_status_bar())
        self.setCentralWidget(root)

    def _build_toolbar(self):
        frame = QFrame()
        frame.setObjectName("toolbarFrame")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(12)

        title_layout = QVBoxLayout()
        title_layout.setSpacing(2)

        title = QLabel("Tutor Console")
        title.setObjectName("windowTitle")
        title_layout.addWidget(title)

        subtitle = QLabel("Stable classroom grid with reused cards and 60-second safe refresh.")
        subtitle.setObjectName("windowMeta")
        title_layout.addWidget(subtitle)
        layout.addLayout(title_layout, 1)

        self.refreshButton = self._toolbar_button("Refresh")
        self.refreshButton.clicked.connect(self.manual_refresh)
        layout.addWidget(self.refreshButton)

        self.remoteButton = self._toolbar_button("Connect")
        self.remoteButton.clicked.connect(self._remote_selected)
        layout.addWidget(self.remoteButton)

        self.restartButton = self._toolbar_button("Restart", "warning")
        self.restartButton.clicked.connect(self._restart_selected)
        layout.addWidget(self.restartButton)

        self.shutdownButton = self._toolbar_button("Shutdown", "danger")
        self.shutdownButton.clicked.connect(self._shutdown_selected)
        layout.addWidget(self.shutdownButton)
        return frame

    def _toolbar_button(self, text, kind="default"):
        button = QPushButton(text)
        button.setObjectName("toolbarButton")
        if kind != "default":
            button.setProperty("kind", kind)
        return button

    def _build_sidebar(self):
        frame = QFrame()
        frame.setObjectName("sidebarFrame")
        frame.setFixedWidth(220)

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(14, 16, 14, 16)
        layout.setSpacing(8)

        title = QLabel("Rooms")
        title.setObjectName("sidebarTitle")
        layout.addWidget(title)

        subtitle = QLabel("Filter clients by classroom.")
        subtitle.setObjectName("sidebarMeta")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        self.roomButtonsLayout = QVBoxLayout()
        self.roomButtonsLayout.setSpacing(8)
        layout.addLayout(self.roomButtonsLayout)

        layout.addStretch(1)
        return frame

    def _build_center_panel(self):
        frame = QFrame()
        frame.setObjectName("gridPanel")

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(10)

        title_layout = QVBoxLayout()
        title_layout.setSpacing(2)

        panel_title = QLabel("Client Computers")
        panel_title.setObjectName("panelTitle")
        title_layout.addWidget(panel_title)

        self.panelSubtitle = QLabel("0 visible cards")
        self.panelSubtitle.setObjectName("panelSubtitle")
        title_layout.addWidget(self.panelSubtitle)
        header.addLayout(title_layout, 1)

        self.roomBadge = QLabel("All Rooms")
        self.roomBadge.setObjectName("roomBadge")
        header.addWidget(self.roomBadge)
        layout.addLayout(header)

        self.scrollArea = QScrollArea()
        self.scrollArea.setWidgetResizable(True)
        self.scrollArea.setFrameShape(QFrame.NoFrame)
        self.scrollArea.viewport().installEventFilter(self)

        self.gridContainer = QWidget()
        self.gridContainer.setObjectName("gridContainer")
        self.gridLayout = QGridLayout(self.gridContainer)
        self.gridLayout.setContentsMargins(4, 4, 4, 4)
        self.gridLayout.setHorizontalSpacing(14)
        self.gridLayout.setVerticalSpacing(14)
        self.scrollArea.setWidget(self.gridContainer)
        layout.addWidget(self.scrollArea, 1)
        return frame

    def _build_status_bar(self):
        frame = QFrame()
        frame.setObjectName("statusFrame")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(10)

        total_chip, self.totalCountLabel = self._status_chip("Total clients")
        online_chip, self.onlineCountLabel = self._status_chip("Online count")
        offline_chip, self.offlineCountLabel = self._status_chip("Offline count")

        layout.addWidget(total_chip)
        layout.addWidget(online_chip)
        layout.addWidget(offline_chip)
        layout.addStretch(1)

        self.selectionLabel = QLabel("Selected: 0")
        self.selectionLabel.setObjectName("statusMetaLabel")
        layout.addWidget(self.selectionLabel)

        self.filterLabel = QLabel("Filter: All Rooms")
        self.filterLabel.setObjectName("statusMetaLabel")
        layout.addWidget(self.filterLabel)

        self.actionLabel = QLabel("Ready")
        self.actionLabel.setObjectName("statusActionLabel")
        layout.addWidget(self.actionLabel)
        return frame

    def _status_chip(self, text):
        frame = QFrame()
        frame.setObjectName("statusChip")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(8)

        label = QLabel(text)
        label.setObjectName("statusChipLabel")

        value = QLabel("0")
        value.setObjectName("statusChipValue")

        layout.addWidget(label)
        layout.addWidget(value)
        return frame, value

    def safe_refresh(self):
        if self.is_refreshing:
            return

        self.is_refreshing = True
        try:
            clients = load_clients()
            if self._structure_changed(clients):
                self.refresh_ui(clients)
            else:
                self.update_status_only(clients)
        except Exception as exc:
            log_error(f"Dashboard safe_refresh failed: {exc}\n{traceback.format_exc()}")
            self._set_action_message(f"Refresh failed: {exc}")
        finally:
            self.is_refreshing = False

    def manual_refresh(self):
        if self.is_refreshing:
            return

        self.is_refreshing = True
        try:
            clients = load_clients()
            self.refresh_ui(clients, force_relayout=True)
            self._set_action_message("Manual refresh complete")
        except Exception as exc:
            log_error(f"Dashboard manual_refresh failed: {exc}\n{traceback.format_exc()}")
            self._set_action_message(f"Manual refresh failed: {exc}")
        finally:
            self.is_refreshing = False

    def _structure_changed(self, clients):
        new_signature = tuple(sorted((client.hostname, client.room) for client in clients.values()))
        return new_signature != self.structure_signature

    def _filtered_clients(self, clients):
        visible = list(clients.values())
        if self.active_room != "All Rooms":
            visible = [client for client in visible if client.room == self.active_room]
        return sorted(visible, key=lambda client: (client.room.lower(), client.hostname.lower()))

    def refresh_ui(self, clients, force_relayout=False):
        self.clients = clients
        self.structure_signature = tuple(sorted((client.hostname, client.room) for client in clients.values()))

        self.room_names = ["All Rooms"] + sorted({client.room for client in clients.values()})
        if self.active_room not in self.room_names:
            self.active_room = "All Rooms"
        self._rebuild_room_sidebar_buttons()

        current_hostnames = set(clients)
        existing_hostnames = set(self.cards)

        for hostname in sorted(current_hostnames - existing_hostnames):
            card = CardWidget(clients[hostname])
            card.clicked.connect(self._handle_card_clicked)
            card.doubleClicked.connect(self._remote_hostname)
            card.menuRequested.connect(self._show_card_menu)
            self.cards[hostname] = card

        for hostname in sorted(existing_hostnames - current_hostnames):
            card = self.cards.pop(hostname)
            self.gridLayout.removeWidget(card)
            card.deleteLater()
            self.selected_hostnames.discard(hostname)

        for hostname, client in clients.items():
            self.cards[hostname].update_client(client)
            self.cards[hostname].set_selected(hostname in self.selected_hostnames)

        visible_clients = self._filtered_clients(clients)
        new_visible_hostnames = [client.hostname for client in visible_clients]
        if force_relayout or new_visible_hostnames != self.visible_hostnames:
            self.visible_hostnames = new_visible_hostnames
            self._relayout_cards()

        self._update_sidebar_selection()
        self._update_status_bar(visible_clients)

    def update_status_only(self, clients):
        self.clients = clients
        visible_clients = self._filtered_clients(clients)
        visible_hostnames = {client.hostname for client in visible_clients}
        self.selected_hostnames = {hostname for hostname in self.selected_hostnames if hostname in self.clients}

        for hostname, client in clients.items():
            card = self.cards.get(hostname)
            if card is not None:
                card.update_client(client, status_only=True)
                card.set_selected(hostname in self.selected_hostnames)

        self.selectionLabel.setText(f"Selected: {len(self.selected_hostnames)}")
        self._update_status_bar(visible_clients)

        if set(self.visible_hostnames) != visible_hostnames:
            self.refresh_ui(clients)

    def _relayout_cards(self):
        while self.gridLayout.count():
            self.gridLayout.takeAt(0)

        widgets = [self.cards[hostname] for hostname in self.visible_hostnames if hostname in self.cards]
        if not widgets:
            widgets = [self.placeholder_card]

        card_width = max(widget.sizeHint().width() for widget in widgets)
        spacing = self.gridLayout.horizontalSpacing()
        available_width = max(1, self.scrollArea.viewport().width() - 20)
        columns = max(1, available_width // max(1, card_width + spacing))

        for index, widget in enumerate(widgets):
            row = index // columns
            column = index % columns
            self.gridLayout.addWidget(widget, row, column)

        for column in range(columns):
            self.gridLayout.setColumnStretch(column, 1)
        self.gridLayout.setRowStretch((len(widgets) // columns) + 1, 1)

    def _rebuild_room_sidebar_buttons(self):
        while self.roomButtonsLayout.count():
            item = self.roomButtonsLayout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        self.room_buttons = {}
        for room in self.room_names:
            button = QPushButton(room)
            button.setObjectName("roomButton")
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.clicked.connect(lambda checked=False, selected_room=room: self._set_room_filter(selected_room))
            self.roomButtonsLayout.addWidget(button)
            self.room_buttons[room] = button

        self._update_sidebar_selection()

    def _update_sidebar_selection(self):
        for room_name, button in self.room_buttons.items():
            button.setChecked(room_name == self.active_room)

    def _set_room_filter(self, room):
        self.active_room = room
        self.refresh_ui(self.clients, force_relayout=True)

    def _update_status_bar(self, visible_clients):
        online_count = sum(1 for client in visible_clients if client.online)
        offline_count = len(visible_clients) - online_count

        self.totalCountLabel.setText(str(len(visible_clients)))
        self.onlineCountLabel.setText(str(online_count))
        self.offlineCountLabel.setText(str(offline_count))
        self.selectionLabel.setText(f"Selected: {len(self.selected_hostnames)}")
        self.filterLabel.setText(f"Filter: {self.active_room}")
        self.roomBadge.setText(self.active_room)
        self.panelSubtitle.setText(
            f"{len(visible_clients)} visible cards  |  Auto refresh: 60 sec  |  No full rebuild"
        )

    def _handle_card_clicked(self, hostname, modifiers):
        ctrl_pressed = bool(modifiers & int(Qt.ControlModifier))
        if ctrl_pressed:
            if hostname in self.selected_hostnames:
                self.selected_hostnames.remove(hostname)
            else:
                self.selected_hostnames.add(hostname)
        else:
            self.selected_hostnames = {hostname}
        self._sync_selection()

    def _sync_selection(self):
        for hostname in self.visible_hostnames:
            card = self.cards.get(hostname)
            if card is not None:
                card.set_selected(hostname in self.selected_hostnames)
        self.selectionLabel.setText(f"Selected: {len(self.selected_hostnames)}")

    def _selected_clients(self):
        return [self.clients[hostname] for hostname in self.selected_hostnames if hostname in self.clients]

    def _show_card_menu(self, hostname, global_pos):
        if hostname not in self.selected_hostnames:
            self.selected_hostnames = {hostname}
            self._sync_selection()

        menu = QMenu(self)
        connect_action = menu.addAction("Connect")
        restart_action = menu.addAction("Restart")
        shutdown_action = menu.addAction("Shutdown")

        chosen = menu.exec_(global_pos)
        if chosen == connect_action:
            self._remote_selected()
        elif chosen == restart_action:
            self._restart_selected()
        elif chosen == shutdown_action:
            self._shutdown_selected()

    def _remote_hostname(self, hostname):
        client = self.clients.get(hostname)
        if client is not None:
            self._launch_ultraviewer(client)

    def _remote_selected(self):
        clients = self._selected_clients()
        if not clients:
            self._set_action_message("No client selected")
            return
        if len(clients) != 1:
            self._set_action_message("Connect supports one client at a time")
            return
        self._launch_ultraviewer(clients[0])

    def _launch_ultraviewer(self, client):
        worker = UltraViewerWorker(client, self)
        worker.statusChanged.connect(self._set_action_message)
        worker.finished.connect(lambda worker_ref=worker: self._cleanup_remote_worker(worker_ref))
        self.remote_workers.append(worker)
        worker.start()

    def _restart_selected(self):
        self._dispatch_power_command("restart")

    def _shutdown_selected(self):
        self._dispatch_power_command("shutdown")

    def _dispatch_power_command(self, action):
        clients = self._selected_clients()
        if not clients:
            self._set_action_message(f"No client selected for {action}")
            return

        for client in clients:
            worker = ClientCommandWorker(client, action, self)
            worker.statusChanged.connect(self._set_action_message)
            worker.finished.connect(lambda worker_ref=worker: self._cleanup_command_worker(worker_ref))
            self.command_workers.append(worker)
            worker.start()

        self._set_action_message(f"{action.title()} requested for {len(clients)} client(s)")

    def _cleanup_remote_worker(self, worker):
        if worker in self.remote_workers:
            self.remote_workers.remove(worker)
        worker.deleteLater()

    def _cleanup_command_worker(self, worker):
        if worker in self.command_workers:
            self.command_workers.remove(worker)
        worker.deleteLater()

    def _set_action_message(self, message):
        self.actionLabel.setText(message)

    def eventFilter(self, obj, event):
        if obj == self.scrollArea.viewport() and event.type() == QEvent.Resize:
            QTimer.singleShot(0, self._relayout_cards)
        return super().eventFilter(obj, event)

    def _stylesheet(self):
        return """
        QWidget {
            background: #1e1e2f;
            color: #f3f6ff;
            font-family: "Segoe UI";
            font-size: 10pt;
        }
        QFrame#toolbarFrame, QFrame#sidebarFrame, QFrame#gridPanel, QFrame#statusFrame {
            background: #27293d;
            border: 1px solid #373a56;
            border-radius: 18px;
        }
        QLabel#windowTitle {
            font-size: 20pt;
            font-weight: 700;
            color: white;
        }
        QLabel#windowMeta, QLabel#panelSubtitle, QLabel#sidebarMeta, QLabel#statusMetaLabel {
            color: #aeb8d9;
        }
        QLabel#panelTitle, QLabel#sidebarTitle {
            color: white;
            font-size: 14pt;
            font-weight: 700;
        }
        QPushButton#toolbarButton {
            background: #353a59;
            border: 1px solid #444a70;
            border-radius: 12px;
            padding: 10px 16px;
            color: #f7f9ff;
            font-weight: 600;
        }
        QPushButton#toolbarButton:hover {
            background: #41476c;
        }
        QPushButton#toolbarButton[kind="warning"] {
            background: #a96d1d;
            border-color: #c6842b;
        }
        QPushButton#toolbarButton[kind="danger"] {
            background: #8f2d2d;
            border-color: #b94141;
        }
        QPushButton#roomButton {
            background: #2f3350;
            border: 1px solid #3d4469;
            border-radius: 10px;
            padding: 10px 12px;
            text-align: left;
            color: #edf1ff;
        }
        QPushButton#roomButton:checked {
            background: #5260a9;
            border-color: #7a88db;
        }
        QFrame#cardFrame {
            border-radius: 18px;
            border: 1px solid rgba(255, 255, 255, 0.12);
        }
        QFrame#cardFrame[status="online"] {
            background: #2ecc71;
        }
        QFrame#cardFrame[status="offline"] {
            background: #e74c3c;
        }
        QFrame#cardFrame[selected="true"] {
            border: 2px solid #f5f7ff;
        }
        QFrame#cardFrame[hovered="true"] {
            border: 2px solid rgba(255, 255, 255, 0.45);
        }
        QLabel#hostnameLabel {
            font-size: 13pt;
            font-weight: 700;
            color: white;
        }
        QLabel#statusPill {
            padding: 4px 10px;
            border-radius: 10px;
            font-weight: 700;
            color: #132015;
            background: rgba(255, 255, 255, 0.85);
        }
        QLabel#statusPill[status="offline"] {
            color: #3b1111;
        }
        QLabel#selectionBadge {
            background: rgba(15, 24, 36, 0.35);
            color: white;
            border-radius: 9px;
            padding: 4px 8px;
            font-weight: 700;
        }
        QFrame#detailsFrame {
            background: rgba(18, 22, 35, 0.24);
            border-radius: 14px;
        }
        QLabel#infoKey {
            color: rgba(255, 255, 255, 0.82);
            font-weight: 700;
            min-width: 92px;
        }
        QLabel#infoValue {
            color: white;
        }
        QLabel#cardHint {
            color: rgba(255, 255, 255, 0.88);
            font-size: 9pt;
        }
        QFrame#placeholderCard {
            background: #2a3048;
            border: 1px solid #3c456c;
            border-radius: 18px;
        }
        QLabel#placeholderTitle {
            color: white;
            font-size: 16pt;
            font-weight: 700;
        }
        QLabel#placeholderMessage {
            color: #c8d0ef;
            font-size: 10pt;
        }
        QFrame#statusChip {
            background: #2f3350;
            border: 1px solid #3d4469;
            border-radius: 12px;
        }
        QLabel#statusChipLabel {
            color: #cdd5f0;
            font-weight: 600;
        }
        QLabel#statusChipValue {
            color: white;
            font-size: 13pt;
            font-weight: 700;
        }
        QLabel#statusActionLabel {
            color: #f7faff;
            font-weight: 600;
        }
        QLabel#roomBadge {
            background: #2f3350;
            border: 1px solid #42496f;
            border-radius: 12px;
            padding: 6px 12px;
            color: white;
            font-weight: 700;
        }
        """


def main():
    try:
        app = QApplication(sys.argv)
        window = MainWindow()
        window.show()
        return app.exec_()
    except Exception:
        error_text = traceback.format_exc()
        log_error(f"Unhandled dashboard startup error:\n{error_text}")
        raise


if __name__ == "__main__":
    sys.exit(main())
