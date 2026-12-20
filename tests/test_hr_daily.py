"""Daily clock/lease/fairness tests use isolated state and fake collectors only."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
import pytest_asyncio
from harvey.hr_daily import DailyHrResearch
from harvey.hr_research import (
    HrResearch,
    persist_event,
    validate_event,
    source_document,
)
from harvey.config import load_config
from harvey.state import StateManager
from harvey.models.company import Company
from harvey.models.prospect import Prospect
from harvey.signals import seed_signal_catalog

NOW = datetime(2026, 10, 30, 2, tzinfo=timezone.utc)  # 10:00 local


class FakeCollector:
    def __init__(self):
        self.seen = []

    async def discover(self, cid):
        self.seen.append(cid)
        return []


@pytest_asyncio.fixture
async def daily(tmp_path, monkeypatch):
    import harvey.config as config_module
    from harvey.config import EnvConfig

    monkeypatch.setattr(config_module, "load_env", lambda: EnvConfig())
    # The paid people fallback is tested in test_hr_people; no live calls here.
    monkeypatch.setattr(DailyHrResearch, "_people", lambda self: None)
    state = StateManager(str(tmp_path / "daily.db"))
    await state.init_db()
    await seed_signal_catalog(state)
    cfg = load_config(str(Path(__file__).parents[1] / "harvey.yaml"))
    cfg.icp.titles = ["Chief People Officer"]
    cfg.icp.excluded_titles = ["Manager", "Recruiter"]
    cfg.icp.require_hr_change = True
    await state.set_setting(
        "context:relationship_holds",
        json.dumps(
            {
                "reviewed": True,
                "observed_at": NOW.isoformat(),
                "domains": ["crm-held.example"],
            }
        ),
    )
    companies = []
    for i in range(12):
        c = Company(name="Fictional " + str(i), domain=f"company-{i}.example")
        await state.add_company(c)
        companies.append(c)
    return state, cfg, companies


@pytest.mark.asyncio
async def test_local_due_once_overlap_and_no_missed_day_replay(daily):
    s, cfg, companies = daily
    clock = [NOW.replace(hour=0, minute=59)]
    a = DailyHrResearch(s, cfg, None, clock=lambda: clock[0], collector=FakeCollector())
    assert (await a.run())["status"] == "not_due"
    clock[0] = NOW
    results = await asyncio.gather(
        *(
            DailyHrResearch(
                s, cfg, None, clock=lambda: clock[0], collector=FakeCollector()
            ).run()
            for _ in range(3)
        )
    )
    assert sum(r["status"].startswith("completed") for r in results) == 1
    assert all(
        r["status"] in ("completed_with_holds", "already_running", "already_ran")
        for r in results
    )
    assert (await a.run())["status"] == "already_ran"
    clock[0] += timedelta(days=3)
    assert (await a.run())["day"] == "2026-11-02"
    assert not await s.get_setting("hr:daily:run:2026-10-31")
    assert await s.get_setting("research_only") == "1"


@pytest.mark.asyncio
async def test_oldest_rotation_covers_entire_twelve_company_pool(daily):
    s, cfg, companies = daily
    clock = [NOW]
    collector = FakeCollector()
    runner = DailyHrResearch(s, cfg, None, clock=lambda: clock[0], collector=collector)
    for _ in range(4):
        r = await runner.run()
        assert r["eligible_pool"] == 12 and len(r["companies"]) == 3
        clock[0] += timedelta(days=1)
    assert len(collector.seen) == 12 and len(set(collector.seen)) == 12


@pytest.mark.asyncio
async def test_crm_and_company_reply_optout_stops_cannot_enter_pool(daily):
    s, cfg, companies = daily
    await s.set_setting(
        "context:relationship_holds",
        json.dumps(
            {
                "reviewed": True,
                "observed_at": NOW.isoformat(),
                "domains": [companies[0].domain],
            }
        ),
    )
    p = Prospect(
        first_name="Known",
        last_name="Example",
        company_id=companies[1].id,
        status="opted_out",
    )
    await s.add_prospect(p)
    p = Prospect(
        first_name="Replied",
        last_name="Example",
        company_id=companies[2].id,
        status="replied",
    )
    await s.add_prospect(p)
    collector = FakeCollector()
    r = await DailyHrResearch(
        s, cfg, None, clock=lambda: NOW, collector=collector
    ).run()
    assert r["eligible_pool"] == 9
    assert not set(collector.seen) & {c.id for c in companies[:3]}


@pytest.mark.asyncio
async def test_expired_lease_holds_uncertain_slot_and_resumes_remaining_only(daily):
    s, cfg, _ = daily
    clock = [NOW]
    collector = FakeCollector()
    runner = DailyHrResearch(s, cfg, None, clock=lambda: clock[0], collector=collector)
    r, stop = await runner._claim()
    r["companies"][0]["status"] = "started"
    await runner._save(r)
    first = r["companies"][0]["id"]
    clock[0] += timedelta(seconds=901)
    recovered = await runner.run()
    assert (
        recovered["run_id"] == r["run_id"]
        and recovered["companies"][0]["status"] == "interrupted_held"
    )
    assert first not in collector.seen and len(collector.seen) == 2
    assert (await runner.run())["status"] == "already_ran"


@pytest.mark.asyncio
async def test_today_existing_source_spending_is_adopted_and_zero_http_trial(daily):
    s, cfg, _ = daily
    for i in range(6):
        response = {"markdown": "source"} if i < 2 else {"results": []}
        await s.set_setting(
            "context:request:legacy-" + str(i),
            json.dumps(
                {
                    "status": "complete",
                    "at": NOW.timestamp(),
                    "credits_consumed": 1,
                    "response": response,
                }
            ),
        )
    await s.set_setting("context:credits:total", "116")
    collector = FakeCollector()
    runner = DailyHrResearch(s, cfg, None, clock=lambda: NOW, collector=collector)
    r = await runner.run()
    assert r["status"] == "budget_held" and not collector.seen
    assert r["source_budget"] == {
        "credits": 6,
        "source_search": 4,
        "markdown_scrape": 2,
        "limit": 6,
    }
    assert await s.get_setting("context:credits:total") == "116"
    assert (await runner.run())["status"] == "already_ran"


@pytest.mark.asyncio
async def test_new_event_appends_candidate_and_preserves_editorial_preview(daily):
    s, cfg, companies = daily
    c = companies[0]
    original = {
        "subject": "Agent editorial title",
        "body": "Keep my reviewed editorial text",
        "agent_edited": True,
        "editorial_reviewed": True,
        "user_reviewed": False,
        "user_approved": False,
        "research_only": True,
        "send_ready": False,
        "company_fit": "pending_review",
    }
    await s.set_setting("hr:preview:" + c.id, json.dumps(original))
    quote = f"{c.name} appointed Jane Example as Chief People Officer."
    document = source_document(
        "<title>"
        + c.name
        + ' announcement</title><meta property="article:published_time" content="2026-10-20"><article>'
        + quote
        + "</article>"
    )
    event = validate_event(
        {"name": c.name, "domain": c.domain},
        {
            "signal_code": "HR_LEADERSHIP_CHANGE",
            "event_subject": "Jane Example",
            "quote": quote,
            "publication_date": "2026-10-20",
        },
        document,
        "https://" + c.domain + "/news",
        today=NOW.date(),
    )

    class Collector(FakeCollector):
        async def discover(self, cid):
            self.seen.append(cid)
            return ["https://" + c.domain + "/news"] if cid == c.id else []

        async def collect(self, cid, urls):
            await persist_event(s, cid, event)
            return {"fetched": 1, "inserted": 1, "rejected": []}

        async def preview(self, *args, **kwargs):
            brain = SimpleNamespace(
                think_json=AsyncMock(
                    return_value={
                        "subject": "people priorities",
                        "body": "Which employee priorities are you reviewing?",
                    }
                )
            )
            return await HrResearch(s, cfg, brain).preview(*args, **kwargs)

    # Put this company first deterministically without changing any company record.
    for other in companies[1:]:
        await s.set_setting("hr:daily:company:" + other.id, NOW.isoformat())
    r = await DailyHrResearch(
        s, cfg, None, clock=lambda: NOW, collector=Collector()
    ).run()
    assert len(r["preview_ids"]) == 1 and len(r["new_event_ids"]) == 1
    assert json.loads(await s.get_setting("hr:preview:" + c.id)) == original
    candidate = json.loads(await s.get_setting(r["preview_ids"][0]))
    assert (
        candidate["research_only"]
        and not candidate["send_ready"]
        and not candidate["user_approved"]
        and not candidate["user_reviewed"]
    )
    assert candidate["review_status"] == "pending_user_review"
    assert await s.count_outbox_sent() == 0


@pytest.mark.asyncio
async def test_status_configuration_is_paused_until_explicit_external_activation(daily):
    s, cfg, _ = daily
    runner = DailyHrResearch(s, cfg, None, clock=lambda: NOW)
    status = await runner.configure("fictional-supported-heartbeat")
    assert (
        status["schedule_registered"]
        and status["schedule_status"] == "paused"
        and status["people_lookup"] == "context_fallback"
    )
    assert status["next_due"].endswith("+08:00")
    assert "Computer on" in status["wake_requirement"]
    assert (await runner.configure("fictional-supported-heartbeat", "active"))[
        "schedule_status"
    ] == "active"


@pytest.mark.asyncio
async def test_daily_entry_keeps_preapproved_outbox_undeliverable(daily):
    from tests.test_outbox_native import FakeProvider, make_sender, seed_prospect

    s, cfg, _ = daily
    await DailyHrResearch(
        s, cfg, None, clock=lambda: NOW, collector=FakeCollector()
    ).run()
    await s.set_setting(
        "sending_paused", ""
    )  # research flag still independently blocks delivery
    pid = await seed_prospect(s)
    await s.add_outbox_item(
        prospect_id=pid,
        campaign_id="fake",
        to_email="jane@acme.com",
        subject="test",
        body="fake",
        send_at="2000-01-01",
        status="approved",
        provider="gmail",
    )
    provider = FakeProvider()
    sender = make_sender(s, provider)
    await sender._drain_due()
    assert not provider.sent and await s.count_outbox_sent() == 0


@pytest.mark.asyncio
async def test_all_three_selected_companies_get_one_paid_discovery_chance(
    daily, monkeypatch
):
    from harvey.agents.scout import Scout
    from harvey.integrations.context_people import ContextWeb
    import harvey.config as config_module
    from harvey.config import EnvConfig

    s, cfg, _ = daily
    seen = []
    monkeypatch.setattr(
        config_module, "load_env", lambda: EnvConfig(context_dev_api_key="fictional")
    )
    monkeypatch.setattr(Scout, "_search_duckduckgo", AsyncMock(return_value=[]))

    async def search(self, query):
        seen.append(query)
        return {"results": [], "request_id": "fixture", "credits_consumed": 1}

    monkeypatch.setattr(ContextWeb, "search", search)
    collector = HrResearch(s, cfg, None)
    report = await DailyHrResearch(
        s, cfg, None, clock=lambda: NOW, collector=collector
    ).run()
    assert len(seen) == 3 and len({q.split()[0] for q in seen}) == 3
    assert len(report["companies"]) == 3


@pytest.mark.asyncio
async def test_trial_is_distinct_idempotent_and_does_not_replay_daily_claim(daily):
    s, cfg, _ = daily
    clock = [NOW]
    collector = FakeCollector()
    runner = DailyHrResearch(s, cfg, None, clock=lambda: clock[0], collector=collector)
    await runner.run()
    daily_raw = await s.get_setting("hr:daily:run:2026-10-30")
    trial = await runner.run("official-stable")
    assert (
        trial["kind"] == "trial"
        and trial["credit_ceiling"] == 100
        and trial["run_id"] == "hr-trial:official-stable"
    )
    assert await s.get_setting("hr:daily:run:2026-10-30") == daily_raw
    calls = len(collector.seen)
    clock[0] += timedelta(days=1)
    assert (await runner.run("official-stable"))["status"] == "already_ran"
    assert len(collector.seen) == calls


@pytest.mark.asyncio
async def test_trial_and_daily_share_one_global_work_lease(daily):
    s, cfg, _ = daily
    runner = DailyHrResearch(s, cfg, None, clock=lambda: NOW, collector=FakeCollector())
    record, _ = await runner._claim("official-stable")
    assert (
        await DailyHrResearch(
            s, cfg, None, clock=lambda: NOW, collector=FakeCollector()
        ).run()
    )["status"] == "already_running"
    assert (await runner.run("another-id"))["status"] == "already_running"
    record["status"] = "completed"
    await runner._save(record)


@pytest.mark.asyncio
async def test_expanded_configuration_selects_twenty_without_changing_old_defaults(
    daily,
):
    from harvey.config import EnvConfig

    s, cfg, companies = daily
    for i in range(12, 20):
        await s.add_company(
            Company(name="Fictional " + str(i), domain=f"company-{i}.example")
        )
    env = EnvConfig(
        context_dev_total_credits=5000,
        context_dev_daily_credits=100,
        context_dev_source_daily_credits=100,
        context_dev_source_searches=60,
        context_dev_source_scrapes=40,
        hr_research_daily_companies=20,
        hr_research_daily_concepts=10,
        hr_research_company_searches=3,
        hr_research_company_scrapes=2,
    )
    collector = FakeCollector()
    report = await DailyHrResearch(
        s, cfg, None, clock=lambda: NOW, collector=collector, env=env
    ).run("expanded")
    assert (
        len(report["companies"]) == 20
        and len(collector.seen) == 20
        and report["max_previews"] == 10
        and report["credit_ceiling"] == 100
    )
    assert (
        EnvConfig().context_dev_total_credits == 200
        and EnvConfig().context_dev_source_daily_credits == 6
    )


def test_changed_excerpt_of_unchanged_source_does_not_duplicate_concept():
    from harvey.hr_daily import fingerprint

    original = {
        "independent_event_key": "same-event",
        "quote": "Original exact excerpt",
        "source_text_sha256": "same-content",
        "strength": "strong",
    }
    assert fingerprint([original]) == fingerprint(
        [{**original, "quote": "Different exact excerpt"}]
    )
    assert fingerprint([original]) != fingerprint(
        [{**original, "source_text_sha256": "new-content"}]
    )


@pytest.mark.asyncio
async def test_funding_queue_shares_daily_slots_and_never_replays_completed_day(
    daily, monkeypatch
):
    from harvey.funding_intake import FundingResearch

    s, cfg, _companies = daily
    await s.set_setting("funding:entry:fictional", "{}")
    process = AsyncMock(
        return_value={"processed": 2, "records": [], "context_calls": []}
    )
    monkeypatch.setattr(FundingResearch, "process", process)
    collector = FakeCollector()
    runner = DailyHrResearch(s, cfg, None, clock=lambda: NOW, collector=collector)
    first = await runner.run()
    assert first["funding_phase"]["reserved_slots"] == 3
    assert process.await_count == 1
    assert (
        len(collector.seen) == 0
    )  # funding-first stays within the legacy three-slot ceiling
    assert (await runner.run())["status"] == "already_ran"
    assert process.await_count == 1
    assert await s.count_outbox_sent() == 0


@pytest.mark.asyncio
async def test_fund_alerts_take_ten_of_twenty_daily_slots_without_replay(
    daily, monkeypatch
):
    from harvey.config import EnvConfig
    from harvey.funding_intake import FundingResearch

    s, cfg, companies = daily
    await s.set_setting("funding:entry:fund-alert-queue", "{}")
    process = AsyncMock(
        return_value={"processed": 10, "records": [], "context_calls": []}
    )
    monkeypatch.setattr(FundingResearch, "process", process)
    collector = FakeCollector()
    env = EnvConfig(hr_research_daily_companies=20, hr_research_daily_concepts=10)
    runner = DailyHrResearch(
        s, cfg, None, clock=lambda: NOW, collector=collector, env=env
    )
    result = await runner.run()
    assert (
        result["funding_phase"]["reserved_slots"] == 10
        and process.call_args.kwargs["limit"] == 10
    )
    assert len(collector.seen) == 10 and len(result["companies"]) == 10
    assert (await runner.run())["status"] == "already_ran" and process.await_count == 1


@pytest.mark.asyncio
async def test_people_lookups_have_their_own_run_ledger(tmp_path):
    """An unclear source page stops the rest of the source run; the HR-leader
    people lookups that day must not stop with it."""
    from harvey.config import EnvConfig
    from harvey.integrations.context_people import ContextPeopleError

    state = StateManager(str(tmp_path / "people-run.db"))
    await state.init_db()
    collector = FakeCollector()
    collector.source_run_id = "hr-daily-source:2026-11-23"
    runner = DailyHrResearch(state, None, None, collector=collector,
                             env=EnvConfig(context_dev_api_key="fictional-secret"))
    people = runner._people()
    assert people.run_id == "hr-daily-source:2026-11-23:people"
    await state.set_setting("context:stop:run:hr-daily-source:2026-11-23",
                            "Context source failed; unknown outcome held")
    # The source run is stopped; a people claim still goes through.
    cached, counters = await people._claim("context:request:fictional-people-page")
    assert cached is None and "context:credits:run:hr-daily-source:2026-11-23:people" in counters
    assert not await state.get_setting("context:credits:run:hr-daily-source:2026-11-23")
    # A stop on the people run itself still stops people lookups.
    await state.set_setting("context:stop:run:hr-daily-source:2026-11-23:people", "unclear")
    with pytest.raises(ContextPeopleError):
        await runner._people()._claim("context:request:another-people-page")
