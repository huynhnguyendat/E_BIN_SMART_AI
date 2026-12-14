import json
import unittest
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import api
from database import firestore as firestore_database
from database.firestore import (
    EmailPasswordProviderNotEnabledError,
    InvalidCredentialsError,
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
