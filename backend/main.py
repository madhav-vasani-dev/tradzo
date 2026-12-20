"""Tradzo FastAPI backend — entry point.

Run locally:
    uvicorn main:app --reload --port 8000
"""
import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from config import settings
from routers import admin, broker, deployments, execution, health, notifications, seasonality
from scheduler import shutdown_scheduler, start_scheduler
from services import egress, firebase_service, live_feed_service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("tradzo")


async def _ip_pool_startup() -> None:
    """Learn the default public IP and stamp every broker account's outgoing IP (display)."""
    try:
        ip = await egress.detect_default_ip()
        n = await asyncio.to_thread(egress.sync_all)
        log.info("IP pool ready: default IP %s, %d broker account(s) updated.", ip or "unknown", n)
    except Exception as exc:  # noqa: BLE001
        log.warning("IP pool startup sync failed: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    firebase_service.init_firebase()
    start_scheduler()
    # Long-lived websocket + mark-to-market loop; must live on the app's event loop
    # (scheduler jobs run in worker threads with their own short-lived loops).
    live_feed_service.start()
    app.state.ip_pool_startup = asyncio.create_task(_ip_pool_startup())
    log.info("Tradzo backend started on port %s.", settings.port)
    yield
    # Shutdown
    await live_feed_service.stop()
    shutdown_scheduler()
    from services import compute_worker
    compute_worker.shutdown()
    log.info("Tradzo backend stopped.")


app = FastAPI(title="Tradzo Backend", version="1.0.0", lifespan=lifespan)


# Registered BEFORE CORSMiddleware, so it sits inside it: an unexpected error becomes a JSON
# 500 that still carries the CORS headers. Without this the browser only saw "failed to
# fetch" and pages hid the error (e.g. P&L showed "No trades recorded").
@app.middleware("http")
async def _errors_as_json(request, call_next):
    try:
        return await call_next(request)
    except Exception as exc:  # noqa: BLE001
        log.exception("Unhandled error on %s %s", request.method, request.url.path)
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=500, content={"detail": f"Server error: {exc}"})


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(broker.router)
app.include_router(execution.router)
app.include_router(deployments.router)
app.include_router(admin.router)
app.include_router(seasonality.router)
app.include_router(notifications.router)


@app.get("/")
def root():
    return {"service": "tradzo-backend", "docs": "/docs", "health": "/health"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host=settings.host, port=settings.port, reload=True)
