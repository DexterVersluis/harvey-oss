"""Opt-in, isolated native HR research UI; external network is denied."""

import asyncio
import os
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from harvey.models.company import Company
from harvey.hr_research import persist_event, validate_event, source_document
import harvey.dashboard as dash
from tests.test_shared_mailboxes_browser import mailbox_server  # noqa: F401, F811
from tests.mailbox_dashboard_fixture import isolated_dashboard  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_MAILBOX_BROWSER_TESTS") != "1", reason="isolated browser opt-in"
)


def test_native_hr_evidence_and_preview_ui(mailbox_server, monkeypatch):  # noqa: F811
    from playwright.sync_api import sync_playwright, expect

    f = mailbox_server
    import yaml

    path = f["root"] / "harvey.yaml"
    config = yaml.safe_load(path.read_text())
    config["icp"]["titles"] = ["Chief People Officer"]
    path.write_text(yaml.safe_dump(config))
    s = f["state"]
    c = Company(name="Fictional Payments", domain="example.net")
    quote = "Fictional Payments appointed Jane Example as Chief People Officer."

    async def seed():
        from harvey.signals import seed_signal_catalog

        await seed_signal_catalog(s)
        await s.add_company(c)
        d = date.today().isoformat()
        html = f'<title>Fictional Payments news</title><meta property="article:published_time" content="{d}"><article>{quote}</article>'
        r = validate_event(
            {"name": c.name, "domain": c.domain},
            {
                "signal_code": "HR_LEADERSHIP_CHANGE",
                "event_subject": "Jane Example",
                "quote": quote,
                "publication_date": d,
            },
            source_document(html),
            "https://example.net/news",
        )
        await persist_event(s, c.id, r)
        await s.set_setting("research_only", "1")

    asyncio.run(seed())
    brain = SimpleNamespace(
        think_json=AsyncMock(
            return_value={
                "subject": "people priorities",
                "body": "What employee priorities are you reviewing after your appointment?",
            }
        )
    )
    monkeypatch.setattr(dash, "_hr_brain", lambda state: brain)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.goto(f["origin"] + "/#token=" + f["token"])
        page.wait_for_function('typeof loadHrEvidence === "function"')
        page.evaluate(
            "document.body.insertAdjacentHTML('beforeend','<div id=hr-test></div>')"
        )
        page.evaluate('cid => loadHrEvidence("hr-test", cid)', c.id)
        el = page.locator("#hr-test")
        assert "Company fit needs review" not in el.inner_text()
        expect(el).to_contain_text(quote)
        expect(el).to_contain_text("HR leadership change")
        el.locator("summary", has_text="Research tools and history").click()
        el.get_by_role("button", name="Write research preview").click()
        el.locator(".research-concept summary").click()
        expect(el).to_contain_text("View concept")
        expect(el).to_contain_text("What employee priorities")
        assert (
            page.request.post(
                f["origin"] + "/api/sending/resume",
                headers={"Authorization": "Bearer " + f["token"]},
            ).status
            == 409
        )
        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 1000})
            assert (
                el.locator("a", has_text="Read source").get_attribute("href")
                == "https://example.net/news"
            )
        assert brain.think_json.await_count == 1
        browser.close()

    async def check():
        assert await s.count_outbox_sent() == 0
        assert not await s.get_setting("context:credits:total")

    asyncio.run(check())


def test_hr_presentation_prioritizes_strong_and_bounds_unique_source_excerpts(
    mailbox_server,  # noqa: F811
):
    from playwright.sync_api import sync_playwright, expect

    f = mailbox_server
    long_quote = "appointments to its executive team: Wrong Example as Product Officer, Second Example as Revenue Officer, and Jane Example as Chief People Officer."

    def event(quote, source, strength="strong"):
        return {
            "event_type": "HR_LEADERSHIP_CHANGE",
            "event_subject": "Jane Example",
            "person_title": "Chief People Officer",
            "strength": strength,
            "quote": quote,
            "source_urls": [source],
            "held_reasons": ["Wrong function; held for review"],
            "publication_date": "2026-10-01",
        }

    def lead(name, events):
        return {
            "company": name,
            "company_id": name,
            "status": "company_fit_review",
            "rank_reason": "Senior HR leadership change",
            "events": events,
            "preview": {
                "subject": "people priorities",
                "body": "Which employee priorities are you reviewing?",
            },
        }

    payload = {
        "leads": [
            lead(
                "First",
                [
                    event(
                        "Wrong Example is Product Officer",
                        "https://example.net/one",
                        "held",
                    ),
                    event(long_quote, "https://example.net/one"),
                ],
            ),
            lead("Repeated source", [event(long_quote, "https://example.net/one")]),
            lead(
                "Navigation",
                [
                    event(
                        "Fictional Payments appointed Jane Example as Chief People Officer [Home](https://example.org/) / [Insights](https://example.org/news)",
                        "https://example.org/two",
                    )
                ],
            ),
        ],
        "context_used": 116,
        "context_limit": 200,
        "verifier_calls": 13,
        "verifier_limit": 50,
        "running": False,
    }
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(f["origin"] + "/#token=" + f["token"])
        page.wait_for_function('typeof loadHrEvidence === "function"')
        page.evaluate(
            "data => {window.api=async()=>data;document.body.insertAdjacentHTML('beforeend','<div id=hr-render-test></div>')}",
            payload,
        )
        page.evaluate('loadHrEvidence("hr-render-test", "First")')
        el = page.locator("#hr-render-test")
        expect(el.locator(".hr-accepted-evidence").first).to_contain_text("HR leadership change")
        assert "strong" not in el.inner_text()
        assert "Wrong Example" not in el.inner_text() and "Second Example" not in el.inner_text()
        assert "Repeated source" not in el.inner_text()
        excerpts = el.locator(".hr-evidence-excerpt").all_text_contents()
        assert len(excerpts) == 1
        assert len(excerpts[0].split()) <= 20
        assert el.locator(".research-concept summary").count() == 1
        el.locator("summary", has_text="Research tools and history").first.click()
        el.locator("summary", has_text="Source evidence and research history").first.click()
        expect(el.locator(".research-audit")).to_contain_text("Wrong function; held for review")
        browser.close()
