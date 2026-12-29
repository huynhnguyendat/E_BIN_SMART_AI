import json
import unittest
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import api
from database import firestore as firestore_database
from database.firestore import (
    EmailPasswordProviderNotEnabledError,
    FirestoreUnavailableError,
    InvalidCredentialsError,
    get_leaderboard,
    login_user,
)
from firebase_admin.exceptions import NotFoundError


class RegisterRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()

    @patch("api.register_user")
    def test_registration_creates_user_and_returns_firestore_uid(self, register_user):
        register_user.return_value = {
            "uid": "firebase-user-id",
            "name": "Nguyen Van A",
            "email": "user@example.com",
            "role": "user",
        }

        response = self.client.post(
            "/api/register",
            json={
                "name": "  Nguyen Van A  ",
                "email": " User@Example.com ",
                "password": "secure-password",
            },
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["uid"], "firebase-user-id")
        register_user.assert_called_once_with(
            name="Nguyen Van A",
            email="user@example.com",
            password="secure-password",
        )

    @patch("api.register_user")
    def test_registration_rejects_short_password_before_firebase(self, register_user):
        response = self.client.post(
            "/api/register",
            json={
                "name": "Nguyen Van A",
                "email": "user@example.com",
                "password": "short",
            },
        )

        self.assertEqual(response.status_code, 400)
        register_user.assert_not_called()

    @patch(
        "api.register_user",
        side_effect=EmailPasswordProviderNotEnabledError(
            "Firebase Authentication chưa có cấu hình nhà cung cấp đăng nhập. "
            "Hãy bật Email/Password trong Firebase Console."
        ),
    )
    def test_registration_explains_when_email_password_provider_is_disabled(
        self, _register_user
    ):
        response = self.client.post(
            "/api/register",
            json={
                "name": "Nguyen Van A",
                "email": "user@example.com",
                "password": "secure-password",
            },
        )

        self.assertEqual(response.status_code, 503)
        self.assertIn("bật Email/Password", response.get_json()["error"])


class LoginRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()

    @patch("api.login_user")
    def test_login_returns_authenticated_profile(self, login_user_mock):
        login_user_mock.return_value = {
            "uid": "firebase-user-id",
            "name": "Nguyen Van A",
            "email": "user@example.com",
            "role": "user",
            "token": "firebase-id-token",
        }

        response = self.client.post(
            "/api/login",
            json={"email": " User@Example.com ", "password": "secure-password"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["token"], "firebase-id-token")
        login_user_mock.assert_called_once_with(
            email="user@example.com",
            password="secure-password",
        )

    @patch("api.login_user", side_effect=InvalidCredentialsError())
    def test_login_returns_generic_invalid_credentials(self, _login_user):
        response = self.client.post(
            "/api/login",
            json={"email": "user@example.com", "password": "wrong-password"},
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["error"], "Email hoặc mật khẩu không đúng.")


class LeaderboardRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()

    @patch("api.get_leaderboard")
    def test_leaderboard_returns_public_user_scores(self, get_leaderboard_mock):
        get_leaderboard_mock.return_value = [
            {"name": "Nguyen Van A", "points": 120, "contributions": 12}
        ]

        response = self.client.get("/api/leaderboard")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["users"],
            [{"name": "Nguyen Van A", "points": 120, "contributions": 12}],
        )

    @patch("api.get_leaderboard", side_effect=FirestoreUnavailableError())
    def test_leaderboard_reports_firestore_unavailable(self, _get_leaderboard):
        response = self.client.get("/api/leaderboard")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["error"],
            "Không thể tải bảng xếp hạng lúc này.",
        )


class BinSessionRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()
        with api.BIN_SESSION_LOCK:
            api.BIN_SESSIONS.clear()

    @patch("api.start_server_camera", return_value=(False, "Webcam máy chủ chưa kết nối."))
    def test_server_camera_status_reports_camera_errors(self, _start_camera):
        response = self.client.get("/api/camera/status")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["error"],
            "Webcam máy chủ chưa kết nối.",
        )

    @patch("api.latest_server_camera_frame", return_value=b"server-webcam-frame")
    def test_server_camera_frame_returns_the_server_capture(self, _latest_frame):
        response = self.client.get("/api/camera/frame")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/jpeg")
        self.assertEqual(response.data, b"server-webcam-frame")

    @patch("api.start_server_camera", return_value=(True, None))
    @patch("api.latest_server_camera_frame", return_value=b"server-webcam-frame")
    def test_server_camera_stream_serves_mjpeg_frames(self, _latest_frame, _start_camera):
        response = self.client.get("/api/camera/stream", buffered=False)
        try:
            self.assertIn(b"multipart/x-mixed-replace", response.content_type.encode())
            self.assertIn(b"--frame", next(response.response))
        finally:
            response.close()

    @patch("api.send_esp32_command")
    def test_start_sends_otp_to_device_without_returning_it(self, send_command):
        response = self.client.post(
            "/api/bin-sessions/start",
            json={"address": "  E-Bin công viên A  "},
        )

        self.assertEqual(response.status_code, 201)
        payload = response.get_json()
        self.assertNotIn("otp", payload)
        self.assertRegex(send_command.call_args.args[0], r"^OTP:\d{6}$")
        self.assertEqual(payload["status"], "awaiting_otp")
        self.assertEqual(
            api.BIN_SESSIONS[payload["sessionId"]]["address"],
            "E-Bin công viên A",
        )

    @patch("api.send_esp32_command")
    def test_collector_session_enables_rfid_only_after_otp_and_completes(
        self, send_command
    ):
        start = self.client.post(
            "/api/bin-sessions/start",
            json={
                "purpose": "collector",
                "binId": "ebin-03",
                "address": "Công viên 29/3",
            },
        )

        self.assertEqual(start.status_code, 201)
        session_id = start.get_json()["sessionId"]
        otp = api.BIN_SESSIONS[session_id]["otp"]
        self.assertEqual(self.client.get("/api/collector-access/poll").get_json(), {
            "authorized": False,
        })

        verify = self.client.post(
            "/api/bin-sessions/verify",
            json={"sessionId": session_id, "code": otp},
        )

        self.assertEqual(verify.status_code, 200)
        self.assertEqual(verify.get_json()["status"], "awaiting_rfid")
        send_command.assert_has_calls([
            unittest.mock.call(f"OTP:{otp}"),
            unittest.mock.call("COLLECTOR_READY"),
        ])
        access = self.client.get("/api/collector-access/poll").get_json()
        self.assertTrue(access["authorized"])
        self.assertEqual(access["sessionId"], session_id)
        self.assertEqual(access["binId"], "ebin-03")

        complete = self.client.post(
            "/api/collector-access/complete",
            json={"sessionId": session_id},
        )

        self.assertEqual(complete.status_code, 200)
        self.assertEqual(complete.get_json()["status"], "completed")
        self.assertEqual(
            self.client.get("/api/collector-access/poll").get_json(),
            {"authorized": False},
        )

    @patch("api.send_esp32_command")
    def test_collector_start_rejects_missing_or_malformed_bin_id(self, send_command):
        response = self.client.post(
            "/api/bin-sessions/start",
            json={
                "purpose": "collector",
                "binId": "not-a-bin",
                "address": "Công viên 29/3",
            },
        )

        self.assertEqual(response.status_code, 400)
        send_command.assert_not_called()

    @patch("api.send_esp32_command")
    def test_collector_otp_skip_requires_test_flag_and_enables_rfid(self, send_command):
        start = self.client.post(
            "/api/bin-sessions/start",
            json={
                "purpose": "collector",
                "binId": "ebin-03",
                "address": "Công viên 29/3",
            },
        )
        session_id = start.get_json()["sessionId"]
        otp = api.BIN_SESSIONS[session_id]["otp"]

        with patch.dict("os.environ", {"EBIN_ENABLE_COLLECTOR_OTP_BYPASS": "0"}):
            disabled = self.client.post(
                "/api/bin-sessions/skip-otp",
                json={"sessionId": session_id},
            )
        self.assertEqual(disabled.status_code, 403)
        self.assertEqual(api.BIN_SESSIONS[session_id]["stage"], "awaiting_otp")

        with patch.dict("os.environ", {"EBIN_ENABLE_COLLECTOR_OTP_BYPASS": "1"}):
            enabled = self.client.post(
                "/api/bin-sessions/skip-otp",
                json={"sessionId": session_id},
            )

        self.assertEqual(enabled.status_code, 200)
        self.assertEqual(
            enabled.get_json(),
            {"status": "awaiting_rfid", "bypassed": True},
        )
        self.assertEqual(api.BIN_SESSIONS[session_id]["stage"], "awaiting_rfid")
        send_command.assert_has_calls([
            unittest.mock.call("OTP:" + otp),
            unittest.mock.call("COLLECTOR_READY"),
        ])

    @patch("api.send_esp32_command")
    def test_valid_otp_advances_session_and_requests_scan(self, send_command):
        with api.BIN_SESSION_LOCK:
            api.BIN_SESSIONS["session-test"] = {
                "address": "E-Bin A",
                "otp": "004219",
                "attempts": 0,
                "stage": "awaiting_otp",
                "expiresAt": api.time.monotonic() + 60,
            }

        response = self.client.post(
            "/api/bin-sessions/verify",
            json={"sessionId": "session-test", "code": "004219"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "awaiting_scan")
        send_command.assert_called_once_with("SCAN_ITEM")
        self.assertEqual(api.BIN_SESSIONS["session-test"]["stage"], "awaiting_scan")
        self.assertIsNone(api.BIN_SESSIONS["session-test"]["otp"])

    @patch("api.send_esp32_command")
    def test_wrong_otp_is_limited_and_expired_session_is_rejected(self, send_command):
        with api.BIN_SESSION_LOCK:
            api.BIN_SESSIONS["session-test"] = {
                "address": "E-Bin A",
                "otp": "004219",
                "attempts": 0,
                "stage": "awaiting_otp",
                "expiresAt": api.time.monotonic() - 1,
            }

        expired = self.client.post(
            "/api/bin-sessions/verify",
            json={"sessionId": "session-test", "code": "004219"},
        )

        self.assertEqual(expired.status_code, 410)
        send_command.assert_not_called()

        with api.BIN_SESSION_LOCK:
            api.BIN_SESSIONS["session-test"] = {
                "address": "E-Bin A",
                "otp": "004219",
                "attempts": 0,
                "stage": "awaiting_otp",
                "expiresAt": api.time.monotonic() + 60,
            }

        for _ in range(api.BIN_SESSION_MAX_ATTEMPTS - 1):
            response = self.client.post(
                "/api/bin-sessions/verify",
                json={"sessionId": "session-test", "code": "999999"},
            )
            self.assertEqual(response.status_code, 401)

        blocked = self.client.post(
            "/api/bin-sessions/verify",
            json={"sessionId": "session-test", "code": "999999"},
        )

        self.assertEqual(blocked.status_code, 429)
        send_command.assert_not_called()

    @patch("api.camera_python.predict_proba", return_value=0.90)
    @patch("api.send_esp32_command")
    @patch("api.current_model", return_value={"acc": 72})
    @patch("api.camera_python.classify")
    @patch("api.latest_server_camera_frame")
    def test_guided_analysis_uses_trained_model_and_sends_allow_command(
        self, server_frame, classify, _current_model, send_command, predict_proba
    ):
        classify.return_value = {
            "warn": False,
            "pcb_pct": 100,
            "det_pct": 100,
            "gold_pct": 100,
            "feat": None,
            "brightness": 50,
            "blur": 100,
        }
        with api.BIN_SESSION_LOCK:
            api.BIN_SESSIONS["session-test"] = {
                "address": "E-Bin A",
                "otp": None,
                "attempts": 0,
                "stage": "awaiting_scan",
                "expiresAt": api.time.monotonic() + 60,
            }
        ok, encoded_image = api.cv2.imencode(
            ".jpg",
            api.np.zeros((16, 16, 3), dtype=api.np.uint8),
        )
        self.assertTrue(ok)
        server_frame.return_value = encoded_image.tobytes()

        response = self.client.post(
            "/api/analyze",
            data={
                "source": "guided",
                "sessionId": "session-test",
                "mode": "model",
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["mode"], "model")
        self.assertTrue(payload["modelLoaded"])
        self.assertEqual(payload["modelAccuracy"], 72)
        self.assertEqual(payload["modelScore"], 90.0)
        self.assertTrue(payload["itemApproved"])
        self.assertTrue(payload["deviceCommandSent"])
        send_command.assert_called_once_with("ALLOW_ITEM")
        predict_proba.assert_called_once()
        self.assertEqual(api.BIN_SESSIONS["session-test"]["stage"], "approved")

    @patch("api.send_esp32_command")
    @patch("api.current_model", return_value=None)
    @patch("api.camera_python.classify")
    @patch("api.latest_server_camera_frame")
    def test_guided_rejections_throttle_device_commands_during_live_scan(
        self, server_frame, classify, _current_model, send_command
    ):
        classify.return_value = {
            "warn": True,
            "pcb_pct": 0,
            "det_pct": 0,
            "gold_pct": 0,
            "feat": None,
            "brightness": 50,
            "blur": 100,
        }
        with api.BIN_SESSION_LOCK:
            api.BIN_SESSIONS["session-test"] = {
                "address": "E-Bin A",
                "otp": None,
                "attempts": 0,
                "stage": "awaiting_scan",
                "expiresAt": api.time.monotonic() + 60,
                "lastRejectCommandAt": None,
            }
        ok, encoded_image = api.cv2.imencode(
            ".jpg",
            api.np.zeros((16, 16, 3), dtype=api.np.uint8),
        )
        self.assertTrue(ok)
        server_frame.return_value = encoded_image.tobytes()

        for _ in range(2):
            response = self.client.post(
                "/api/analyze",
                data={
                    "source": "guided",
                    "sessionId": "session-test",
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.get_json()["itemApproved"])

        send_command.assert_called_once_with("ITEM_REJECTED")
        self.assertEqual(api.BIN_SESSIONS["session-test"]["stage"], "awaiting_scan")


class TelemetryRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()
        with api.DEVICE_LOCK:
            api.DEVICE_TELEMETRY = None
            api.LEVEL_SENSOR_TELEMETRY = None

    def tearDown(self):
        with api.DEVICE_LOCK:
            api.DEVICE_TELEMETRY = None
            api.LEVEL_SENSOR_TELEMETRY = None

    def test_fill_sensor_updates_level_without_replacing_control_device(self):
        main_response = self.client.post(
            "/api/telemetry",
            json={
                "fillPercent": 12.0,
                "lidOpen": True,
                "rssi": -60,
                "deviceIp": "192.0.2.10",
            },
        )
        sensor_response = self.client.post(
            "/api/telemetry",
            json={
                "deviceId": "fill_sensor",
                "fillPercent": 72.5,
                "rssi": -50,
                "deviceIp": "192.0.2.20",
            },
        )

        self.assertEqual(main_response.status_code, 200)
        self.assertEqual(sensor_response.status_code, 200)
        telemetry = self.client.get("/api/telemetry").get_json()

        self.assertEqual(telemetry["fillPercent"], 72.5)
        self.assertEqual(telemetry["oldBatteryFillPercent"], 12.0)
        self.assertEqual(telemetry["electronicCircuitFillPercent"], 72.5)
        self.assertEqual(telemetry["oldBatteryHistory"][-1]["fillPercent"], 12.0)
        self.assertEqual(
            telemetry["electronicCircuitHistory"][-1]["fillPercent"], 72.5
        )
        self.assertEqual(telemetry["history"][-1]["fillPercent"], 72.5)
        self.assertTrue(telemetry["lidOpen"])
        self.assertEqual(telemetry["deviceIp"], "192.0.2.10")
        self.assertTrue(telemetry["controlOnline"])
        self.assertTrue(telemetry["sensorOnline"])


class FirestoreProfileTests(unittest.TestCase):
    @patch("database.firestore._firebase_app", return_value=object())
    @patch("database.firestore.auth.create_user")
    @patch("database.firestore.firestore.client")
    def test_profile_starts_with_point_fields_and_never_stores_password(
        self, firestore_client, create_user, _firebase_app
    ):
        create_user.return_value.uid = "firebase-user-id"

        firestore_database.register_user(
            name="Nguyen Van A",
            email="user@example.com",
            password="secure-password",
        )

        document = (
            firestore_client.return_value.collection.return_value.document.return_value
        )
        document.create.assert_called_once()
        profile = document.create.call_args.args[0]
        self.assertEqual(profile["uid"], "firebase-user-id")
        self.assertEqual(profile["role"], "user")
        self.assertEqual(profile["points"], 0)
        self.assertEqual(profile["contributions"], 0)
        self.assertIs(profile["createdAt"], firestore_database.firestore.SERVER_TIMESTAMP)
        self.assertNotIn("password", profile)

    @patch("database.firestore._firebase_app", return_value=object())
    @patch("database.firestore.firestore.client")
    def test_leaderboard_orders_users_and_omits_private_fields(
        self, firestore_client, _firebase_app
    ):
        top_profile = Mock()
        top_profile.to_dict.return_value = {
            "name": "  Nguyen Van A  ",
            "email": "private@example.com",
            "points": 120,
            "contributions": 12,
        }
        unranked_profile = Mock()
        unranked_profile.to_dict.return_value = {
            "name": " ",
            "points": "invalid",
            "contributions": False,
        }
        user_query = firestore_client.return_value.collection.return_value.where.return_value
        query = user_query.order_by.return_value
        query.limit.return_value.stream.return_value = [top_profile, unranked_profile]

        result = get_leaderboard()

        self.assertEqual(
            result,
            [
                {"name": "Nguyen Van A", "points": 120, "contributions": 12},
                {"name": "Người dùng E-Bin", "points": 0, "contributions": 0},
            ],
        )
        firestore_client.return_value.collection.return_value.where.assert_called_once_with(
            "role", "==", "user"
        )
        user_query.order_by.assert_called_once_with(
            "points", direction=firestore_database.firestore.Query.DESCENDING
        )

    @patch("database.firestore._firebase_app", return_value=object())
    @patch(
        "database.firestore.auth.create_user",
        side_effect=NotFoundError(
            "No auth provider found for the given identifier (CONFIGURATION_NOT_FOUND)."
        ),
    )
    def test_auth_provider_configuration_error_is_actionable(
        self, _create_user, _firebase_app
    ):
        with self.assertRaises(EmailPasswordProviderNotEnabledError):
            firestore_database.register_user(
                name="Nguyen Van A",
                email="user@example.com",
                password="secure-password",
            )

    def test_login_reads_profile_after_firebase_verifies_password(self):
        auth_result = {
            "localId": "firebase-user-id",
            "email": "user@example.com",
            "displayName": "Nguyen Van A",
            "idToken": "firebase-id-token",
        }
        snapshot = Mock(exists=True)
        snapshot.to_dict.return_value = {
            "name": "Nguyen Van A",
            "role": "user",
            "points": 0,
        }

        with (
            patch.dict("os.environ", {"FIREBASE_WEB_API_KEY": "test-api-key"}),
            patch("database.firestore._firebase_app", return_value=object()),
            patch(
                "database.firestore.urlopen",
                return_value=BytesIO(json.dumps(auth_result).encode("utf-8")),
            ),
            patch("database.firestore.firestore.client") as firestore_client,
        ):
            firestore_client.return_value.collection.return_value.document.return_value.get.return_value = snapshot
            result = login_user("user@example.com", "secure-password")

        self.assertEqual(result["uid"], "firebase-user-id")
        self.assertEqual(result["role"], "user")
        self.assertEqual(result["token"], "firebase-id-token")

    def test_login_maps_firebase_invalid_credentials(self):
        error_body = json.dumps(
            {"error": {"message": "INVALID_LOGIN_CREDENTIALS"}}
        ).encode("utf-8")
        http_error = HTTPError(
            "https://identitytoolkit.googleapis.com/",
            400,
            "Bad Request",
            {},
            BytesIO(error_body),
        )

        with (
            patch.dict("os.environ", {"FIREBASE_WEB_API_KEY": "test-api-key"}),
            patch("database.firestore._firebase_app", return_value=object()),
            patch("database.firestore.urlopen", side_effect=http_error),
        ):
            with self.assertRaises(InvalidCredentialsError):
                login_user("user@example.com", "wrong-password")


if __name__ == "__main__":
    unittest.main()
