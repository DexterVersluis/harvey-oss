"""Follow-ups drafted when they fall due, not when the first email went out.

Schedule: step 2 four working days after step 1 went
out, step 3 seven working days after step 2, step 4 three working days
after step 3. A follow-up is only drafted when the person (and nobody at
their company) has replied, opted out or bounced, and nothing for them is
still waiting in the Outbox.

Drafting late lets the follow-up use what is new since: a fresh signal
(funding, open roles, a new HR leader) the earlier emails didn't use leads
the email. Without one, step 2 is a short nudge, step 3 the other offer
(onboarding ↔ hiring), step 4 a last note; the words come from the campaign
pack (campaign.local.yaml). Off unless ``features.follow_ups`` is on. Every draft goes to the Outbox for
review, in the same thread and from the same mailbox; nothing is approved
or sent here.
"""

import calendar
import json
import logging
from datetime import date, datetime, timedelta

import aiosqlite

from harvey.campaign import enabled, load_pack, signature
from harvey.outbox_senders import _render
from harvey.signal_hooks import ask, choose_hook

logger = logging.getLogger(__name__)

GAPS = {2: 4, 3: 7, 4: 3}      # step -> working days after the step before
OPEN = ("pending_review", "approved", "sending")
STOP_STATUSES = {"replied", "opted_out", "bounced", "meeting", "closed", "lost"}
USED = "followup:hooks:"
# Out of office: when an auto-reply names a return
# date, the next follow-up waits until two working days after it. Follow-ups
# queued at that moment are cancelled with this reason and drafted again.
# An auto-reply without a return date waits a month.
# OOO_NEXT holds the first day the next follow-up may be drafted, either way.
OOO_RETURN = "ooo:return:"
OOO_NEXT = "ooo:next:"
OOO_CANCELLED = "out_of_office"
RETURN_GAP = 2


def one_month_later(day: date) -> date:
    """The same day next month (the month's last day when it has fewer),
    moved to Monday when that is a weekend."""
    year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    later = date(year, month, min(day.day, calendar.monthrange(year, month)[1]))
    while later.weekday() >= 5:
        later += timedelta(days=1)
    return later


def ooo_follow_up_from(back: date | None, today: date) -> date:
    """When the next follow-up may go after an out-of-office: two working
    days after the return date, or a month from today without one."""
    return add_working_days(back, RETURN_GAP) if back else one_month_later(today)


def add_working_days(day: date, n: int) -> date:
    while n > 0:
        day += timedelta(days=1)
        if day.weekday() < 5:
            n -= 1
    return day


def first_kind(body: str) -> str:
    """The signal a first email used, read back from its text (the pack's markers)."""
    for kind, words in load_pack().follow_ups.markers.items():
        if words and all(w in body for w in words):
            return kind
    return "generic"


def _thing(body: str) -> str:
    f = load_pack().follow_ups
    for word in f.things:
        if word in body:
            return word
    return f.default_thing


def _greeting(first):
    return f"Hi {first},\n\n"


def fallback(step, first, company, product, body, sign=""):
    f = load_pack().follow_ups
    thing = _thing(body)
    sign = sign or signature()
    if step == 2:
        text = [t.format(thing=thing, company=company) for t in f.nudge]
    elif step == 3:
        text = [t.format(thing=thing, company=company)
                for t in (f.to_hire if product == "onboard" else f.to_onboard)]
    else:
        topic = f.hire_topic if product == "hire" else f.onboard_topic
        return (_greeting(first) + f.last_note.format(topic=topic, thing=thing, company=company)
                + "\n\n" + sign)
    return _greeting(first) + text[0] + "\n\n" + text[1] + "\n\n" + sign


async def _candidates(state):
    """The latest sent step per person, where the next step is not drafted."""
    async with state._connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT o.* FROM outbox o WHERE o.kind='sequence' AND o.status='sent' "
            "AND o.campaign_id='' AND o.step < 4 AND NOT EXISTS ("
            "SELECT 1 FROM outbox n WHERE n.prospect_id=o.prospect_id AND n.campaign_id='' "
            "AND n.kind='sequence' AND n.step > o.step "
            "AND NOT (n.status='cancelled' AND n.error=?))",
            (OOO_CANCELLED,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def _first_body(state, prospect_id):
    async with state._connect() as db:
        async with db.execute(
            "SELECT body FROM outbox WHERE prospect_id=? AND campaign_id='' AND step=1 "
            "ORDER BY created_at LIMIT 1", (prospect_id,)
        ) as cur:
            row = await cur.fetchone()
    return row[0] if row else ""


async def _waiting(state, prospect_id):
    async with state._connect() as db:
        async with db.execute(
            f"SELECT 1 FROM outbox WHERE prospect_id=? AND status IN ({','.join('?' * len(OPEN))})",
            (prospect_id, *OPEN),
        ) as cur:
            return await cur.fetchone() is not None


async def draft_due(state, config, today=None, hook=choose_hook):
    """Draft every follow-up that is due. Returns a short report."""
    if not enabled("follow_ups"):
        return {"drafted": 0, "new_signal": 0, "stopped": 0, "not_due": 0, "disabled": True}
    today = today or datetime.utcnow().date()
    report = {"drafted": 0, "new_signal": 0, "stopped": 0, "not_due": 0}
    for prev in await _candidates(state):
        step = int(prev["step"]) + 1
        sent = datetime.fromisoformat(str(prev["sent_at"])).date()
        due = add_working_days(sent, GAPS[step])
        back = await state.get_setting(OOO_RETURN + str(prev["prospect_id"]))
        if back:
            try:
                due = max(due, add_working_days(date.fromisoformat(back), RETURN_GAP))
            except ValueError:
                pass
        not_before = await state.get_setting(OOO_NEXT + str(prev["prospect_id"]))
        if not_before:
            try:
                due = max(due, date.fromisoformat(not_before))
            except ValueError:
                pass
        if due > today:
            report["not_due"] += 1
            continue
        prospect = await state.get_prospect(prev["prospect_id"])
        if (
            prospect is None
            or prospect.status in STOP_STATUSES
            or await state.colleague_who_replied(prospect.id)
            or await _waiting(state, prospect.id)
        ):
            report["stopped"] += 1
            continue
        company = await state.get_company(prospect.company_id) if prospect.company_id else None
        name = company.name if company else (prospect.company or "")
        first_body = await _first_body(state, prospect.id)
        used = json.loads(await state.get_setting(USED + prospect.id) or "null") or [first_kind(first_body)]
        product = "hire" if any(k.startswith("hire") for k in used) else "onboard"
        fresh = await hook(
            state, company_id=prospect.company_id, domain=company.domain if company else "",
            company=name, person_name=f"{prospect.first_name} {prospect.last_name}".strip(),
            person_title=prospect.title, home=company.location if company else "",
        )
        new_signal = fresh["kind"] not in ("generic", "founder") and not any(
            fresh["kind"].split(":")[0] == k.split(":")[0] for k in used)
        if new_signal and step < 4:
            body = (_greeting(prospect.first_name) + fresh["opener"] + "\n\n"
                    + ask(name + ":" + str(step)) + "\n\n" + signature(config))
            used.append(fresh["kind"])
            report["new_signal"] += 1
        else:
            body = fallback(step, prospect.first_name, name, product, first_body, signature(config))
        mailbox = await state.get_mailbox(prev["mailbox_id"]) if prev.get("mailbox_id") else None
        if mailbox:
            body = _render(body, mailbox, config)
        subject = prev["subject"] if prev["subject"].lower().startswith("re:") else "Re: " + prev["subject"]
        from harvey.sending_mode import initial_outbox_status
        item_id = await state.add_outbox_item(
            prospect_id=prospect.id, to_email=prev["to_email"], subject=subject, body=body,
            send_at=datetime.utcnow().isoformat(), step=step, **initial_outbox_status(config),
            provider=prev.get("provider") or "", thread_ref=prev.get("thread_ref") or "",
            in_reply_to=prev.get("message_id") or "",
            mailbox_id=prev.get("mailbox_id") or "", from_email=prev.get("from_email") or "",
            sender_name=prev.get("sender_name") or "",
            match_status=prev.get("match_status") or "", match_provider=prev.get("match_provider") or "",
            match_reason=prev.get("match_reason") or "",
        )
        if item_id:
            await state.set_setting(USED + prospect.id, json.dumps(used))
            report["drafted"] += 1
    if report["drafted"]:
        logger.info(f"Follow-ups: {report}")
    return report
