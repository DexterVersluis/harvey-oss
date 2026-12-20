"""Recipient mail-host evidence. This is routing, never email verification."""

import asyncio
import time
from dataclasses import asdict, dataclass
from email.utils import parseaddr

import dns.exception
import dns.resolver


@dataclass(frozen=True)
class HostMatch:
    provider: str
    status: str
    reason: str
    evidence: tuple[str, ...] = ()
    expires_at: float = 0

    def as_dict(self):
        return asdict(self)


# Which sender mailbox may write to a recipient on a known mail host.
# Cross-provider (23 Nov 2026): an inbox placement test showed each of our
# mailboxes landing in spam at recipients on its own provider (Gmail-sent
# mail in Google spam, Microsoft-sent mail in Microsoft spam) and in the
# business inbox at the other one. So Google-hosted recipients get a
# Microsoft mailbox and Microsoft-hosted recipients a Gmail mailbox.
SENDER_FOR_RECIPIENT = {"gmail": "microsoft", "microsoft": "gmail"}


def mailbox_fits(mailbox_provider: str, recipient_provider: str) -> bool:
    """True when a mailbox on ``mailbox_provider`` may write to a recipient
    whose mail host is ``recipient_provider``. Unknown hosts take any."""
    wanted = SENDER_FOR_RECIPIENT.get(recipient_provider)
    return wanted is None or mailbox_provider == wanted


class InboxMatcher:
    def __init__(self, resolver=None, clock=time.time):
        self.resolver = resolver or (
            lambda domain: dns.resolver.resolve(domain, "MX", lifetime=5)
        )
        self.clock = clock
        self.cache = {}

    async def resolve(self, email):
        domain = parseaddr(email)[1].rpartition("@")[2].lower().rstrip(".")
        if not domain or len(domain) > 253:
            return HostMatch("unknown", "undeliverable", "invalid recipient domain")
        prior = self.cache.get(domain)
        if prior and prior.expires_at > self.clock():
            return prior
        ttl = 300
        try:
            answer = await asyncio.wait_for(
                asyncio.to_thread(self.resolver, domain), timeout=6
            )
            hosts = tuple(
                sorted(
                    {str(getattr(r, "exchange", r)).lower().rstrip(".") for r in answer}
                )
            )
            ttl = max(
                30, min(3600, int(getattr(getattr(answer, "rrset", None), "ttl", 300)))
            )
            if not hosts:
                result = HostMatch(
                    "unknown",
                    "unknown",
                    "no MX evidence; shared sender pool",
                    hosts,
                    self.clock() + ttl,
                )
            elif "" in hosts:
                result = HostMatch(
                    "unknown",
                    "undeliverable",
                    "recipient domain does not accept mail",
                    hosts,
                    self.clock() + ttl,
                )
            else:
                providers = set()
                for host in hosts:
                    if any(
                        host == s or host.endswith("." + s)
                        for s in ("google.com", "googlemail.com", "smtp.goog")
                    ):
                        providers.add("gmail")
                    elif any(
                        host == family or host.endswith("." + family)
                        for family in ("protection.outlook.com", "mx.microsoft")
                    ):
                        providers.add("microsoft")
                    else:
                        providers.add("unknown")
                provider = next(iter(providers)) if len(providers) == 1 else "unknown"
                result = HostMatch(
                    provider,
                    "known" if provider != "unknown" else "unknown",
                    "recipient MX host: " + provider
                    if provider != "unknown"
                    else "mail host unknown; shared sender pool",
                    hosts,
                    self.clock() + ttl,
                )
        except dns.resolver.NXDOMAIN:
            result = HostMatch(
                "unknown",
                "undeliverable",
                "recipient domain does not exist",
                expires_at=self.clock() + 300,
            )
        except dns.resolver.NoAnswer:
            result = HostMatch(
                "unknown",
                "unknown",
                "no MX evidence; shared sender pool",
                expires_at=self.clock() + 300,
            )
        except (dns.exception.DNSException, TimeoutError, OSError):
            result = HostMatch(
                "unknown",
                "transient",
                "mail host lookup unavailable; retry later",
                expires_at=self.clock() + 30,
            )
        self.cache[domain] = result
        return result


async def resolve_mail_host(email, resolver=None):
    return await InboxMatcher(resolver).resolve(email)
