# ruff: noqa: F811
"""Authenticated operator funding snapshots have a separate research admission route."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harvey.funding_intake import (
    FundingResearch,
    canonical_role,
    funding_status,
    import_handoff,
    role_evidence,
)
from harvey.hr_research import source_document
from tests.test_funding_intake import DAY, QUOTE, fixture, handoff, html, record  # noqa: F401


def authentic(rows):
    data = handoff(rows[0])
    data["companies"] = rows
    data["account"] = {
        "workspace": "Example Workspace",
        "workspace_id": "workspace",
        "workspace_slug": "example",
        "owner_id": "fictional-test-operator",
        "verified": "Fictional Operator",
    }
    return data


@pytest.mark.asyncio
async def test_fund_alert_unknown_small_outside_sector_still_reaches_concept(fixture):
    s, cfg = fixture
    r = record()
    r["relationship"] = {"type": "unknown", "evidence": {}}
    r["firmographics"] = {
        "size": "11–50",
        "target_countries": ["ID"],
        "sector": "outside ordinary ICP",
    }
    await import_handoff(s, authentic([r]), cfg)
    seen = []

    async def fetch(url):
        seen.append(url)
        return (
            html(QUOTE)
            if url.endswith("/news")
            else html("Jane Example Chief People Officer")
        )

    async def think(prompt, **kwargs):
        if kwargs["task"] == "Funding source facts":
            return {
                "quotes": [QUOTE],
                "announcement_date": DAY,
                "funding_type": "mixed_equity_debt",
            }
        return {
            "subject": "employee journeys",
            "body": "Hi Jane,\nExample Co supports employee onboarding journeys. How are responsibilities coordinated across teams?\nAlex",
        }

    brain = SimpleNamespace(
        think_json=AsyncMock(side_effect=think),
        load_skills_for_agent=lambda _: (
            "Example Co supports employee onboarding journeys."
        ),
    )
    await FundingResearch(s, cfg, brain, fetcher=fetch).process(1)
    row = (await funding_status(s, cfg))["records"][0]
    assert row["priority_admitted"] and row["admission_route"] == "fund_alert"
    assert row["status"] == "pending_review" and row["relationship_review_required"]
    assert (
        row["fit_status"] == "fund_alert_priority"
        and row["context_facts"]["size"] == "11–50"
    )
    assert (
        row["concept"]["source"] == "fund_alert" and not row["concept"]["user_approved"]
    )
    assert not any(
        "/about" in url for url in seen
    )  # no ordinary size/country fetch gate
    assert (await s.get_company_by_domain(r["domain"])).source == "fund_alert"
    assert (
        not await s.get_setting("context:credits:total")
        and await s.count_outbox_sent() == 0
    )


@pytest.mark.parametrize("kind", ["customer", "partner", "closed", "unknown"])
@pytest.mark.asyncio
async def test_all_members_import_but_real_communication_protections_stay(
    fixture, kind
):
    s, cfg = fixture
    r = record()
    r["relationship"]["type"] = kind
    before = await s.get_setting("context:relationship_holds")
    await import_handoff(s, authentic([r]), cfg)
    row = (await funding_status(s, cfg))["records"][0]
    assert row["priority_admitted"] and await s.get_company_by_domain(r["domain"])
    assert row["payload"]["funding_events"][0]["crm_funding_event_id"] == "event-one"
    assert bool(row["current_relationship_hold"]) == (kind != "unknown")
    assert await s.get_setting("context:relationship_holds") == before


@pytest.mark.asyncio
async def test_all_fifty_native_companies_duplicate_snapshot_preserves_processing(
    fixture,
):
    s, cfg = fixture
    rows = []
    for i in range(50):
        r = record()
        r.update(
            crm_company_id="fictional-" + str(i),
            name="Fictional " + str(i),
            domain=f"company-{i}.example",
        )
        r["funding_events"][0].update(
            crm_funding_event_id="event-" + str(i),
            source_url=f"https://company-{i}.example/news",
        )
        r["relationship"]["type"] = "unknown" if i >= 46 else "prospect"
        rows.append(r)
    for offset in range(0, 50, 10):
        await import_handoff(s, authentic(rows[offset : offset + 10]), cfg)
    status = await funding_status(s, cfg)
    assert status["total"] == 50 and status["priority_source_count"] == 50
    async with s._connect() as db:
        cursor = await db.execute(
            "SELECT count(*) FROM companies WHERE source='fund_alert'"
        )
        assert (await cursor.fetchone())[0] == 50
    key = "funding:entry:fictional-0"
    r = json.loads(await s.get_setting(key))
    r.update(
        processed_at="2026-10-30T01:00:00+00:00",
        policy_review_due=False,
        status="contact_research_needed",
    )
    await s.set_setting(key, json.dumps(r))
    await import_handoff(s, authentic(rows[:10]), cfg)
    again = json.loads(await s.get_setting(key))
    assert (
        again["processed_at"] == r["processed_at"]
        and again["policy_review_due"] is False
        and again["status"] == r["status"]
    )
    assert not await s.get_setting("context:credits:total")


@pytest.mark.parametrize("flag", ["skip_icp", "bypass_icp", "fund_alert_approved"])
@pytest.mark.asyncio
async def test_freeform_skip_flags_cannot_admit_funding_source(fixture, flag):
    s, cfg = fixture
    data = handoff()
    data["companies"][0][flag] = True
    with pytest.raises(ValueError):
        await import_handoff(s, data, cfg)


@pytest.mark.parametrize(
    "title",
    [
        "Chief People & Culture Officer",
        "Chief Accounting Officer and Director Human Resources",
        "Chief Accounting Officer and Director, Human Resources",
    ],
)
def test_expanded_senior_hr_ownership_not_ta_or_finance_alone(title):
    person = {
        "name": "Jane Example",
        "title": title,
        "role_source_url": "https://fictional.example/team",
    }
    assert canonical_role(title)
    assert role_evidence(
        person, source_document(html("Jane Example " + title)), record()
    )
    assert not canonical_role("Chief Accounting Officer") and not canonical_role(
        "Recruitment Director"
    )


@pytest.mark.asyncio
async def test_existing_review_concept_survives_crm_source_alias_refresh(fixture):
    s, cfg = fixture
    r = record()
    await import_handoff(s, authentic([r]), cfg)
    key = "funding:entry:" + r["crm_company_id"]
    row = json.loads(await s.get_setting(key))
    concept = {
        "id": "existing-review",
        "body": "Original prepared concept",
        "user_approved": False,
        "send_ready": False,
    }
    row.update(
        concept=concept,
        status="pending_review",
        events=[
            {
                "source_url": "https://fictional.example/verified-source",
                "strength": "growth_context",
            }
        ],
    )
    await s.set_setting(key, json.dumps(row))
    r["funding_events"][0]["source_url"] = (
        "https://fictional.example/alternate-crm-source"
    )
    await import_handoff(s, authentic([r]), cfg)
    updated = json.loads(await s.get_setting(key))
    assert (
        updated["concept"] == concept
        and updated["status"] == "pending_review"
        and updated["source_refresh_required"]
    )
    assert updated["events"] == row["events"]


@pytest.mark.asyncio
async def test_existing_company_source_transition_is_audited_not_deleted(fixture):
    from harvey.models.company import Company

    s, cfg = fixture
    c = Company(
        name="Fictional Payments",
        domain="fictional.example",
        source="manual",
        source_url="https://fictional.example/original",
    )
    await s.add_company(c)
    await import_handoff(s, authentic([record()]), cfg)
    updated = await s.get_company_by_domain(c.domain)
    assert updated.id == c.id and updated.source == "fund_alert"
    async with s._connect() as db:
        cur = await db.execute(
            "SELECT value FROM settings WHERE key LIKE 'funding:company_source_history:%'"
        )
        old = json.loads((await cur.fetchone())[0])
        assert old["source"] == "manual" and old["source_url"] == c.source_url
