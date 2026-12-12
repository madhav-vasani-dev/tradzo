"""Add the Crude 12.26 strategy (CRUDEOILM futures, 12/26 EMA cross) to Firestore WITHOUT touching
anything else.

Run once from the backend directory:
  python scripts/seed_crude_ema_strategy.py

Creates/updates strategies/crude-ema-12-26 (merge — fields you edited in the admin UI that are not
defined here are kept; the keys defined here are overwritten).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.firebase_service import get_db, init_firebase  # noqa: E402
from scripts.seed_firestore import CRUDE_EMA_DOC  # noqa: E402


def main():
    init_firebase()
    ref = get_db().collection("strategies").document("crude-ema-12-26")
    doc = dict(CRUDE_EMA_DOC)
    if ref.get().exists:
        doc.pop("createdAt", None)          # keep the original creation time
    ref.set(doc, merge=True)
    print("[OK] strategies/crude-ema-12-26")


if __name__ == "__main__":
    main()
