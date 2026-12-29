"""Local Flask API for the Smart E-Bin image classifier."""

import ipaddress
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from threading import Lock, Thread
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import cv2
import numpy as np
from flask import Flask, Response, jsonify, request

import camera_python
from database.firestore import (
    EmailPasswordProviderNotEnabledError,
    FirebaseAuthenticationSetupError,
    FirestoreUnavailableError,
    InvalidCredentialsError,
    UserAlreadyRegisteredError,
    get_leaderboard,
    login_user,
    register_user,
)


MAX_IMAGE_PIXELS = 30_000_000
MODEL = None
MODEL_SIGNATURE = None
MODEL_LOCK = Lock()
DEVICE_LOCK = Lock()
DEVICE_TELEMETRY = None
LEVEL_SENSOR_TELEMETRY = None
DEVICE_ONLINE_TIMEOUT_SECONDS = 15
COMMAND_LOCK = Lock()
BIN_SESSION_LOCK = Lock()
BIN_SESSIONS = {}
BIN_SESSION_TTL_SECONDS = 300
BIN_SESSION_MAX_ATTEMPTS = 5
BIN_SESSION_REJECT_COMMAND_INTERVAL_SECONDS = 2
CAMERA_EWASTE_DETECTED = False
CAMERA_LAST_ANALYSIS_AT = 0.0
CAMERA_DETECTION_TIMEOUT_SECONDS = 5.0
ESP32_CONTROL_TIMEOUT_SECONDS = 3
SERVER_CAMERA_LOCK = Lock()
SERVER_CAMERA_START_LOCK = Lock()
SERVER_CAMERA_THREAD = None
SERVER_CAMERA_FRAME = None
SERVER_CAMERA_FRAME_AT = None
SERVER_CAMERA_ERROR = None
SERVER_CAMERA_STARTED = False
VERDICT_LABELS = {
    "MACH DIEN TU": "MẠCH ĐIỆN TỬ",
    "CO THE LA MACH": "CÓ THỂ LÀ MẠCH",
    "KHONG PHAI MACH": "KHÔNG PHẢI MẠCH",
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024


def _capture_server_camera():
    global SERVER_CAMERA_ERROR, SERVER_CAMERA_FRAME
    global SERVER_CAMERA_FRAME_AT, SERVER_CAMERA_STARTED
    while True:
        try:
            configured_index = os.environ.get("CAMERA_INDEX")
            camera_index = (
                int(configured_index)
                if configured_index is not None
                else camera_python.pick_camera_index([])
            )
        except ValueError:
            with SERVER_CAMERA_LOCK:
                SERVER_CAMERA_ERROR = "CAMERA_INDEX phải là số nguyên."
            return

        backend = cv2.CAP_DSHOW if os.name == "nt" else cv2.CAP_ANY
        capture = cv2.VideoCapture(camera_index, backend)
        if not capture.isOpened():
            capture.release()
            with SERVER_CAMERA_LOCK:
                SERVER_CAMERA_ERROR = (
                    f"Không mở được webcam máy chủ (camera index {camera_index}). "
                    "Hãy kiểm tra kết nối hoặc đặt CAMERA_INDEX."
                )
                SERVER_CAMERA_STARTED = True
            time.sleep(2)
            continue

        capture.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        with SERVER_CAMERA_LOCK:
            SERVER_CAMERA_ERROR = None
            SERVER_CAMERA_STARTED = True

        while True:
            ok, frame = capture.read()
            if not ok:
                capture.release()
                with SERVER_CAMERA_LOCK:
                    SERVER_CAMERA_ERROR = "Mất tín hiệu webcam máy chủ; đang thử kết nối lại."
                break

            encoded_ok, encoded = cv2.imencode(
                ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80]
            )
            if encoded_ok:
                with SERVER_CAMERA_LOCK:
                    SERVER_CAMERA_FRAME = encoded.tobytes()
                    SERVER_CAMERA_FRAME_AT = time.monotonic()
                    SERVER_CAMERA_ERROR = None

        time.sleep(1)


def start_server_camera():
    global SERVER_CAMERA_THREAD
    with SERVER_CAMERA_START_LOCK:
        if SERVER_CAMERA_THREAD is None or not SERVER_CAMERA_THREAD.is_alive():
            SERVER_CAMERA_THREAD = Thread(
                target=_capture_server_camera,
                name="server-webcam",
                daemon=True,
            )
            SERVER_CAMERA_THREAD.start()

    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        with SERVER_CAMERA_LOCK:
            if (
                SERVER_CAMERA_FRAME is not None
                and SERVER_CAMERA_FRAME_AT is not None
                and time.monotonic() - SERVER_CAMERA_FRAME_AT <= 2
            ):
                return True, None
            if SERVER_CAMERA_STARTED and SERVER_CAMERA_ERROR:
                return False, SERVER_CAMERA_ERROR
        time.sleep(0.05)

    with SERVER_CAMERA_LOCK:
        return False, SERVER_CAMERA_ERROR or "Webcam máy chủ chưa gửi được hình ảnh."


def latest_server_camera_frame():
    with SERVER_CAMERA_LOCK:
        if (
            SERVER_CAMERA_FRAME_AT is None
            or time.monotonic() - SERVER_CAMERA_FRAME_AT > 2
        ):
            return None
        return SERVER_CAMERA_FRAME


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


def should_send_open_lid(verdict, source):
    global CAMERA_EWASTE_DETECTED, CAMERA_LAST_ANALYSIS_AT
    with COMMAND_LOCK:
        is_ewaste = verdict == "MACH DIEN TU"
        should_open_lid = is_ewaste
        if source in ("camera", "server_camera"):
            now = time.monotonic()
            if now - CAMERA_LAST_ANALYSIS_AT > CAMERA_DETECTION_TIMEOUT_SECONDS:
                CAMERA_EWASTE_DETECTED = False
            should_open_lid = is_ewaste and not CAMERA_EWASTE_DETECTED
            CAMERA_EWASTE_DETECTED = is_ewaste
            CAMERA_LAST_ANALYSIS_AT = now

        return should_open_lid


def send_esp32_command(command):
    with DEVICE_LOCK:
        telemetry = dict(DEVICE_TELEMETRY) if DEVICE_TELEMETRY else None
    if telemetry is None:
        raise RuntimeError("Chưa nhận telemetry để xác định địa chỉ ESP32.")
    age_seconds = datetime.now(timezone.utc).timestamp() - telemetry["lastSeenEpoch"]
    if age_seconds > DEVICE_ONLINE_TIMEOUT_SECONDS:
        raise RuntimeError("ESP32 đang ngoại tuyến; không gửi được lệnh mở nắp.")

    device_ip = telemetry.get("deviceIp")
    if not device_ip:
        raise RuntimeError("Firmware ESP32 chưa gửi địa chỉ IP trong telemetry.")

    body = json.dumps({"command": command}).encode("utf-8")
    request = Request(
        f"http://{device_ip}/control",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=ESP32_CONTROL_TIMEOUT_SECONDS) as response:
            status_code = response.getcode()
            response_body = response.read().decode("utf-8")
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"ESP32 từ chối lệnh (HTTP {error.code}): {detail}"
        ) from error
    except (URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"Không kết nối được ESP32 qua Wi-Fi: {error}") from error

    if not 200 <= status_code < 300:
        raise RuntimeError(f"ESP32 trả về HTTP {status_code}.")
    try:
        result = json.loads(response_body)
    except json.JSONDecodeError as error:
        raise RuntimeError("ESP32 trả về phản hồi JSON không hợp lệ.") from error
    if not isinstance(result, dict) or result.get("status") != "ok":
        raise RuntimeError("ESP32 chưa xác nhận lệnh mở nắp.")


def current_model():
    global MODEL, MODEL_SIGNATURE
    with MODEL_LOCK:
        try:
            model_stat = os.stat(camera_python.MODEL_PATH)
        except FileNotFoundError:
            MODEL = None
            MODEL_SIGNATURE = None
            return None

        signature = (model_stat.st_mtime_ns, model_stat.st_size)
        if signature != MODEL_SIGNATURE:
            MODEL = camera_python.load_model()
            MODEL_SIGNATURE = signature
        return MODEL


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify(error="Ảnh vượt quá giới hạn 10 MB."), 413


@app.post("/api/telemetry")
def receive_telemetry():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Dữ liệu telemetry phải là JSON hợp lệ."), 400

    device_id = payload.get("deviceId", "main")
    if device_id not in ("main", "fill_sensor"):
        return jsonify(error="deviceId không hợp lệ."), 400

    fill_percent = payload.get("fillPercent")
    if fill_percent is not None and (
        isinstance(fill_percent, bool)
        or not isinstance(fill_percent, (int, float))
        or not 0 <= fill_percent <= 100
    ):
        return jsonify(error="fillPercent phải là số từ 0 đến 100 hoặc null."), 400

    if device_id == "fill_sensor":
        if "fillPercent" not in payload:
            return jsonify(error="Cảm biến mức rác phải gửi fillPercent."), 400
    else:
        lid_open = payload.get("lidOpen")
        if not isinstance(lid_open, bool):
            return jsonify(error="lidOpen phải là true hoặc false."), 400

    device_ip = payload.get("deviceIp")
    if device_ip is not None:
        if not isinstance(device_ip, str):
            return jsonify(error="deviceIp phải là địa chỉ IPv4 dạng chuỗi."), 400
        try:
            parsed_ip = ipaddress.ip_address(device_ip)
        except ValueError:
            return jsonify(error="deviceIp không phải địa chỉ IP hợp lệ."), 400
        if parsed_ip.version != 4:
            return jsonify(error="deviceIp phải là địa chỉ IPv4."), 400
        device_ip = str(parsed_ip)

    rssi = payload.get("rssi")
    if isinstance(rssi, bool) or not isinstance(rssi, int) or not -127 <= rssi <= 0:
        return jsonify(error="rssi phải là số nguyên từ -127 đến 0."), 400

    now = datetime.now(timezone.utc)
    global DEVICE_TELEMETRY, LEVEL_SENSOR_TELEMETRY
    with DEVICE_LOCK:
        if device_id == "fill_sensor":
            previous = LEVEL_SENSOR_TELEMETRY or {}
            history = list(previous.get("history", []))
            if fill_percent is not None:
                history.append(
                    {"timestamp": now.isoformat(), "fillPercent": round(fill_percent, 1)}
                )
            LEVEL_SENSOR_TELEMETRY = {
                "fillPercent": round(fill_percent, 1) if fill_percent is not None else None,
                "rssi": rssi,
                "deviceIp": device_ip,
                "lastSeen": now.isoformat(),
                "lastSeenEpoch": now.timestamp(),
                "history": history[-1000:],
            }
            return jsonify(ok=True, lastSeen=now.isoformat()), 200

        previous = DEVICE_TELEMETRY or {}
        history = list(previous.get("history", []))
        if fill_percent is not None:
            history.append(
                {"timestamp": now.isoformat(), "fillPercent": round(fill_percent, 1)}
            )
        DEVICE_TELEMETRY = {
            "fillPercent": round(fill_percent, 1) if fill_percent is not None else None,
            "lidOpen": lid_open,
            "rssi": rssi,
            "deviceIp": device_ip,
            "lastSeen": now.isoformat(),
            "lastSeenEpoch": now.timestamp(),
            "history": history[-1000:],
        }

    return jsonify(ok=True, lastSeen=now.isoformat()), 200


@app.post("/api/register")
def register():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Dữ liệu đăng ký phải là JSON hợp lệ."), 400

    name = payload.get("name")
    email = payload.get("email")
    password = payload.get("password")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
        return jsonify(error="Họ tên phải từ 1 đến 60 ký tự."), 400
    if not isinstance(email, str):
        return jsonify(error="Email không hợp lệ."), 400
    email = email.strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return jsonify(error="Email không hợp lệ."), 400
    if not isinstance(password, str) or not 8 <= len(password) <= 4096:
        return jsonify(error="Mật khẩu phải có từ 8 đến 4096 ký tự."), 400

    try:
        user = register_user(
            name=name.strip(),
            email=email,
            password=password,
        )
    except UserAlreadyRegisteredError as error:
        return jsonify(error=str(error)), 409
    except EmailPasswordProviderNotEnabledError as error:
        app.logger.error("Firebase Email/Password sign-in provider is not enabled.")
        return jsonify(error=str(error)), 503
    except FirestoreUnavailableError:
        app.logger.exception("Firebase registration failed")
        return jsonify(error="Không thể lưu tài khoản vào Firebase lúc này."), 503

    return jsonify(ok=True, **user), 201


@app.post("/api/login")
def login():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Dữ liệu đăng nhập phải là JSON hợp lệ."), 400

    email = payload.get("email")
    password = payload.get("password")
    if not isinstance(email, str):
        return jsonify(error="Email không hợp lệ."), 400
    email = email.strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return jsonify(error="Email không hợp lệ."), 400
    if not isinstance(password, str) or not password:
        return jsonify(error="Vui lòng nhập mật khẩu."), 400

    try:
        user = login_user(email=email, password=password)
    except InvalidCredentialsError:
        return jsonify(error="Email hoặc mật khẩu không đúng."), 401
    except FirebaseAuthenticationSetupError as error:
        app.logger.error("Firebase Authentication login configuration is missing.")
        return jsonify(error=str(error)), 503
    except FirestoreUnavailableError:
        app.logger.exception("Firebase login failed")
        return jsonify(error="Không thể đăng nhập bằng Firebase lúc này."), 503

    return jsonify(ok=True, **user), 200


@app.get("/api/leaderboard")
def leaderboard():
    try:
        users = get_leaderboard()
    except FirestoreUnavailableError:
        app.logger.exception("Firebase leaderboard request failed")
        return jsonify(error="Không thể tải bảng xếp hạng lúc này."), 503

    return jsonify(users=users), 200


@app.post("/api/bin-sessions/start")
def start_bin_session():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Dữ liệu sử dụng thùng phải là JSON hợp lệ."), 400

    purpose = payload.get("purpose", "user")
    if purpose not in ("user", "collector"):
        return jsonify(error="Mục đích sử dụng thùng không hợp lệ."), 400

    address = payload.get("address")
    if not isinstance(address, str) or not 1 <= len(address.strip()) <= 160:
        return jsonify(error="Địa chỉ thùng phải từ 1 đến 160 ký tự."), 400
    address = address.strip()

    bin_id = payload.get("binId")
    if purpose == "collector" and (
        not isinstance(bin_id, str)
        or not re.fullmatch(r"ebin-\d{2}", bin_id)
    ):
        return jsonify(error="Mã thùng thu gom không hợp lệ."), 400

    otp = f"{secrets.randbelow(1_000_000):06d}"
    try:
        send_esp32_command(f"OTP:{otp}")
    except RuntimeError as error:
        return jsonify(error=str(error)), 503

    now = time.monotonic()
    session_id = secrets.token_urlsafe(24)
    with BIN_SESSION_LOCK:
        if purpose == "collector":
            for session in BIN_SESSIONS.values():
                if session.get("purpose") == "collector" and session["stage"] not in (
                    "completed",
                    "expired",
                ):
                    session["stage"] = "cancelled"
                    session["otp"] = None
        expired_sessions = [
            key
            for key, session in BIN_SESSIONS.items()
            if session["expiresAt"] <= now
        ]
        for key in expired_sessions:
            del BIN_SESSIONS[key]
        BIN_SESSIONS[session_id] = {
            "address": address,
            "binId": bin_id,
            "purpose": purpose,
            "otp": otp,
            "attempts": 0,
            "stage": "awaiting_otp",
            "expiresAt": now + BIN_SESSION_TTL_SECONDS,
            "lastRejectCommandAt": None,
        }

    return jsonify(
        sessionId=session_id,
        status="awaiting_otp",
        expiresInSeconds=BIN_SESSION_TTL_SECONDS,
    ), 201


@app.post("/api/bin-sessions/verify")
def verify_bin_session():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Dữ liệu xác nhận OTP phải là JSON hợp lệ."), 400

    session_id = payload.get("sessionId")
    code = payload.get("code")
    if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
        return jsonify(error="Phiên sử dụng thùng không hợp lệ."), 400
    if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
        return jsonify(error="Mã OTP phải gồm đúng 6 chữ số."), 400

    with BIN_SESSION_LOCK:
        session = BIN_SESSIONS.get(session_id)
        if session is None:
            return jsonify(error="Không tìm thấy phiên sử dụng thùng. Hãy bắt đầu lại."), 404
        if session["expiresAt"] <= time.monotonic():
            session["stage"] = "expired"
            session["otp"] = None
            return jsonify(error="Mã OTP đã hết hạn. Hãy bắt đầu lại."), 410
        if session["stage"] != "awaiting_otp":
            return jsonify(error="Phiên này không còn chờ xác nhận OTP."), 409
        if code != session["otp"]:
            session["attempts"] += 1
            attempts_remaining = BIN_SESSION_MAX_ATTEMPTS - session["attempts"]
            if attempts_remaining <= 0:
                session["stage"] = "expired"
                session["otp"] = None
                return jsonify(error="Đã nhập sai OTP quá số lần cho phép. Hãy bắt đầu lại."), 429
            return jsonify(
                error="Mã OTP chưa chính xác.",
                attemptsRemaining=attempts_remaining,
            ), 401
        session["stage"] = "verifying"

    try:
        command = (
            "COLLECTOR_READY"
            if session.get("purpose") == "collector"
            else "SCAN_ITEM"
        )
        send_esp32_command(command)
    except RuntimeError as error:
        with BIN_SESSION_LOCK:
            session = BIN_SESSIONS.get(session_id)
            if session and session["stage"] == "verifying":
                session["stage"] = "awaiting_otp"
        return jsonify(error=str(error)), 503

    with BIN_SESSION_LOCK:
        session = BIN_SESSIONS.get(session_id)
        if session is None or session["stage"] != "verifying":
            return jsonify(error="Phiên sử dụng thùng đã hết hạn. Hãy bắt đầu lại."), 410
        session["stage"] = (
            "awaiting_rfid"
            if session.get("purpose") == "collector"
            else "awaiting_scan"
        )
        session["otp"] = None

    return jsonify(status=session["stage"]), 200


@app.post("/api/bin-sessions/skip-otp")
def skip_collector_otp_for_test():
    if os.environ.get("EBIN_ENABLE_COLLECTOR_OTP_BYPASS") != "1":
        return jsonify(
            error=(
                "Đã tắt bỏ qua OTP. Chỉ bật "
                "EBIN_ENABLE_COLLECTOR_OTP_BYPASS=1 khi kiểm thử tại chỗ."
            )
        ), 403

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Dữ liệu bỏ qua OTP phải là JSON hợp lệ."), 400

    session_id = payload.get("sessionId")
    if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
        return jsonify(error="Phiên thu gom không hợp lệ."), 400

    with BIN_SESSION_LOCK:
        session = BIN_SESSIONS.get(session_id)
        if session is None:
            return jsonify(error="Không tìm thấy phiên thu gom."), 404
        if session.get("purpose") != "collector":
            return jsonify(error="Chỉ phiên thu gom mới hỗ trợ bỏ qua OTP."), 403
        if session["expiresAt"] <= time.monotonic():
            session["stage"] = "expired"
            session["otp"] = None
            return jsonify(error="Phiên thu gom đã hết hạn."), 410
        if session["stage"] != "awaiting_otp":
            return jsonify(error="Phiên này không còn chờ xác nhận OTP."), 409
        session["stage"] = "verifying"

    try:
        send_esp32_command("COLLECTOR_READY")
    except RuntimeError as error:
        with BIN_SESSION_LOCK:
            session = BIN_SESSIONS.get(session_id)
            if session and session["stage"] == "verifying":
                session["stage"] = "awaiting_otp"
        return jsonify(error=str(error)), 503

    with BIN_SESSION_LOCK:
        session = BIN_SESSIONS.get(session_id)
        if session is None or session["stage"] != "verifying":
            return jsonify(error="Phiên thu gom đã hết hạn. Hãy bắt đầu lại."), 410
        session["stage"] = "awaiting_rfid"
        session["otp"] = None

    return jsonify(status="awaiting_rfid", bypassed=True), 200


@app.get("/api/collector-access/poll")
def poll_collector_access():
    now = time.monotonic()
    with BIN_SESSION_LOCK:
        for session_id, session in reversed(list(BIN_SESSIONS.items())):
            if session.get("purpose") != "collector":
                continue
            if session["expiresAt"] <= now:
                session["stage"] = "expired"
                session["otp"] = None
                continue
            if session["stage"] == "awaiting_rfid":
                return jsonify(
                    authorized=True,
                    sessionId=session_id,
                    binId=session["binId"],
                    expiresInSeconds=max(
                        0, int(session["expiresAt"] - now)
                    ),
                ), 200

    return jsonify(authorized=False), 200


@app.post("/api/collector-access/complete")
def complete_collector_access():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Dữ liệu hoàn tất thu gom phải là JSON hợp lệ."), 400

    session_id = payload.get("sessionId")
    if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
        return jsonify(error="Phiên thu gom không hợp lệ."), 400

    with BIN_SESSION_LOCK:
        session = BIN_SESSIONS.get(session_id)
        if session is None or session.get("purpose") != "collector":
            return jsonify(error="Không tìm thấy phiên thu gom."), 404
        if session["stage"] == "completed":
            return jsonify(status="completed"), 200
        if session["expiresAt"] <= time.monotonic():
            session["stage"] = "expired"
            return jsonify(error="Phiên thu gom đã hết hạn."), 410
        if session["stage"] != "awaiting_rfid":
            return jsonify(error="Phiên thu gom chưa được xác thực OTP."), 409
        session["stage"] = "completed"

    return jsonify(status="completed"), 200


@app.get("/api/telemetry")
def get_telemetry():
    with DEVICE_LOCK:
        if DEVICE_TELEMETRY is None and LEVEL_SENSOR_TELEMETRY is None:
            return jsonify(error="Thiết bị chưa gửi dữ liệu telemetry."), 503
        main_telemetry = dict(DEVICE_TELEMETRY) if DEVICE_TELEMETRY else None
        sensor_telemetry = (
            dict(LEVEL_SENSOR_TELEMETRY) if LEVEL_SENSOR_TELEMETRY else None
        )

    now_epoch = datetime.now(timezone.utc).timestamp()
    control_online = (
        main_telemetry is not None
        and now_epoch - main_telemetry["lastSeenEpoch"] <= DEVICE_ONLINE_TIMEOUT_SECONDS
    )
    sensor_online = (
        sensor_telemetry is not None
        and now_epoch - sensor_telemetry["lastSeenEpoch"] <= DEVICE_ONLINE_TIMEOUT_SECONDS
    )

    result = (
        dict(main_telemetry)
        if main_telemetry is not None
        else dict(sensor_telemetry)
    )
    if main_telemetry is None:
        result["lidOpen"] = False
        result["deviceIp"] = None
    if sensor_telemetry is not None:
        result["sensorRssi"] = sensor_telemetry["rssi"]
        result["sensorIp"] = sensor_telemetry["deviceIp"]
        result["fillLastSeen"] = sensor_telemetry["lastSeen"]
        if (
            (sensor_online and sensor_telemetry["fillPercent"] is not None)
            or main_telemetry is None
        ):
            result["fillPercent"] = sensor_telemetry["fillPercent"]
            result["history"] = sensor_telemetry["history"]
    else:
        result["sensorRssi"] = None
        result["sensorIp"] = None
        result["fillLastSeen"] = None

    old_battery_fill = (
        main_telemetry["fillPercent"] if main_telemetry is not None else None
    )
    circuit_fill = (
        sensor_telemetry["fillPercent"] if sensor_telemetry is not None else None
    )
    result["oldBatteryFillPercent"] = old_battery_fill
    result["electronicCircuitFillPercent"] = circuit_fill
    result["oldBatteryHistory"] = (
        main_telemetry["history"] if main_telemetry is not None else []
    )
    result["electronicCircuitHistory"] = (
        sensor_telemetry["history"] if sensor_telemetry is not None else []
    )
    available_fill_levels = [
        fill for fill in (old_battery_fill, circuit_fill) if fill is not None
    ]
    result["fillPercent"] = max(available_fill_levels) if available_fill_levels else None

    latest_telemetry = max(
        (telemetry for telemetry in (main_telemetry, sensor_telemetry) if telemetry),
        key=lambda telemetry: telemetry["lastSeenEpoch"],
    )
    result["lastSeen"] = latest_telemetry["lastSeen"]
    result["online"] = control_online or sensor_online
    result["controlOnline"] = control_online
    result["sensorOnline"] = sensor_online
    result.pop("lastSeenEpoch", None)
    return jsonify(result)


@app.get("/api/health")
def health():
    model = current_model()
    sample_counts = {}
    for label, folder in (
        ("mach", camera_python.DIR_MACH),
        ("khong_phai", camera_python.DIR_OTHER),
    ):
        try:
            sample_counts[label] = sum(
                name.lower().endswith((".jpg", ".jpeg", ".png"))
                for name in os.listdir(folder)
            )
        except FileNotFoundError:
            sample_counts[label] = 0

    return jsonify(
        status="ok",
        modelLoaded=model is not None,
        modelAccuracy=model.get("acc") if model else None,
        sampleCounts=sample_counts,
    )


@app.get("/api/camera/status")
def camera_status():
    ready, error = start_server_camera()
    if not ready:
        return jsonify(error=error), 503
    return jsonify(status="ok", ready=True)


@app.get("/api/camera/frame")
def camera_frame():
    frame = latest_server_camera_frame()
    if frame is None:
        ready, error = start_server_camera()
        if not ready:
            return jsonify(error=error), 503
        frame = latest_server_camera_frame()
    if frame is None:
        return jsonify(error="Webcam máy chủ chưa có khung hình."), 503
    return Response(frame, mimetype="image/jpeg")


@app.get("/api/camera/stream")
def camera_stream():
    ready, error = start_server_camera()
    if not ready:
        return jsonify(error=error), 503

    def frames():
        last_frame = None
        while True:
            frame = latest_server_camera_frame()
            if frame is not None and frame != last_frame:
                last_frame = frame
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: "
                    + str(len(frame)).encode("ascii")
                    + b"\r\n\r\n"
                    + frame
                    + b"\r\n"
                )
            time.sleep(0.05)

    return Response(
        frames(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/analyze")
def analyze_image():
    source = request.form.get("source", "upload")
    guided_session_id = request.form.get("sessionId") if source == "guided" else None
    if source == "guided":
        if not guided_session_id:
            return jsonify(error="Thiếu phiên sử dụng thùng."), 400
        with BIN_SESSION_LOCK:
            session = BIN_SESSIONS.get(guided_session_id)
            if session is None:
                return jsonify(error="Không tìm thấy phiên sử dụng thùng."), 404
            if session["expiresAt"] <= time.monotonic():
                session["stage"] = "expired"
                return jsonify(error="Phiên sử dụng thùng đã hết hạn. Hãy bắt đầu lại."), 410
            if session["stage"] != "awaiting_scan":
                return jsonify(error="Phiên này chưa sẵn sàng để quét vật thể."), 409

    if source in ("server_camera", "guided"):
        encoded_image = latest_server_camera_frame()
        if encoded_image is None:
            ready, error = start_server_camera()
            if not ready:
                return jsonify(error=error), 503
            encoded_image = latest_server_camera_frame()
    else:
        image_file = request.files.get("image")
        if image_file is None or not image_file.filename:
            return jsonify(error="Vui lòng chọn ảnh để phân tích."), 400
        encoded_image = image_file.read()
    if not encoded_image:
        return jsonify(error="Không nhận được khung hình từ webcam máy chủ."), 503

    image = cv2.imdecode(np.frombuffer(encoded_image, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return jsonify(error="Không đọc được ảnh. Hãy chọn tệp JPG hoặc PNG hợp lệ."), 400

    height, width = image.shape[:2]
    if width < 16 or height < 16:
        return jsonify(error="Ảnh quá nhỏ để phân tích. Hãy chọn ảnh tối thiểu 16 × 16 px."), 400
    if width * height > MAX_IMAGE_PIXELS:
        return jsonify(error="Kích thước ảnh quá lớn để phân tích."), 413

    if source in ("camera", "server_camera"):
        image = cv2.resize(image, (camera_python.AW, camera_python.AH))
    elif width > camera_python.AW:
        resized_height = max(1, int(round(height * camera_python.AW / width)))
        image = cv2.resize(image, (camera_python.AW, resized_height))

    result = camera_python.classify(image)
    try:
        weights = {
            "pcb": float(request.form.get("weightPcb", camera_python.W_PCB)),
            "detail": float(request.form.get("weightDetail", camera_python.W_DET)),
            "gold": float(request.form.get("weightGold", camera_python.W_GOLD)),
        }
        threshold_maybe = float(request.form.get("thresholdMaybe", camera_python.T_LOW))
        threshold_board = float(request.form.get("thresholdBoard", camera_python.T_HIGH))
    except ValueError:
        return jsonify(error="Thông số hiệu chỉnh phải là số hợp lệ."), 400

    if any(not 0 <= weight <= 1 for weight in weights.values()):
        return jsonify(error="Trọng số phải nằm trong khoảng 0 đến 1."), 400
    if not 10 <= threshold_maybe <= 80 or not 30 <= threshold_board <= 95:
        return jsonify(error="Ngưỡng phân loại nằm ngoài phạm vi cho phép."), 400
    if threshold_board <= threshold_maybe:
        threshold_board = threshold_maybe + 1

    weight_sum = sum(weights.values())
    if weight_sum == 0:
        weight_sum = 1
    pcb_score = min(1, result["pcb_pct"] / 100 / camera_python.PCB_FULL)
    detail_score = min(1, result["det_pct"] / 100 / camera_python.DET_FULL)
    gold_score = min(1, result["gold_pct"] / 100 / camera_python.GOLD_FULL)
    legacy_score = 100 * (
        weights["pcb"] * pcb_score
        + weights["detail"] * detail_score
        + weights["gold"] * gold_score
    ) / weight_sum

    model = current_model()
    model_score = float(camera_python.predict_proba(model, result["feat"]) * 100) if model else None
    mode = request.form.get("mode", "legacy")
    if mode not in ("legacy", "model"):
        return jsonify(error="Chế độ phân loại không hợp lệ."), 400
    if mode == "model" and model_score is None:
        return jsonify(error="Chưa có model đã huấn luyện để sử dụng."), 409

    score = model_score if mode == "model" else legacy_score
    if result["warn"] or score < threshold_maybe:
        verdict = "KHONG PHAI MACH"
    elif score < threshold_board:
        verdict = "CO THE LA MACH"
    else:
        verdict = "MACH DIEN TU"

    is_guided_scan = source == "guided"
    item_approved = verdict == "MACH DIEN TU"
    should_open_lid = should_send_open_lid(verdict, source)
    lid_open_command_sent = False
    device_command_sent = False
    lid_open_command_error = None
    if is_guided_scan:
        command = "ALLOW_ITEM" if item_approved else None
        if not item_approved:
            with BIN_SESSION_LOCK:
                session = BIN_SESSIONS.get(guided_session_id)
                now = time.monotonic()
                last_reject_command_at = (
                    session.get("lastRejectCommandAt") if session is not None else None
                )
                if session is not None and (
                    last_reject_command_at is None
                    or now - last_reject_command_at
                    >= BIN_SESSION_REJECT_COMMAND_INTERVAL_SECONDS
                ):
                    session["lastRejectCommandAt"] = now
                    command = "ITEM_REJECTED"

        if command is not None:
            try:
                send_esp32_command(command)
                device_command_sent = True
                lid_open_command_sent = item_approved
            except RuntimeError as error:
                lid_open_command_error = str(error)

        with BIN_SESSION_LOCK:
            session = BIN_SESSIONS.get(guided_session_id)
            if session is not None:
                session["stage"] = (
                    "approved" if item_approved and device_command_sent else "awaiting_scan"
                )
    elif should_open_lid:
        try:
            send_esp32_command("E_WASTE")
            lid_open_command_sent = True
        except RuntimeError as error:
            lid_open_command_error = str(error)

    return jsonify(
        label=VERDICT_LABELS[verdict],
        labelCode=verdict,
        itemApproved=item_approved if is_guided_scan else None,
        deviceCommandSent=device_command_sent if is_guided_scan else None,
        lidOpenCommandSent=lid_open_command_sent,
        lidOpenCommandError=lid_open_command_error,
        score=round(float(score), 1),
        legacyScore=round(float(legacy_score), 1),
        modelScore=round(model_score, 1) if model_score is not None else None,
        modelLoaded=model is not None,
        modelAccuracy=model.get("acc") if model else None,
        warning=result["warn"] or None,
        mode=mode,
        image={"width": width, "height": height},
        metrics={
            "pcbPercent": round(float(result["pcb_pct"]), 1),
            "goldPercent": round(float(result["gold_pct"]), 1),
            "detailPercent": round(float(result["det_pct"]), 1),
            "brightnessPercent": round(float(result["brightness"]), 1),
            "sharpness": round(float(result["blur"]), 1),
        },
    )


if __name__ == "__main__":
    host = os.environ.get("CAMERA_API_HOST", "0.0.0.0")
    port = int(os.environ.get("CAMERA_API_PORT", "5000"))
    app.run(host=host, port=port, debug=False)
