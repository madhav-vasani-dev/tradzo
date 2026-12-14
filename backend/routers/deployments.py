"""Strategy deployment actions: the only way to change a deployment's status, lock or size."""
import logging

from fastapi import APIRouter, Body, Depends, HTTPException

from services import deployment_actions as da
from services import firebase_service
from utils.auth import get_current_user

log = logging.getLogger("tradzo.deployments.router")
router = APIRouter(prefix="/deployments", tags=["deployments"])


def _require_firestore():
    if not firebase_service.is_ready():
        raise HTTPException(status_code=503, detail="Firestore is not configured.")


@router.get("/{dep_id}")
def get_deployment_state(dep_id: str, current_user: dict = Depends(get_current_user)):
    """Current state of a deployment and the actions allowed right now."""
    _require_firestore()
    actor = da.actor_for(current_user["uid"])
    try:
        dep = da.load(dep_id)
    except da.ActionError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    if dep.get("userId") != actor["uid"] and not actor["isAdmin"]:
        raise HTTPException(status_code=403, detail="You do not own this strategy deployment.")
    return da.view(dep)


@router.post("/{dep_id}/actions/{action}")
async def deployment_action(dep_id: str, action: str, body: dict | None = Body(default=None),
                            current_user: dict = Depends(get_current_user)):
    """Run one action (turn_on, turn_off, skip_today, exit_now, update_settings, lock, …)."""
    _require_firestore()
    actor = da.actor_for(current_user["uid"])
    try:
        return await da.perform(dep_id, action, actor, body or {})
    except da.ActionError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
