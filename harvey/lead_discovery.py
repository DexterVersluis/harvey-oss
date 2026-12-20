"""Daily discovery of new senior people in the operator's target sector through Context.

Each round walks a fixed rotation of FAST people queries (role x sector x
country), following up to PAGES_PER_QUERY pages of each query in the same run
(Context cursors do not last until the next day), until ``target`` new
people are staged in the Outbox or the Context ceilings stop it. A person
counts only with a full name, a senior HR title, a current employer domain,
residence in a target country, and an employer that is not on a
relationship hold or already in the Outbox. Nothing is sent.
"""

import hashlib
import json
import re
import logging
import time

from harvey.hr_daily import short_name
from harvey.hr_people import clean_name, full_name, funding_validated, senior_hr_title
from harvey.integrations.context_people import (
    ContextPeople,
    ContextPeopleError,
    ContextRequestRejected,
    ContextRequestSettled,
)
from harvey.models.company import Company
from harvey.outbox_handoff import KEY as HANDOFF_KEY, _norm, stage_concept
from harvey.campaign import load_pack, require
from harvey.permission_campaign import permission_offer

logger = logging.getLogger(__name__)

# Who to look for comes from the operator's campaign pack (campaign.local.yaml).
_D = load_pack().discovery
TITLES = tuple(_D.titles)
SECTORS = tuple(_D.sectors)
COUNTRIES = dict(_D.countries)
MORE_TITLES = tuple(_D.more_titles)
MORE_SECTORS = tuple(_D.more_sectors)


def _queries(titles, sectors):
    return [_D.query.format(title=t, sector=s, size=_D.company_size, country=c)
            for c in COUNTRIES for s in sectors for t in titles]


# The extra titles and sectors are appended, so the stored rotation position
# and every existing query's cursor stay valid when a pack grows.
QUERIES = _queries(TITLES, SECTORS) + _queries(MORE_TITLES, SECTORS) + _queries(TITLES, MORE_SECTORS)
# Titles the added queries look for that the research round's stricter HR
# leader check (hr_people.senior_hr_title) does not count.
MORE_TITLE = re.compile(_D.more_title_pattern, re.I) if _D.more_title_pattern.strip() else None


def discovery_title(title):
    """A title discovery stages: a senior HR leader, or one of the added roles."""
    return senior_hr_title(title) or bool(MORE_TITLE and MORE_TITLE.search(title or ""))


# Countries whose queries run before the rest.
PRIORITY = tuple(_D.priority)
# The search asks for a sector, but Context's employer can be anything; the
# employer's own homepage must read like that sector.
SECTOR_WORDS = re.compile(r"\b(" + "|".join(_D.sector_words) + r")\b", re.I)
STATE = "lead_discovery:query:"
NEXT = "lead_discovery:next"
# Pages followed per query in one run (10 credits each).
PAGES_PER_QUERY = 5


def _order(start):
    rotation = [(start + step) % len(QUERIES) for step in range(len(QUERIES))]
    return sorted(rotation, key=lambda i: not any(p in QUERIES[i] for p in PRIORITY))


async def looks_in_sector(state, domain):
    """True/False from the homepage, cached; None when it can't be read or
    says too little (a script-rendered page). One sector word is enough;
    a page of real text without any is not in the sector."""
    key = "icp:sector:" + domain
    cached = await state.get_setting(key)
    if cached in ("1", "0"):
        return cached == "1"
    from harvey.signal_hooks import _fetch_page

    html = await _fetch_page(f"https://{domain}")
    if not html:
        return None
    text = re.sub(r"(?s)<(script|style)[^>]*>.*?</\1>|<[^>]+>", " ", html)
    if SECTOR_WORDS.search(text):
        verdict = True
    elif len(text.split()) >= 150:
        verdict = False
    else:
        return None
    await state.set_setting(key, "1" if verdict else "0")
    return verdict


def _qkey(query):
    return STATE + hashlib.sha256(query.encode()).hexdigest()[:16]


def _employer(person):
    role = person.get("role")
    if not isinstance(role, dict) or not isinstance(role.get("company"), dict):
        return None
    domain = str(role["company"].get("domain") or "").lower().removeprefix("www.").rstrip(".")
    return role, domain, str(role["company"].get("name") or "").strip()


async def _taken_domains(state):
    holds = json.loads(await state.get_setting("context:relationship_holds") or "{}")
    taken = {d.lower() for d in holds.get("domains", [])}
    async with state._connect() as db:
        async with db.execute(
            "SELECT to_email FROM outbox WHERE status NOT IN ('cancelled','rejected')"
        ) as cur:
            taken |= {row[0].rsplit("@", 1)[-1].lower() for row in await cur.fetchall()}
    return taken


async def discover(state, config, env, run_id, target=20, people=None):
    """Stage up to ``target`` new HR people. Returns a short report."""
    require("lead_discovery")
    people = people or ContextPeople(state, env, run_id)
    taken = await _taken_domains(state)
    start = int(await state.get_setting(NEXT) or 0)
    # Parked leads (address not verifiable yet) count toward the target: they
    # are real leads, staged once a verifier confirms them.
    report = {"staged": [], "parked": 0, "no_address": 0, "pages": 0, "stopped": ""}

    def found_enough():
        return len(report["staged"]) + report["parked"] >= target

    async def take(page, query):
        """Stage the qualifying people on one page; False when the campaign is off."""
        for person in page["results"]:
            if found_enough():
                break
            found = _employer(person)
            name = clean_name(person.get("name"))
            country = str((person.get("location") or {}).get("country_code") or "")
            if not found or not full_name(name) or country not in COUNTRIES.values():
                continue
            role, domain, company_name = found
            title = str(role.get("title") or "").strip()
            if not domain or domain in taken or not discovery_title(title):
                continue
            if await state.get_setting(HANDOFF_KEY + _norm(domain) + ":" + _norm(name)):
                continue
            if await looks_in_sector(state, domain) is False:
                taken.add(domain)
                report["not_in_sector"] = report.get("not_in_sector", 0) + 1
                continue
            company = await state.get_company_by_domain(domain)
            if company is None:
                company_id = await state.add_company(Company(
                    name=company_name or domain, domain=domain, source="context_people",
                    location=country, notes="Found by daily Context HR-people discovery: " + query,
                ))
            else:
                company_id = company.id
            display = short_name(company_name or (company.name if company else domain))
            concept = await permission_offer(
                state, name.split()[0], company=display,
                funded=await funding_validated(state, company_id),
                company_id=company_id, domain=domain, person_name=name,
                person_title=title, home=country,
            )
            if not concept:
                report["stopped"] = "campaign_off"
                return False
            profile = next((p for p in person.get("profiles") or []
                            if isinstance(p, str) and "linkedin.com/in/" in p), "")
            outcome = await stage_concept(
                state, config, env, company_id=company_id, domain=domain,
                company_name=display, person_name=name, person_title=title,
                concept=concept, source_url=profile,
            )
            if outcome["status"] == "staged":
                taken.add(domain)
                report["staged"].append({"name": name, "title": title, "domain": domain,
                                         "to_email": outcome["to_email"],
                                         "email_status": outcome["email_status"]})
            elif outcome["status"] == "unverified":
                taken.add(domain)
                report["parked"] += 1
            elif outcome["status"] == "no_address":
                report["no_address"] += 1
        return True

    for index in _order(start):
        if found_enough() or report["stopped"]:
            break
        query = QUERIES[index]
        cursor_state = json.loads(await state.get_setting(_qkey(query)) or "{}")
        if cursor_state.get("exhausted"):
            continue
        cursor = cursor_state.get("cursor") or ""
        # Context cursors expire well within a day, so a query's further pages
        # are followed now, in this run, rather than saved for tomorrow. The
        # per-query cap spreads the run's credits across queries.
        for _ in range(PAGES_PER_QUERY):
            try:
                page = await people.search(query, cursor=cursor)
            except ContextRequestSettled as exc:
                # This exact request already has an outcome (Context refused
                # it, or an earlier attempt ended unknown) and is never sent
                # again. Drop its cursor so a later round starts the query
                # afresh; a settled first page retires the query. Only this
                # request is settled, so the round moves on to the next query.
                kind = "rejected" if isinstance(exc, ContextRequestRejected) else "unresolved"
                report[kind] = report.get(kind, 0) + 1
                logger.warning("Lead discovery: skipped a %s Context request (%s); moving on", kind, exc)
                await state.set_setting(_qkey(query), json.dumps({
                    "cursor": "",
                    "exhausted": not cursor,
                    "settled": kind,
                    "settled_reason": str(exc),
                    "settled_at": int(time.time()),
                    "settled_cursor": bool(cursor),
                }))
                await state.set_setting(NEXT, str((index + 1) % len(QUERIES)))
                break
            except ContextPeopleError as exc:
                report["stopped"] = str(exc)
                break
            report["pages"] += 1
            cursor = page.get("next_cursor") or ""
            await state.set_setting(_qkey(query), json.dumps({
                "cursor": cursor,
                "exhausted": not cursor,
                "cursor_at": int(time.time()),
            }))
            # The next round starts at the following query, so every query advances.
            await state.set_setting(NEXT, str((index + 1) % len(QUERIES)))
            if not await take(page, query):
                return report
            if not cursor or found_enough():
                break
    logger.info("Lead discovery: %s staged, %s pages", len(report["staged"]), report["pages"])
    return report
