"""Evidence and no-send boundaries use isolated state, fake HTML and model data."""

import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
import pytest_asyncio
from harvey.hr_research import (
    source_document,
    validate_event,
    persist_event,
    lead_review,
    HrResearch,
    eligible_company,
    enable_research_only,
)
from harvey.state import StateManager
from harvey.models.company import Company
from harvey.models.prospect import Prospect
from harvey.config import load_config, EnvConfig
from harvey.signals import seed_signal_catalog

TODAY = date(2026, 10, 30)
QUOTE = "Fictional Payments appointed Jane Example as Chief People Officer."


def doc(quote=QUOTE, published="2026-10-01"):
    return source_document(
        f'<html><title>Fictional Payments leadership</title><meta property="article:published_time" content="{published}"><article>{quote}</article></html>'
    )


def candidate(**kw):
    return {
        "signal_code": "HR_LEADERSHIP_CHANGE",
        "event_subject": "Jane Example",
        "quote": QUOTE,
        "publication_date": "2026-10-01",
        "event_date": None,
        **kw,
    }


def validate(data=None, document=None):
    return validate_event(
        {"name": "Fictional Payments", "domain": "example.net"},
        data or candidate(),
        document or doc(),
        "https://example.net/news",
        today=TODAY,
    )


def test_source_exact_quote_and_separate_dates():
    r = validate()
    assert (
        r["strength"] == "strong"
        and r["event_date"] is None
        and r["publication_date"] == "2026-10-01"
    )
    assert (
        r["date_basis"] == "publication"
        and r["source_text_sha256"]
        and r["server_validation_version"] == 1
    )
    assert (
        validate(
            candidate(
                quote="Fictional Payments appointed Invented Example as Chief People Officer.",
                validated=True,
            )
        )
        is None
    )


@pytest.mark.parametrize(
    "kind", ["undated", "future", "stale", "historical", "unsupported_date", "merchant"]
)
def test_unqualified_date_scope_never_becomes_current_hr_change(kind):
    c = candidate()
    d = doc()
    if kind == "undated":
        c["publication_date"] = None
    if kind == "future":
        c["publication_date"] = "2027-01-01"
        d = doc(published="2027-01-01")
    if kind == "stale":
        c["publication_date"] = "2025-10-01"
        d = doc(published="2025-10-01")
    if kind == "historical":
        c["quote"] = (
            "Fictional Payments appointed Jane Example as Chief People Officer in 2025."
        )
        d = doc(c["quote"], published="2026-05-20")
        c["publication_date"] = "2026-05-20"
    if kind == "unsupported_date":
        c["publication_date"] = "2026-10-30"
    if kind == "merchant":
        c.update(
            signal_code="HR_PROCESS_INITIATIVE",
            quote="Fictional Payments launched customer onboarding and KYC implementation.",
            event_subject="customer onboarding",
        )
        d = doc(c["quote"])
    r = validate(c, d)
    assert r["strength"] == "held" and r["held_reasons"]


def test_employee_hr_initiative_distinct_from_org_context():
    c = candidate(
        signal_code="HR_PROCESS_INITIATIVE",
        event_subject="employee onboarding",
        quote="Fictional Payments redesigned employee onboarding for our employees using a new HR platform.",
    )
    assert validate(c, doc(c["quote"]))["strength"] == "strong"
    c = candidate(
        signal_code="ORGANIZATIONAL_CHANGE",
        event_subject="new office",
        quote="Fictional Payments opened a new office for employees in London.",
    )
    assert validate(c, doc(c["quote"]))["strength"] == "context"


@pytest_asyncio.fixture
async def fixture(tmp_path):
    state = StateManager(str(tmp_path / "test.db"))
    await state.init_db()
    await seed_signal_catalog(state)
    for code in (
        "HR_LEADERSHIP_CHANGE",
        "HR_PROCESS_INITIATIVE",
        "ORGANIZATIONAL_CHANGE",
    ):
        await state.set_signal_status(code, "confirmed")
    company = Company(name="Fictional Payments", domain="example.net")
    await state.add_company(company)
    config = load_config(str(Path(__file__).parents[1] / "harvey.yaml"))
    config.icp.require_hr_change = True
    config.icp.titles = ["Chief People Officer", "Head of People"]
    config.icp.excluded_titles = ["Recruiter", "Manager", "Chief of Staff"]
    return state, company, config


@pytest.mark.asyncio
async def test_dedup_multiple_sources_and_generic_observation_cannot_mint_event(
    fixture,
):
    s, c, cfg = fixture
    r = validate()
    assert await persist_event(s, c.id, r)
    r2 = {
        **r,
        "source_url": "https://news.example.org/copy",
        "source_urls": ["https://news.example.org/copy"],
    }
    assert not await persist_event(s, c.id, r2)
    rows = await lead_review(s, cfg)
    assert len(rows) == 1 and len(rows[0]["events"]) == 1
    assert len(rows[0]["events"][0]["source_urls"]) == 2
    assert (
        rows[0]["status"] == "company_fit_review"
        and rows[0]["buying_intent"] == "UNKNOWN"
    )
    # Generic profile rows, even if carrying validated=true, do not count.
    await s.add_observation(
        "HR_PROCESS_INITIATIVE",
        company_id=c.id,
        collector="profile",
        value_text=json.dumps({"validated": True, "strength": "strong"}),
    )
    assert len((await lead_review(s, cfg))[0]["events"]) == 1


@pytest.mark.asyncio
async def test_fit_and_senior_role_are_gates_not_intent_points(fixture):
    s, c, cfg = fixture
    await persist_event(s, c.id, validate())
    assert not await eligible_company(s, c.id, cfg)
    await s.set_setting(
        "context:qualified:" + c.id,
        json.dumps({"approved": True, "relationships_screened": True}),
    )
    assert await eligible_company(s, c.id, cfg)
    await s.add_prospect(
        Prospect(
            first_name="Wrong",
            last_name="Person",
            title="Talent Acquisition Manager",
            company_id=c.id,
        )
    )
    assert (await lead_review(s, cfg))[0]["status"] == "buyer_identity_review"
    await s.add_prospect(
        Prospect(
            first_name="Jane",
            last_name="Example",
            title="Chief People Officer",
            company_id=c.id,
        )
    )
    assert (await lead_review(s, cfg))[0]["status"] == "review_ready"


@pytest.mark.asyncio
async def test_collector_server_extracts_validates_caches_and_preview_creates_no_recipient(
    fixture,
):
    s, c, cfg = fixture
    published = (date.today() - timedelta(days=5)).isoformat()
    html = f'<html><title>Fictional Payments leadership</title><meta property="article:published_time" content="{published}"><p>{QUOTE}</p></html>'
    extraction = candidate(publication_date=published)
    brain = SimpleNamespace(
        think_json=AsyncMock(
            side_effect=[
                {"events": [extraction]},
                {
                    "subject": "people priorities",
                    "body": "Hi Jane, your appointment was announced recently. What employee journey priority are you focusing on?",
                },
            ]
        )
    )
    fetch = AsyncMock(return_value=html)
    engine = HrResearch(s, cfg, brain, fetcher=fetch)
    first = await engine.collect(c.id, ["https://example.net/news"])
    assert first["inserted"] == 1
    assert (await engine.collect(c.id, ["https://example.net/news"]))["inserted"] == 0
    assert brain.think_json.await_count == 1
    preview = await engine.preview(
        c.id, person_name="Jane Example", person_title="Chief People Officer"
    )
    assert (
        preview["research_only"]
        and not preview["send_ready"]
        and preview["company_fit"] == "pending_review"
    )
    assert not await s.get_contacts_for_company(c.id) and not await s.get_outbox()
    assert await s.get_setting("research_only") == "1"
    assert brain.think_json.await_count == 2


@pytest.mark.asyncio
async def test_weak_company_blocks_paid_lookup_free_fallback_and_writer(
    fixture, monkeypatch
):
    from harvey.agents.scout import Scout
    from harvey.agents.writer import Writer
    import harvey.integrations.context_people as context

    s, c, cfg = fixture
    await s.set_setting(
        "context:qualified:" + c.id,
        json.dumps(
            {
                "approved": True,
                "domain": c.domain,
                "relationships_screened": True,
                "source_urls": ["https://example.net"],
            }
        ),
    )
    search = AsyncMock()
    monkeypatch.setattr(context.ContextPeople, "search", search)
    scout = Scout(None, s, cfg, EnvConfig(context_dev_api_key="fictional"))
    assert await scout._prospect_via_context() == 0
    search.assert_not_called()
    p = Prospect(
        first_name="Jane",
        last_name="Example",
        title="Chief People Officer",
        company_id=c.id,
    )
    assert not await scout._store_prospect(p)
    assert await scout._resolve_email("Jane", "Example", "example.net") == (
        "",
        "invalid",
    )
    brain = SimpleNamespace(think_json=AsyncMock())
    writer = Writer(brain, s, cfg)
    assert await writer._write_personal_email(p) is None
    brain.think_json.assert_not_called()


@pytest.mark.asyncio
async def test_research_lock_blocks_sender_even_if_pause_is_cleared(fixture):
    from harvey.agents.sender import Sender

    s, c, cfg = fixture
    await enable_research_only(s)
    await s.set_setting("sending_paused", "")
    sender = Sender.__new__(Sender)
    sender.state = s
    assert "Research-only" in await sender._sending_hold()
    # A pre-approved row cannot make delivery leave this entry point.
    await s.add_outbox_item(
        prospect_id="fictional",
        campaign_id="fake",
        to_email="person@example.net",
        subject="test",
        body="fake",
        send_at="2000-01-01",
        status="approved",
        provider="gmail",
    )
    sender._stale_outbox_cleanup = (
        AsyncMock() if hasattr(sender, "_stale_outbox_cleanup") else None
    )
    # Test the actual run entry's delivery guard without requiring any mailbox.
    assert await sender._sending_hold()


def test_hr_appointment_ignores_unrelated_business_footer_and_modified_date():
    html = (
        '<html><title>Fictional Payments announcement</title><meta property="article:published_time" content="2026-10-01"><meta property="article:modified_time" content="2026-10-30"><article>'
        + QUOTE
        + "</article><footer>Customer onboarding, merchant KYC and AML infrastructure.</footer></html>"
    )
    assert validate(document=source_document(html))["strength"] == "strong"
    old = "Fictional Payments appointed Jane Example as Chief People Officer in 2025."
    assert (
        validate(candidate(quote=old), source_document(html.replace(QUOTE, old)))[
            "strength"
        ]
        == "held"
    )


@pytest.mark.asyncio
async def test_actual_native_drain_cannot_send_preapproved_row_in_research_mode(
    fixture,
):
    from tests.test_outbox_native import make_sender, FakeProvider, seed_prospect

    s, c, cfg = fixture
    pid = await seed_prospect(s, email="person@example.net")
    await s.add_outbox_item(
        prospect_id=pid,
        campaign_id="fake",
        to_email="person@example.net",
        subject="A real approved fixture",
        body="What is your priority?",
        send_at="2000-01-01T00:00:00",
        status="approved",
        provider="fake",
    )
    provider = FakeProvider()
    sender = make_sender(s, provider)
    await enable_research_only(s)
    await s.set_setting("sending_paused", "")
    await sender._drain_due()
    assert provider.sent == [] and (await s.get_outbox(status="approved"))


def test_neighboring_product_executive_cannot_borrow_people_officer_role():
    from harvey.hr_research import repair_source_quote

    text = "Fictional Payments appointed Tanya Example Chief Product Officer, and Jane Example as Chief People Officer."
    d = doc(text)
    wrong = candidate(event_subject="Tanya Example", quote=text)
    # More than25words is not involved: the person-role association itself fails.
    assert validate(wrong, d)["strength"] == "held"
    partial = candidate(
        event_subject="Tanya Example",
        quote="Fictional Payments appointed Tanya Example Chief Product Officer",
    )
    assert repair_source_quote(partial, d) == partial


def test_prior_year_in_same_event_sentence_is_not_refreshed():
    sentence = (
        "In 2025, Fictional Payments appointed Jane Example as Chief People Officer."
    )
    assert (
        validate(candidate(), doc(sentence, published="2026-10-01"))["strength"]
        == "held"
    )


@pytest.mark.asyncio
async def test_discovery_uses_free_then_metered_and_filters_sources(
    fixture, monkeypatch
):
    from harvey.agents.scout import Scout
    from harvey.integrations.context_people import ContextWeb

    s, c, cfg = fixture
    monkeypatch.setattr(Scout, "_search_duckduckgo", AsyncMock(return_value=[]))
    paid = AsyncMock(
        return_value={
            "request_id": "fake",
            "credits_consumed": 1,
            "results": [
                {"url": "https://example.net/news#top"},
                {"url": "https://evil.example.org/no"},
                {"url": "https://www.globenewswire.com/news-release/example"},
            ],
        }
    )
    monkeypatch.setattr(ContextWeb, "search", paid)
    rows = await HrResearch(s, cfg, None).discover(c.id)
    assert rows == [
        "https://example.net/news",
        "https://www.globenewswire.com/news-release/example",
    ]
    assert paid.await_count == 1


@pytest.mark.asyncio
async def test_api_rejects_caller_validation_and_release_stays_paused(fixture):
    from fastapi import FastAPI
    from harvey.hr_research_api import create_hr_research_router
    import httpx

    s, c, cfg = fixture
    app = FastAPI()
    app.include_router(
        create_hr_research_router(lambda: s, lambda: cfg, lambda s: None)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        bad = await client.post(
            "/api/hr-research/" + c.id + "/collect", json={"validated": True}
        )
        assert bad.status_code == 400
        await enable_research_only(s)
        assert (await client.get("/api/hr-research")).json()["mode"] == "research_only"
        assert (
            await client.post("/api/hr-research/release-lock", json={})
        ).status_code == 409
        assert (
            await client.post(
                "/api/hr-research/release-lock",
                json={"confirm": "release research-only delivery lock"},
            )
        ).status_code == 200
        assert await s.get_setting("research_only") != "1"
        assert await s.get_setting("sending_paused")


@pytest.mark.asyncio
async def test_legacy_handler_final_delivery_honors_research_lock(fixture, monkeypatch):
    from tests.test_outbox_native import make_handler, FakeProvider, seed_prospect
    import harvey.agents.handler as mod

    s, c, cfg = fixture
    monkeypatch.setattr(mod, "legacy_sending_held", lambda cfg: False)
    await seed_prospect(s)
    await enable_research_only(s)
    await s.set_setting("sending_paused", "")
    handler = make_handler(s, FakeProvider())
    handler.provider = None
    handler._instantly_reply_held = lambda *args: []
    sent = AsyncMock(return_value={"ok": True})
    handler.instantly.send_reply = sent
    await handler._process_reply(
        "jane@acme.com", "What does this mean?", "fictional-reply"
    )
    sent.assert_not_called()
    assert await s.get_conversations_by_status("needs_human")


@pytest.mark.asyncio
async def test_direct_legacy_campaign_cannot_activate_in_research_mode(fixture):
    from harvey.agents.sender import Sender

    s, c, cfg = fixture
    await enable_research_only(s)
    await s.set_setting("sending_paused", "")
    sender = Sender.__new__(Sender)
    sender.state = s
    sender.instantly = SimpleNamespace(
        create_campaign=AsyncMock(), activate_campaign=AsyncMock()
    )
    await sender._deploy_campaign(SimpleNamespace(name="preapproved"))
    sender.instantly.create_campaign.assert_not_called()
    sender.instantly.activate_campaign.assert_not_called()


@pytest.mark.parametrize(
    "quote",
    [
        "Responsibilities include implementing employee onboarding and HR systems for our employees.",
        "Your role includes implementing new employee onboarding for our employees.",
        "You will launch employee onboarding and implement HR systems for our employees.",
    ],
)
def test_routine_duties_do_not_become_employee_project(quote):
    html = f'<title>Fictional Payments HR role responsibilities</title><meta property="article:published_time" content="2026-10-20"><h1>People Operations Manager</h1><article>{quote}</article>'
    r = validate_event(
        {"name": "Fictional Payments", "domain": "example.net"},
        {
            "signal_code": "HR_PROCESS_INITIATIVE",
            "event_subject": "employee onboarding",
            "quote": quote,
            "publication_date": "2026-10-20",
        },
        source_document(html),
        "https://example.net/careers/people-operations-manager",
        today=TODAY,
    )
    assert r["strength"] == "held"


def test_announced_employee_project_survives_unrelated_careers_footer():
    quote = "Fictional Payments launched a new employee onboarding platform for our employees."
    html = f'<title>Fictional Payments announces employee project</title><meta property="article:published_time" content="2026-10-20"><h1>Employee platform launched</h1><article>{quote}</article><footer>Careers. Responsibilities. People Operations Manager.</footer>'
    r = validate_event(
        {"name": "Fictional Payments", "domain": "example.net"},
        {
            "signal_code": "HR_PROCESS_INITIATIVE",
            "event_subject": "employee onboarding",
            "quote": quote,
            "publication_date": "2026-10-20",
        },
        source_document(html),
        "https://example.net/news/employee-platform",
        today=TODAY,
    )
    assert r["strength"] == "strong"


def test_foreign_customer_project_cannot_become_publishers_hr_change():
    quote = "Other Payments launched a new employee HR platform for Other Payments employees."
    document = source_document(
        '<title>Fictional Payments customer story</title><meta property="article:published_time" content="2026-10-20"><article>'
        + quote
        + "</article>"
    )
    r = validate_event(
        {"name": "Fictional Payments", "domain": "example.net"},
        {
            "signal_code": "HR_PROCESS_INITIATIVE",
            "event_subject": "employee HR platform",
            "quote": quote,
            "publication_date": "2026-10-20",
        },
        document,
        "https://example.net/customer-stories/other-payments",
        today=TODAY,
    )
    assert r["strength"] == "held"


def test_first_person_internal_project_binds_only_own_announcement():
    quote = "We launched a new employee HR platform for our employees."
    document = source_document(
        '<title>Fictional Payments employee platform announcement</title><meta property="article:published_time" content="2026-10-20"><article>'
        + quote
        + "</article>"
    )
    data = {
        "signal_code": "HR_PROCESS_INITIATIVE",
        "event_subject": "employee HR platform",
        "quote": quote,
        "publication_date": "2026-10-20",
    }
    company = {"name": "Fictional Payments", "domain": "example.net"}
    assert (
        validate_event(
            company, data, document, "https://example.net/news/platform", today=TODAY
        )["strength"]
        == "strong"
    )
    assert (
        validate_event(
            company,
            data,
            document,
            "https://example.net/customer-stories/other",
            today=TODAY,
        )["strength"]
        == "held"
    )


def test_own_company_appointment_headline_anchors_short_quote():
    quote = "today announced the promotion of Jane Example to Chief People Officer."
    document = source_document(
        '<title>Fictional Payments Promotes Jane Example to Chief People Officer</title><meta property="article:published_time" content="2026-10-20"><article>'
        + quote
        + "</article>"
    )
    data = {
        "signal_code": "HR_LEADERSHIP_CHANGE",
        "event_subject": "Jane Example",
        "quote": quote,
        "publication_date": "2026-10-20",
    }
    assert (
        validate_event(
            {"name": "Fictional Payments", "domain": "example.net"},
            data,
            document,
            "https://www.globenewswire.com/news-release/example",
            today=TODAY,
        )["strength"]
        == "strong"
    )


@pytest.mark.parametrize(
    "code,subject,quote",
    [
        (
            "HR_LEADERSHIP_CHANGE",
            "Jane Example",
            "Other Payments appointed Jane Example as Chief People Officer.",
        ),
        (
            "ORGANIZATIONAL_CHANGE",
            "new office",
            "Other Payments opened a new office for employees in London.",
        ),
        (
            "HR_PROCESS_INITIATIVE",
            "employee HR platform",
            "Fictional Payments customer Other Payments launched an employee HR platform for its employees.",
        ),
    ],
)
def test_foreign_actor_hold_is_shared_across_hr_types(code, subject, quote):
    html = f'<title>Fictional Payments customer story</title><meta property="article:published_time" content="2026-10-20"><article>{quote}</article>'
    r = validate_event(
        {"name": "Fictional Payments", "domain": "example.net"},
        {
            "signal_code": code,
            "event_subject": subject,
            "quote": quote,
            "publication_date": "2026-10-20",
        },
        source_document(html),
        "https://example.net/customer-stories/other-payments",
        today=TODAY,
    )
    assert r["strength"] == "held"


@pytest.mark.asyncio
async def test_product_grounded_concept_has_greeting_product_question_signoff(fixture):
    s, c, cfg = fixture
    cfg.persona.company = "Example Product"
    cfg.persona.name = "Alex Example"
    await persist_event(s, c.id, validate())
    text = "Hi Jane,\n\nI saw your People appointment. Example Product helps teams coordinate employee onboarding. Is role-specific onboarding among your current priorities?\n\nAlex"
    brain = SimpleNamespace(
        load_skills_for_agent=lambda role: (
            "Example Product supports employee onboarding journeys with role context."
        ),
        think_json=AsyncMock(
            return_value={"subject": "employee onboarding", "body": text}
        ),
    )
    result = await HrResearch(s, cfg, brain).preview(
        c.id,
        person_name="Jane Example",
        person_title="Chief People Officer",
        store_key="hr:preview_candidate:fake",
        product_grounded=True,
    )
    assert (
        result["body"] == text and result["research_only"] and not result["send_ready"]
    )
    assert "confirmed product guidance" in brain.think_json.call_args.args[0]
    brain.think_json = AsyncMock(
        return_value={
            "subject": "priorities",
            "body": "RESEARCH PREVIEW — What are the priorities?",
        }
    )
    with pytest.raises(ValueError, match="greeting"):
        await HrResearch(s, cfg, brain).preview(
            c.id,
            person_name="Jane Example",
            person_title="Chief People Officer",
            store_key="hr:preview_candidate:invalid",
            product_grounded=True,
        )
    assert not await s.get_setting("hr:preview_candidate:invalid")


@pytest.mark.asyncio
async def test_all_query_lanes_attempted_and_process_pages_not_buried(
    fixture, monkeypatch
):
    from harvey.agents.scout import Scout
    from harvey.integrations.context_people import ContextWeb

    s, c, cfg = fixture

    async def free(self, query):
        return (
            [("lead", "https://example.net/leader-" + str(i)) for i in range(6)]
            if "Chief People Officer" in query
            else []
        )

    async def paid(self, query):
        lane = "process" if "onboarding" in query else "learning"
        return {
            "results": [{"url": "https://example.net/" + lane}],
            "request_id": lane,
            "credits_consumed": 1,
            "credits_consumed_this_call": 1,
            "cache_hit": False,
        }

    monkeypatch.setattr(Scout, "_search_duckduckgo", free)
    monkeypatch.setattr(ContextWeb, "search", paid)
    engine = HrResearch(s, cfg, None)
    engine.cover_query_lanes = True
    urls = await engine.discover(c.id)
    assert urls[:3] == [
        "https://example.net/leader-0",
        "https://example.net/process",
        "https://example.net/learning",
    ]
    trace = json.loads(await s.get_setting("hr:discovery:" + c.id))["attempts"]
    assert {r["lane"] for r in trace} == {
        "hr_leadership",
        "employee_process",
        "employee_learning",
    }
    assert len([r for r in trace if r["provider"] == "context_search"]) == 2


@pytest.mark.parametrize(
    "employer,expected", [("Novapay", "strong"), ("OtherPay", "held")]
)
def test_named_hr_role_at_explicit_employer_binding(employer, expected):
    quote = f"We’re excited to welcome Jordan Example as Chief People Officer at {employer}!"
    html = (
        '<title>Novapay people news</title><meta property="article:published_time" content="2026-05-04"><article>'
        + quote
        + "</article>"
    )
    record = validate_event(
        {"name": "Novapay", "domain": "novapay.example"},
        {
            "signal_code": "HR_LEADERSHIP_CHANGE",
            "event_subject": "Jordan Example",
            "quote": quote,
            "publication_date": "2026-05-04",
        },
        source_document(html),
        "https://www.linkedin.com/posts/example",
        today=TODAY,
    )
    assert (
        record["strength"] == expected
        and record["publication_date"] == "2026-05-04"
        and record["effective_date"] is None
    )


@pytest.mark.parametrize(
    "author,expected", [("Jordan Example", "strong"), ("Different Author", None)]
)
def test_first_person_appointment_requires_fetched_social_author(author, expected):
    quote = "I've joined Novapay as Chief People Officer."
    schema = {
        "@type": "SocialMediaPosting",
        "author": {"@type": "Person", "name": author},
        "headline": quote,
        "datePublished": "2026-05-04T23:24:03.104Z",
        "url": "https://www.linkedin.com/posts/example",
    }
    html = (
        '<title>Novapay appointment</title><script type="application/ld+json">'
        + json.dumps(schema)
        + "</script><article>"
        + quote
        + "</article>"
    )
    record = validate_event(
        {"name": "Novapay", "domain": "novapay.example"},
        {
            "signal_code": "HR_LEADERSHIP_CHANGE",
            "event_subject": "Jordan Example",
            "quote": quote,
            "publication_date": "2026-05-04",
        },
        source_document(html),
        "https://www.linkedin.com/posts/example",
        today=TODAY,
    )
    assert (record["strength"] if record else None) == expected


def test_role_at_foreign_employer_defeats_own_publisher_headline():
    quote = (
        "Novapay welcomes Jordan Example as Chief People Officer at OtherPay!"
    )
    html = (
        '<title>Novapay welcomes its Chief People Officer</title><meta property="article:published_time" content="2026-05-04"><article>'
        + quote
        + "</article>"
    )
    record = validate_event(
        {"name": "Novapay", "domain": "novapay.example"},
        {
            "signal_code": "HR_LEADERSHIP_CHANGE",
            "event_subject": "Jordan Example",
            "quote": quote,
            "publication_date": "2026-05-04",
        },
        source_document(html),
        "https://novapay.example/news",
        today=TODAY,
    )
    assert record["strength"] == "held"


def test_recent_comment_date_cannot_refresh_old_social_appointment():
    quote = "I've joined Novapay as Chief People Officer."
    schema = {
        "@type": "SocialMediaPosting",
        "author": {"@type": "Person", "name": "Jordan Example"},
        "headline": quote,
        "datePublished": "2025-05-04",
        "url": "https://www.linkedin.com/posts/example",
        "comment": {"@type": "Comment", "datePublished": "2026-10-01"},
    }
    html = (
        '<title>Novapay appointment</title><script type="application/ld+json">'
        + json.dumps(schema)
        + "</script><article>"
        + quote
        + "</article>"
    )
    r = validate_event(
        {"name": "Novapay", "domain": "novapay.example"},
        {
            "signal_code": "HR_LEADERSHIP_CHANGE",
            "event_subject": "Jordan Example",
            "quote": quote,
            "publication_date": "2026-10-01",
        },
        source_document(html),
        "https://www.linkedin.com/posts/example",
        today=TODAY,
    )
    assert r["strength"] == "held" and any(
        "primary social" in x for x in r["held_reasons"]
    )


@pytest.mark.asyncio
async def test_verified_same_url_actor_recheck_keeps_old_hash_audit(fixture):
    s, c, cfg = fixture
    old = validate()
    old.update(
        strength="held",
        held_reasons=["Changed employer is not bound to this company's event evidence"],
    )
    await persist_event(s, c.id, old)
    current = validate()
    current["source_text_sha256"] = "f" * 64
    await persist_event(s, c.id, current)
    from harvey.hr_research import events

    record = (await events(s))[c.id][0]
    assert record["strength"] == "strong" and record["source_text_sha256"] == "f" * 64
    assert (
        record["evidence_history"][-1]["strength"] == "held"
        and record["evidence_history"][-1]["source_text_sha256"]
        == old["source_text_sha256"]
    )


@pytest.mark.asyncio
async def test_actor_recheck_cannot_change_source_or_event_dates(fixture):
    s, c, cfg = fixture
    old = validate()
    old.update(
        strength="held",
        held_reasons=["Changed employer is not bound to this company's event evidence"],
    )
    await persist_event(s, c.id, old)
    new = validate()
    new["source_text_sha256"] = "f" * 64
    new["source_urls"] = ["https://different.example/news"]
    await persist_event(s, c.id, new)
    from harvey.hr_research import events

    assert (await events(s))[c.id][0]["strength"] == "held"


@pytest.mark.asyncio
async def test_research_rounds_do_not_relock_sending_after_release(tmp_path):
    from harvey.hr_research import RELEASED, enable_research_only
    from harvey.state import StateManager

    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    await enable_research_only(state)
    assert await state.get_setting("research_only") == "1"
    await state.delete_setting("research_only")
    await state.set_setting("sending_paused", "")
    await state.set_setting(RELEASED, "2026-11-03T05:00:00+00:00")
    await enable_research_only(state)
    assert not await state.get_setting("research_only")
    assert not await state.get_setting("sending_paused")
