# ruff: noqa: F811
"""Research lifecycle uses isolated state and fake work, never outreach/providers."""

import asyncio
import json
from datetime import UTC, datetime

import pytest

from harvey.config import EnvConfig
from harvey.research_runtime import (
    ZONE,
    ResearchRuntime,
    create_research_runtime_router,
)
from tests.test_funding_intake import fixture  # noqa: F401

pytestmark = pytest.mark.asyncio


def runtime(state, cfg, work, **kwargs):
    return ResearchRuntime(
        lambda: state,
        lambda: cfg,
        lambda _: None,
        env_loader=lambda: EnvConfig(
            context_dev_daily_credits=100,
            context_dev_total_credits=5000,
            hr_research_daily_concepts=10,
        ),
        batch_factory=work,
        interval=0.02,
        shutdown_grace=0.01,
        **kwargs,
    )


async def eventually(predicate):
    for _ in range(100):
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Expected lifecycle state was not reached")


async def test_concurrent_start_one_task_and_cooperative_stop_keeps_no_send(fixture):
    s, cfg = fixture
    gate = asyncio.Event()
    calls = []

    class Work:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs

        async def run(self, identifier):
            calls.append(identifier)
            await self.kwargs["progress"](
                {
                    "phase": "funding",
                    "company": "Fictional",
                    "processed": 0,
                    "total": 10,
                }
            )
            await gate.wait()
            return {
                "status": "paused",
                "funding_intake": {"processed": 1},
                "companies": [],
            }

    manager = runtime(s, cfg, Work)
    await s.set_setting("hr:daily:run:existing", "unchanged-day-claim")
    await asyncio.gather(*(manager.start() for _ in range(3)))

    async def running():
        return len(calls) == 1 and (await manager.status())["company"] == "Fictional"

    await eventually(running)
    current = await manager.status()
    assert (
        current["task_running"]
        and current["status"] == "running"
        and current["company"] == "Fictional"
    )
    assert isinstance(current["last_result"], str)
    stopping = await manager.stop()
    assert not stopping["desired_on"] and stopping["status"] == "stopping"
    gate.set()

    async def stopped():
        return manager.task.done()

    await eventually(stopped)
    assert (await manager.status())["status"] == "stopped" and len(calls) == 1
    assert await s.get_setting("research_only") == "1" and await s.get_setting(
        "sending_paused"
    )
    assert await s.get_setting("hr:daily:run:existing") == "unchanged-day-claim"
    assert await s.count_outbox_sent() == 0


async def test_budget_full_and_unknown_pending_are_real_waiting_not_fake_work(fixture):
    s, cfg = fixture
    calls = []

    class Work:
        def __init__(self, *a, **k):
            pass

        async def run(self, i):
            calls.append(i)
            return {"status": "completed", "companies": []}

    day = datetime.now(UTC).date().isoformat()
    await s.set_setting("context:credits:day:" + day, "169")
    await s.set_setting("context:daily_policy_baseline:" + day, "116")
    await s.set_setting("context:credits:total", "169")
    pending = json.dumps({"status": "pending", "reserved": 10})
    await s.set_setting("context:request:fictional-pending", pending)
    manager = runtime(s, cfg, Work)
    await manager.start()

    async def waiting():
        return (await manager.status())["status"] == "waiting_budget"

    await eventually(waiting)
    assert not calls
    assert (await manager.status())["budget"]["context_daily_limit"] == 216
    assert await s.get_setting("context:request:fictional-pending") == pending
    await manager.stop()
    await manager.shutdown()


async def test_restart_preserves_desired_and_does_not_replay_uncertain_call(fixture):
    s, cfg = fixture
    started = asyncio.Event()
    calls = []

    class Work:
        def __init__(self, *a, **k):
            pass

        async def run(self, i):
            calls.append(i)
            await s.set_setting(
                "context:request:interrupted",
                json.dumps({"status": "pending", "reserved": 1}),
            )
            started.set()
            await asyncio.Event().wait()

    first = runtime(s, cfg, Work)
    await first.start()
    await started.wait()
    await first.shutdown()
    assert await s.get_setting("research:runtime:desired") == "1"
    raw = await s.get_setting("context:request:interrupted")
    second = runtime(s, cfg, Work)
    await second.restore()

    async def held():
        return (await second.status())["status"] == "waiting_budget"

    await eventually(held)
    assert len(calls) == 1 and await s.get_setting("context:request:interrupted") == raw
    await second.stop()
    await second.shutdown()


async def test_only_today_bootstraps_manual_future_uses_shared_normal_dayclaim(fixture):
    s, cfg = fixture
    calls = []

    class Work:
        def __init__(self, *a, **k):
            pass

        async def run(self, i):
            calls.append(i)
            return {"status": "already_ran", "companies": []}

    await s.set_setting("research:runtime:bootstrap_day", "2020-01-01")
    manager = runtime(s, cfg, Work)
    await manager.start()

    async def done():
        return bool(calls)

    await eventually(done)
    assert calls == [None]
    await manager.stop()
    await manager.shutdown()


async def test_quarantined_error_is_not_retried_or_refunded(fixture):
    s, cfg = fixture
    calls = []
    raw = json.dumps({"status": "error", "reserved": 1, "credits_consumed": None})
    await s.set_setting("context:request:quarantined", raw)
    await s.set_setting("context:credits:total", "169")

    class Work:
        def __init__(self, *a, **k):
            pass

        async def run(self, i):
            calls.append(i)
            return {"status": "completed", "companies": []}

    manager = runtime(s, cfg, Work)
    await manager.start()

    async def done():
        return bool(calls)

    await eventually(done)
    assert (
        await s.get_setting("context:request:quarantined") == raw
        and await s.get_setting("context:credits:total") == "169"
    )
    await manager.stop()
    await manager.shutdown()


async def test_api_exact_confirmation_never_accepts_send_flag(fixture):
    import httpx
    from fastapi import FastAPI

    s, cfg = fixture

    class Work:
        def __init__(self, *a, **k):
            pass

        async def run(self, i):
            return {"status": "completed", "companies": []}

    manager = runtime(s, cfg, Work)
    app = FastAPI()
    app.include_router(create_research_runtime_router(lambda: manager))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://isolated"
    ) as client:
        assert (
            await client.post(
                "/api/research-runtime/start",
                json={"confirm_research_only": True, "send": True},
            )
        ).status_code == 400
        assert (
            await client.post("/api/research-runtime/start", content="notjson")
        ).status_code == 400
        data = (
            await client.post(
                "/api/research-runtime/start", json={"confirm_research_only": True}
            )
        ).json()
        assert (
            data["desired_on"]
            and data["sending_paused"]
            and not data["full_outreach_worker_started"]
        )
        assert (
            await client.post("/api/research-runtime/stop", json={"confirm_stop": True})
        ).status_code == 200
    await manager.shutdown()
    assert await s.count_outbox_sent() == 0


async def test_real_bootstrap_queue_progress_shared_lease_and_preapproved_mail_stays_unsent(
    fixture, monkeypatch
):
    from harvey.funding_intake import FundingResearch, import_handoff
    from harvey.hr_daily import DailyHrResearch
    from harvey.models.prospect import Prospect
    from tests.test_fund_alert_priority import authentic
    from tests.test_funding_intake import record
    from tests.test_hr_daily import FakeCollector

    s, cfg = fixture
    today = datetime.now(ZONE).date().isoformat()
    await s.set_setting(
        "context:relationship_holds",
        json.dumps(
            {
                "reviewed": True,
                "observed_at": datetime.now(UTC).isoformat(),
                "domains": ["unrelated.example"],
            }
        ),
    )
    legacy = json.dumps(
        {"status": "budget_held", "day": today, "run_id": "untouched-normal-day"}
    )
    await s.set_setting("hr:daily:run:" + today, legacy)
    await import_handoff(s, authentic([record()]), cfg)
    prospect = Prospect(
        first_name="Fictional",
        last_name="Recipient",
        email="recipient@example.test",
        status="new",
    )
    pid = await s.add_prospect(prospect)
    oid = await s.add_outbox_item(
        prospect_id=pid,
        to_email=prospect.email,
        subject="Already approved fixture",
        body="No delivery is permitted.",
        send_at="2020-01-01T00:00:00",
        status="approved",
        provider="gmail",
    )
    started = asyncio.Event()
    gate = asyncio.Event()
    calls = []

    async def fake_company(self, row):
        calls.append(row["id"])
        started.set()
        await gate.wait()
        row.update(
            status="contact_research_needed",
            hold_reason="Fixture current HR proof required",
        )

    monkeypatch.setattr(FundingResearch, "_company", fake_company)
    env = EnvConfig(hr_research_daily_companies=1, hr_research_daily_concepts=10)

    def batch(state, config, brain, **kwargs):
        return DailyHrResearch(
            state, config, brain, collector=FakeCollector(), **kwargs
        )

    manager = ResearchRuntime(
        lambda: s,
        lambda: cfg,
        lambda _: None,
        env_loader=lambda: env,
        batch_factory=batch,
        interval=0.02,
    )
    await manager.start()
    await started.wait()
    assert (await manager.status())["company"] == "Fictional Payments"
    other = await DailyHrResearch(s, cfg, None, collector=FakeCollector(), env=env).run(
        "competing-manual"
    )
    assert other["status"] == "already_running"
    gate.set()

    async def completed():
        return bool(await s.get_setting("research:runtime:finished_day"))

    await eventually(completed)
    await manager.stop()
    await manager.shutdown()
    assert len(calls) == 1
    assert await s.get_setting("hr:daily:run:" + today) == legacy
    async with s._connect() as db:
        cur = await db.execute("SELECT status FROM outbox WHERE id=?", (oid,))
        assert (await cur.fetchone())[0] == "approved"
    assert (
        await s.count_outbox_sent() == 0 and await s.get_setting("research_only") == "1"
    )


async def test_stop_as_last_funder_finishes_cannot_research_an_eleventh_on_resume(
    fixture, monkeypatch
):
    from harvey.funding_intake import FundingResearch
    from harvey.hr_daily import DailyHrResearch
    from tests.test_hr_daily import FakeCollector

    s, cfg = fixture
    now = datetime.now(UTC)
    await s.set_setting(
        "context:relationship_holds",
        json.dumps(
            {
                "reviewed": True,
                "observed_at": now.isoformat(),
                "domains": ["protected.example"],
            }
        ),
    )
    await s.set_setting("funding:entry:fixture", "{}")
    stop = asyncio.Event()
    calls = []

    async def final_slot(self, limit, **kwargs):
        calls.append(limit)
        stop.set()
        return {"processed": limit, "records": [], "context_calls": []}

    monkeypatch.setattr(FundingResearch, "process", final_slot)
    runner = DailyHrResearch(
        s,
        cfg,
        None,
        env=EnvConfig(hr_research_daily_companies=20),
        collector=FakeCollector(),
        active_mode=True,
        stop_event=stop,
    )
    first = await runner.run("last-slot-stop")
    assert (
        first["status"] == "paused"
        and first["funding_phase"]["status"] == "completed"
        and calls == [10]
    )
    stop.clear()
    second = await runner.run("last-slot-stop")
    assert calls == [10] and second["funding_intake"]["processed"] == 10
