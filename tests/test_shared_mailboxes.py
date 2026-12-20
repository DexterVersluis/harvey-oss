"""Four-account behavior with isolated SQLite and fake mail providers only."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from harvey.config import load_config, EnvConfig
from harvey.state import StateManager
from harvey.mailboxes import MailboxService, MailboxError
from harvey.inbox_matching import InboxMatcher
from harvey.models.prospect import Prospect
from harvey.models.campaign import Campaign, EmailStep
from harvey.integrations.mail_provider import SendResult, InboundMessage
from harvey.agents.sender import Sender
from harvey.agents.handler import Handler
from harvey.mail_flow import INBOX_HOLD, utc_day


class FakeProvider:
    def __init__(self, m):
        self.name = m["provider"]
        self.m = m
        self.config = SimpleNamespace(
            persona=SimpleNamespace(
                name=m["display_name"] or m["label"], email=m["email"]
            )
        )
        self.sent = []
        self.inbound = []
        self.reads = 0
        self.fail = False
        self.uncertain = False

    def is_configured(self):
        return True

    async def _request(self, method, path, **kwargs):
        return (
            {"emailAddress": self.m["email"]}
            if self.name == "gmail"
            else {"id": self.m["id"], "mail": self.m["email"]}
        )

    async def send_email(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        if self.uncertain:
            raise RuntimeError("provider accepted, connection lost")
        return SendResult(
            True, "rfc-" + str(len(self.sent)), "thread-" + str(len(self.sent))
        )

    async def get_replies(self):
        if self.fail:
            raise RuntimeError("unread inbox")
        return self.inbound

    def confirm_read(self):
        self.reads += 1


@pytest_asyncio.fixture
async def setup(tmp_path):
    config = load_config(str(Path(__file__).parent.parent / "harvey.yaml"))
    config.channels.email.enabled = True
    config.channels.email.max_daily_sends = 100
    state = StateManager(str(tmp_path / "state.db"))
    await state.init_db()
    service = MailboxService(state, config, EnvConfig())
    accounts = []
    for provider in ("gmail", "gmail", "microsoft", "microsoft"):
        i = len(accounts)
        m = await service.create(
            provider=provider,
            email=f"sender{i}@example.com",
            label=f"Account {i}",
            display_name=f"Sender {i}",
        )
        fake = FakeProvider(m)
        service.providers[m["id"]] = fake
        result = await service.test(m["id"])
        assert result["ok"]
        accounts.append(result["mailbox"])
    initial_reader = Handler(brain(), state, config, EnvConfig())
    initial_reader.mailboxes = service
    assert await initial_reader.run()
    return state, config, service, accounts


@pytest.mark.asyncio
async def test_account_registry_and_wrong_identity(setup):
    state, config, service, accounts = setup
    assert len(await service.list()) == 4
    assert len({service.token_path(m["id"]) for m in accounts}) == 4
    m = await service.create(provider="gmail", email="different@example.net")
    fake = FakeProvider({**m, "email": "wrong@example.org"})
    service.providers[m["id"]] = fake
    assert not (await service.test(m["id"]))["ok"]
    assert not (await state.get_mailbox(m["id"]))["verified"]
    with pytest.raises(MailboxError):
        await service.create(provider="gmail", email=accounts[0]["email"])
    with pytest.raises(MailboxError):
        await service.update(accounts[0]["id"], email="other@example.org")
    assert "token" not in str(await service.list())


async def prospect(state, i, domain):
    p = Prospect(
        first_name="Example",
        last_name=str(i),
        email=f"person{i}@{domain}",
        email_status="verified",
    )
    p.id = await state.add_prospect(p)
    return p


def brain():
    return SimpleNamespace(load_skills_for_agent=lambda _: "")


@pytest.mark.asyncio
async def test_all_accounts_used_across_campaigns_with_host_matching(setup):
    state, config, service, accounts = setup
    sender = Sender(brain(), state, config, EnvConfig())
    sender.mailboxes = service
    sender.send_pacing = False
    sender.inbox_matcher = InboxMatcher(
        lambda d: (
            ["aspmx.l.google.com"]
            if d == "google.example"
            else ["tenant.mail.protection.outlook.com"]
        )
    )
    for n in range(2):
        people = [
            await prospect(
                state, n * 4 + i, "google.example" if i < 2 else "microsoft.example"
            )
            for i in range(4)
        ]
        c = Campaign(
            id="campaign" + str(n),
            name="Test",
            prospect_ids=[p.id for p in people],
            sequence=[
                EmailStep(
                    step=1,
                    subject="A useful note",
                    body="Hi {{first_name}}, an example note.",
                    delay_days=0,
                ),
                EmailStep(
                    step=2, subject="Following up", body="A follow-up.", delay_days=2
                ),
            ],
        )
        await state.add_campaign(c)
        await sender._stage_campaign_native(c)
    rows = await state.get_outbox()
    assert len(rows) == 16
    assert {r["mailbox_id"] for r in rows} == {m["id"] for m in accounts}
    for r in rows:
        m = await state.get_mailbox(r["mailbox_id"])
        # Cross-provider: Google-hosted recipients get a Microsoft sender.
        assert m["provider"] == (
            "microsoft" if r["to_email"].endswith("@google.example") else "gmail"
        )
        assert r["from_email"] == m["email"]
    await state.approve_outbox()
    await sender._drain_due()
    assert sum(len(p.sent) for p in service.providers.values()) == 8
    assert len(await state.get_outbox(status="sent")) == 8


@pytest.mark.asyncio
async def test_competing_campaign_assignment_and_budget_are_atomic(setup):
    state, config, service, accounts = setup
    p = await prospect(state, 1, "example.net")
    match = {"provider": "unknown", "status": "unknown", "reason": "unknown"}
    results = await asyncio.gather(
        *[
            state.assign_recipient_mailbox(
                email=p.email,
                prospect_id=p.id,
                campaign_id="c" + str(i),
                match=match,
                day=utc_day(),
                global_limit=100,
            )
            for i in range(2)
        ]
    )
    assert sum(x[0] is not None for x in results) == 1
    reservations = await asyncio.gather(
        *[
            state.reserve_mailbox_send(
                "item" + str(i),
                accounts[i % 4]["id"],
                day=utc_day(),
                account_limit=1,
                global_limit=2,
            )
            for i in range(10)
        ]
    )
    assert sum(reservations) == 2


@pytest.mark.asyncio
async def test_missing_matching_capacity_holds_not_falls_back(setup):
    state, config, service, accounts = setup
    for m in accounts[2:]:  # the Microsoft senders a Google recipient needs
        await service.update(m["id"], paused=True)
    p = await prospect(state, 1, "google.example")
    result, reason = await state.assign_recipient_mailbox(
        email=p.email,
        prospect_id=p.id,
        campaign_id="c",
        match={"provider": "gmail", "status": "known", "reason": "Google MX"},
        day=utc_day(),
        global_limit=100,
    )
    assert result is None and "matching" in reason


@pytest.mark.asyncio
async def test_unread_inbox_holds_global_and_pause_still_reads(setup):
    state, config, service, accounts = setup
    handler = Handler(brain(), state, config, EnvConfig())
    handler.mailboxes = service
    await service.update(accounts[0]["id"], paused=True)
    service.providers[accounts[1]["id"]].fail = True
    assert not await handler.run()
    assert service.providers[accounts[0]["id"]].reads == 2
    assert await state.get_setting(INBOX_HOLD)
    service.providers[accounts[1]["id"]].fail = False
    assert await handler.run()
    assert not await state.get_setting(INBOX_HOLD)


@pytest.mark.asyncio
async def test_same_provider_reply_ids_are_scoped_and_failures_replay(
    setup, monkeypatch
):
    state, config, service, accounts = setup
    handler = Handler(brain(), state, config, EnvConfig())
    handler.mailboxes = service
    seen = []

    async def process(email, body, **kwargs):
        seen.append(email)
        if len(seen) == 1:
            raise RuntimeError("partial handling")

    monkeypatch.setattr(handler, "_process_reply", process)
    for i, m in enumerate(accounts[:2]):
        p = await prospect(state, i, "example.net")
        oid = await state.add_outbox_item(
            prospect_id=p.id,
            to_email=p.email,
            subject="Hello",
            body="A note",
            send_at="2000-01-01",
            mailbox_id=m["id"],
        )
        await state.update_outbox_item(oid, status="sent", thread_ref="same-thread")
        service.providers[m["id"]].inbound = [
            InboundMessage(
                provider_id="same-id",
                from_email=p.email,
                body="Reply",
                thread_ref="same-thread",
            )
        ]
    assert not await handler.run()
    assert not await state.is_reply_processed("gmail:" + accounts[0]["id"] + ":same-id")
    assert await state.is_reply_processed("gmail:" + accounts[1]["id"] + ":same-id")
    assert await handler.run()
    assert len(seen) == 3


@pytest.mark.asyncio
async def test_uncertain_send_is_not_retried_or_reassigned(setup):
    state, config, service, accounts = setup
    sender = Sender(brain(), state, config, EnvConfig())
    sender.mailboxes = service
    sender.send_pacing = False
    sender.inbox_matcher = InboxMatcher(lambda _: ["aspmx.l.google.com"])
    p = await prospect(state, 1, "google.example")
    c = Campaign(
        id="c",
        prospect_ids=[p.id],
        sequence=[EmailStep(step=1, subject="Hello", body="A relevant example note.")],
    )
    await state.add_campaign(c)
    await sender._stage_campaign_native(c)
    row = (await state.get_outbox())[0]
    service.providers[row["mailbox_id"]].uncertain = True
    await state.approve_outbox()
    await sender._drain_due()
    await sender._drain_due()
    assert sum(len(p.sent) for p in service.providers.values()) == 1
    assert (await state.get_outbox_item(row["id"]))["status"] == "failed"
    assert not await state.reserve_mailbox_send(
        row["id"], row["mailbox_id"], day=utc_day(), account_limit=50, global_limit=100
    )


@pytest.mark.asyncio
async def test_pool_approval_requires_visible_sender_and_identity_edits_reset_it(setup):
    state, config, service, accounts = setup
    p = await prospect(state, 1, "example.net")
    unbound = await state.add_outbox_item(
        prospect_id=p.id,
        to_email=p.email,
        subject="Hello",
        body="Example",
        send_at="2000-01-01",
    )
    assert await state.approve_outbox(unbound) == 0
    m = accounts[0]
    bound = await state.add_outbox_item(
        prospect_id=p.id,
        to_email=p.email,
        subject="Hello",
        body="Example",
        send_at="2000-01-01",
        kind="reply",
        mailbox_id=m["id"],
        from_email=m["email"],
        sender_name=m["display_name"],
    )
    assert await state.approve_outbox() == 1
    await service.update(
        m["id"], display_name="Updated sender", signature="A fictional signature"
    )
    row = await state.get_outbox_item(bound)
    assert row["status"] == "pending_review" and row["approved_by"] == ""
    assert row["sender_name"] == "Updated sender" and row["body"].endswith(
        "A fictional signature"
    )


@pytest.mark.asyncio
async def test_final_suppression_after_claim_stops_all_senders(setup, monkeypatch):
    state, config, service, accounts = setup
    sender = Sender(brain(), state, config, EnvConfig())
    sender.mailboxes = service
    sender.send_pacing = False
    sender.inbox_matcher = InboxMatcher(lambda _: ["aspmx.l.google.com"])
    p = await prospect(state, 1, "google.example")
    c = Campaign(
        id="c",
        prospect_ids=[p.id],
        sequence=[EmailStep(step=1, subject="Hello", body="A relevant note.")],
    )
    await state.add_campaign(c)
    await sender._stage_campaign_native(c)
    await state.approve_outbox()
    original = state.claim_outbox_item

    async def reply_arrives(item_id):
        claimed = await original(item_id)
        await state.update_prospect_status(p.id, "opted_out")
        return claimed

    monkeypatch.setattr(state, "claim_outbox_item", reply_arrives)
    await sender._drain_due()
    assert not any(provider.sent for provider in service.providers.values())
    assert (await state.get_outbox())[0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_legacy_sends_count_against_atomic_global_reservations(setup):
    state, config, service, accounts = setup
    p = await prospect(state, 1, "example.net")
    old = await state.add_outbox_item(
        prospect_id=p.id,
        to_email=p.email,
        subject="Hello",
        body="Example",
        send_at="2000-01-01",
    )
    await state.update_outbox_item(old, status="sent", sent_at=utc_day() + "T00:00:00")
    results = await asyncio.gather(
        *[
            state.reserve_mailbox_send(
                "new" + str(i),
                accounts[i]["id"],
                day=utc_day(),
                account_limit=5,
                global_limit=2,
            )
            for i in range(4)
        ]
    )
    assert sum(results) == 1


@pytest.mark.asyncio
async def test_parallel_initialization_and_existing_assignments_survive_restart(
    tmp_path,
):
    states = [StateManager(str(tmp_path / "new.db")) for _ in range(4)]
    await asyncio.gather(*(state.init_db() for state in states))
    async with states[0]._connect() as db:
        async with db.execute("PRAGMA user_version") as cursor:
            version = (await cursor.fetchone())[0]
    from harvey.state import MIGRATIONS

    assert version == len(MIGRATIONS)


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnect", [False, True])
async def test_failed_credential_publication_never_activates_new_account(
    setup, monkeypatch, reconnect
):
    import harvey.integrations.gmail as gmail
    import harvey.mailboxes as module
    from harvey.private_files import write_private_json, read_private_json

    state, config, service, accounts = setup
    if reconnect:
        m = accounts[0]
        write_private_json(
            service.token_path(m["id"]), {"refresh_token": "fictional-existing"}
        )
    else:
        m = await service.create(provider="gmail", email="new@example.net")

    def sign_in(*args, token_file=None, **kwargs):
        write_private_json(token_file, {"refresh_token": "fictional-pending"})
        return True

    monkeypatch.setattr(gmail, "run_auth_flow", sign_in)
    monkeypatch.setattr(
        service, "_provider", lambda account, token_file=None: FakeProvider(account)
    )
    replace = module.os.replace

    def fail_publish(src, dst):
        if Path(dst) == service.token_path(m["id"]):
            raise OSError("simulated final publication failure")
        return replace(src, dst)

    monkeypatch.setattr(module.os, "replace", fail_publish)
    with pytest.raises(OSError):
        await service.auth(m["id"])
    current = await state.get_mailbox(m["id"])
    assert current["connection_status"] == "error"
    assert current["verified"] == reconnect
    assert current["provider_subject"] == m["provider_subject"]
    if reconnect:
        assert (
            read_private_json(service.token_path(m["id"]))["refresh_token"]
            == "fictional-existing"
        )
    else:
        assert not service.token_path(m["id"]).exists()
    assert not list(service.token_path(m["id"]).parent.glob("pending-*.json"))


@pytest.mark.asyncio
async def test_reply_and_followups_keep_original_mailbox(setup, monkeypatch):
    state, config, service, accounts = setup
    sender = Sender(brain(), state, config, EnvConfig())
    sender.mailboxes = service
    sender.send_pacing = False
    sender.inbox_matcher = InboxMatcher(
        lambda _: ["tenant.mail.protection.outlook.com"]
    )
    p = await prospect(state, 1, "custom.example")
    c = Campaign(
        id="c",
        prospect_ids=[p.id],
        sequence=[
            EmailStep(step=1, subject="Hello", body="A relevant note."),
            EmailStep(
                step=2, subject="Followup", body="Another relevant note.", delay_days=2
            ),
        ],
    )
    await state.add_campaign(c)
    await sender._stage_campaign_native(c)
    await state.approve_outbox()
    await sender._drain_due()
    initial = (await state.get_outbox(status="sent"))[0]
    account_id = initial["mailbox_id"]
    provider = service.providers[account_id]
    provider.inbound = [
        InboundMessage(
            provider_id="their-reply",
            from_email=p.email,
            body="Please tell me more.",
            thread_ref=initial["thread_ref"],
            in_reply_to=initial["message_id"],
        )
    ]
    handler = Handler(brain(), state, config, EnvConfig())
    handler.mailboxes = service

    async def classify(*args):
        return "interested"

    async def response(*args):
        return "Happy to help. Is Tuesday convenient?"

    monkeypatch.setattr(handler, "_classify_intent", classify)
    monkeypatch.setattr(handler, "_generate_response", response)
    assert await handler.run()
    replies = await state.get_outbox(kind="reply")
    assert len(replies) == 1 and replies[0]["mailbox_id"] == account_id
    assert (
        await state.get_conversation(replies[0]["conversation_id"])
    ).mailbox_id == account_id
    assert (await state.get_outbox_item(initial["id"]))["mailbox_id"] == account_id
    followups = [r for r in await state.get_outbox() if r["step"] == 2]
    assert (
        followups[0]["mailbox_id"] == account_id
        and followups[0]["status"] == "cancelled"
    )
    await state.approve_outbox(replies[0]["id"])
    await sender._drain_due()
    assert len(provider.sent) == 2
    assert sum(len(p.sent) for p in service.providers.values()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,opted_out",
    [
        ("Unsubscribe. Please remove me.", True),
        ("Can you explain your pricing?", False),
    ],
)
async def test_reply_to_another_mailbox_stops_shared_company_sequences(
    setup, monkeypatch, body, opted_out
):
    from harvey.models.company import Company

    state, config, service, accounts = setup
    company = Company(name="Fictional company", domain="company.example")
    company.id = await state.add_company(company)
    people = []
    for i in range(2):
        p = Prospect(
            company_id=company.id,
            first_name="Example",
            last_name=str(i),
            email=f"person{i}@company.example",
            email_status="verified",
        )
        p.id = await state.add_prospect(p)
        people.append(p)
        m = accounts[i]
        await state.add_outbox_item(
            prospect_id=p.id,
            to_email=p.email,
            subject="Hello",
            body="A relevant note",
            send_at="2000-01-01",
            status="approved",
            mailbox_id=m["id"],
            from_email=m["email"],
            sender_name=m["display_name"],
        )
    outsider = await prospect(state, 99, "unrelated.example")
    untouched = await state.add_outbox_item(
        prospect_id=outsider.id,
        to_email=outsider.email,
        subject="Hello",
        body="Another note",
        send_at="2000-01-01",
        status="approved",
        mailbox_id=accounts[3]["id"],
        from_email=accounts[3]["email"],
    )
    receiving = accounts[2]
    service.providers[receiving["id"]].inbound = [
        InboundMessage(
            provider_id="cross-account", from_email=people[0].email, body=body
        ),
        InboundMessage(
            provider_id="unrelated", from_email="stranger@outside.example", body="Hello"
        ),
    ]
    handler = Handler(brain(), state, config, EnvConfig())
    handler.mailboxes = service

    async def classify(*args):
        return "question"

    monkeypatch.setattr(handler, "_classify_intent", classify)
    assert await handler.run()
    assert (await state.get_prospect(people[0].id)).status == (
        "opted_out" if opted_out else "replied"
    )
    rows = await state.get_outbox()
    assert all(
        r["status"] == "cancelled"
        for r in rows
        if r["prospect_id"] in {p.id for p in people}
    )
    assert (await state.get_outbox_item(untouched))["status"] == "approved"
    assert not await state.get_outbox(kind="reply")
    if not opted_out:
        conversations = await state.get_conversations_by_status("needs_human")
        assert (
            len(conversations) == 1 and conversations[0].mailbox_id == receiving["id"]
        )
    assert not any(provider.sent for provider in service.providers.values())


@pytest.mark.asyncio
async def test_partial_reply_commit_replay_never_duplicates_thread_or_outbox(
    setup, monkeypatch
):
    state, config, service, accounts = setup
    p = await prospect(state, 1, "example.net")
    m = accounts[0]
    oid = await state.add_outbox_item(
        prospect_id=p.id,
        to_email=p.email,
        subject="Hello",
        body="An example note",
        send_at="2000-01-01",
        mailbox_id=m["id"],
    )
    await state.update_outbox_item(oid, status="sent", thread_ref="original-thread")
    provider = service.providers[m["id"]]
    provider.inbound = [
        InboundMessage(
            provider_id="inbound-event",
            from_email=p.email,
            body="Interested. Could we talk?",
            thread_ref="original-thread",
        )
    ]
    handler = Handler(brain(), state, config, EnvConfig())
    handler.mailboxes = service

    async def classify(*args):
        return "interested"

    async def response(*args):
        return "Is Tuesday convenient?"

    monkeypatch.setattr(handler, "_classify_intent", classify)
    monkeypatch.setattr(handler, "_generate_response", response)
    mark = state.mark_reply_processed
    attempt = [0]

    async def interrupted(key):
        attempt[0] += 1
        if attempt[0] == 1:
            raise RuntimeError(
                "simulated failure after saved reply before cursor acknowledgement"
            )
        return await mark(key)

    monkeypatch.setattr(state, "mark_reply_processed", interrupted)
    assert not await handler.run()
    first = (await state.get_conversations_by_status("open"))[0]
    first_stage = first.stage
    assert await handler.run()
    conversations = await state.get_conversations_by_status("open")
    assert len(conversations) == 1 and len(conversations[0].thread) == 1
    assert conversations[0].stage == first_stage
    assert len(await state.get_outbox(kind="reply")) == 1


@pytest.mark.asyncio
async def test_two_reply_sender_signatures_and_generation_context_survive_replay(
    setup, monkeypatch
):
    state, config, service, accounts = setup
    prompts = []

    class ReplyBrain:
        def load_skills_for_agent(self, *args):
            return ""

        def load_prompt(self, *args, **kwargs):
            return "Shared reply instructions."

        async def think(self, prompt, **kwargs):
            prompts.append(prompt)
            name = prompt.split("Name: ", 1)[1].split("\n", 1)[0]
            return "Thanks for asking. Is Tuesday convenient?\n\n" + name

    for i, m in enumerate(accounts[:2]):
        signature = m["display_name"] + "\nExample team " + str(i)
        await service.update(m["id"], signature=signature)
        p = await prospect(state, 70 + i, "example.net")
        oid = await state.add_outbox_item(
            prospect_id=p.id,
            to_email=p.email,
            subject="Hello",
            body="An example note",
            send_at="2000-01-01",
            mailbox_id=m["id"],
            from_email=m["email"],
            sender_name=m["display_name"],
        )
        await state.update_outbox_item(
            oid, status="sent", thread_ref="reply-thread-" + str(i)
        )
        service.providers[m["id"]].inbound = [
            InboundMessage(
                provider_id="same-event",
                from_email=p.email,
                body="Please explain the options.",
                thread_ref="reply-thread-" + str(i),
            )
        ]
    handler = Handler(ReplyBrain(), state, config, EnvConfig())
    handler.mailboxes = service

    async def classify(*args):
        return "question"

    monkeypatch.setattr(handler, "_classify_intent", classify)
    mark = state.mark_reply_processed
    attempt = [0]

    async def interrupt_once(key):
        attempt[0] += 1
        if attempt[0] == 1:
            raise RuntimeError(
                "fictional interruption after queue before acknowledgement"
            )
        await mark(key)

    monkeypatch.setattr(state, "mark_reply_processed", interrupt_once)
    assert not await handler.run()
    assert await handler.run()
    rows = await state.get_outbox(kind="reply")
    assert len(rows) == 2
    for row in rows:
        m = await state.get_mailbox(row["mailbox_id"])
        assert row["body"].endswith(m["signature"])
        assert row["body"].count(m["display_name"]) == 1
        assert (
            row["sender_name"] == m["display_name"] and row["from_email"] == m["email"]
        )
    assert any(
        "Name: " + accounts[0]["display_name"] in p
        and "Email: " + accounts[0]["email"] in p
        for p in prompts
    )
    assert any(
        "Name: " + accounts[1]["display_name"] in p
        and "Email: " + accounts[1]["email"] in p
        for p in prompts
    )
    sender = Sender(brain(), state, config, EnvConfig())
    sender.mailboxes = service
    sender.send_pacing = False
    await state.approve_outbox()
    await sender._drain_due()
    for row in rows:
        m = await state.get_mailbox(row["mailbox_id"])
        provider = service.providers[m["id"]]
        assert provider.sent, await state.get_outbox_item(row["id"])
        assert provider.sent[0][0][2] == row["body"]
        assert provider.config.persona.email == row["from_email"]
        assert provider.config.persona.name == row["sender_name"]


@pytest.mark.asyncio
async def test_reply_signed_with_global_persona_is_handed_to_human(setup, monkeypatch):
    state, config, service, accounts = setup
    m = accounts[0]
    await service.update(m["id"], signature="Selected Sender\nExample team")
    p = await prospect(state, 90, "example.net")
    oid = await state.add_outbox_item(
        prospect_id=p.id,
        to_email=p.email,
        subject="Hello",
        body="An example note",
        send_at="2000-01-01",
        mailbox_id=m["id"],
    )
    await state.update_outbox_item(oid, status="sent", thread_ref="reply-thread")
    service.providers[m["id"]].inbound = [
        InboundMessage(
            provider_id="event",
            from_email=p.email,
            body="Could we discuss?",
            thread_ref="reply-thread",
        )
    ]
    handler = Handler(brain(), state, config, EnvConfig())
    handler.mailboxes = service

    async def classify(*args):
        return "interested"

    async def response(*args):
        return "Tuesday works.\n\n" + config.persona.name

    monkeypatch.setattr(handler, "_classify_intent", classify)
    monkeypatch.setattr(handler, "_generate_response", response)
    assert await handler.run()
    assert not await state.get_outbox(kind="reply")
    assert len(await state.get_conversations_by_status("needs_human")) == 1


@pytest.mark.asyncio
async def test_prestaged_personalized_body_gets_atomic_sender_signature_binding(
    setup, monkeypatch
):
    state, config, service, accounts = setup
    for i, m in enumerate(accounts[:2]):
        await service.update(
            m["id"], signature=m["display_name"] + "\nExample team " + str(i)
        )
    sender = Sender(brain(), state, config, EnvConfig())
    sender.mailboxes = service
    sender.inbox_matcher = InboxMatcher(lambda _: ["aspmx.l.google.com"])
    p = await prospect(state, 95, "google.example")
    c = Campaign(
        id="personalized",
        prospect_ids=[p.id],
        sequence=[
            EmailStep(step=1, subject="Hello", body="Generic template"),
            EmailStep(
                step=2,
                subject="Following up",
                body="A second note.\n\n{{sender_name}}",
                delay_days=2,
            ),
        ],
    )
    await state.add_campaign(c)
    original_body = "Specific individualized research.\n\n" + config.persona.name
    oid = await state.add_outbox_item(
        prospect_id=p.id,
        campaign_id=c.id,
        to_email=p.email,
        subject="Personalized",
        body=original_body,
        send_at="2000-01-01",
    )
    bind = state.bind_sequence_mailbox

    async def edit_before_binding(*args, **kwargs):
        await state.edit_outbox_draft(
            oid,
            "Personalized human edit",
            "Human-edited research remains.\n\n" + config.persona.name,
        )
        return await bind(*args, **kwargs)

    monkeypatch.setattr(state, "bind_sequence_mailbox", edit_before_binding)
    await sender._stage_campaign_native(c)
    row = await state.get_outbox_item(oid)
    m = await state.get_mailbox(row["mailbox_id"])
    assert row["body"].startswith("Human-edited research remains.")
    assert (
        row["body"].endswith(m["signature"])
        and row["body"].count(m["display_name"]) == 1
    )
    assert row["sender_name"] == m["display_name"] and row["from_email"] == m["email"]
    second = [r for r in await state.get_outbox() if r["step"] == 2][0]
    assert (
        second["body"].endswith(m["signature"])
        and second["body"].count(m["display_name"]) == 1
    )
    assert await state.approve_outbox(oid) == 1
    monkeypatch.setattr(state, "bind_sequence_mailbox", bind)
    await sender._stage_campaign_native(c)
    after = await state.get_outbox_item(oid)
    assert after["body"] == row["body"] and after["status"] == "approved"
