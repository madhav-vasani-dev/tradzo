"""Push-notification endpoints: register this browser, preferences, test push."""
import logging

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from services import firebase_service, push_service
from utils.auth import get_current_admin, get_current_user

log = logging.getLogger("tradzo.notifications.router")
router = APIRouter(prefix="/notifications", tags=["notifications"])


def _require_firestore():
    if not firebase_service.is_ready():
        raise HTTPException(status_code=503, detail="Firestore is not configured.")


def _token_from(body: dict | None) -> str:
    token = str((body or {}).get("token") or "").strip()
    if len(token) < 20 or len(token) > 4096:
        raise HTTPException(status_code=400, detail="A valid FCM token is required.")
    return token


@router.post("/register")
def register(request: Request, body: dict = Body(...), current_user: dict = Depends(get_current_user)):
    _require_firestore()
    token = _token_from(body)
    push_service.register_token(current_user["uid"], token, platform=str(body.get("platform") or "web"),
                                user_agent=request.headers.get("user-agent", ""))
    return {"ok": True}


@router.post("/unregister")
def unregister(body: dict = Body(...), current_user: dict = Depends(get_current_user)):
    _require_firestore()
    push_service.unregister_token(current_user["uid"], _token_from(body))
    return {"ok": True}


@router.get("/prefs")
def get_prefs(current_user: dict = Depends(get_current_user)):
    _require_firestore()
    return push_service.get_prefs(current_user["uid"])


@router.put("/prefs")
def put_prefs(body: dict = Body(...), current_user: dict = Depends(get_current_user)):
    _require_firestore()
    uid = current_user["uid"]
    prefs = push_service.set_prefs(uid, body)
    push_service.invalidate_prefs(uid)
    return prefs


@router.post("/test")
def send_test(current_user: dict = Depends(get_current_admin)):
    """Send a test push to the admin's own devices (admins only)."""
    _require_firestore()
    sent = push_service.send_to_user(current_user["uid"], "Tradzo test notification",
                                     "Push notifications are working on this device.", tag="test")
    if sent == 0:
        raise HTTPException(status_code=409, detail="No registered device accepted the notification. "
                                                    "Turn notifications on from this browser first.")
    return {"ok": True, "delivered": sent}
