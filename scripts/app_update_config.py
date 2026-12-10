"""
Forced-update config for the TrueVAR PE app: Firestore config/eu.truevar.pe.
The app blocks itself with an "Update required" screen when its build number
(pubspec "version: x.y.z+BUILD") is below minBuild for its platform.

    .venv/bin/python -m scripts.app_update_config                show current
    .venv/bin/python -m scripts.app_update_config android 4      force Android build >= 4
    .venv/bin/python -m scripts.app_update_config ios 4          force iOS build >= 4
    .venv/bin/python -m scripts.app_update_config ios-url <url>  set the App Store link

Only raise minBuild AFTER that build is live in the store, or users get sent
to a store page that has no newer version yet.
"""
import json
import sys

from firebase_admin import firestore

from infrastructure.firebase_client import init_firestore

PACKAGE = "eu.truevar.pe"
DEFAULTS = {
    "packageName": PACKAGE,
    "message": "A new version of TrueVAR PE is required. Please update to continue.",
    "android": {"minBuild": 1, "storeUrl": f"https://play.google.com/store/apps/details?id={PACKAGE}"},
    "ios": {"minBuild": 1, "storeUrl": ""},
}


def main():
    db = init_firestore()
    ref = db.collection("config").document(PACKAGE)
    snap = ref.get()
    if not snap.exists:
        ref.set({**DEFAULTS, "updatedAt": firestore.SERVER_TIMESTAMP})
        print(f"created config/{PACKAGE}")

    args = sys.argv[1:]
    if len(args) == 2 and args[0] in ("android", "ios"):
        ref.update({f"{args[0]}.minBuild": int(args[1]), "updatedAt": firestore.SERVER_TIMESTAMP})
    elif len(args) == 2 and args[0] == "ios-url":
        ref.update({"ios.storeUrl": args[1], "updatedAt": firestore.SERVER_TIMESTAMP})
    elif args:
        print(__doc__)
        sys.exit(1)

    data = ref.get().to_dict()
    data.pop("updatedAt", None)
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
