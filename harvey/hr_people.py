"""Find a company's named senior People/HR leader from public sources.

The daily round writes to any company with an evidenced senior HR person,
not only to one with fresh HR news. The person comes from Harvey's own HR
evidence (held only because it is older) or from the company's public
about/team/leadership pages. A name and title are accepted only when the
source quote contains both, word for word.
"""

import json
import logging
import re
from datetime import date, timedelta

from harvey.hr_research import events, norm, source_document
from harvey.untrusted import UNTRUSTED_RULE, fence

logger = logging.getLogger(__name__)

# Held only for age: the person and role are still bound to this company.
AGE_REASONS = {
    "Outside the 180-day research window",
    "Evidence is no longer inside the 180-day window",
    "Nearby source date describes an older event",
    "Undated event; observed time is not an event date",
}
MAX_AGE_DAYS = 3 * 365
PAGES = ("", "/about", "/about-us", "/team", "/leadership", "/company")
CACHE_DAYS = 30
TITLE = re.compile(
    r"chief people|chief human resources|chro\b|people officer|head of (?:people|hr|human resources|talent)"
    r"|(?:vp|vice president|director),? (?:of )?(?:people|hr|human resources)|hr director|people director"
    r"|(?:vp|vice president|director|head|lead),? (?:of )?talent acquisition|talent acquisition (?:lead|director)",
    re.I,
)


def senior_hr_title(title):
    return bool(TITLE.search(title or ""))


def clean_name(name):
    """ "Erin Example, SPHR, SHRM-SCP" -> "Erin Example"; "Ann (she/her) Lee" -> "Ann Lee"."""
    import re as _re

    name = _re.sub(r"\([^)]*\)", " ", str(name or "")).split(",")[0]
    return " ".join(name.split())


def full_name(name):
    parts = name.split()
    return len(parts) >= 2 and len(parts[0].rstrip(".")) > 1 and len(parts[-1].rstrip(".")) > 1


def _from_evidence(records):
    today = date.today()
    for r in records:
        reasons = set(r.get("held_reasons") or [])
        if reasons - AGE_REASONS:
            continue
        anchor = r.get("event_date") or r.get("publication_date")
        if anchor and date.fromisoformat(anchor) < today - timedelta(days=MAX_AGE_DAYS):
            continue
        name, title = r.get("event_subject", ""), r.get("person_title", "")
        if len(name.split()) >= 2 and senior_hr_title(title):
            return {"name": name, "title": title, "source_url": r.get("source_url", ""),
                    "basis": "hr_evidence"}
    return None


async def _fetch(url):
    from harvey.public_http import public_http_client

    try:
        async with public_http_client(timeout=15) as client:
            response = await client.get(url)
    except Exception:
        return ""
    if response.status_code != 200 or len(response.content) > 2000000:
        return ""
    if "html" not in response.headers.get("content-type", ""):
        return ""
    return response.text


async def _from_pages(brain, company, fetch):
    for path in PAGES:
        url = "https://" + company.domain + path
        html = await fetch(url)
        if not html:
            continue
        text = source_document(html)["text"]
        if not TITLE.search(text):
            continue
        answer = await brain.think_json(
            "Who is the current senior People/HR leader (Chief People Officer, CHRO, "
            "Head of People/HR, VP or Director of People/HR) at " + company.name + "? "
            'Return JSON {"name":"full name","title":"exact title","quote":"exact continuous '
            'source quote, 3-25 words, containing the name and the title"} or {"name":""} '
            "when the page names nobody in such a role.\n" + UNTRUSTED_RULE + "\n"
            + fence(text[:18000], "public company page"),
            agent="hr_research", task="Find senior HR leader",
        )
        if not isinstance(answer, dict):
            continue
        name = str(answer.get("name") or "").strip()
        title = str(answer.get("title") or "").strip()
        quote = str(answer.get("quote") or "")
        if (
            len(name.split()) >= 2
            and senior_hr_title(title)
            and norm(quote) in norm(text)
            and norm(name) in norm(quote)
            and norm(title) in norm(quote)
        ):
            return {"name": name, "title": title, "source_url": url, "basis": "company_page"}
    return None


async def _from_context(people, company):
    """One paid Context people page (10 credits). Accepted only when the
    person's current employer domain is this company and the title is a
    senior HR title."""
    domain = company.domain.lower().removeprefix("www.")
    page = await people.search(
        f'Current roles at "{company.name}" ({domain}): Chief People Officer; '
        "CHRO; Head of People; Head of HR; VP People; HR Director"
    )
    found = []
    for person in page["results"]:
        role = person.get("role")
        if not isinstance(role, dict) or not isinstance(role.get("company"), dict):
            continue
        employer = str(role["company"].get("domain") or "").lower().removeprefix("www.").rstrip(".")
        name = clean_name(person.get("name"))
        title = str(role.get("title") or "").strip()
        # "Audrey A.": an initial gives no address pattern and no salutation.
        if employer != domain or not full_name(name) or not senior_hr_title(title):
            continue
        profile = next((p for p in person.get("profiles") or []
                        if isinstance(p, str) and "linkedin.com/in/" in p), "")
        found.append({"name": name, "title": title, "source_url": profile,
                      "basis": "context_people", "request_id": page.get("request_id", "")})
    # The most senior first: a Chief People Officer over a VP People.
    found.sort(key=lambda p: not re.search(r"chief|chro\b", p["title"], re.I))
    return found[0] if found else None


async def find_hr_leader(state, brain, company, fetch=_fetch, people=None):
    """The evidenced senior HR person at ``company``, or None. Cached.

    ``people`` (a ContextPeople client) is the paid fallback, asked only
    when Harvey's evidence and the free company pages name nobody. A
    budget stop or hold leaves the company open for a later round.
    """
    key = "hr:leader:" + company.id
    cached = json.loads(await state.get_setting(key) or "null")
    fresh = bool(cached) and date.fromisoformat(cached["checked"]) > date.today() - timedelta(days=CACHE_DAYS)
    if fresh and (cached["leader"] or cached.get("context") or people is None):
        return cached["leader"]
    context = False
    if fresh:
        leader = None
    else:
        leader = _from_evidence((await events(state)).get(company.id, []))
        if not leader:
            leader = await _from_pages(brain, company, fetch)
    if not leader and people is not None:
        from harvey.integrations.context_people import ContextPeopleError

        try:
            leader = await _from_context(people, company)
            context = True
        except ContextPeopleError as exc:
            logger.warning("HR leader: Context stopped for %s: %s", company.domain, exc)
    checked = cached["checked"] if fresh else date.today().isoformat()
    await state.set_setting(key, json.dumps({"checked": checked, "leader": leader, "context": context}))
    return leader


async def funding_validated(state, company_id):
    """True when Harvey's funding research verified a raise for this company."""
    async with state._connect() as db:
        async with db.execute(
            "SELECT value FROM settings WHERE key LIKE 'funding:entry:%'"
        ) as cur:
            rows = await cur.fetchall()
    for (value,) in rows:
        try:
            row = json.loads(value)
        except ValueError:
            continue
        if row.get("company_id") == company_id and row.get("events"):
            return True
    return False
