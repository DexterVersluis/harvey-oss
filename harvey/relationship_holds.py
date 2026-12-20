"""The relationship-hold review: domains Harvey must never research or contact.

The list is a saved snapshot of the CRM (customers, partners, open deals and
anyone in conversation), not a live sync. The daily HR round refuses to start
once the last review is older than ``MAX_AGE_DAYS``. ``review`` records a new
review in one step and keeps every earlier snapshot in a history, so a change
can be traced and undone.
"""

import json
import re
from datetime import datetime, timezone

KEY = "context:relationship_holds"
HISTORY = "context:relationship_holds:history"
MAX_AGE_DAYS = 30
DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class HoldReviewError(ValueError):
    pass


def normalise(domain):
    return str(domain or "").strip().lower().removeprefix("www.").rstrip(".")


def observed_at(snapshot):
    """The review time, or None when the snapshot is not a usable review."""
    try:
        when = datetime.fromisoformat(snapshot["observed_at"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    if (
        not snapshot.get("reviewed")
        or not isinstance(snapshot.get("domains"), list)
        or not snapshot["domains"]
    ):
        return None
    return when


def is_current(snapshot, now):
    when = observed_at(snapshot)
    return when is not None and 0 <= (now - when).total_seconds() <= MAX_AGE_DAYS * 86400


COVERAGE = ("PASS", "WARN", "NOT VERIFIED")


def _parse(raw):
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


async def load(state):
    return _parse(await state.get_setting(KEY))


async def status(state, now=None):
    now = now or datetime.now(timezone.utc)
    snapshot = await load(state)
    when = observed_at(snapshot)
    age = None if when is None else (now - when).total_seconds() / 86400
    return {
        "current": is_current(snapshot, now),
        "observed_at": snapshot.get("observed_at", ""),
        "age_days": None if age is None else round(age, 1),
        "days_left": None if age is None else round(MAX_AGE_DAYS - age, 1),
        "domains": len(snapshot.get("domains") or []),
        "source": snapshot.get("source", ""),
    }


async def review(state, *, source, add=(), remove=None, customer_coverage="", now=None):
    """Record a review: keep the list, add ``add``, drop each ``remove`` domain
    (a mapping of domain to the reason the CRM no longer protects it).

    Returns the change. Raises HoldReviewError and writes nothing on bad input.
    """
    now = now or datetime.now(timezone.utc)
    remove = remove or {}
    if not str(source or "").strip():
        raise HoldReviewError("Say where the review came from (--source)")
    if customer_coverage and customer_coverage not in COVERAGE:
        raise HoldReviewError("Customer coverage is one of: " + ", ".join(COVERAGE))
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            change = await _review(db, now, source, add, remove, customer_coverage)
        except BaseException:
            await db.rollback()
            raise
        await db.commit()
    return change


async def _read(db, key):
    async with db.execute("SELECT value FROM settings WHERE key=?", (key,)) as cur:
        row = await cur.fetchone()
    return row[0] if row else None


async def _review(db, now, source, add, remove, customer_coverage):
    previous = _parse(await _read(db, KEY))
    domains = [normalise(d) for d in previous.get("domains") or []]
    added = []
    for raw in add:
        domain = normalise(raw)
        if not DOMAIN.match(domain):
            raise HoldReviewError(f"Not a domain: {raw!r}")
        if domain not in domains and domain not in added:
            added.append(domain)
    removed = {}
    for raw, reason in remove.items():
        domain = normalise(raw)
        if not str(reason or "").strip():
            raise HoldReviewError(f"Removing {domain} needs a reason")
        if domain not in domains:
            raise HoldReviewError(f"{domain} is not on the hold list")
        if domain in added:
            raise HoldReviewError(f"{domain} is both added and removed")
        removed[domain] = str(reason).strip()
    result = [d for d in domains if d not in removed] + added
    if not result:
        raise HoldReviewError("A review cannot leave the hold list empty")
    stamp = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    snapshot = {
        "reviewed": True,
        "observed_at": stamp,
        "source": str(source).strip(),
        "customer_coverage": customer_coverage or previous.get("customer_coverage", "NOT VERIFIED"),
        "domains": result,
    }
    change = {"at": stamp, "added": added, "removed": removed, "previous": previous}
    try:
        history = json.loads(await _read(db, HISTORY) or "[]")
    except ValueError:
        history = []
    if not isinstance(history, list):
        history = [history]
    history.append(change)
    for key, value in ((HISTORY, history), (KEY, snapshot)):
        await db.execute(
            "INSERT INTO settings(key,value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )
    return {"added": added, "removed": removed, "domains": len(result), "observed_at": stamp}
