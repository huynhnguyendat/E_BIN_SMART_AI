# Firebase setup

The API uses Firebase Authentication for email/password accounts and Cloud
Firestore for user profiles. In Firebase Console, open **Authentication >
Sign-in method** (or **Sign-in providers**), enable **Email/Password**, and
create a Firestore database in the same Firebase project.

By default, the API reads the service-account JSON from `database/key.json`.
For deployment, set `GOOGLE_APPLICATION_CREDENTIALS` to the service-account
file path instead. Keep service-account files out of source control.

Firebase login also requires the project's Web API key. Set the
`FIREBASE_WEB_API_KEY` environment variable from Firebase Console's
**Project settings > General > Web API Key** before starting the API.

`POST /api/register` creates a Firebase Authentication account and stores a
`users/{uid}` document with `name`, `email`, `role`, `points: 0`,
`contributions: 0`, and `createdAt`. Passwords are never written to Firestore.

`POST /api/login` verifies email and password with Firebase Authentication,
then returns the corresponding Firestore profile and Firebase ID token.

`GET /api/leaderboard` returns up to 100 profiles ordered by points. It only
includes display names, points, and contribution counts; email addresses are
not returned.

The user "Dùng thùng" flow uses `POST /api/bin-sessions/start` with an
`address`, then `POST /api/bin-sessions/verify` with its `sessionId` and the
six-digit code shown on the OLED. The OTP is sent to the ESP32 and is never
returned by the API. Sessions expire after five minutes and allow five failed
OTP attempts. After verification, `/api/analyze` accepts `source=guided` and
the session ID with the image; the API tells the ESP32 whether the item is
electronic waste. The entered address is descriptive only: commands are sent
to the ESP32 currently reporting telemetry, not selected by address.
