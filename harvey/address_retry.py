"""Verify again what an empty verifier left as a guess.

The send gate refuses a guessed address, so such concepts wait here
instead of in the Outbox:

- retry_parked: concepts stage_concept parked as "unverified" are tried
  again (verifier first, Hunter last) and staged once the address holds.
- recheck_outbox: Outbox items whose recipient is still a guess (or risky
  while channels.email.send_to_risky is off). While the
  address can't be confirmed they leave the review list ("failed" with a
  WAITING note, so nobody approves mail that can't go). Once it holds, they
  go back where they were: approved mail to the queue, the rest to review.
  An address the verifier calls invalid cancels the item.

Nothing is sent here, and an item is never approved on anyone's behalf.
"""

import json
import logging

import aiosqlite

from harvey.gate import deliverable_statuses, grade_on_domain
from harvey.integrations import email_finder as ef
from harvey.outbox_handoff import KEY, stage_concept

logger = logging.getLogger(__name__)

WAITING = "waiting for address verification"


async def retry_parked(state, config, env, stage=stage_concept):
    async with state._connect() as db:
        async with db.execute("SELECT key,value FROM settings WHERE key LIKE ?", (KEY + "%",)) as cur:
            rows = await cur.fetchall()
    report = {"staged": 0, "still_parked": 0, "no_address": 0}
    for _, value in rows:
        try:
            parked = json.loads(value)
        except ValueError:
            continue
        if parked.get("status") != "unverified" or not parked.get("args"):
            continue
        outcome = await stage(state, config, env, **parked["args"])
        status = outcome["status"]
        if status in ("staged", "already_staged"):
            report["staged"] += 1
        elif status == "unverified":
            report["still_parked"] += 1
        else:
            report["no_address"] += 1
    return report


async def _guess_items(state, allowed):
    marks = ",".join("?" for _ in allowed)
    async with state._connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT o.id,o.status,o.error,o.approved_by,o.to_email,p.id AS pid,p.email_status "
            "FROM outbox o JOIN prospects p ON p.id=o.prospect_id "
            f"WHERE o.kind='sequence' AND COALESCE(p.email_status,'guess') NOT IN ({marks}) "
            "AND (o.status IN ('pending_review','approved') "
            "OR (o.status='failed' AND (o.error LIKE 'gate: email_status%' OR o.error LIKE ?)))",
            (*sorted(allowed), WAITING + "%"),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def recheck_outbox(state, env, verify=None, config=None):
    """``config`` decides whether a risky address counts as deliverable
    (channels.email.send_to_risky); without it, only verified does."""
    verify = verify or ef._verify_candidate
    allowed = deliverable_statuses(config)
    report = {"restored": 0, "waiting": 0, "cancelled": 0}
    for item in await _guess_items(state, allowed):
        domain = item["to_email"].rpartition("@")[2]
        mx_host = await ef.get_mx_host(domain)
        status = None
        if mx_host:
            status, _ = await verify(item["to_email"], ef.classify_mx(mx_host), env)
            if status:
                status = grade_on_domain(status, await state.is_catch_all_domain(item["to_email"]))
        was_approved = item["status"] == "approved" or bool(item["approved_by"]) or (
            item["error"] or "").startswith("gate:") or (item["error"] or "").endswith("(approved)")
        if status in allowed:
            await state.update_prospect_email(item["pid"], item["to_email"], status)
            await state.update_outbox_item(
                item["id"], status="approved" if was_approved else "pending_review", error="")
            report["restored"] += 1
        elif status == "invalid":
            await state.update_outbox_item(item["id"], status="cancelled", error="address invalid")
            report["cancelled"] += 1
        else:
            await state.update_outbox_item(
                item["id"], status="failed",
                error=WAITING + (" (approved)" if was_approved else ""))
            report["waiting"] += 1
    return report
