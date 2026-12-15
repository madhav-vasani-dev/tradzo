"""The Control Center's scheduler panel (15 Dec 2026: config.IST is a zone *name*, and using it
as a tzinfo crashed job_status, so the page always said "Scheduler: not running")."""
import asyncio
import types

import scheduler
from config import settings


def test_job_status_reports_running_jobs(monkeypatch):
    monkeypatch.setattr(settings, "enable_scheduler", True)

    async def main():
        scheduler.start_scheduler()
        try:
            st = scheduler.job_status()
        finally:
            scheduler.shutdown_scheduler()
        return st

    st = asyncio.run(main())
    assert st["running"] is True
    assert len(st["jobs"]) > 10
    assert all(j["next"] is None or "+05:30" in j["next"] for j in st["jobs"])


def test_job_results_are_recorded():
    from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
    scheduler._record_job_event(types.SimpleNamespace(job_id="x", code=EVENT_JOB_EXECUTED, retval={"ready": 3}))
    scheduler._record_job_event(types.SimpleNamespace(job_id="y", code=EVENT_JOB_ERROR, exception=RuntimeError("boom")))
    assert scheduler._job_results["x"]["ok"] and scheduler._job_results["x"]["summary"] == "ready=3"
    assert not scheduler._job_results["y"]["ok"] and "boom" in scheduler._job_results["y"]["error"]
