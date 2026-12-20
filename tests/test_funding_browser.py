"""Native funding research stays distinct and unapproved, in an isolated browser."""

import asyncio
import json
import os

import pytest

from harvey.funding_intake import import_handoff
from tests.mailbox_dashboard_fixture import isolated_dashboard  # noqa: F401
from tests.test_funding_intake import handoff
from tests.test_shared_mailboxes_browser import mailbox_server  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_MAILBOX_BROWSER_TESTS") != "1", reason="isolated browser opt-in"
)


def test_native_funding_research_review(mailbox_server):  # noqa: F811
    from playwright.sync_api import expect, sync_playwright

    from harvey.config import load_config

    f = mailbox_server
    s = f["state"]

    async def seed():
        cfg = load_config(str(f["root"] / "harvey.yaml"))
        await import_handoff(s, handoff(), cfg)
        key = "funding:entry:fictional-crm"
        row = json.loads(await s.get_setting(key))
        row.update(
            status="concept_pending_review",
            fit_status="user_review_pending",
            events=[
                {
                    "funding_type": "mixed_equity_debt",
                    "announcement_date": "2026-10-01",
                    "source_url": "https://fictional.example/news",
                    "amount_display": "$28 million combined equity and debt",
                }
            ],
            concept={
                "subject": "Employee journeys",
                "body": "Hi Jane,\nIs employee onboarding a priority?\nAlex",
                "send_ready": False,
                "user_approved": False,
            },
        )
        from harvey.models.company import Company
        company = Company(name=row["payload"]["name"], domain=row["payload"]["domain"])
        await s.add_company(company)
        row["company_id"] = company.id
        await s.set_setting(key, json.dumps(row))

    asyncio.run(seed())
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(f["origin"] + "/#token=" + f["token"])
        page.wait_for_function('typeof loadFundingResearch === "function"')
        page.evaluate("showTab('companies')")
        expect(page.locator("#companies-list tbody tr")).to_have_count(1)
        page.locator("#companies-list tbody tr").first.click()
        el = page.locator("#company-funding-research")
        expect(el).to_contain_text("$28 million combined equity and debt")
        el.locator(".research-concept summary").click()
        expect(el).to_contain_text("Hi Jane")
        el.locator("summary", has_text="Research history").first.click()
        el.get_by_role("button", name="Mark research reviewed").click()
        el.locator("summary", has_text="Research history").first.click()
        expect(el.get_by_role("button", name="Research reviewed", exact=True)).to_be_visible()
        response = page.request.get(
            f["origin"] + "/api/funding-research",
            headers={"Authorization": "Bearer " + f["token"]},
        ).json()
        row = response["records"][0]
        assert (
            row["user_reviewed"] and not row["user_approved"] and not row["send_ready"]
        ), {k: row.get(k) for k in ("user_reviewed", "user_approved", "send_ready")}
        assert row["concept"]["body"].startswith("Hi Jane")
        browser.close()
    assert asyncio.run(s.count_outbox_sent()) == 0


def test_all_fifty_priority_companies_visible_with_raw_source_review(mailbox_server):  # noqa: F811
    from playwright.sync_api import expect, sync_playwright

    from harvey.config import load_config
    from tests.test_fund_alert_priority import authentic
    from tests.test_funding_intake import record

    f = mailbox_server
    s = f["state"]

    async def seed():
        cfg = load_config(str(f["root"] / "harvey.yaml"))
        for offset in range(0, 50, 10):
            rows = []
            for i in range(offset, offset + 10):
                r = record()
                r.update(
                    crm_company_id="priority-" + str(i),
                    name="Priority Company " + str(i),
                    domain=f"priority-{i}.example",
                )
                r["funding_events"][0].update(
                    crm_funding_event_id="funding-" + str(i),
                    source_url=f"https://priority-{i}.example/news",
                )
                r["relationship"]["type"] = "unknown" if i >= 46 else "prospect"
                r["firmographics"] = {
                    "size": "11–50",
                    "target_countries": ["ID"],
                    "sector": "context only",
                }
                rows.append(r)
            await import_handoff(s, authentic(rows), cfg)

    asyncio.run(seed())
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        page.goto(f["origin"] + "/#token=" + f["token"])
        page.wait_for_function('typeof loadFundingResearch === "function"')
        page.evaluate("showTab('signals')")
        assert "Priority Company" not in page.locator("#signals").inner_text()
        assert page.locator("#signals .research-row").count() == 0
        page.evaluate("showTab('companies')")
        expect(page.locator("#companies-list tbody tr")).to_have_count(50)
        page.locator("#companies-list tbody tr").last.click()
        el = page.locator("#company-funding-research")
        expect(el.locator("section")).to_have_count(1)
        expect(el).to_contain_text("Funding alert")
        assert el.get_by_role("link", name="Read source").count() == 1
        el.locator("summary", has_text="Research history").first.click()
        el.locator("summary", has_text="Source evidence and research history").click()
        expect(el.locator(".research-audit")).to_contain_text("fund_alert")
        b.close()
    assert asyncio.run(s.count_outbox_sent()) == 0
