"""Stage CRM lead contacts as permission concepts in the Outbox.

The CRM is read through its MCP tools by the operator session, never by
Harvey; this takes that read as a JSON list of contacts. Per company one
person: the HR/People contact first, a founder or executive only when no HR
contact gets an address. Companies on a relationship hold or with an Outbox
item already are skipped. Nothing is sent.
"""

import json
import re

from harvey.hr_daily import short_name
from harvey.hr_people import full_name, funding_validated
from harvey.outbox_handoff import stage_concept
from harvey.permission_campaign import permission_offer
from harvey.campaign import load_pack, require

LEAD_SOURCES = set(load_pack().crm.lead_sources)
HR = re.compile(r"people|human resources|\bhr\b|chro|talent|culture", re.I)
FOUNDER = re.compile(r"founder|\bceo\b|\bcoo\b|chief executive|chief operating|chief of staff|managing director", re.I)


def role(title):
    if HR.search(title or ""):
        return "hr"
    if FOUNDER.search(title or ""):
        return "founder"
    return ""


def _domain(contact):
    company = contact.get("company") or {}
    return str(company.get("domain") or "").lower().removeprefix("www.").strip()


async def _skipped_domains(state):
    holds = json.loads(await state.get_setting("context:relationship_holds") or "{}")
    skipped = {d.lower() for d in holds.get("domains", [])}
    async with state._connect() as db:
        async with db.execute(
            "SELECT o.to_email FROM outbox o WHERE o.status NOT IN ('cancelled','rejected')"
        ) as cur:
            skipped |= {row[0].rsplit("@", 1)[-1].lower() for row in await cur.fetchall()}
    return skipped


async def stage_crm_contacts(state, config, env, contacts):
    """Returns one result row per CRM lead contact considered."""
    require("crm_outbox")
    skipped = await _skipped_domains(state)
    by_domain = {}
    for c in contacts:
        name = " ".join(filter(None, [c.get("firstName"), c.get("lastName")])).strip()
        kind = role(c.get("title") or "")
        domain = _domain(c)
        if c.get("source") not in LEAD_SOURCES or not domain or not kind or not full_name(name):
            continue
        by_domain.setdefault(domain, []).append((kind != "hr", name, c))
    results = []
    for domain, people in sorted(by_domain.items()):
        if domain in skipped:
            results.append({"domain": domain, "status": "skipped"})
            continue
        company = await state.get_company_by_domain(domain)
        company_id = company.id if company else ""
        company_name = short_name(company.name if company else (people[0][2].get("company") or {}).get("name", domain))
        funded = bool(company_id) and await funding_validated(state, company_id)
        for founder, name, c in sorted(people, key=lambda p: p[0]):
            concept = await permission_offer(
                state, name.split()[0], company=company_name, funded=funded, founder=founder,
                company_id=company_id, domain=domain, person_name=name,
                person_title=c.get("title") or "", home=company.location if company else "",
            )
            if not concept:
                return results + [{"domain": domain, "status": "campaign_off"}]
            outcome = await stage_concept(
                state, config, env,
                company_id=company_id, domain=domain, company_name=company_name,
                person_name=name, person_title=c.get("title") or "",
                concept=concept, source_url="crm:" + str(c.get("id") or ""),
                email=c.get("email") or "", founder=founder,
            )
            results.append({"domain": domain, "name": name, "title": c.get("title"), **outcome})
            # A parked HR address is still this company's person: no founder fallback.
            if outcome["status"] in ("staged", "already_staged", "unverified"):
                break
    return results
