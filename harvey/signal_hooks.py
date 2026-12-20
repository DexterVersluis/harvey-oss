"""One small, relevant opener per company, only when the evidence holds.

Order: the recipient just started as HR leader (strong HR-change evidence
naming them), financing announced in the last 90 days or many open roles
(the hiring offer), 3+ open roles in one team (the company's own ATS
feed), 3+ open roles in another country. Without one, a rotating general
variant. The words come from the campaign pack (campaign.local.yaml).

Every fact comes from a stored source or a public feed; nothing is
guessed. The offer matches the signal: the pack's plan by default, a
topic asset (a compliance checklist, ...) when the team fits better. Topic
assets may not exist yet, so each one offered in a staged concept is logged for the
copywriters (``campaign:offer_requests``).
"""

import hashlib
import json
import logging
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from harvey.campaign import load_pack
from harvey.collectors.ats import detect_board, read_board

logger = logging.getLogger(__name__)

PLAN = "plan"
FUNDING_DAYS = 90
BOARD_DAYS = 7
MIN_ROLES = 3
REQUESTS = "campaign:offer_requests"

# The words come from the operator's campaign pack (campaign.local.yaml).
# Claims stay within what the operator's product really does.
_C = load_pack().copy
PLAN_OFFER = _C.plan_offer
# (key, pattern on department/title, team label, why it's hard, offer).
TEAMS = tuple((t.key, t.pattern, t.label, t.pain, t.offer) for t in _C.teams)

COUNTRIES = {
    "United States": ("united states", "usa", "new york", "san francisco", "chicago", "austin",
                      "boston", "seattle", "los angeles", "miami", "denver", "atlanta"),
    "United Kingdom": ("united kingdom", "london", "manchester", "edinburgh", "england", "scotland"),
    "Netherlands": ("netherlands", "amsterdam", "rotterdam", "utrecht", "the hague"),
    "Singapore": ("singapore",),
    "Germany": ("germany", "berlin", "munich", "frankfurt", "hamburg"),
    "France": ("france", "paris"),
    "Spain": ("spain", "madrid", "barcelona"),
    "Ireland": ("ireland", "dublin"),
    "Portugal": ("portugal", "lisbon", "porto"),
    "Poland": ("poland", "warsaw", "krakow"),
    "Lithuania": ("lithuania", "vilnius"),
    "India": ("india", "bangalore", "bengaluru", "mumbai", "pune", "hyderabad", "delhi"),
    "Brazil": ("brazil", "são paulo", "sao paulo"),
    "Mexico": ("mexico", "mexico city"),
    "Canada": ("canada", "toronto", "vancouver", "montreal"),
    "Australia": ("australia", "sydney", "melbourne"),
    "United Arab Emirates": ("united arab emirates", "uae", "dubai", "abu dhabi"),
}
CODES = {"US": "United States", "GB": "United Kingdom", "UK": "United Kingdom",
         "NL": "Netherlands", "SG": "Singapore"}

HIRE_ROLES = _C.hire_roles
HIRE_PAIN = _C.hire_pain
HIRE_PRODUCT = _C.hire_product
HIRE_OFFER_RAISE = _C.hire_offer_raise
HIRE_OFFER_PACE = _C.hire_offer_pace
ABROAD_OFFER = _C.abroad_offer
ABROAD_PAIN = _C.abroad_pain

ASKS = tuple(_C.asks)
GENERIC = tuple(g.format(plan_offer=PLAN_OFFER) for g in _C.generic)
FOUNDER = _C.founder.format(plan_offer=PLAN_OFFER)
GENERIC_SUBJECTS = tuple(_C.generic_subjects)


def _pick(options, seed):
    return options[int(hashlib.sha256(seed.encode()).hexdigest(), 16) % len(options)]


def _country(text):
    text = " " + (text or "").casefold() + " "
    if (text.strip().upper()) in CODES:
        return CODES[text.strip().upper()]
    for country, names in COUNTRIES.items():
        if any(re.search(r"(?<![a-z])" + re.escape(n) + r"(?![a-z])", text) for n in names):
            return country
    return ""


def _day(value):
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


async def _fetch_page(url):
    from harvey.hr_people import _fetch

    return await _fetch(url)


async def board_postings(state, domain, fetch=None):
    """Open roles from the company's own ATS feed, cached for a week.
    [] when the site links no board Harvey can read."""
    key = "hook:board:" + domain
    cached = json.loads(await state.get_setting(key) or "null")
    if cached and (_day(cached.get("checked")) or date.min) > date.today() - timedelta(days=BOARD_DAYS):
        return cached["postings"]
    fetch = fetch or _fetch_page
    board = None
    for path in ("", "/careers", "/jobs"):
        html = await fetch(f"https://{domain}{path}")
        board = detect_board(html or "", domain)
        if board:
            break
    postings = []
    if board:
        from harvey.public_http import public_http_client

        async with public_http_client(timeout=15) as client:
            found = await read_board(client, board)
        postings = [
            {"title": p.title, "department": p.department, "location": p.location,
             "url": p.url or board.page_url}
            for p in found or []
        ]
    await state.set_setting(key, json.dumps({"checked": date.today().isoformat(), "postings": postings}))
    return postings


def _team(postings):
    counts = Counter()
    for p in postings:
        text = (p.get("department") or "") + " " + (p.get("title") or "")
        for key, pattern, *_ in TEAMS:
            if re.search(pattern, text, re.I):
                counts[key] += 1
                break
    if counts:
        key, n = counts.most_common(1)[0]
        if n >= MIN_ROLES:
            return next(t for t in TEAMS if t[0] == key), n
    return None, 0


def _abroad(postings, home):
    if not home:
        return "", 0
    counts = Counter(c for c in (_country(p.get("location")) for p in postings) if c and c != home)
    if counts:
        country, n = counts.most_common(1)[0]
        if n >= MIN_ROLES:
            return country, n
    return "", 0


async def _new_leader(state, company_id, person_name):
    if not company_id or not person_name:
        return None
    from harvey.hr_people import senior_hr_title
    from harvey.hr_research import events

    for r in (await events(state)).get(company_id, []):
        if (
            r.get("strength") == "strong"
            and r.get("signal_code") == "HR_LEADERSHIP_CHANGE"
            and (r.get("event_subject") or "").casefold() == person_name.casefold()
            and senior_hr_title(r.get("person_title"))
        ):
            return r
    return None


async def _recent_funding(state, company_id):
    if not company_id:
        return False
    async with state._connect() as db:
        async with db.execute("SELECT value FROM settings WHERE key LIKE 'funding:entry:%'") as cur:
            rows = await cur.fetchall()
    cutoff = date.today() - timedelta(days=FUNDING_DAYS)
    for (value,) in rows:
        try:
            row = json.loads(value)
        except ValueError:
            continue
        if row.get("company_id") != company_id:
            continue
        for e in row.get("events") or []:
            when = _day(e.get("announcement_date") or e.get("publication_date") or e.get("event_date"))
            if when and cutoff <= when <= date.today():
                return True
    return False


async def log_offer(state, offer, company):
    """Called once a concept offering this asset is staged."""
    requests = json.loads(await state.get_setting(REQUESTS) or "{}")
    row = requests.setdefault(offer, {"count": 0, "companies": [], "first": date.today().isoformat()})
    if company not in row["companies"]:
        row["count"] += 1
        row["companies"].append(company)
    await state.set_setting(REQUESTS, json.dumps(requests))


async def choose_hook(state, *, company_id="", domain="", company="", person_name="",
                      person_title="", home="", funded=False, founder=False, fetch=None):
    """{"kind", "subject", "opener", "offer"}; opener ends with the offer sentence."""
    seed = (domain or company) + ":" + person_name
    if await _new_leader(state, company_id, person_name):
        return {
            "kind": "new_leader", "offer": PLAN, "subject": _C.new_leader_subject,
            "opener": _C.new_leader_opener.format(
                company=company, title=person_title or "the new HR lead", plan_offer=PLAN_OFFER),
        }
    postings = []
    if domain:
        try:
            postings = await board_postings(state, domain, fetch=fetch)
        except Exception as exc:
            logger.warning(f"Signal hooks: job board for {domain} unreadable: {exc}")
    funded_recently = (funded and not company_id) or await _recent_funding(state, company_id)
    roles = len(postings)
    if funded_recently or roles >= HIRE_ROLES:
        if funded_recently:
            seen = f"I saw {company} raised new funding" + (
                f" and has {roles} open roles right now." if roles >= MIN_ROLES else ".")
            offer, subject = HIRE_OFFER_RAISE, "hiring after the raise"
        else:
            seen = f"I saw {company} has {roles} open roles right now."
            offer, subject = HIRE_OFFER_PACE, f"{roles} open roles at {company}"
        return {
            "kind": "hire:funding" if funded_recently else "hire:roles", "offer": offer,
            "subject": subject, "opener": f"{seen} {HIRE_PAIN} {HIRE_PRODUCT} We put together {offer}.",
        }
    team, n = _team(postings)
    if team:
        key, _, label, pain, offer = team
        return {
            "kind": "team:" + key, "offer": offer, "subject": f"{label} hires at {company}",
            "opener": f"I saw {company} is hiring {n} people in {label} right now. "
                      f"{pain} We put together {offer}.",
        }
    country, n = _abroad(postings, _country(home))
    if country:
        offer = ABROAD_OFFER
        return {
            "kind": "abroad", "offer": offer, "subject": f"hiring in {country}",
            "opener": f"I saw {company} is hiring {n} people in {country}. {ABROAD_PAIN} "
                      f"We put together {offer}.",
        }
    return {
        "kind": "founder" if founder else "generic", "offer": PLAN,
        "subject": _pick(GENERIC_SUBJECTS, seed).format(company=company or "your team"),
        "opener": FOUNDER if founder else _pick(GENERIC, seed),
    }


def ask(seed):
    return _pick(ASKS, seed)
