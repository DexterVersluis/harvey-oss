"""Mail-host routing evidence uses fake DNS, never a network lookup."""

import dns.resolver
import pytest
from harvey.inbox_matching import InboxMatcher


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hosts,provider,status",
    [
        (["aspmx.l.google.com."], "gmail", "known"),
        (["tenant.mail.protection.outlook.com."], "microsoft", "known"),
        (["aspmx.l.google.com.attacker.example"], "unknown", "unknown"),
        (["google.com.attacker.example"], "unknown", "unknown"),
        (
            ["aspmx.l.google.com", "tenant.mail.protection.outlook.com"],
            "unknown",
            "unknown",
        ),
        (["mx.example.net"], "unknown", "unknown"),
        ([], "unknown", "unknown"),
        (["."], "unknown", "undeliverable"),
    ],
)
async def test_dns_evidence(hosts, provider, status):
    match = await InboxMatcher(lambda _: hosts).resolve("person@custom.example")
    assert (match.provider, match.status) == (provider, status)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc,status",
    [
        (dns.resolver.NXDOMAIN(), "undeliverable"),
        (dns.resolver.NoAnswer(), "unknown"),
        (dns.resolver.NoNameservers(), "transient"),
        (TimeoutError(), "transient"),
    ],
)
async def test_dns_failures(exc, status):
    def resolver(_):
        raise exc

    assert (
        await InboxMatcher(resolver).resolve("person@custom.example")
    ).status == status


@pytest.mark.asyncio
async def test_cache_expires_and_is_per_domain():
    calls = []
    now = [0]

    def resolver(domain):
        calls.append(domain)
        return ["aspmx.l.google.com"]

    matcher = InboxMatcher(resolver, clock=lambda: now[0])
    await matcher.resolve("one@custom.example")
    await matcher.resolve("two@custom.example")
    assert calls == ["custom.example"]
    now[0] = 301
    await matcher.resolve("two@custom.example")
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hosts,provider,status",
    [
        (["example-com.o-v1.mx.microsoft."], "microsoft", "known"),
        (["EXAMPLE-COM.O-V1.MX.MICROSOFT."], "microsoft", "known"),
        (["example-com.olc.protection.outlook.com."], "microsoft", "known"),
        (
            [
                "example-com.mail.protection.outlook.com",
                "example-com.o-v1.mx.microsoft",
            ],
            "microsoft",
            "known",
        ),
        (["example-com.o-v1.mx.microsoft.attacker.test"], "unknown", "unknown"),
        (["notmx.microsoft"], "unknown", "unknown"),
        (["evilprotection.outlook.com"], "unknown", "unknown"),
        (["aspmx.l.google.com", "example-com.o-v1.mx.microsoft"], "unknown", "unknown"),
        (
            ["unrecognized.example", "example-com.o-v1.mx.microsoft"],
            "unknown",
            "unknown",
        ),
    ],
)
async def test_documented_microsoft_mx_family_and_boundary_fixtures(
    hosts, provider, status
):
    match = await InboxMatcher(lambda _: hosts).resolve("person@custom.example")
    assert (match.provider, match.status) == (provider, status)


import pytest as _pytest

from harvey.inbox_matching import mailbox_fits


@_pytest.mark.parametrize("mailbox, recipient, fits", [
    ("microsoft", "gmail", True), ("gmail", "gmail", False),
    ("gmail", "microsoft", True), ("microsoft", "microsoft", False),
    ("gmail", "unknown", True), ("microsoft", "unknown", True),
])
def test_senders_cross_providers(mailbox, recipient, fits):
    assert mailbox_fits(mailbox, recipient) is fits


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mailbox,recipient,held",
    [
        ("gmail", "gmail", True),
        ("microsoft", "microsoft", True),
        ("gmail", "microsoft", False),
        ("microsoft", "gmail", False),
        ("gmail", "unknown", False),
        ("microsoft", "", False),
    ],
)
async def test_send_time_holds_same_provider(mailbox, recipient, held):
    from harvey.mail_flow import SAME_PROVIDER_HOLD, MailboxSender

    box = {
        "id": "m1", "email": "a@x.example", "label": "A", "provider": mailbox,
        "verified": True, "enabled": True, "paused": False,
        "connection_status": "connected",
    }

    class State:
        async def get_mailbox(self, _):
            return box

    class Provider:
        def is_configured(self):
            return True

    class Boxes:
        async def provider(self, _):
            return Provider()

    sender = MailboxSender()
    sender.state, sender.mailboxes = State(), Boxes()
    item = {"mailbox_id": "m1", "from_email": "a@x.example", "sender_name": "A",
            "match_provider": recipient}
    _, _, reason = await sender._mailbox_for_send(item)
    assert (reason == SAME_PROVIDER_HOLD) is held
    assert held or reason == ""
