"""MM-01/02/09/11/13 browser acceptance against real isolated local APIs.

Run: RUN_MAILBOX_BROWSER_TESTS=1 .venv/bin/python -m pytest
     tests/test_shared_mailboxes_browser.py -q

The two parameterized runs are independent acceptance runs with fresh backend
state, not retries. External OAuth and provider identity are fakes; real account
acceptance is deliberately outside this fixture's claim.
"""
import asyncio
import json
import os
from pathlib import Path
import socket
import threading
import time
from urllib.parse import urlparse

import pytest
import uvicorn

import harvey.dashboard as dash
from harvey.models.conversation import Conversation, Message
from harvey.models.prospect import Prospect
from tests.mailbox_dashboard_fixture import (  # noqa: F401
    isolated_dashboard, confirm_fake_inbox_read, run_fixture_async,
)

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_MAILBOX_BROWSER_TESTS") != "1",
    reason="Opt-in isolated browser acceptance; no external providers are used",
)


@pytest.fixture
def mailbox_server(isolated_dashboard):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(dash.app, host="127.0.0.1", port=port,
                                           log_level="error", access_log=False))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "Isolated local dashboard did not start"
    yield {**isolated_dashboard, "origin": f"http://127.0.0.1:{port}"}
    server.should_exit = True
    thread.join(timeout=10)
    sock.close()
    assert not thread.is_alive(), "Isolated server must stop before fixture cleanup"


async def _seed_exchange(state, accounts):
    for i, account in enumerate(accounts[:2]):
        prospect = Prospect(first_name="Example" + str(i), last_name="Person",
                            email=f"recipient-{i}@example.test", email_status="verified",
                            company="Fictional Studio", status="replied")
        pid = await state.add_prospect(prospect)
        await state.add_outbox_item(
            prospect_id=pid, campaign_id="fake-campaign-" + str(i),
            to_email=prospect.email, subject="A fictional draft " + str(i),
            body="A fictional email for local browser acceptance.", send_at="2099-01-01T09:00:00",
            provider="gmail", mailbox_id=account["id"], from_email=account["email"],
            sender_name=account["display_name"], match_status="known", match_provider="gmail",
            match_reason="Recipient domain uses Google mail records (fixture DNS).",
        )
        await state.add_conversation(Conversation(
            id="fixture-conversation-" + str(i), prospect_id=pid,
            campaign_id="fake-campaign-" + str(i), mailbox_id=account["id"],
            thread=[Message(sender="prospect", content="A fictional reply.")],
        ))
    pending = await state.add_prospect(Prospect(
        first_name="Pending", last_name="Example", email="pending@example.test", email_status="verified"))
    await state.add_outbox_item(prospect_id=pending, campaign_id="unassigned-campaign",
        to_email="pending@example.test", subject="Waiting to assign a sender",
        body="This fixture draft cannot be approved before a sender is visible.",
        send_at="2099-01-01T09:00:00")


@pytest.mark.parametrize("acceptance_run", [1, 2])
def test_shared_mailboxes_browser_persistence_and_actions(mailbox_server, acceptance_run):
    from playwright.sync_api import expect, sync_playwright

    fixture = mailbox_server
    artifact_dir = fixture["root"] / "browser-evidence"
    artifact_dir.mkdir(mode=0o700)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 1100})
        context.tracing.start(screenshots=True, snapshots=True)
        external = []

        def local_only(route):
            if urlparse(route.request.url).netloc != urlparse(fixture["origin"]).netloc:
                external.append(route.request.url.split("?")[0])
                route.abort()
            else:
                route.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            # The guard refuses a tokenless API request; only this temporary
            # dashboard token unlocks the browser, through the real auth.js flow.
            assert page.request.get(fixture["origin"] + "/api/mailboxes").status == 401
            page.goto(fixture["origin"] + "/#token=" + fixture["token"])
            expect(page.locator("#lock-screen")).not_to_be_visible()
            page.get_by_role("button", name="Settings", exact=True).click()
            expect(page.locator("#mailboxes-list")).to_contain_text("Add your sending mailboxes")
            expect(page.locator(".mailbox-routing")).to_contain_text("All active senders, every campaign")

            definitions = [
                ("Gmail one", "gmail", "gmail-one@example.test"),
                ("Gmail two", "gmail", "gmail-two@example.test"),
                ("Outlook one", "microsoft", "outlook-one@example.test"),
                ("Outlook two", "microsoft", "outlook-two@example.test"),
            ]
            for i, (label, provider, address) in enumerate(definitions):
                page.get_by_role("button", name="Add mailbox", exact=True).click()
                page.locator("#mailbox-label").fill(label)
                page.locator("#mailbox-provider").select_option(provider)
                page.locator("#mailbox-email").fill(address)
                page.locator("#mailbox-display_name").fill("Example Sender " + str(i + 1))
                page.locator("#mailbox-signature").fill("Example Sender\nFictional Company")
                page.locator("#mailbox-max_daily_sends").fill("12")
                page.get_by_role("button", name="Save mailbox", exact=True).click()
                expect(page.locator("#mailbox-form")).to_be_hidden()
                expect(page.locator("#mailboxes-list tr[data-mailbox-id]")).to_have_count(i + 1)

            # Reload proves the four rows were stored by the actual API, not
            # merely appended to browser memory.
            page.reload()
            page.get_by_role("button", name="Settings", exact=True).click()
            expect(page.locator("#mailboxes-list tr[data-mailbox-id]")).to_have_count(4)
            rows = page.locator("#mailboxes-list tr[data-mailbox-id]")
            for i in range(4):
                row = rows.nth(i)
                row.get_by_role("button", name="Connect", exact=True).click()
                if i == 1:
                    expect(row).to_contain_text("Connection failed")
                    row.get_by_role("button", name="Connect", exact=True).click()
                expect(row).to_contain_text("Active in every campaign")

            response = page.request.get(fixture["origin"] + "/api/mailboxes", headers={
                "Authorization": "Bearer " + fixture["token"],
            })
            accounts = response.json()["mailboxes"]
            assert len(accounts) == 4 and all(m["verified"] for m in accounts)
            assert "fixture-only-secret" not in response.text()
            assert len(run_fixture_async(fixture["state"].list_mailboxes())) == 4

            rows.nth(0).get_by_role("button", name="Pause", exact=True).click()
            expect(rows.nth(0)).to_contain_text("Sending paused")
            assert run_fixture_async(fixture["state"].get_mailbox(accounts[0]["id"]))["paused"] is True
            rows.nth(0).get_by_role("button", name="Resume", exact=True).click()
            expect(rows.nth(0)).to_contain_text("Active in every campaign")
            rows.nth(0).get_by_role("button", name="Edit", exact=True).click()
            expect(page.locator("#mailbox-email")).to_have_attribute("readonly", "")
            page.locator("#mailbox-label").fill("Gmail primary")
            page.get_by_role("button", name="Save mailbox", exact=True).click()
            expect(rows.nth(0)).to_contain_text("Gmail primary")

            run_fixture_async(_seed_exchange(fixture["state"], accounts))
            page.get_by_role("button", name="Outbox", exact=True).click()
            expect(page.locator("#outbox-desk")).to_contain_text("gmail-one@example.test")
            expect(page.locator("#outbox-desk")).to_contain_text("Google inbox match")
            expect(page.locator("#outbox-desk")).to_contain_text("fixture DNS")
            page.locator("#outbox-mailbox").select_option(accounts[1]["id"])
            expect(page.locator("#outbox-desk")).to_contain_text("gmail-two@example.test")
            expect(page.locator("#outbox-desk")).not_to_contain_text("gmail-one@example.test")
            page.locator("#outbox-mailbox").select_option("")
            page.locator(".desk-list").get_by_text("Waiting to assign a sender", exact=True).click()
            expect(page.locator("#outbox-desk")).to_contain_text("Waiting for sender assignment")
            expect(page.get_by_role("button", name="Approve A", exact=True)).to_be_disabled()
            page.keyboard.press("a")
            unassigned = run_fixture_async(fixture["state"].get_outbox(status="pending_review"))
            assert any(m["subject"] == "Waiting to assign a sender" for m in unassigned)
            page.get_by_role("button", name="Conversations", exact=True).click()
            expect(page.locator(".convo-card")).to_have_count(2)
            page.locator("#conversation-mailbox").select_option(accounts[0]["id"])
            expect(page.locator(".convo-card")).to_have_count(1)
            expect(page.locator(".convo-card")).to_contain_text("gmail-one@example.test")

            page.get_by_role("button", name="Settings", exact=True).click()
            rows.nth(0).get_by_role("button", name="Reconnect", exact=True).click()
            expect(rows.nth(0)).to_contain_text("Active in every campaign")
            # Fake inbound read is an explicit fixture precondition: the real
            # service refuses disconnecting an inbox it has never read.
            confirm_fake_inbox_read(fixture["state"], accounts[3]["id"])
            rows.nth(3).get_by_role("button", name="Disconnect", exact=True).click()
            page.locator("#mailbox-disposition").select_option("cancel")
            page.get_by_role("button", name="Confirm disconnect", exact=True).click()
            expect(rows.nth(3)).to_contain_text("Not in sender pool")
            saved = run_fixture_async(fixture["state"].get_mailbox(accounts[3]["id"]))
            assert saved["enabled"] is False
            page.reload()
            page.get_by_role("button", name="Settings", exact=True).click()
            expect(rows.nth(0)).to_contain_text("Gmail primary")
            expect(rows.nth(3)).to_contain_text("Not in sender pool")
            page.screenshot(path=str(artifact_dir / "mailboxes-desktop.png"), full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            page.screenshot(path=str(artifact_dir / "mailboxes-mobile.png"), full_page=True)
            assert not external, "Browser must make no external requests"
            assert not errors, "Browser JavaScript errors: " + "; ".join(errors)
            (artifact_dir / "receipt.json").write_text(json.dumps({
                "acceptance_run": acceptance_run, "accounts": 4,
                "external_requests": len(external), "javascript_errors": len(errors),
                "scope": "real isolated local state/API/guard; fake external OAuth and identities",
            }, indent=2))
        except BaseException:
            page.screenshot(path=str(artifact_dir / "first-failure.png"), full_page=True)
            raise
        finally:
            context.tracing.stop(path=str(artifact_dir / "trace.zip"))
            context.close()
            browser.close()
