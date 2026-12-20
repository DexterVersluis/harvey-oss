"""Give staged Outbox concepts a sender mailbox.

Campaign mail gets its sender from the Sender's sequence loop. Concepts
staged from research have no campaign, so they would wait for a sender
forever. This picks one with the same rules: the mailbox must fit the
recipient's mail host (inbox_matching.mailbox_fits), and a recipient keeps the mailbox it was given
first. There is no daily cap here: the per-mailbox and global send caps
apply when mail goes out, so approved mail spreads over the days. Each
concept goes to the eligible mailbox with the shortest queue. Nothing is
sent; approval and the sending pause still hold delivery.
"""

import json
import logging
from types import SimpleNamespace

import aiosqlite

from harvey.inbox_matching import InboxMatcher, mailbox_fits
from harvey.mail_flow import MailboxSender
from harvey.mail_state import utcnow

logger = logging.getLogger(__name__)

CAMPAIGN = "outbox-"


def _render(body, mailbox, config):
    name = mailbox.get("display_name") or mailbox["label"]
    lines = body.rstrip().split("\n")
    # Concepts sign off with the first name; the signature carries it now.
    if mailbox.get("signature", "").strip() and lines and lines[-1].strip() == name.split()[0]:
        body = "\n".join(lines[:-1])
    return MailboxSender._sender_body(SimpleNamespace(config=config), body, mailbox)


async def _unassigned(state, outbox_id=""):
    async with state._connect() as db:
        db.row_factory = aiosqlite.Row
        sql = (
            "SELECT * FROM outbox WHERE mailbox_id='' AND campaign_id='' "
            "AND status IN ('pending_review','approved')"
        )
        args = ()
        if outbox_id:
            sql += " AND id=?"
            args = (outbox_id,)
        async with db.execute(sql + " ORDER BY created_at", args) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def _bind(state, item, mailbox, match, body):
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET mailbox_id=?,from_email=?,sender_name=?,provider=?,"
            "match_status=?,match_provider=?,match_reason=?,body=?,error='' "
            "WHERE id=? AND mailbox_id='' AND status IN ('pending_review','approved')",
            (
                mailbox["id"],
                mailbox["email"],
                mailbox.get("display_name") or mailbox["label"],
                mailbox["provider"],
                match["status"],
                match["provider"],
                match["reason"],
                body,
                item["id"],
            ),
        )
        await db.commit()


async def _pick(state, item, match):
    """Bind the recipient to a mailbox once, under SQLite's write lock."""
    email = item["to_email"].strip().lower()
    async with state._connect() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(
            "SELECT * FROM recipient_assignments WHERE email=?", (email,)
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            await db.commit()
            if existing["campaign_id"] != CAMPAIGN + item["id"]:
                return None, "recipient already belongs to another sequence"
            return dict(existing), ""
        if match["status"] not in ("known", "unknown"):
            await db.commit()
            return None, match["reason"]
        async with db.execute("SELECT data_json FROM mailboxes") as cur:
            accounts = [json.loads(r[0]) for r in await cur.fetchall()]
        candidates = []
        for m in accounts:
            if not (
                m["verified"]
                and m["enabled"]
                and not m["paused"]
                and m["connection_status"] == "connected"
            ):
                continue
            if not mailbox_fits(m["provider"], match["provider"]):
                continue
            async with db.execute(
                "SELECT COUNT(*) FROM outbox WHERE mailbox_id=? "
                "AND status IN ('approved','pending_review','sending')",
                (m["id"],),
            ) as cur:
                queued = (await cur.fetchone())[0]
            candidates.append((queued, m["id"]))
        if not candidates:
            await db.commit()
            return None, "no matching sender mailbox"
        mailbox_id = min(candidates)[1]
        await db.execute(
            "INSERT INTO recipient_assignments VALUES(?,?,?,?,?,?)",
            (email, item["prospect_id"], CAMPAIGN + item["id"], mailbox_id,
             json.dumps(match), utcnow()),
        )
        await db.commit()
        return {"mailbox_id": mailbox_id, "match_json": json.dumps(match)}, ""


async def assign_senders(state, config, outbox_id="", matcher=None):
    """Assign senders to unassigned staged concepts.

    Returns {"assigned": n, "waiting": n, "reasons": {reason: n}}.
    """
    matcher = matcher or InboxMatcher()
    assigned, reasons = 0, {}
    for item in await _unassigned(state, outbox_id):
        match = (await matcher.resolve(item["to_email"])).as_dict()
        binding, reason = await _pick(state, item, match)
        if not binding:
            reasons[reason] = reasons.get(reason, 0) + 1
            continue
        mailbox = await state.get_mailbox(binding["mailbox_id"])
        match = json.loads(binding["match_json"])
        await _bind(state, item, mailbox, match, _render(item["body"], mailbox, config))
        assigned += 1
    waiting = sum(reasons.values())
    if assigned or waiting:
        logger.info(f"Outbox senders: {assigned} assigned, {waiting} waiting {reasons}")
    return {"assigned": assigned, "waiting": waiting, "reasons": reasons}
