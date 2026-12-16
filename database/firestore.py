"""Firebase Authentication and Firestore operations."""

import json
import os
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import firebase_admin
from firebase_admin import auth, credentials, firestore
from firebase_admin.exceptions import FirebaseError, NotFoundError
from dotenv import load_dotenv
from google.api_core.exceptions import GoogleAPIError


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

_APP_LOCK = Lock()


class FirestoreUnavailableError(RuntimeError):
    """Raised when Firebase credentials or services are unavailable."""


class UserAlreadyRegisteredError(RuntimeError):
    """Raised when an account already exists for the email address."""


class EmailPasswordProviderNotEnabledError(RuntimeError):
    """Raised when Firebase Authentication has no configured sign-in provider."""


class InvalidCredentialsError(RuntimeError):
    """Raised when Firebase Authentication rejects an email/password pair."""


class FirebaseAuthenticationSetupError(RuntimeError):
    """Raised when Firebase Authentication client configuration is missing."""


def _firebase_app():
    try:
        return firebase_admin.get_app()
    except ValueError:
        pass

    credential_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if not credential_path:
        credential_path = str(Path(__file__).with_name("key.json"))
    credential_path = Path(credential_path).expanduser()
    if not credential_path.is_absolute():
        credential_path = PROJECT_ROOT / credential_path
    if not credential_path.is_file():
        raise FirestoreUnavailableError(
            "Firebase credentials are missing. Configure "
            "GOOGLE_APPLICATION_CREDENTIALS in ebinsmartAI/.env or place "
            "key.json in database/."
        )

    with _APP_LOCK:
        try:
            return firebase_admin.get_app()
        except ValueError:
            try:
                certificate = credentials.Certificate(str(credential_path))
                return firebase_admin.initialize_app(certificate)
            except (ValueError, FirebaseError, OSError) as error:
                raise FirestoreUnavailableError(
                    "Firebase credentials could not be initialized."
                ) from error


def register_user(name, email, password):
    """Create a Firebase Auth account and its point-ready Firestore profile."""
    app = _firebase_app()
    try:
        user = auth.create_user(
            email=email,
            password=password,
            display_name=name,
            app=app,
        )
    except auth.EmailAlreadyExistsError as error:
        raise UserAlreadyRegisteredError(
            "Email này đã được đăng ký."
        ) from error
    except NotFoundError as error:
        if "CONFIGURATION_NOT_FOUND" not in str(error):
            raise FirestoreUnavailableError(
                "Firebase could not find the authentication project configuration."
            ) from error
        raise EmailPasswordProviderNotEnabledError(
            "Firebase Authentication chưa có cấu hình nhà cung cấp đăng nhập. "
            "Hãy bật Email/Password trong Firebase Console."
        ) from error
    except FirebaseError as error:
        raise FirestoreUnavailableError(
            "Firebase không thể tạo tài khoản lúc này."
        ) from error

    profile = {
        "uid": user.uid,
        "name": name,
        "email": email,
        "role": "user",
        "points": 0,
        "contributions": 0,
        "createdAt": firestore.SERVER_TIMESTAMP,
    }

    try:
        firestore.client(app=app).collection("users").document(user.uid).create(profile)
    except (FirebaseError, GoogleAPIError, OSError) as error:
        try:
            auth.delete_user(user.uid, app=app)
        except (FirebaseError, GoogleAPIError, OSError) as cleanup_error:
            raise FirestoreUnavailableError(
                "The profile could not be saved and the temporary account could not "
                "be removed. Check the Firebase service logs."
            ) from cleanup_error
        raise FirestoreUnavailableError(
            "The profile could not be saved to Firestore."
        ) from error

    return {
        "uid": user.uid,
        "name": name,
        "email": email,
        "role": "user",
    }


def login_user(email, password):
    """Authenticate with Firebase and load the user's Firestore profile."""
    app = _firebase_app()
    api_key = os.environ.get("FIREBASE_WEB_API_KEY", "").strip()
    if not api_key:
        raise FirebaseAuthenticationSetupError(
            "Chưa cấu hình FIREBASE_WEB_API_KEY để đăng nhập Firebase."
        )

    url = (
        "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?"
        + urlencode({"key": api_key})
    )
    body = json.dumps(
        {"email": email, "password": password, "returnSecureToken": True}
    ).encode("utf-8")
    auth_request = Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urlopen(auth_request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        try:
            error_body = json.loads(error.read().decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            error_body = {}
        finally:
            error.close()
        error_data = error_body.get("error") if isinstance(error_body, dict) else None
        error_code = error_data.get("message") if isinstance(error_data, dict) else None
        if error_code in (
            "EMAIL_NOT_FOUND",
            "INVALID_PASSWORD",
            "INVALID_LOGIN_CREDENTIALS",
        ):
            raise InvalidCredentialsError(
                "Email hoặc mật khẩu không đúng."
            ) from error
        if error_code == "OPERATION_NOT_ALLOWED":
            raise FirebaseAuthenticationSetupError(
                "Firebase Authentication chưa bật nhà cung cấp Email/Password."
            ) from error
        if error_code in ("API_KEY_INVALID", "PROJECT_NOT_FOUND"):
            raise FirebaseAuthenticationSetupError(
                "FIREBASE_WEB_API_KEY không hợp lệ hoặc không thuộc dự án Firebase đang dùng."
            ) from error
        raise FirestoreUnavailableError(
            "Firebase Authentication không thể xác thực lúc này."
        ) from error
    except (URLError, TimeoutError, OSError) as error:
        raise FirestoreUnavailableError(
            "Không kết nối được Firebase Authentication."
        ) from error
    except json.JSONDecodeError as error:
        raise FirestoreUnavailableError(
            "Firebase Authentication trả về phản hồi không hợp lệ."
        ) from error

    uid = result.get("localId") if isinstance(result, dict) else None
    token = result.get("idToken") if isinstance(result, dict) else None
    if not isinstance(uid, str) or not uid or not isinstance(token, str) or not token:
        raise FirestoreUnavailableError(
            "Firebase Authentication không trả về thông tin tài khoản hợp lệ."
        )

    try:
        profile_snapshot = (
            firestore.client(app=app).collection("users").document(uid).get()
        )
    except (FirebaseError, GoogleAPIError, OSError) as error:
        raise FirestoreUnavailableError(
            "Không đọc được hồ sơ người dùng trong Firestore."
        ) from error

    if not profile_snapshot.exists:
        raise FirestoreUnavailableError(
            "Tài khoản đã xác thực nhưng chưa có hồ sơ trong Firestore."
        )
    profile = profile_snapshot.to_dict() or {}
    role = profile.get("role")
    if role not in ("admin", "collector", "user"):
        raise FirestoreUnavailableError(
            "Hồ sơ Firestore không có vai trò người dùng hợp lệ."
        )

    return {
        "uid": uid,
        "name": profile.get("name") or result.get("displayName") or email,
        "email": result.get("email") or email,
        "role": role,
        "token": token,
    }


def get_leaderboard(limit=100):
    """Return public ranking fields for users with the most points."""
    app = _firebase_app()
    try:
        profiles = list(
            firestore.client(app=app)
            .collection("users")
            .where("role", "==", "user")
            .order_by("points", direction=firestore.Query.DESCENDING)
            .limit(limit)
            .stream()
        )
    except (FirebaseError, GoogleAPIError, OSError) as error:
        raise FirestoreUnavailableError(
            "Không đọc được bảng xếp hạng từ Firestore."
        ) from error

    leaderboard = []
    for profile_snapshot in profiles:
        profile = profile_snapshot.to_dict() or {}
        points = profile.get("points", 0)
        contributions = profile.get("contributions", 0)
        if isinstance(points, bool) or not isinstance(points, int):
            points = 0
        if isinstance(contributions, bool) or not isinstance(contributions, int):
            contributions = 0
        name = profile.get("name")
        leaderboard.append(
            {
                "name": (
                    name.strip()
                    if isinstance(name, str) and name.strip()
                    else "Người dùng E-Bin"
                ),
                "points": points,
                "contributions": contributions,
            }
        )

    return leaderboard
