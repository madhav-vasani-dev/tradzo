"""Add the VWAP Intraday Stocks strategy to Firestore WITHOUT touching anything else.

Run once from the backend directory:
  python scripts/seed_vwap_strategy.py

Creates/updates strategies/vwap-intraday-stocks (merge — existing fields you edited in the admin
UI, e.g. isVisible or the description, are overwritten only by the keys defined here).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.firebase_service import get_db, init_firebase  # noqa: E402
from scripts.seed_firestore import VWAP_INTRADAY_DOC  # noqa: E402


def main():
    init_firebase()
    ref = get_db().collection("strategies").document("vwap-intraday-stocks")
    doc = dict(VWAP_INTRADAY_DOC)
    if ref.get().exists:
        doc.pop("createdAt", None)          # keep the original creation time
    ref.set(doc, merge=True)
    print("[OK] strategies/vwap-intraday-stocks")


if __name__ == "__main__":
    main()
