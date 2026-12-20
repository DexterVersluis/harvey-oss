"""Operator/MCP funding snapshots become independently checked growth research.

No CRM credentials or sending agents. Snapshots are dated operator input, not
cryptographic CRM verification. Existing blanket holds are never cleared.
"""

import asyncio
import hashlib
import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from harvey.hr_research import (
    dates_in,
    enable_research_only,
    norm,
    source_document,
)
from harvey.campaign import load_pack, require, signature
from harvey.humanize import humanize, humanizer_enabled
from harvey.models.company import Company
from harvey.public_http import UnsafeURLError, public_http_client

CODE = "FUNDING_GROWTH"
TYPES = {
    "mixed_equity_debt",
    "equity",
    "debt_facility",
    "warehouse_facility",
    "credit_provider_financing",
    "unknown_instrument",
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def timestamp(value):
    return datetime.fromisoformat(str(value))


def aliases(item):
    return [
        x.strip().casefold() for x in item["name"].split("/") if len(x.strip()) >= 3
    ] + [item["domain"].split(".")[0].casefold()]


def same_domain(domain, other):
    return (
        domain == other or domain.endswith("." + other) or other.endswith("." + domain)
    )


def validate_handoff(data):
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or data.get("source") != load_pack().crm.funding_source
    ):
        raise ValueError("Use the version1 CRM funding-watch handoff")
    rows = data.get("companies")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 10:
        raise ValueError("Use one to ten funding companies")

    def reject(value):
        if isinstance(value, dict):
            for key, v in value.items():
                if (
                    key
                    in {
                        "approved",
                        "native_validated",
                        "relationship_override",
                        "trusted",
                        "user_approved",
                        "send_authorized",
                        "draft_ready",
                        "skip_icp",
                        "bypass_icp",
                        "fund_alert_approved",
                    }
                    and v is True
                ):
                    raise ValueError(
                        "Intake cannot grant trust, fit or sending approval"
                    )
                if (
                    key in {"email", "email_address"}
                    and isinstance(v, str)
                    and v.strip()
                ):
                    raise ValueError("Email addresses are not part of research intake")
                reject(v)
        elif isinstance(value, list):
            for v in value:
                reject(v)

    reject(data)
    for item in rows:
        if not isinstance(item, dict) or not all(
            isinstance(item.get(k), str) and item[k]
            for k in ("crm_company_id", "name", "domain")
        ):
            raise ValueError("Company identity is required")
        from harvey.company_review import _domain

        item["domain"] = _domain(item["domain"])
        if (
            not isinstance(item.get("funding_events"), list)
            or not 1 <= len(item["funding_events"]) <= 5
        ):
            raise ValueError("Use bounded funding events")
        for event in item["funding_events"]:
            if (
                not isinstance(event, dict)
                or not event.get("crm_funding_event_id")
                or not isinstance(event.get("source_url"), str)
            ):
                raise ValueError("CRM funding ID and source URL required")
    return rows


def fund_alert_origin(data, item):
    """Dated operator/MCP provenance, not an arbitrary skip-ICP request flag."""
    account = data.get("account") or {}
    try:
        fresh = (
            0
            <= (datetime.now(UTC) - timestamp(data["observed_at"])).total_seconds()
            <= 86400
        )
    except (KeyError, ValueError, TypeError):
        fresh = False
    if not (
        fresh
        and account.get("workspace_id") == load_pack().crm.workspace_id
        and account.get("workspace_slug") == load_pack().crm.workspace_slug
        and account.get("workspace") == load_pack().crm.workspace
        and account.get("owner_id")
        and account.get("verified")
    ):
        return None
    membership = {
        "company_id": item["crm_company_id"],
        "domain": item["domain"],
        "name": item["name"],
        "events": [
            [e["crm_funding_event_id"], e["source_url"], e.get("announcement_date")]
            for e in item["funding_events"]
        ],
    }
    return {
        "source": "fund_alert",
        "membership": membership,
        "binding_sha256": digest(membership),
        "snapshot_at": data["observed_at"],
        "workspace_id": account["workspace_id"],
        "workspace_slug": account["workspace_slug"],
        "snapshot_sha256": digest(
            {"account": account, "observed_at": data["observed_at"]}
        ),
        "trust": "Dated operator-provided CRM tool-read snapshot; no live or cryptographic CRM verification",
    }


def is_fund_alert(item, origin):
    membership = {
        "company_id": item["crm_company_id"],
        "domain": item["domain"],
        "name": item["name"],
        "events": [
            [e["crm_funding_event_id"], e["source_url"], e.get("announcement_date")]
            for e in item["funding_events"]
        ],
    }
    return bool(
        isinstance(origin, dict)
        and origin.get("source") == "fund_alert"
        and origin.get("workspace_id") == load_pack().crm.workspace_id
        and origin.get("workspace_slug") == load_pack().crm.workspace_slug
        and origin.get("binding_sha256") == digest(membership)
        and origin.get("membership") == membership
    )


async def relationship_hold(state, item, config, *, origin=None):
    priority = is_fund_alert(item, origin)
    rel = item.get("relationship") or {}
    e = rel.get("evidence") or {}
    try:
        fresh = (
            0
            <= (datetime.now(UTC) - timestamp(e["observed_at"])).total_seconds()
            <= 86400
        )
    except (KeyError, ValueError, TypeError):
        fresh = False
    if not priority and (
        not fresh
        or rel.get("type") != "prospect"
        or e.get("label") != "Prospect"
        or e.get("field_key") != "lead_category"
        or not e.get("option_id")
    ):
        return "Current explicit CRM Prospect evidence is required"
    if rel.get("type") in ("customer", "partner", "closed", "opted_out"):
        return "Known CRM customer, partner or closed-route communication protection"
    phase = norm(" ".join(str(rel.get(k) or "") for k in ("stage", "status", "tags")))
    if re.search(
        r"closed|lost|won|customer|partner|do.not.contact|opt.out|no.interest|parked",
        phase,
    ):
        return "CRM relationship or phase is protected"
    counts = e.get("activity_counts") or {}
    if (
        not priority
        and (
            e.get("open_deal_count") != 0
            or counts.get("all") != 0
            or e.get("company_last_activity_at")
        )
    ) or (
        priority
        and (
            (e.get("open_deal_count") or 0) > 0
            or (counts.get("all") or 0) > 0
            or e.get("company_last_activity_at")
        )
    ):
        return "Commercial activity/deal history needs communication review"
    from harvey.config import live_do_not_contact

    domain = item["domain"]
    for entry in live_do_not_contact(config):
        host = entry.rsplit("@", 1)[-1]
        if same_domain(domain, host):
            return "Native do-not-contact protection"
    async with (
        state._connect() as db,
        db.execute(
            "SELECT 1 FROM prospects p WHERE (p.company_id=(SELECT id FROM companies WHERE domain=?) OR lower(p.email) LIKE ?) AND (p.status IN ('opted_out','replied','meeting','closed','lost') OR EXISTS (SELECT 1 FROM settings s WHERE s.key='company_stop:'||p.id)) LIMIT 1",
            (domain, "%@" + domain),
        ) as cur,
    ):
        if await cur.fetchone():
            return "Native reply, opt-out or closed-route protection"
    legacy = json.loads(await state.get_setting("context:relationship_holds") or "{}")
    if not priority and any(
        d != domain and same_domain(domain, d) for d in legacy.get("domains", [])
    ):
        return "Related CRM domain has an ambiguous protected relationship"
    async with (
        state._connect() as db,
        db.execute(
            "SELECT value FROM settings WHERE key LIKE 'funding:entry:%'"
        ) as cur,
    ):
        for (raw,) in await cur.fetchall():
            other = json.loads(raw).get("payload", {})
            if (
                other.get("domain")
                and same_domain(domain, other["domain"])
                and other.get("relationship", {}).get("type")
                in ("customer", "partner", "closed")
            ):
                return "Customer or partner relationship is protected"
    # Preserve every legacy hold. The exception authorizes this record's public
    # funding research only; it never changes Scout/outreach eligibility.
    return ""


async def import_handoff(state, data, config):
    require("funding_intake")
    rows = validate_handoff(data)
    await enable_research_only(state)
    result = []
    for item in rows:
        key = "funding:entry:" + item["crm_company_id"]
        old = json.loads(await state.get_setting(key) or "{}")
        identity = digest(
            [
                (e["crm_funding_event_id"], e["source_url"], e.get("announcement_date"))
                for e in item["funding_events"]
            ]
        )
        origin = fund_alert_origin(data, item)
        hold = await relationship_hold(state, item, config, origin=origin)
        transition = bool(origin and not is_fund_alert(item, old.get("origin")))
        if old and transition:
            await state.set_setting(
                "funding:history:" + item["crm_company_id"] + ":" + digest(old),
                json.dumps(old),
            )
        if old and old.get("identity") != identity:
            await state.set_setting(
                "funding:history:" + item["crm_company_id"] + ":" + old["identity"],
                json.dumps(old),
            )
        record = {
            **(old if old.get("identity") == identity else {}),
            "id": item["crm_company_id"],
            "identity": identity,
            "snapshot_observed_at": data["observed_at"],
            "snapshot_trust": "Operator-provided CRM tool-read snapshot; Harvey does not call CRM live",
            "payload": item,
            "status": "held_relationship"
            if hold
            else old.get("status", "queued")
            if old.get("identity") == identity
            else "queued",
            "relationship_hold": hold,
            "user_reviewed": old.get("user_reviewed", False),
            "user_approved": False,
            "send_ready": False,
        }
        # Preserve prepared review concepts and their validated provenance when
        # a fresh CRM snapshot restores a different source URL for the same company.
        # New intake facts remain in payload/history; nothing is re-approved.
        if old.get("concept"):
            for field in ("concept", "senior_person", "events", "processed_at"):
                if field in old:
                    record[field] = old[field]
            record["status"] = "held_relationship" if hold else "pending_review"
            record["source_refresh_required"] = old.get("identity") != identity
        if origin:
            company = await state.get_company_by_domain(item["domain"])
            if not company:
                company = Company(
                    name=item["name"],
                    domain=item["domain"],
                    website=item.get("website") or "https://" + item["domain"],
                    source="fund_alert",
                    source_url=item["funding_events"][0]["source_url"],
                )
                await state.add_company(company)
            elif company.source != "fund_alert":
                previous = company.model_dump(mode="json")
                await state.set_setting(
                    "funding:company_source_history:"
                    + company.id
                    + ":"
                    + digest(previous),
                    json.dumps(previous),
                )
                async with state._connect() as db:
                    await db.execute(
                        "UPDATE companies SET source='fund_alert',source_url=? WHERE id=?",
                        (item["funding_events"][0]["source_url"], company.id),
                    )
                    await db.commit()
            record.update(
                company_id=company.id,
                source="fund_alert",
                origin=origin,
                admission_route="fund_alert",
                priority_reason="Authentic funding-alert source; size, country and sector are context, not admission filters",
                relationship_review_required=item.get("relationship", {}).get("type")
                != "prospect",
                fit_status="fund_alert_priority",
                fit_holds=[],
                context_facts=item.get("firmographics") or {},
            )
            if transition and not record.get("concept") and not hold:
                record.update(
                    status="queued",
                    policy_review_due=True,
                    previous_policy_status=old.get("status"),
                )
                record.pop("hold_reason", None)
        await state.set_setting(key, json.dumps(record))
        result.append(
            {"id": record["id"], "company": item["name"], "status": record["status"]}
        )
    return {
        "imported": len(result),
        "records": result,
        "source_calls": 0,
        "context_credits": 0,
        "crm_writes": 0,
    }


def financing_type(text):
    t = norm(text)
    if "equity" in t and "debt" in t:
        return "mixed_equity_debt"
    if re.search(r"warehouse|accordion", t):
        return "warehouse_facility"
    if re.search(
        r"debt (?:financing|facility)|credit (?:facility|line)|debt facility", t
    ):
        return "debt_facility"
    if re.search(r"credit partners|credit provider|private debt", t):
        return "credit_provider_financing"
    if re.search(r"\bequity\b|series [a-f]\b|seed round", t):
        return "equity"
    return "unknown_instrument"


def funding_document(html):
    """Parse wire-origin anchors from fetched HTML, never from intake flags."""
    from bs4 import BeautifulSoup

    doc = source_document(html)
    soup = BeautifulSoup(html, "html.parser")
    doc["wire_origins"] = sorted(
        {
            anchor["href"]
            for anchor in soup.find_all("a", href=True)
            if re.fullmatch(
                r"https://(?:www\.)?businesswire\.com/news/home/\d{12,20}/en/?",
                anchor["href"],
            )
        }
    )
    return doc


def validate_funding(item, candidate, doc, url):
    quotes = candidate.get("quotes")
    ai_date = candidate.get("announcement_date")
    source_dates = sorted(set(doc.get("published_dates", [])))
    published = str(ai_date or (source_dates[0] if len(source_dates) == 1 else ""))
    if (
        not isinstance(quotes, list)
        or not 1 <= len(quotes) <= 3
        or any(
            not isinstance(q, str)
            or not 3 <= len(q.split()) <= 25
            or "@" in q
            or norm(q) not in norm(doc["text"])
            for q in quotes
        )
    ):
        return None
    q = " ".join(quotes)
    nq = norm(q)
    name_patterns = "|".join(re.escape(a) for a in aliases(item))
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    firstparty = host == item["domain"] or host.endswith("." + item["domain"])
    certified_syndication = (
        host == "markets.financialcontent.com"
        and urlsplit(url).path.startswith("/stocks/article/bizwire-")
        and bool(doc.get("wire_origins"))
        and bool(
            re.search(
                r"\bby:\s*(?:" + name_patterns + r")\s+via\s+business wire\b",
                norm(doc["text"]),
            )
        )
        and published in doc["published_dates"]
        and any(
            "/" + published.replace("-", "") in origin
            for origin in doc.get("wire_origins", [])
        )
    )
    if (
        not firstparty
        and not certified_syndication
        and host
        not in {
            "www.prnewswire.com",
            "prnewswire.com",
            "www.businesswire.com",
            "businesswire.com",
            "www.globenewswire.com",
            "globenewswire.com",
        }
    ):
        return None
    actor_pattern = (
        r"\b(?:"
        + name_patterns
        + r")(?:\s*,[^,.;]{1,100},)?(?:\s*\([^)]{1,50}\))?\s+(?:(?:has|have|today|announced|announces)\s+)*(?:rais\w*|secur\w*|receiv\w*|clos\w*|announc\w*)"
    )
    target_quotes = [
        quote
        for quote in quotes
        if re.search(actor_pattern, norm(quote))
        or (
            firstparty
            and any(a in norm(doc["title"]) for a in aliases(item))
            and re.match(r"(?:we|the company|our company)\b", norm(quote))
        )
    ]
    if not target_quotes:
        return None
    # Investor descriptions and unrelated quotes cannot relabel this financing.
    # Raw model extraction remains cached; the normalized event uses target facts.
    quotes = target_quotes
    q = " ".join(quotes)
    nq = norm(q)
    # A company investing IN another entity is the investor, not the recipient.
    for recipient in re.finditer(
        r"\binvest(?:ment|s|ed|ing)?\s+(?:in|into)\s+([^.;]+)", nq
    ):
        if not any(
            re.match(re.escape(alias) + r"(?=\s*(?:[,;.]|$))", recipient.group(1))
            for alias in aliases(item)
        ):
            return None
    if not re.search(
        r"funding|financing|investment|credit facility|warehouse facility|equity|debt|\bseries [a-f]\b|\bseed round\b",
        nq,
    ):
        return None
    reasons = []
    if len(source_dates) > 1 or (
        ai_date and len(source_dates) == 1 and str(ai_date) != source_dates[0]
    ):
        reasons.append(
            "Conflicting source publication metadata or AI announcement date"
        )
    try:
        d = date.fromisoformat(published)
    except ValueError:
        d = None
    if not d or not date.today() - timedelta(days=180) <= d <= date.today():
        reasons.append("Undated, stale or future financing announcement")
    if published not in doc["published_dates"] and published not in dates_in(
        doc["text"][:1500]
    ):
        reasons.append("Announcement date is not evidenced by the source")
    # A page's publication/refresh timestamp never renews an explicitly old event.
    explicit_dates = [date.fromisoformat(value) for value in dates_in(q)]
    if any(
        value < date.today() - timedelta(days=180) or value > date.today()
        for value in explicit_dates
    ) or any(
        int(year) < date.today().year or int(year) > date.today().year
        for year in re.findall(r"\b(20\d{2})\b", q)
    ):
        reasons.append("Exact financing evidence describes an older or future event")
    kind = financing_type(q)
    if kind != "unknown_instrument" and candidate.get("funding_type") not in (
        None,
        kind,
    ):
        reasons.append("Financing type conflicts with the exact source quotes")
    event_key = digest([item["domain"], published, kind])
    return {
        "event_key": event_key,
        "signal_code": CODE,
        "trigger_class": "growth_financing",
        "funding_type": kind,
        "quotes": quotes,
        "source_url": url,
        "announcement_date": published,
        "publication_date": source_dates[0] if len(source_dates) == 1 else None,
        "date_basis": "source_publication"
        if published in source_dates
        else "exact_source_date",
        "event_date": None,
        "effective_date": None,
        "ai_announcement_date": ai_date,
        "ai_funding_type": candidate.get("funding_type"),
        "amount_display": candidate.get("amount_display")
        if candidate.get("amount_display") and norm(candidate["amount_display"]) in nq
        else None,
        "component_amounts": "undisclosed unless separately evidenced",
        "strength": "held" if reasons else "growth_context",
        "held_reasons": reasons,
        "source_text_sha256": hashlib.sha256(doc["text"].encode()).hexdigest(),
        "issuer_syndication": {
            "byline": "Target issuer via Business Wire",
            "original_release_urls": doc["wire_origins"],
        }
        if certified_syndication
        else None,
        "observed_at": datetime.now(UTC).isoformat(),
        "buying_need": "UNKNOWN",
        "hr_change_inferred": False,
        "user_approved": False,
    }


def size_source_identity(item, url, html):
    """Bind a safe-fetched company profile using its dedicated Website field."""
    from bs4 import BeautifulSoup

    host = (urlsplit(url).hostname or "").removeprefix("www.")
    if host == item["domain"] or host.endswith("." + item["domain"]):
        return {"basis": "first_party_source", "source_url": url}
    if not (host == "linkedin.com" or host.endswith(".linkedin.com")) or not urlsplit(
        url
    ).path.startswith("/company/"):
        return None
    soup = BeautifulSoup(html, "html.parser")
    title = (
        soup.title.get_text(" ", strip=True).split("|", 1)[0].strip()
        if soup.title
        else ""
    )
    if norm(title) not in aliases(item):
        return None
    for field in soup.select('[data-test-id="about-us__website"]'):
        label = field.find("dt")
        if not label or norm(label.get_text(" ", strip=True)) != "website":
            continue
        for link in field.select("dd a[href]"):
            visible = link.get_text(" ", strip=True)
            destination = link["href"]
            parsed = urlsplit(destination)
            if (
                parsed.hostname == "www.linkedin.com"
                or parsed.hostname == "linkedin.com"
            ) and parsed.path == "/redir/redirect":
                destination = (parse_qs(parsed.query).get("url") or [""])[0]
            targets = [urlsplit(value) for value in (visible, destination)]
            if all(
                value.scheme in {"http", "https"}
                and not value.username
                and not value.password
                and (value.hostname or "").removeprefix("www.") == item["domain"]
                for value in targets
            ):
                return {
                    "basis": "official_profile_dedicated_website",
                    "source_url": url,
                    "company_name": title,
                    "official_website": destination,
                    "html_sha256": hashlib.sha256(html.encode()).hexdigest(),
                }
    return None


def canonical_role(title):
    t = norm(title)
    if re.search(
        r"recruit|talent acquisition|hrbp|business partner|coordinator|assistant", t
    ):
        return ""
    for pattern, role in [
        (r"chief people(?: (?:and|&) culture)? officer", "Chief People Officer"),
        (r"chief human resources officer|\bchro\b", "Chief Human Resources Officer"),
        (r"\bvp(?: of)? people|vice president(?: of)? people", "VP People"),
        (r"head of (?:people|hr|human resources)", "Head of People"),
        (
            r"(?:hr|human resources|people) director|director,?(?: of)? (?:hr|human resources|people)",
            "HR Director",
        ),
    ]:
        if re.search(pattern, t):
            if "chief of staff" in t and (
                role != "VP People" or not re.search(r"&|\band\b", t)
            ):
                return ""
            return role
    return ""


def profile_document(html):
    """Keep primary profile identity and visible employment blocks together."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    doc = source_document(html)
    nodes = []

    def collect(value):
        if isinstance(value, dict):
            if value.get("@type") == "Person":
                nodes.append(value)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            collect(json.loads(script.string or script.get_text()))
        except (ValueError, TypeError):
            pass
    canonical = soup.select_one('link[rel="canonical"]')
    doc["profile_canonical"] = canonical.get("href", "") if canonical else ""
    doc["profile_people"] = nodes
    for tag in soup.select("script,style,nav,header,footer"):
        tag.decompose()
    visible = soup.get_text("\n", strip=True)
    # Remove only Markdown presentation syntax, never words or role facts.
    visible = re.sub(r"\[([^]\n]+)\]\([^\n)]*\)", r"\1", visible)
    doc["profile_lines"] = [
        re.sub(r"^\s*(?:[-*]\s+)?#{1,6}\s+", "", line).strip()
        for line in visible.splitlines()
        if line.strip()
    ]
    doc["profile_raw_sha256"] = hashlib.sha256(html.encode()).hexdigest()
    return doc


def current_profile_role(person, doc, item, role):
    def identity(url):
        parsed = urlsplit(str(url))
        host = parsed.hostname or ""
        return (
            parsed.path.rstrip("/").casefold()
            if parsed.scheme == "https"
            and (host == "linkedin.com" or host.endswith(".linkedin.com"))
            and parsed.path.startswith("/in/")
            and not parsed.username
            else ""
        )

    expected = identity(person.get("role_source_url"))
    if not expected or identity(doc.get("profile_canonical")) != expected:
        return None
    for node in doc.get("profile_people", []):
        urls = node.get("sameAs", [])
        urls = urls if isinstance(urls, list) else [urls]
        if norm(node.get("name")) != norm(person["name"]) or not any(
            identity(url) == expected for url in [node.get("url"), *urls]
        ):
            continue
        titles = node.get("jobTitle", [])
        titles = titles if isinstance(titles, list) else [titles]
        if role not in [canonical_role(title) for title in titles]:
            continue
        organizations = node.get("worksFor", [])
        organizations = (
            organizations if isinstance(organizations, list) else [organizations]
        )
        if not organizations or any(
            not isinstance(org, dict)
            or norm(org.get("name")) not in aliases(item)
            or (org.get("member") or {}).get("endDate")
            for org in organizations
        ):
            continue  # Unpaired titles across different employers are ambiguous.
        lines = doc.get("profile_lines", [])
        for index, line in enumerate(lines[:-2]):
            if canonical_role(line) != role or norm(lines[index + 1]) not in aliases(
                item
            ):
                continue
            current = re.match(
                r"^[a-z.]+\s+(20\d{2})\s*[-–—]\s*(?:present|prezent)\b",
                norm(lines[index + 2]),
            )
            if current and int(current[1]) <= date.today().year:
                return {
                    "name": person["name"],
                    "title": role,
                    "source_url": person["role_source_url"],
                    "source_quote": " | ".join(lines[index : index + 3]),
                    "verification": "Matching primary Person identity, same-employer roles and explicit current employment block",
                    "source_sha256": doc["profile_raw_sha256"],
                    "verified_at": datetime.now(UTC).isoformat(),
                }
    return None


def role_evidence(person, doc, item):
    role = canonical_role(person.get("title", ""))
    name = norm(person.get("name"))
    host = (urlsplit(person.get("role_source_url", "")).hostname or "").removeprefix(
        "www."
    )
    if not (
        host == item["domain"]
        or host.endswith("." + item["domain"])
        or (host == "linkedin.com" or host.endswith(".linkedin.com"))
        and "/in/" in person.get("role_source_url", "")
    ):
        return None
    if not role or name not in norm(doc["text"]):
        return None
    if (host == "linkedin.com" or host.endswith(".linkedin.com")) and doc.get(
        "profile_people"
    ):
        return current_profile_role(person, doc, item, role)
    t = norm(doc["text"])
    pattern = {
        "Chief People Officer": r"chief people(?: (?:and|&) culture)? officer",
        "HR Director": r"(?:hr|human resources|people) director|director,?(?: of)? (?:hr|human resources|people)",
    }.get(role, re.escape(norm(role)).replace(r"\ ", r"\s+"))
    positions = list(re.finditer(pattern, t))
    for pos in positions:
        nearby = t[max(0, pos.start() - 150) : pos.end() + 150]
        if re.search(r"former|previously|used to", nearby):
            continue
        names = list(re.finditer(r"(?<!\w)" + re.escape(name) + r"(?!\w)", t))
        bound = False
        for found in names:
            between = (
                t[found.end() : pos.start()]
                if found.end() <= pos.start()
                else t[pos.end() : found.start()]
                if pos.end() <= found.start()
                else "not_bound"
            )
            if len(between) <= 90 and all(
                w
                in {
                    "as",
                    "is",
                    "our",
                    "the",
                    "chief",
                    "of",
                    "staff",
                    "and",
                    "at",
                    "accounting",
                    "officer",
                }
                for w in re.findall(r"[a-z]+", between)
            ):
                bound = True
        # A personal profile must bind THIS expanded role to THIS employer.
        # Its page title/name cannot borrow a role at another company.
        employer_tail = t[pos.end() : pos.end() + 160].lstrip()
        employer_names = "|".join(re.escape(a) for a in aliases(item))
        target_employer = bool(
            re.match(
                r"(?:at\s+|for\s+)?(?:"
                + employer_names
                + r")(?=\s*(?:[.;|•]|present\b|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\s+20\d{2}|$))",
                employer_tail,
            )
        )
        personal_profile = host == "linkedin.com" or host.endswith(".linkedin.com")
        explicit_foreign = (
            bool(re.match(r"(?:at|for)\s+", employer_tail)) and not target_employer
        )
        if personal_profile and not target_employer or explicit_foreign:
            continue
        if bound:
            return {
                "name": person["name"],
                "title": role,
                "source_url": person["role_source_url"],
                "source_quote": doc["text"][max(0, pos.start() - 80) : pos.end() + 80],
                "verified_at": datetime.now(UTC).isoformat(),
            }
        if (
            name in norm(doc["title"])
            and personal_profile
            and target_employer
            and "present" in t[pos.start() : pos.end() + 250]
            and any(a in t[pos.start() : pos.end() + 250] for a in aliases(item))
        ):
            return {
                "name": person["name"],
                "title": role,
                "source_url": person["role_source_url"],
                "verification": "Named own profile with role/employer/Present timeline",
                "verified_at": datetime.now(UTC).isoformat(),
            }
    return None


async def funding_status(state, config):
    async with (
        state._connect() as db,
        db.execute(
            "SELECT value FROM settings WHERE key LIKE 'funding:entry:%' ORDER BY rowid"
        ) as cur,
    ):
        records = [json.loads(r[0]) for r in await cur.fetchall()]
    for r in records:
        hold = await relationship_hold(
            state, r["payload"], config, origin=r.get("origin")
        )
        if hold:
            r.update(status="held_relationship", relationship_hold=hold, concept=None)
        r["current_relationship_hold"] = hold
        r["priority_admitted"] = is_fund_alert(r["payload"], r.get("origin"))
        r["admission_route"] = (
            "fund_alert" if r["priority_admitted"] else "ordinary_funding_research"
        )
    records.sort(
        key=lambda r: (
            not bool(r.get("concept") and not r["current_relationship_hold"]),
            not r["priority_admitted"],
            r["payload"]["name"].casefold(),
        )
    )
    return {
        "records": records,
        "queued": sum(r["status"] == "queued" for r in records),
        "priority_source_count": sum(
            is_fund_alert(r["payload"], r.get("origin")) for r in records
        ),
        "total": len(records),
        "mode": "research_only",
        "snapshot_note": "Dated CRM tool-read snapshot; no live CRM sync or sending approval",
    }


class FundingResearch:
    def __init__(
        self,
        state,
        config,
        brain,
        *,
        fetcher=None,
        fallback_credits=0,
        progress=None,
        stop_event=None,
        runtime_env=None,
        runtime_run_id=None,
    ):
        self.state, self.config, self.brain = state, config, brain
        self.fetcher = fetcher
        self.fallback_credits = min(max(fallback_credits, 0), 5)
        self.run_id = runtime_run_id or "funding-source-initial"
        self.progress, self.stop_event = progress, stop_event
        if runtime_env is not None:
            self.fallback_credits = min(
                runtime_env.context_dev_source_daily_credits,
                runtime_env.context_dev_daily_credits,
            )
        self.traces = []

    async def _stage(self, item, person, concept):
        """Put the concept in the Outbox for review; a failed lookup keeps
        the concept and never fails the funding row."""
        from harvey.config import load_env
        from harvey.outbox_handoff import stage_concept

        try:
            company = await self.state.get_company_by_domain(item["domain"])
            return await stage_concept(
                self.state, self.config, load_env(),
                company_id=company.id if company else "", domain=item["domain"],
                company_name=item["name"], person_name=person["name"],
                person_title=person["title"], concept=concept,
                source_url=person.get("role_source_url", ""),
            )
        except Exception as exc:
            return {"status": "error", "reason": type(exc).__name__}

    async def fetch(self, url):
        key = "funding:source:" + hashlib.sha256(url.encode()).hexdigest()
        cached = json.loads(await self.state.get_setting(key) or "{}")
        if (
            cached
            and (datetime.now(UTC) - timestamp(cached["at"])).total_seconds() < 86400
        ):
            return cached["html"]
        if self.fetcher:
            return await self.fetcher(url)
        try:
            async with public_http_client(timeout=20) as client:
                response = await client.get(url)
            if (
                response.status_code == 200
                and len(response.content) < 2000000
                and (
                    "html" in response.headers.get("content-type", "")
                    or "text" in response.headers.get("content-type", "")
                )
            ):
                html = response.text
            else:
                raise ValueError("Public source not readable")
        except UnsafeURLError:
            raise
        except Exception:
            if not self.fallback_credits:
                raise
            from html import escape

            from harvey.config import load_env
            from harvey.integrations.context_people import ContextSource

            env = load_env().model_copy(
                update={"context_dev_run_credits": self.fallback_credits}
            )
            result = await ContextSource(self.state, env, self.run_id).scrape(url)
            html = (
                "<title>"
                + escape(str(result["metadata"].get("title") or ""))
                + "</title><article>"
                + escape(result["markdown"])
                + "</article>"
            )
            self.traces.append(
                {
                    "url": url,
                    "request_id": result["request_id"],
                    "credits": result.get(
                        "credits_consumed_this_call", result["credits_consumed"]
                    ),
                }
            )
        await self.state.set_setting(
            key,
            json.dumps({"html": html, "at": datetime.now(UTC).isoformat()}),
        )
        return html

    async def process(self, limit=2, *, lease_owner=None, domains=None):
        require("funding_intake")
        await enable_research_only(self.state)
        if not 1 <= limit <= 10:
            raise ValueError("Process one to ten funding companies")
        owner = lease_owner or uuid.uuid4().hex
        now = datetime.now(UTC)
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT value FROM settings WHERE key='hr:research:lease'"
            ) as cur:
                row = await cur.fetchone()
            if (
                row
                and timestamp(json.loads(row[0])["lease_until"]) > now
                and json.loads(row[0])["owner"] != lease_owner
            ):
                return {"status": "already_running", "processed": 0}
            await db.execute(
                "INSERT INTO settings(key,value) VALUES ('hr:research:lease',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (
                    json.dumps(
                        {
                            "owner": owner,
                            "lease_until": (now + timedelta(minutes=15)).isoformat(),
                            "journal_key": "funding:intake",
                        }
                    ),
                ),
            )
            await db.commit()
        report = {"processed": 0, "records": [], "context_calls": []}
        try:
            rows = (await funding_status(self.state, self.config))["records"]

            def priority(row):
                band = re.fullmatch(
                    r"(\d+)\s*[-–—]\s*(\d+)",
                    str((row["payload"].get("firmographics") or {}).get("size") or ""),
                )
                fit = bool(band and 150 <= int(band[1]) <= int(band[2]) <= 1500)
                return (
                    bool(row.get("processed_at")),
                    not fit,
                    not bool(row["payload"].get("public_senior_people")),
                    row.get("processed_at", ""),
                    row["payload"]["name"],
                )

            rows.sort(
                key=lambda row: (
                    not is_fund_alert(row["payload"], row.get("origin")),
                    not bool(row["payload"].get("public_senior_people")),
                    *priority(row),
                )
            )
            for row in rows:
                if self.stop_event and self.stop_event.is_set():
                    break
                if report["processed"] >= limit:
                    break
                if domains and row["payload"]["domain"] not in domains:
                    continue
                if row["status"] == "held_relationship":
                    continue
                if (
                    row.get("processed_at")
                    and not row.get("policy_review_due")
                    and (now - timestamp(row["processed_at"])).total_seconds() < 86400
                ):
                    continue
                item = row["payload"]
                if self.progress:
                    await self.progress(
                        {
                            "phase": "funding",
                            "company": item["name"],
                            "processed": report["processed"],
                            "total": limit,
                        }
                    )
                row["status"] = "processing"
                await self.state.set_setting(
                    "funding:entry:" + row["id"], json.dumps(row)
                )
                try:
                    async with asyncio.timeout(180):
                        await self._company(row)
                except Exception as exc:  # noqa: BLE001 — record a per-company hold; never retry or send
                    row.update(
                        status="held_source",
                        hold_reason=type(exc).__name__
                        + ": source or evidence unavailable",
                    )
                row["processed_at"] = datetime.now(UTC).isoformat()
                row["policy_review_due"] = False
                await self.state.set_setting(
                    "funding:entry:" + row["id"], json.dumps(row)
                )
                report["processed"] += 1
                report["records"].append(
                    {
                        "company": item["name"],
                        "company_id": row.get("company_id"),
                        "domain": item["domain"],
                        "status": row["status"],
                        "concept": bool(row.get("concept")),
                    }
                )
                async with self.state._connect() as db:
                    async with db.execute(
                        "SELECT value FROM settings WHERE key='hr:research:lease'"
                    ) as cur:
                        lease = json.loads((await cur.fetchone())[0])
                    if lease["owner"] != owner:
                        raise ValueError("Research lease ownership changed")
                await self.state.set_setting(
                    "hr:research:lease",
                    json.dumps(
                        {
                            "owner": owner,
                            "lease_until": (
                                datetime.now(UTC) + timedelta(minutes=15)
                            ).isoformat(),
                            "journal_key": "funding:intake",
                        }
                    ),
                )
            report["context_calls"] = self.traces
            await self.state.set_setting("funding:last_run", json.dumps(report))
            return report
        finally:
            async with self.state._connect() as db:
                async with db.execute(
                    "SELECT value FROM settings WHERE key='hr:research:lease'"
                ) as cur:
                    row = await cur.fetchone()
                if not lease_owner and row and json.loads(row[0])["owner"] == owner:
                    await self.state.set_setting(
                        "hr:research:lease",
                        json.dumps(
                            {
                                "owner": owner,
                                "lease_until": datetime.now(UTC).isoformat(),
                                "journal_key": "funding:intake",
                            }
                        ),
                    )

    async def _company(self, row):
        item = row["payload"]
        hold = await relationship_hold(
            self.state, item, self.config, origin=row.get("origin")
        )
        if hold:
            row.update(status="held_relationship", hold_reason=hold)
            return
        company = await self.state.get_company_by_domain(item["domain"])
        if not company:
            company = Company(
                name=item["name"],
                domain=item["domain"],
                website=item.get("website") or "https://" + item["domain"],
                source="crm_funding_research",
                source_url=item["funding_events"][0]["source_url"],
            )
            await self.state.add_company(company)
        row["company_id"] = company.id
        verified = []
        docs = {}
        for source in list(
            dict.fromkeys(e["source_url"] for e in item["funding_events"])
        )[:3]:
            doc = funding_document(await self.fetch(source))
            docs[source] = doc
            cache = "funding:extract:" + digest([source, doc])
            extracted = json.loads(await self.state.get_setting(cache) or "null")
            if extracted is None:
                from harvey.untrusted import UNTRUSTED_RULE, fence

                extracted = await self.brain.think_json(
                    'Extract this company’s actual financing announcement. Return JSON {"quotes":["exact continuous source quote, 3–25 words, include company/self subject and financing action","type evidence quote if needed"],"announcement_date":"YYYY-MM-DD or null","funding_type":"mixed_equity_debt|equity|debt_facility|warehouse_facility|credit_provider_financing|unknown_instrument","amount_display":"exact source amount wording or null"}. Do not label credit financing or warehouse capacity equity. Investment alone does not establish equity; use unknown_instrument unless the exact target financing clause explicitly proves the instrument. A combined total is not an equity component amount. Use actual source publication/event date, never capture date. Target: '
                    + item["name"]
                    + ". Source metadata dates:"
                    + json.dumps(doc["published_dates"])
                    + "\n"
                    + UNTRUSTED_RULE
                    + "\n"
                    + fence(doc["text"][:18000], "untrusted public financing source"),
                    agent="funding_research",
                    task="Funding source facts",
                )
                await self.state.set_setting(cache, json.dumps(extracted))
            if isinstance(extracted, dict):
                event = validate_funding(item, extracted, doc, source)
                if event:
                    verified.append(event)
        row["events"] = verified
        active = [e for e in verified if e["strength"] == "growth_context"]
        if not active:
            row.update(
                status="held_evidence",
                hold_reason="No dated company financing event passed native source validation",
            )
            return
        from harvey.signals import seed_signal_catalog

        await seed_signal_catalog(self.state)
        for event in active:
            key = "funding:event:" + event["event_key"]
            if not await self.state.get_setting(key):
                oid = uuid.uuid4().hex
                async with self.state._connect() as db:
                    await db.execute(
                        "INSERT INTO observations(id,company_id,signal_code,collector,value_num,value_text,confidence,evidence_url,observed_at,run_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            oid,
                            company.id,
                            CODE,
                            "funding_intake",
                            1,
                            json.dumps(event),
                            0.9,
                            event["source_url"],
                            event["observed_at"],
                            "funding-intake",
                        ),
                    )
                    await db.execute(
                        "INSERT INTO settings(key,value) VALUES (?,?)", (key, oid)
                    )
                    await db.commit()
        if is_fund_alert(item, row.get("origin")):
            fit_holds = []
            row.update(
                fit_status="fund_alert_priority",
                fit_holds=[],
                context_facts=item.get("firmographics") or {},
                priority_reason="Fund-alert priority admission; company size, country and sector are context only",
            )
        else:
            fit = item.get("firmographics") or {}
            size = fit.get("size")
            size_url = fit.get("size_source_url")
            fit_holds = []
            if not size or not size_url:
                fit_holds.append("Company size evidence missing")
            else:
                size_html = await self.fetch(size_url)
                identity = size_source_identity(item, size_url, size_html)
                if not identity:
                    raise ValueError(
                        "Size source must identify this employer through its official Website field"
                    )
                row["firmographic_source_identity"] = identity
                size_doc = source_document(size_html)
                band = re.fullmatch(r"(\d+)\s*[-–—]\s*(\d+)", str(size))
                literal = (
                    re.escape(str(size)).replace("–", "[-–—]").replace(r"\-", "[-–—]")
                )
                size_match = re.search(literal, norm(size_doc["text"]))
                if (
                    not band
                    or not (150 <= int(band[1]) <= int(band[2]) <= 1500)
                    or not size_match
                    or not re.search(
                        r"employee|company size|workforce",
                        norm(size_doc["text"])[
                            max(0, size_match.start() - 60) : size_match.end() + 60
                        ],
                    )
                ):
                    fit_holds.append("Size band not independently evidenced")
            countries = fit.get("target_countries") or []
            country_text = norm(" ".join(doc["text"] for doc in docs.values()))
            mapping = {
                "UK": r"london|united kingdom",
                "US": r"new york|united states",
                "NL": r"amsterdam|netherlands",
                "SG": r"singapore",
            }
            if not any(
                c in mapping and re.search(mapping[c], country_text) for c in countries
            ):
                fit_holds.append("Target operating country evidence missing")
            row["fit_holds"] = fit_holds
            row["fit_status"] = (
                "user_review_pending" if not fit_holds else "held_firmographics"
            )
            if fit_holds:
                row.update(
                    status="held_firmographics", hold_reason="; ".join(fit_holds)
                )
                return
        person = None
        for p in item.get("public_senior_people", [])[:3]:
            if not canonical_role(p.get("title", "")):
                continue
            person = role_evidence(
                p, profile_document(await self.fetch(p["role_source_url"])), item
            )
            if person:
                break
        row["senior_person"] = person
        if fit_holds:
            row.update(status="held_firmographics", hold_reason="; ".join(fit_holds))
            return
        if not person:
            row.update(
                status="contact_research_needed",
                hold_reason="Current named senior People/HR source proof missing",
            )
            return
        concept_key = "funding:concept:" + digest(
            [
                item["domain"],
                sorted(e["announcement_date"] for e in active),
                person["name"],
            ]
        )
        cached = await self.state.get_setting(concept_key)
        if cached:
            row.update(concept=json.loads(cached), status="pending_review")
            return
        from harvey.config import load_env
        from harvey.research_budget import reserve_concept
        from harvey.untrusted import UNTRUSTED_RULE, fence

        await reserve_concept(
            self.state, concept_key, load_env().hr_research_daily_concepts
        )
        knowledge = (
            self.brain.load_skills_for_agent("writer")
            if hasattr(self.brain, "load_skills_for_agent")
            else ""
        )
        if not knowledge:
            raise ValueError("Confirmed product guidance is required")
        prompt = (
            "Write a short English conditional research EMAIL CONCEPT, subject/body JSON only. Greeting Hi "
            + person["name"].split()[0]
            + ", one exact financing fact with honest instrument/mixed total/date, "
            + load_pack().funding.capability
            + ", one neutral employee-process question, sign "
            + signature(self.config)
            + ". Under90words. Funding is GROWTH CONTEXT, NOT an HR change, hiring need, available HR budget or buying intent. Do not imply funding creates HR pain. No resources, links, assets, meetings/calendar, email addresses, internal research labels. All fit/user approvals pending. "
            + UNTRUSTED_RULE
            + "\n"
            + fence(knowledge, "confirmed product guidance")
            + "\n"
            + fence(json.dumps(active), "verified financing context")
        )
        from harvey.permission_campaign import permission_offer

        offer = await permission_offer(
            self.state, person["name"].split()[0], company=item["name"], funded=True
        )
        concept = offer or await self.brain.think_json(
            prompt, agent="writer", task="Funding growth concept"
        )

        def invalid(concept):
            return (
                not isinstance(concept, dict)
                or set(concept) - {"subject", "body"}
                or not isinstance(concept.get("subject"), str)
                or not concept.get("subject", "").strip()
                or "@" in concept.get("subject", "")
                or not isinstance(concept.get("body"), str)
                or not concept["body"].startswith("Hi " + person["name"].split()[0])
                or (not offer and self.config.persona.company.strip().casefold()
                    not in concept["body"].casefold())
                or not concept["body"].rstrip().endswith(signature(self.config))
                or concept["body"].count("?") != 1
                or len(concept["body"].split()) > 90
                or re.search(
                    r"@|https?://|calendar|book a|whitepaper|worksheet|RESEARCH PREVIEW",
                    concept["body"],
                    re.IGNORECASE,
                )
            )

        if not offer and not invalid(concept):
            # Rewrite with the operator's writing skill; a rewrite that
            # breaks a rule above keeps the original.
            polished = (await humanize(
                self.brain, [concept], agent="writer",
                enabled=humanizer_enabled(self.config),
            ))[0]
            if not invalid(polished):
                concept = polished
        if invalid(concept):
            raise ValueError("No valid conditional address-free concept returned")
        concept.update(
            id=concept_key,
            recipient_name=person["name"],
            recipient_title=person["title"],
            trigger_class="growth_financing",
            research_only=True,
            send_ready=False,
            user_reviewed=False,
            user_approved=False,
            company_fit="fund_alert_priority"
            if is_fund_alert(item, row.get("origin"))
            else "pending_review",
            source="fund_alert"
            if is_fund_alert(item, row.get("origin"))
            else "ordinary_funding_research",
            hr_need="UNKNOWN",
            source_urls=[e["source_url"] for e in active],
        )
        concept["outbox"] = await self._stage(item, person, concept)
        await self.state.set_setting(concept_key, json.dumps(concept))
        row.update(concept=concept, status="pending_review")
