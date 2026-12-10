"""
Creates (or refreshes) the Google Play / App Store review account for the
TrueVAR PE app, plus a hidden demo tournament it can use. Safe to re-run.

    .venv/bin/python -m scripts.setup_review_account <email> [password]

What it sets up:
  Firebase Auth   email/password user (needs Email/Password enabled in
                  Firebase console → Authentication → Sign-in method)
  users/{uid}     profile, like a normal sign-up
  operators/{uid} role TOO = sees ONLY tournaments it is selected for,
                  i.e. only the demo tournament below, never real events
  tournaments/app-review-demo   hidden from the public site
                  (isExternalPublic False), with meta/operators + meta/inventory
  RTDB tournaments/app-review-demo/courts/court_1/match_data
                  a live poomsae match, so the judging screen can be scored

Without a password argument a random one is generated. Prints the details
to paste into Play Console → App content → App access.
"""
import json
import secrets
import string
import sys
from datetime import datetime, timedelta, timezone

from firebase_admin import auth, db as rtdb, firestore

from infrastructure.firebase_client import init_firestore

RTDB_URL = "https://easytkd-default-rtdb.europe-west1.firebasedatabase.app/"
TOURNAMENT_ID = "app-review-demo"
COURT_ID = "court_1"
NAME = ("App", "Reviewer")


def _password() -> str:
    alphabet = string.ascii_letters + string.digits
    return "Tv-" + "".join(secrets.choice(alphabet) for _ in range(14))


def main():
    if len(sys.argv) not in (2, 3):
        print(__doc__)
        sys.exit(1)
    email = sys.argv[1].strip().lower()
    password = sys.argv[2] if len(sys.argv) == 3 else _password()
    db = init_firestore()

    # ── Auth user ──────────────────────────────────────────────────────
    try:
        user = auth.get_user_by_email(email)
        auth.update_user(user.uid, password=password, email_verified=True, disabled=False)
    except auth.UserNotFoundError:
        user = auth.create_user(email=email, password=password, email_verified=True,
                                display_name=" ".join(NAME))
    uid = user.uid

    # ── Profile + operator record ──────────────────────────────────────
    db.collection("users").document(uid).set({
        "email": email, "photoUrl": "", "firstname": NAME[0], "lastname": NAME[1],
        "birthday": "1990-01-01", "createdAt": firestore.SERVER_TIMESTAMP,
    }, merge=True)
    db.collection("operators").document(uid).set({
        "uid": uid, "role": "TOO", "active": True,
        "name": " ".join(NAME), "email": email, "photoUrl": None,
        "selectedTournamentIds": [TOURNAMENT_ID],
        "isReviewAccount": True,
        "createdBy": "setup_review_account",
        "createdAt": firestore.SERVER_TIMESTAMP,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    }, merge=True)

    # ── Demo tournament (never public) ─────────────────────────────────
    start = (datetime.now(timezone.utc) + timedelta(days=60)).replace(hour=8, minute=0, second=0, microsecond=0)
    t_ref = db.collection("tournaments").document(TOURNAMENT_ID)
    t_ref.set({
        "title": "[App Review] TrueVAR Demo Open",
        "isExternalPublic": False,
        "status": "active",
        "location": "Bratislava",
        "courtNum": 1,
        "dateTime": start,
        "sport": "taekwondo",
        "discipline": "poomsae",
        "isRegistrationOpen": False,
        "settings": {"venueName": "Court", "isStream": True, "mode": "standard"},
        "playlistId": None,
        "streams": {},
    }, merge=True)
    t_ref.collection("meta").document("operators").set({
        "selected": [{"uid": uid, "name": " ".join(NAME), "role": "TOO", "photoUrl": None,
                      "at": datetime.now(timezone.utc)}],
        "updatedAt": firestore.SERVER_TIMESTAMP,
    }, merge=True)
    t_ref.collection("meta").document("inventory").set({
        "items": [
            {"id": "demo-case", "name": "Demo TrueVAR Case", "type": "truevar_case", "photoUrl": None},
            {"id": "demo-router", "name": "Demo SIM Router", "type": "sim_router", "photoUrl": None},
        ],
    }, merge=True)

    # ── Live match for the judging screen ──────────────────────────────
    court = rtdb.reference(f"tournaments/{TOURNAMENT_ID}/courts/{COURT_ID}", url=RTDB_URL)
    court.child("judges").delete()  # fresh judge slots each run
    court.child("match_data").set({
        "matchId": "demo-match-1",
        "categoryLabel": "Individual Poomsae · Seniors · Demo",
        "displayNumber": 1,
        "isSolo": True,
        "scoringMode": "solo",
        "stage": "poomsae_1",
        "stageLabel": "Poomsae 1",
        "roundToken": "demo",
        "poomsae": [{"key": "taegeuk_8", "name": "Taegeuk 8 Jang"}, {"key": "koryo", "name": "Koryo"}],
        "currentPoomsae": "Taegeuk 8 Jang",
        "timerRunning": False,
        "categoryPosition": 1,
        "categoryTotal": 1,
        "corners": {"blue": {"entryId": "demo-athlete", "name": "Demo Athlete", "clubName": "TrueVAR Demo Club"}},
    })

    qr = json.dumps({"tournamentId": TOURNAMENT_ID, "courtId": COURT_ID, "judgeNumber": 1}, separators=(",", ":"))
    print(f"uid:      {uid}")
    print(f"email:    {email}")
    print(f"password: {password}")
    print(f"judge QR: {qr}")


if __name__ == "__main__":
    main()
