"""One-off: add the missing `uid` field to users/{uid} documents.

Email sign-ups used to replace the user record without `uid` (fixed in the frontend on
15 Dec 2026). Users heal on their next login; this fixes everyone at once.

Run where the backend's Firebase credentials are available, e.g. on the server:
    docker-compose exec web python scripts/backfill_user_uid.py           # dry run
    docker-compose exec web python scripts/backfill_user_uid.py --apply   # write
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import firebase_service  # noqa: E402


def main(apply: bool) -> None:
    firebase_service.init_firebase()
    db = firebase_service.get_db()
    fixed = 0
    for snap in db.collection("users").stream():
        data = snap.to_dict() or {}
        if data.get("uid") == snap.id:
            continue
        print(f"{'FIX ' if apply else 'would fix '} {snap.id}  {data.get('email') or data.get('username') or ''}"
              f"  (uid was {data.get('uid')!r})")
        if apply:
            snap.reference.update({"uid": snap.id})
        fixed += 1
    print(f"{fixed} user(s) {'fixed' if apply else 'need fixing — rerun with --apply'}.")


if __name__ == "__main__":
    main("--apply" in sys.argv)
