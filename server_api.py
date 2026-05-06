import json
import threading
import time
import traceback
from pathlib import Path

from flask import Flask, jsonify, request


APP_DIR = Path(__file__).resolve().parent
CLIENTS_PATH = APP_DIR / "clients.json"
ERROR_LOG_PATH = APP_DIR / "server_api_error.log"
DEFAULT_CLIENTS = {}
DEFAULT_CONTROL_PORT = 5055

app = Flask(__name__)
CLIENTS_LOCK = threading.Lock()


def log_error(message):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with ERROR_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"[{timestamp}] {message}\n")
    except OSError:
        pass


def atomic_write_json(path, data):
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temp_path.replace(path)


def normalize_clients_storage(raw_data):
    if isinstance(raw_data, dict):
        normalized = {}
        for hostname, item in raw_data.items():
            if not isinstance(item, dict):
                continue
            resolved_name = str(item.get("hostname") or item.get("name") or hostname).strip()
            if not resolved_name:
                continue
            normalized[resolved_name] = dict(item)
        return normalized

    if isinstance(raw_data, list):
        normalized = {}
        for item in raw_data:
            if not isinstance(item, dict):
                continue
            hostname = str(item.get("hostname") or item.get("name") or "").strip()
            if not hostname:
                continue
            normalized[hostname] = dict(item)
        return normalized

    return dict(DEFAULT_CLIENTS)


def safe_load_clients():
    if not CLIENTS_PATH.exists():
        atomic_write_json(CLIENTS_PATH, DEFAULT_CLIENTS)
        return dict(DEFAULT_CLIENTS)

    try:
        raw_data = json.loads(CLIENTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log_error(f"Resetting clients.json after read failure: {exc}")
        atomic_write_json(CLIENTS_PATH, DEFAULT_CLIENTS)
        return dict(DEFAULT_CLIENTS)

    normalized = normalize_clients_storage(raw_data)
    if normalized != raw_data:
        atomic_write_json(CLIENTS_PATH, normalized)
    return normalized


def safe_save_clients(clients):
    atomic_write_json(CLIENTS_PATH, clients)


def normalize_timestamp(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return time.time()


def normalize_port(value, default=DEFAULT_CONTROL_PORT):
    try:
        port = int(value)
    except (TypeError, ValueError):
        return default
    if 1 <= port <= 65535:
        return port
    return default


def normalize_payload(payload):
    hostname = str(payload.get("hostname") or payload.get("name") or "").strip()
    if not hostname:
        raise ValueError("hostname is required")

    ip_address = str(payload.get("ip") or payload.get("ip_address") or "").strip()
    uv_id = str(payload.get("uv_id") or payload.get("ultraviewer_id") or "").strip()
    password = str(payload.get("password") or payload.get("ultraviewer_password") or "").strip()
    room = str(payload.get("room") or "").strip()

    return {
        "hostname": hostname,
        "name": hostname,
        "ip": ip_address,
        "ip_address": ip_address,
        "uv_id": uv_id,
        "ultraviewer_id": uv_id,
        "password": password,
        "ultraviewer_password": password,
        "room": room or "Unassigned",
        "last_seen": normalize_timestamp(payload.get("last_seen")),
        "online": True,
        "control_port": normalize_port(payload.get("control_port")),
    }


@app.post("/update")
def update_client():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid JSON payload"}), 400

    try:
        client_record = normalize_payload(payload)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        log_error(f"Payload normalization failed: {exc}\n{traceback.format_exc()}")
        return jsonify({"ok": False, "error": "payload normalization failed"}), 500

    with CLIENTS_LOCK:
        clients = safe_load_clients()
        existing = clients.get(client_record["hostname"], {})
        if isinstance(existing, dict) and existing.get("room") and client_record["room"] == "Unassigned":
            client_record["room"] = str(existing.get("room"))
        if isinstance(existing, dict) and existing.get("control_port") and "control_port" not in payload:
            client_record["control_port"] = normalize_port(existing.get("control_port"))
        clients[client_record["hostname"]] = client_record
        safe_save_clients(clients)

    return jsonify({"ok": True, "client": client_record})


@app.get("/clients")
def get_clients():
    with CLIENTS_LOCK:
        clients = safe_load_clients()
    return jsonify(clients)


def main():
    with CLIENTS_LOCK:
        safe_load_clients()
    app.run(host="0.0.0.0", port=5000, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log_error(f"Unhandled server API error:\n{traceback.format_exc()}")
        raise
