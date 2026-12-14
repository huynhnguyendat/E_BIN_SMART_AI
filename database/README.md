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
