"""One day of cold outreach in plain numbers, for the daily update.

The day is the operator's local day (campaign pack operator.timezone);
stored times are UTC.
Read-only, apart from the Reoon balance call, which costs nothing.
"""

import json
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from harvey.campaign import operator_zone

ZONE = operator_zone()


def _utc_range(day: date):
    start = datetime.combine(day, time.min, ZONE).astimezone(timezone.utc).replace(tzinfo=None)
    return start, start + timedelta(days=1)


def _between(value, start, end):
    try:
        at = datetime.fromisoformat(str(value).replace(" ", "T")[:26])
    except ValueError:
        return False
    return start <= at < end


async def _rows(state, sql, args=()):
    async with state._connect() as db:
        async with db.execute(sql, args) as cur:
            return await cur.fetchall()


async def reoon_balance(env):
    key = getattr(env, "reoon_api_key", "") or ""
    if not key:
        return None
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get("https://emailverifier.reoon.com/api/v1/check-account-balance/",
                                  params={"key": key})
        data = r.json()
        return {"instant": data.get("remaining_instant_credits"),
                "daily": data.get("remaining_daily_credits")}
    except Exception:
        return None


SNAPSHOT = "report:daily:"


async def save_snapshot(state, report):
    """Keep the day's numbers: the Outbox and credit counts can't be rebuilt later."""
    await state.set_setting(SNAPSHOT + report["day"], json.dumps(report))


async def period(state, start: date, end: date):
    """Totals and per-day rows from start to end (inclusive). Sent mail,
    leads, follow-ups and replies come from the records themselves;
    Outbox and credit counts from the saved daily snapshots, where kept."""
    days, totals = [], Counter()
    day = start
    while day <= end:
        r = await build(state, None, day)
        saved = json.loads(await state.get_setting(SNAPSHOT + day.isoformat()) or "null")
        row = {"day": r["day"], "sent": r["sent"], "sent_first": r["sent_first"],
               "sent_followups": r["sent_followups"], "new_leads": r["new_leads"],
               "followups_drafted": r["followups_drafted"], "replies": sum(r["replies"].values()),
               "opt_outs": r["opt_outs"], "bounces": r["bounces"],
               "context_credits": saved["context_credits_today_utc"] if saved else None}
        for key in ("sent", "sent_first", "sent_followups", "new_leads", "followups_drafted",
                    "replies", "opt_outs", "bounces"):
            totals[key] += row[key]
        for k, v in r["sent_by_mailbox"].items():
            totals["mailbox:" + k] += v
        days.append(row)
        day += timedelta(days=1)
    return {"from": start.isoformat(), "to": end.isoformat(), "totals": dict(totals), "days": days}


async def build(state, env=None, day: date | None = None):
    day = day or datetime.now(ZONE).date()
    start, end = _utc_range(day)
    outbox = await _rows(state, "SELECT status,step,sent_at,created_at,from_email,error,prospect_id "
                                "FROM outbox WHERE kind='sequence'")
    sent = [r for r in outbox if r[0] == "sent" and _between(r[2], start, end)]
    staged = [r for r in outbox if int(r[1]) == 1 and _between(r[3], start, end)]
    follow_drafted = [r for r in outbox if int(r[1]) > 1 and _between(r[3], start, end)]
    sources = Counter()
    for r in staged:
        src = await _rows(state, "SELECT source FROM prospects WHERE id=?", (r[6],))
        sources[(src[0][0] if src else "") or "unknown"] += 1
    convos = await _rows(state, "SELECT intent,created_at FROM conversations")
    replies = Counter(r[0] or "unclassified" for r in convos if _between(r[1], start, end))
    status_changes = await _rows(state, "SELECT status,updated_at FROM prospects "
                                        "WHERE status IN ('opted_out','bounced')")
    stops = Counter(r[0] for r in status_changes if _between(r[1], start, end))
    now = Counter()
    for r in outbox:
        if r[0] == "pending_review":
            now["review_followups" if int(r[1]) > 1 else "review"] += 1
        elif r[0] in ("approved", "sending"):
            now["queued"] += 1
        elif r[0] == "failed" and (r[5] or "").startswith("waiting for address verification"):
            now["verifying"] += 1
    parked = sum(
        1 for (v,) in await _rows(state, "SELECT value FROM settings WHERE key LIKE 'outbox_handoff:%'")
        if '"status": "unverified"' in v
    )
    utc_day = datetime.now(timezone.utc).date().isoformat()
    credits = dict(await _rows(state, "SELECT key,value FROM settings WHERE key IN (?,?)",
                               ("context:credits:day:" + utc_day, "context:credits:total")))
    requests = json.loads((await state.get_setting("campaign:offer_requests")) or "{}")
    paused = await state.get_setting("sending_paused")
    return {
        "day": day.isoformat(),
        "sent": len(sent),
        "sent_first": sum(1 for r in sent if int(r[1]) == 1),
        "sent_followups": sum(1 for r in sent if int(r[1]) > 1),
        "sent_by_mailbox": dict(Counter(r[4] for r in sent)),
        "new_leads": len(staged),
        "new_leads_by_source": dict(sources),
        "followups_drafted": len(follow_drafted),
        "replies": dict(replies),
        "opt_outs": stops.get("opted_out", 0),
        "bounces": stops.get("bounced", 0),
        "outbox": dict(now),
        "parked": parked,
        "context_credits_today_utc": int(credits.get("context:credits:day:" + utc_day, 0) or 0),
        "context_credits_total": int(credits.get("context:credits:total", 0) or 0),
        "reoon": await reoon_balance(env) if env is not None else None,
        "offer_requests": {k: v["count"] for k, v in requests.items()},
        "sending": "paused: " + paused if paused else "active",
    }
