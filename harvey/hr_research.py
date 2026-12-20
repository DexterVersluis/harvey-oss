"""Bounded public HR-change research. This module never imports a mail sender.

Exact source quotes and source dates survive into normalized observations.
Observed time is not event time. Vacancies, people identity and funding do not
create HR buying intent. No background worker or sending permission is implied.
"""

import hashlib
import json
import re
import uuid
from datetime import date, datetime, timezone, timedelta
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from harvey.humanize import humanize, humanizer_enabled
from harvey.public_http import public_http_client
from harvey.untrusted import fence, UNTRUSTED_RULE

CODES = {
    "HR_LEADERSHIP_CHANGE": "Senior HR leadership appointment or promotion",
    "HR_PROCESS_INITIATIVE": "Employee HR process or systems initiative",
    "ORGANIZATIONAL_CHANGE": "Organizational change context",
}
WINDOW_DAYS = 180
MAX_SOURCES = 12
RESEARCH_REASON = "Research-only: awaiting your review; no messages will be sent"


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def norm(text):
    return " ".join(str(text or "").split()).casefold()


def day(value):
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def source_document(html):
    soup = BeautifulSoup(html, "html.parser")
    published = set()
    social_authors = []
    canonical_tag = soup.find("link", rel="canonical")
    canonical_url = canonical_tag.get("href") if canonical_tag else None

    def social_posts(value):
        if isinstance(value, list):
            for item in value:
                yield from social_posts(item)
        elif isinstance(value, dict):
            types = value.get("@type", [])
            if "SocialMediaPosting" in ([types] if isinstance(types, str) else types):
                authors = value.get("author", [])
                for author in authors if isinstance(authors, list) else [authors]:
                    if (
                        isinstance(author, dict)
                        and author.get("@type") == "Person"
                        and isinstance(author.get("name"), str)
                    ):
                        social_authors.append(
                            {
                                "name": author["name"],
                                "text": str(value.get("headline") or "")
                                + " "
                                + str(value.get("articleBody") or ""),
                                "url": value.get("url")
                                or value.get("@id")
                                or canonical_url,
                                "publication_date": day(
                                    value.get("datePublished")
                                ).isoformat()
                                if day(value.get("datePublished"))
                                else None,
                            }
                        )
            for child in value.values():
                if isinstance(child, (dict, list)):
                    yield from social_posts(child)

    for tag in soup.select(
        'meta[property="article:published_time"], meta[itemprop="datePublished"], meta[name="pubdate"], meta[name="date"], time[datetime]'
    ):
        found = day(tag.get("content") or tag.get("datetime"))
        if found:
            published.add(found.isoformat())
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            list(social_posts(json.loads(script.string or script.get_text())))
        except (ValueError, TypeError):
            pass
        for found in re.findall(
            r'"datePublished"\s*:\s*"([^" ]+)', script.string or script.get_text()
        ):
            if day(found):
                published.add(day(found).isoformat())
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for tag in soup.select("script,style,nav,footer,header"):
        tag.decompose()
    headings = [tag.get_text(" ", strip=True) for tag in soup.select("h1,h2,h3")[:12]]
    text = soup.get_text(" ", strip=True)
    return {
        "text": " ".join(text.split()),
        "title": title,
        "published_dates": sorted(published),
        "headings": headings,
        "social_authors": social_authors,
    }


def dates_in(text):
    result = set(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text))
    months = "January February March April May June July August September October November December".split()
    for month in months:
        for pattern, fmt in [
            (rf"\b{month}\s+\d{{1,2}},?\s+\d{{4}}\b", "%B %d %Y"),
            (rf"\b\d{{1,2}}\s+{month}\s+\d{{4}}\b", "%d %B %Y"),
        ]:
            for value in re.findall(pattern, text, re.I):
                try:
                    result.add(
                        datetime.strptime(value.replace(",", ""), fmt)
                        .date()
                        .isoformat()
                    )
                except ValueError:
                    pass
    return {v for v in result if day(v)}


def person_role_bound(subject, quote):
    q = norm(quote)
    name = norm(subject)
    if name not in q:
        name = name.split()[-1]
    names = list(re.finditer(r"(?<!\w)" + re.escape(name) + r"(?!\w)", q))
    roles = list(
        re.finditer(
            r"chief people officer|chief human resources officer|head of people(?: operations)?|hr director",
            q,
        )
    )
    links = {
        "as",
        "to",
        "the",
        "role",
        "of",
        "our",
        "new",
        "is",
        "was",
        "has",
        "been",
        "appointed",
        "promoted",
        "named",
        "will",
        "be",
        "becomes",
        "became",
        "joins",
        "join",
        "effective",
        "on",
        "from",
    }
    for n in names:
        for r in roles:
            if n.end() <= r.start():
                between = q[n.end() : r.start()]
            elif r.end() <= n.start():
                between = q[r.end() : n.start()]
            else:
                continue
            if len(between) <= 80 and all(
                w in links for w in re.findall(r"[a-z]+", between)
            ):
                return True
    return False


def repair_source_quote(candidate, document):
    """Choose a better CONTIGUOUS source window, never synthesize a quote."""
    if candidate.get("signal_code") != "HR_LEADERSHIP_CHANGE":
        return candidate
    subject = str(candidate.get("event_subject") or "").split()
    if not subject:
        return candidate
    role = re.compile(
        r"chief people officer|chief human resources officer|head of people|hr director",
        re.I,
    )
    action = re.compile(r"appoint\w*|promot\w*|named|will lead", re.I)
    original = candidate.get("quote", "")
    if not role.search(original):
        return candidate  # never borrow another executive's People title
    if role.search(original) and action.search(original):
        return candidate
    words = document["text"].split()
    for start in range(len(words)):
        quote = " ".join(words[start : start + 25])
        if (
            norm(subject[-1]) in norm(quote)
            and role.search(quote)
            and action.search(quote)
        ):
            return {**candidate, "quote": quote}
    return candidate


def validate_event(company, candidate, document, url, *, today=None):
    """Validate untrusted extracted facts; absent/future dates never become today."""
    today = today or date.today()
    code = candidate.get("signal_code")
    quote = candidate.get("quote")
    subject = candidate.get("event_subject")
    if (
        code not in CODES
        or not isinstance(quote, str)
        or not 3 <= len(quote.split()) <= 25
    ):
        return None
    text = norm(document["text"])
    q = norm(quote)
    company_name = norm(company["name"])
    self_role = r"(?:chief people officer|chief human resources officer|head of people(?: operations)?|hr director)"
    self_author = any(
        norm(item.get("name")) == norm(subject)
        and q in norm(item.get("text"))
        and (
            item.get("url")
            and urlsplit(str(item["url"]))._replace(query="", fragment="")
            == urlsplit(url)._replace(query="", fragment="")
        )
        for item in document.get("social_authors", [])
    ) and bool(
        re.search(r"\bi(?:['’]ve| have|['’]m| am)?\b.{0,90}\bjoin(?:ed|ing)?\b", q)
    )
    self_role_binding = bool(
        self_author
        and re.search(
            r"\bi(?:['’]ve| have|['’]m| am)?\s+(?:joined|joining)\s+"
            + re.escape(company_name)
            + r"\s+as\s+"
            + self_role
            + r"\b",
            q,
        )
    )
    if (
        q not in text
        or not isinstance(subject, str)
        or len(subject.strip()) < 3
        or (
            norm(subject) not in q
            and not (norm(subject).split()[-1] in q and norm(subject) in text)
            and not self_author
        )
    ):
        return None
    company_name = norm(company["name"])
    identity = company_name in norm(document["title"]) or company_name in q
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    if not identity and host != company["domain"].removeprefix("www."):
        return None
    published = day(candidate.get("publication_date"))
    event = day(candidate.get("event_date"))
    effective = day(candidate.get("effective_date"))
    reasons = []
    primary_social_dates = {
        item.get("publication_date")
        for item in document.get("social_authors", [])
        if item.get("url")
        and urlsplit(str(item["url"]))._replace(query="", fragment="")
        == urlsplit(url)._replace(query="", fragment="")
        and item.get("publication_date")
    }
    if (
        document.get("social_authors")
        and published
        and published.isoformat() not in primary_social_dates
    ):
        reasons.append(
            "Publication date is not bound to the primary social post URL/node"
        )
    if published and published.isoformat() not in document["published_dates"]:
        reasons.append("Publication date is not supported by source metadata")
    if event:
        # An announcement date may be equal to its verified publication date;
        # an actual different event/start date must appear in the source text.
        if event.isoformat() not in dates_in(document["text"]) and event != published:
            reasons.append("Event date is not supported by the source")
    if effective and effective.isoformat() not in dates_in(document["text"]):
        reasons.append("Effective date is not supported by the source")
    anchor = event or published
    if not anchor:
        reasons.append("Undated event; observed time is not an event date")
    elif (
        anchor > today
        or (published and published > today)
        or (effective and effective > today)
    ):
        reasons.append("Future event or effective date")
    elif anchor < today - timedelta(days=WINDOW_DAYS):
        reasons.append("Outside the 180-day research window")
    # Explicit dates close to the quote may contradict a recent page timestamp.
    start = text.index(q)
    near = text[max(0, start - 180) : start + len(q) + 180]
    explicit = dates_in(near)
    sentence_start = max(text.rfind(mark, 0, start) for mark in (".", "!", "?")) + 1
    endings = [text.find(mark, start + len(q)) for mark in (".", "!", "?")]
    sentence_end = min([p for p in endings if p >= 0] or [len(text)])
    event_sentence = text[sentence_start:sentence_end]
    if any(day(v) < today - timedelta(days=WINDOW_DAYS) for v in explicit) or any(
        int(y) < today.year for y in re.findall(r"\b(20\d{2})\b", event_sentence)
    ):
        reasons.append("Nearby source date describes an older event")
    employee = bool(
        re.search(
            r"\b(employee|employees|workforce|colleague|colleagues|human resources|chief people|people officer|people team|hr|chro)\b",
            q,
        )
    )
    external = bool(
        re.search(r"\b(customer|merchant|client|kyc|payment processing)\b", q)
    )
    internal = bool(
        re.search(
            r"\b(our employees|our people|internal hr|employee onboarding|employee learning|our workforce)\b",
            q,
        )
    )
    if external and not internal:
        reasons.append(
            "Customer/merchant/client scope is not an employee HR initiative"
        )
    if code == "HR_LEADERSHIP_CHANGE":
        if not person_role_bound(subject, quote) and not self_role_binding:
            reasons.append(
                "Named person is not bound to the senior People/HR role in this quote"
            )
        if not re.search(
            r"\b(appoint\w*|promot\w*|named|join(?:ed|ing|s)?|welcom\w*|will lead)\b", q
        ):
            reasons.append("No evidenced appointment or promotion")
        if not re.search(
            r"\b(chief people officer|chief human resources officer|chro|head of (?:people|hr|human resources)|(?:hr|people|human resources) director|vice president.{0,15}(?:people|human resources))\b",
            q,
        ):
            reasons.append(
                "No explicit senior People/HR function; CPO alone is ambiguous"
            )
    elif code == "HR_PROCESS_INITIATIVE":
        genre = norm(document["title"] + " " + " ".join(document.get("headings", [])))
        duties = re.search(
            r"\b(responsibilities|duties|job description|role responsibilities|what you(?:'ll| will) do|you will|you'll|your role|role includes|responsible for)\b",
            q,
        )
        role_page = re.search(
            r"\b(job description|role responsibilities|responsibilities|job opening|vacancy|what you(?:'ll| will) do|your role)\b",
            genre,
        ) or (
            re.search(r"/(?:careers|jobs|vacancies)/", urlsplit(url).path, re.I)
            and re.search(
                r"\b(manager|coordinator|specialist|business partner|recruiter|director|head of)\b",
                genre,
            )
            and not re.search(
                r"\b(announces?|launched|launches|redesigned|introduced|implemented)\b",
                genre,
            )
        )
        if duties or role_page:
            reasons.append(
                "Routine role responsibilities are not an announced employee HR project"
            )
        if not employee or not re.search(
            r"\b(implemented|launch(?:ed|es)|roll(?:ed|ing) out|redesign(?:ed|s)|migrat(?:ed|es)|transformed|introduc(?:ed|es)|announced|(?:is|are) implementing)\b",
            q,
        ):
            reasons.append("No evidenced employee HR process change")
    elif not re.search(
        r"\b(merger|acquis\w*|new office|restructur\w*|workforce|employees)\b", q
    ):
        reasons.append("No evidenced organizational change")
    if re.search(r"\b(vacancy|vacancies|we are hiring|job opening|apply now)\b", q):
        reasons.append("A vacancy alone is not an HR-change event")
    # A publisher's domain/title is provenance, not proof it owns a project
    # described in a customer story. Bind the changed employer to the event.
    genre = norm(document["title"] + " " + " ".join(document.get("headings", [])))
    story = bool(
        re.search(
            r"customer.?stor|client.?stor|case.?stud|merchant.?stor",
            genre + " " + urlsplit(url).path,
        )
    )
    action = r"appoint\w*|promot\w*|announc\w*|launch\w*|implement\w*|redesign\w*|roll\w*|introduc\w*|migrat\w*|transform\w*|expand\w*|restructur\w*|acquir\w*|open\w*|welcom\w*"
    bridge = r"\s*(?:(?:has|have|had|today|recently|is|are|now|will|formally|officially)\s+){0,4}"
    named_actor = bool(
        re.search(
            re.escape(company_name) + r"\b" + bridge + r"(?:" + action + r")\b", q
        )
    )
    headline_actor = bool(
        not story
        and re.search(
            re.escape(company_name) + r"\b" + bridge + r"(?:" + action + r")\b", genre
        )
        and re.search(r"people|human resources|\bhr\b|executive leadership", genre)
    )
    first_party = host == company["domain"].removeprefix("www.") or host.endswith(
        "." + company["domain"].removeprefix("www.")
    )
    internal_actor = (
        first_party
        and not story
        and bool(
            re.search(
                r"\b(?:we|our people team|our hr team|our company)\b"
                + bridge
                + r"(?:"
                + action
                + r")\b",
                q,
            )
        )
    )
    # Explicit [person] as [expanded HR role] at [employer] binds the
    # employer even when the welcome is published by the named person.
    role = self_role
    employers = re.findall(role + r"\s+(?:at|for|of)\s+([^!.,;]+)", q)
    employer_matches = [
        bool(re.fullmatch(re.escape(company_name), value.strip()))
        for value in employers
    ]
    role_at_company = bool(
        employers and all(employer_matches) and person_role_bound(subject, quote)
    )
    author_joined_company = self_role_binding
    if employers and not all(employer_matches):
        reasons.append("Explicit HR-role employer differs from the target company")
    if (
        not named_actor
        and not internal_actor
        and not (
            code == "HR_LEADERSHIP_CHANGE"
            and (role_at_company or author_joined_company)
        )
        and not (code == "HR_LEADERSHIP_CHANGE" and headline_actor)
    ):
        reasons.append("Changed employer is not bound to this company's event evidence")
    strength = "context" if code == "ORGANIZATIONAL_CHANGE" else "strong"
    if reasons:
        strength = "held"
    # Independent of URL and fetch time; conservatively deduplicates a named
    # person's same role change across copied announcements/publication dates.
    event_key = hashlib.sha256(
        (
            company["domain"].lower()
            + "|"
            + code
            + "|"
            + re.sub(r"\W+", " ", norm(subject))
        ).encode()
    ).hexdigest()
    role = re.search(
        r"chief people officer|chief human resources officer|head of people(?: operations)?|head of human resources|hr director",
        quote,
        re.I,
    )
    return {
        "person_title": role.group(0) if role else "",
        "signal_code": code,
        "event_subject": subject.strip(),
        "quote": quote.strip(),
        "publication_date": published.isoformat() if published else None,
        "event_date": event.isoformat() if event else None,
        "effective_date": effective.isoformat() if effective else None,
        "observed_at": now_iso(),
        "event_type": code,
        "scope": "employee_hr"
        if code != "ORGANIZATIONAL_CHANGE"
        else "organization_context",
        "strength": strength,
        "confidence": 0.9
        if strength == "strong"
        else 0.6
        if strength == "context"
        else 0.0,
        "independent_event_key": event_key,
        "source_url": url,
        "source_urls": [url],
        "date_basis": "event" if event else "publication" if published else "unknown",
        "held_reasons": reasons,
        "server_validation_version": 1,
        "actor_grammar_version": 2,
        "publication_source_kind": "SocialMediaPosting.datePublished"
        if primary_social_dates
        else "source_metadata",
        "source_author_names": [
            item["name"] for item in document.get("social_authors", [])
        ],
        "source_text_sha256": hashlib.sha256(document["text"].encode()).hexdigest(),
        "claim_limits": "Observed change is not proof of buying need, budget or product dissatisfaction.",
    }


async def research_only(state):
    return await state.get_setting("research_only") == "1"


RELEASED = "research_only_released"


async def enable_research_only(state):
    """Lock delivery while research runs, until the operator released the
    lock once; after that, research rounds leave sending alone."""
    if await state.get_setting(RELEASED):
        return
    await state.set_setting("research_only", "1")
    await state.set_setting("sending_paused", RESEARCH_REASON)


async def persist_event(state, company_id, record):
    """Atomically bind one independent event to one normalized observation."""
    key = "hr:event:" + record["independent_event_key"]
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("SELECT value FROM settings WHERE key=?", (key,)) as cur:
            old = await cur.fetchone()
        if old:
            async with db.execute(
                "SELECT value_text FROM observations WHERE id=?", (old[0],)
            ) as cur:
                row = await cur.fetchone()
            previous = json.loads(row[0])
            prior_record = previous.copy()
            previous_urls = set(previous.get("source_urls", []))
            previous["source_urls"] = list(
                dict.fromkeys(previous.get("source_urls", []) + record["source_urls"])
            )
            # Revalidate an extraction against the SAME unchanged source.
            # Preserve audit history on either semantic upgrade or downgrade.
            same_source = (
                previous.get("source_text_sha256") == record.get("source_text_sha256")
                and previous.get("publication_date") == record.get("publication_date")
                and previous.get("event_date") == record.get("event_date")
            )
            verified_actor_recheck = (
                prior_record.get("strength") == "held"
                and prior_record.get("held_reasons")
                == ["Changed employer is not bound to this company's event evidence"]
                and record.get("strength") == "strong"
                and record.get("actor_grammar_version") == 2
                and prior_record.get("server_validation_version")
                == record.get("server_validation_version")
                == 1
                and previous_urls.intersection(record.get("source_urls", []))
                and all(
                    prior_record.get(field) == record.get(field)
                    for field in (
                        "quote",
                        "publication_date",
                        "event_date",
                        "effective_date",
                    )
                )
                and re.fullmatch(
                    r"[a-f0-9]{64}", prior_record.get("source_text_sha256", "")
                )
                and re.fullmatch(r"[a-f0-9]{64}", record.get("source_text_sha256", ""))
            )
            if (same_source or verified_actor_recheck) and previous.get(
                "strength"
            ) != record.get("strength"):
                record["evidence_history"] = previous.get("evidence_history", []) + [
                    {
                        k: prior_record.get(k)
                        for k in (
                            "quote",
                            "strength",
                            "held_reasons",
                            "observed_at",
                            "source_text_sha256",
                            "source_urls",
                            "publication_date",
                            "event_date",
                            "effective_date",
                        )
                    }
                ]
                record["source_urls"] = previous["source_urls"]
                previous = record
            await db.execute(
                "UPDATE observations SET value_text=? WHERE id=?",
                (json.dumps(previous), old[0]),
            )
            await db.commit()
            return False
        oid = uuid.uuid4().hex
        await db.execute(
            "INSERT INTO observations(id,company_id,signal_code,collector,value_num,value_text,confidence,evidence_url,observed_at,run_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                oid,
                company_id,
                record["signal_code"],
                "hr_change",
                1 if record["strength"] == "strong" else 0,
                json.dumps(record),
                record["confidence"],
                record["source_url"],
                record["observed_at"],
                "hr-research",
            ),
        )
        await db.execute("INSERT INTO settings(key,value) VALUES(?,?)", (key, oid))
        await db.commit()
        return True


async def events(state):
    async with state._connect() as db:
        async with db.execute(
            "SELECT o.company_id,o.value_text FROM observations o JOIN settings s ON s.value=o.id AND s.key LIKE 'hr:event:%' WHERE o.collector='hr_change'"
        ) as cur:
            rows = await cur.fetchall()
    result = {}
    for company_id, text in rows:
        try:
            r = json.loads(text)
        except ValueError:
            continue
        anchor = day(r.get("event_date") or r.get("publication_date"))
        if r.get("strength") != "held" and (
            not anchor
            or not date.today() - timedelta(days=WINDOW_DAYS) <= anchor <= date.today()
        ):
            r = {
                **r,
                "strength": "held",
                "held_reasons": ["Evidence is no longer inside the 180-day window"],
            }
        result.setdefault(company_id, []).append(r)
    return result


async def eligible_company(state, company_id, config):
    if not getattr(config.icp, "require_hr_change", False):
        return True
    if not company_id:
        return False
    try:
        review = json.loads(
            await state.get_setting("context:qualified:" + company_id) or "{}"
        )
    except ValueError:
        return False
    if not review.get("approved") or not review.get("relationships_screened"):
        return False
    return bool(await strong_evidence_for_company(state, company_id))


async def strong_evidence_for_company(state, company_id):
    return [
        r
        for r in (await events(state)).get(company_id, [])
        if r["strength"] == "strong"
    ]


async def lead_review(state, config):
    from harvey.agents.scout import Scout
    from harvey.config import EnvConfig

    policy = Scout(None, state, config, EnvConfig())
    result = []
    for cid, records in (await events(state)).items():
        company = await state.get_company(cid)
        if not company:
            continue
        qualified = json.loads(
            await state.get_setting("context:qualified:" + cid) or "{}"
        )
        strong = [r for r in records if r["strength"] == "strong"]
        buyers = [
            p
            for p in await state.get_contacts_for_company(cid)
            if policy._title_matches_icp(p.title)
            and p.status not in ("held_research", "opted_out", "closed", "lost")
        ]
        status = (
            "held"
            if not strong
            else "company_fit_review"
            if not qualified.get("approved")
            else "buyer_identity_review"
            if not buyers
            else "review_ready"
        )
        preview = (
            json.loads(await state.get_setting("hr:preview:" + cid) or "null")
            if strong
            else None
        )
        async with state._connect() as db:
            async with db.execute(
                "SELECT key,value FROM settings WHERE key LIKE ? ORDER BY rowid DESC",
                ("hr:preview_candidate:" + cid + ":%",),
            ) as cursor:
                pending_previews = [
                    {**json.loads(value), "id": key}
                    for key, value in await cursor.fetchall()
                ]
        result.append(
            {
                "pending_previews": pending_previews,
                "company_id": cid,
                "company": company.name,
                "domain": company.domain,
                "status": status,
                "events": records,
                "senior_buyers": [
                    {
                        "id": p.id,
                        "name": p.full_name(),
                        "title": p.title,
                        "email_verified": p.email_status == "verified",
                    }
                    for p in buyers
                ],
                "preview": preview,
                "rank_reason": "Employee HR initiative"
                if any(r["signal_code"] == "HR_PROCESS_INITIATIVE" for r in strong)
                else "Senior HR leadership change"
                if strong
                else "Context only or held; not a qualified lead",
                "buying_intent": "UNKNOWN",
            }
        )
    result.sort(
        key=lambda x: (
            {
                "review_ready": 0,
                "buyer_identity_review": 1,
                "company_fit_review": 2,
                "held": 3,
            }[x["status"]],
            0 if x["rank_reason"] == "Employee HR initiative" else 1,
            x["company"],
        )
    )
    return result


class HrResearch:
    def __init__(self, state, config, brain, *, fetcher=None):
        self.state, self.config, self.brain = state, config, brain
        self.fetcher = fetcher
        import uuid

        self.source_run_id = "hr-source-" + uuid.uuid4().hex
        self.scrape_attempts = 0
        self.search_attempts = 0
        self.max_search_attempts = 3
        self.max_scrape_attempts = 3
        self.env_override = None
        self.source_run_credit_limit = None
        self.cover_query_lanes = False

    def source_env(self):
        from harvey.config import load_env

        base = self.env_override or load_env()
        return base.model_copy(
            update={
                "context_dev_run_credits": min(
                    base.context_dev_source_daily_credits,
                    self.source_run_credit_limit
                    or base.context_dev_source_daily_credits,
                )
            }
        )

    async def fetch(self, url):
        if self.fetcher:
            self.last_fetch_info = {
                "url": url,
                "method": "fixture",
                "fresh": False,
                "credits_this_call": 0,
            }
            return await self.fetcher(url)
        from harvey.public_http import UnsafeURLError

        try:
            async with public_http_client(timeout=15) as client:
                response = await client.get(url)
            if (
                response.status_code == 200
                and len(response.content) <= 2000000
                and (
                    "html" in response.headers.get("content-type", "")
                    or "text" in response.headers.get("content-type", "")
                )
            ):
                self.last_fetch_info = {
                    "url": url,
                    "method": "public_http",
                    "fresh": True,
                    "credits_this_call": 0,
                }
                return response.text
        except UnsafeURLError:
            raise
        except Exception:
            pass
        from harvey.integrations.context_people import ContextSource
        from html import escape

        if self.scrape_attempts >= self.max_scrape_attempts:
            raise ValueError(
                "Source-retrieval fallback ceiling reached for this bounded company run"
            )
        self.scrape_attempts += 1
        result = await ContextSource(
            self.state, self.source_env(), self.source_run_id
        ).scrape(url)
        self.last_fetch_info = {
            "url": url,
            "method": "context_markdown",
            "fresh": not result.get("cache_hit", False),
            "request_id": result["request_id"],
            "cache_hit": result.get("cache_hit", False),
            "credits_this_call": result.get(
                "credits_consumed_this_call", result["credits_consumed"]
            ),
        }
        markdown = result["markdown"]
        title = str(result["metadata"].get("title") or "")
        # Source-visible leading datelines are distinct from fetch time.
        leading = markdown[:1800]
        visible_dates = dates_in(leading)
        metas = "".join(
            '<meta property="article:published_time" content="' + d + '">'
            for d in visible_dates
        )
        await self.state.set_setting(
            "hr:source_fetch:" + hashlib.sha256(url.encode()).hexdigest(),
            json.dumps(
                {
                    "method": "context_markdown",
                    "request_id": result["request_id"],
                    "credits": result.get(
                        "credits_consumed_this_call", result["credits_consumed"]
                    ),
                    "visible_dateline_candidates": sorted(visible_dates),
                }
            ),
        )
        return (
            "<html><head><title>"
            + escape(title)
            + "</title>"
            + metas
            + "</head><article>"
            + escape(markdown)
            + "</article></html>"
        )

    async def discover(self, company_id, *, paid_search_limit=3):
        """Bounded leadership/process/learning lanes, with metered fallbacks."""
        from harvey.agents.scout import Scout
        from harvey.config import EnvConfig
        from harvey.integrations.context_people import ContextWeb

        company = await self.state.get_company(company_id)
        if not company:
            raise ValueError("Company not found")
        scout = Scout(None, self.state, self.config, EnvConfig())
        queries = [
            (
                "hr_leadership",
                f'site:{company.domain} "Chief People Officer" appointment',
            ),
            (
                "employee_process",
                f"site:{company.domain} employee onboarding HR transformation initiative",
            ),
            (
                "employee_learning",
                f"site:{company.domain} employee learning development HR platform project",
            ),
        ]
        lanes = {name: [] for name, _ in queries}
        trace = []

        def usable(url, paid=False):
            if not isinstance(url, str):
                return False
            parsed = urlsplit(url)
            host = (parsed.hostname or "").lower().removeprefix("www.")
            domain = company.domain.lower().removeprefix("www.")
            issuers = ("globenewswire.com", "businesswire.com", "prnewswire.com")
            return (
                parsed.scheme in ("http", "https")
                and not parsed.username
                and not parsed.password
                and (
                    not paid
                    or host == domain
                    or host.endswith("." + domain)
                    or any(host == x or host.endswith("." + x) for x in issuers)
                )
            )

        for lane, query in queries:
            try:
                results = await scout._search_duckduckgo(query)
                lanes[lane] = list(
                    dict.fromkeys(
                        urlsplit(url)._replace(fragment="").geturl()
                        for _, url in results
                        if usable(url)
                    )
                )
                trace.append(
                    {
                        "lane": lane,
                        "query": query,
                        "provider": "free_ddg",
                        "results": len(lanes[lane]),
                        "credits_this_call": 0,
                    }
                )
            except Exception as exc:
                trace.append(
                    {
                        "lane": lane,
                        "provider": "free_ddg",
                        "error": type(exc).__name__,
                        "credits_this_call": 0,
                    }
                )
            if not self.cover_query_lanes and sum(map(len, lanes.values())) >= 6:
                break
        client = ContextWeb(self.state, self.source_env(), self.source_run_id)
        for lane, query in queries:
            any_free = any(lanes.values())
            if lanes[lane] or (any_free and not self.cover_query_lanes):
                continue
            if self.search_attempts >= min(self.max_search_attempts, paid_search_limit):
                break
            self.search_attempts += 1
            try:
                page = await client.search(query)
                lanes[lane].extend(
                    urlsplit(item["url"])._replace(fragment="").geturl()
                    for item in page["results"]
                    if usable(item.get("url"), paid=True)
                )
                trace.append(
                    {
                        "lane": lane,
                        "query": query,
                        "provider": "context_search",
                        "request_id": page["request_id"],
                        "cache_hit": page.get("cache_hit", False),
                        "credits_this_call": page.get(
                            "credits_consumed_this_call", page["credits_consumed"]
                        ),
                        "results": len(lanes[lane]),
                    }
                )
            except Exception as exc:
                trace.append(
                    {
                        "lane": lane,
                        "query": query,
                        "provider": "context_search",
                        "error": type(exc).__name__,
                        "credits_this_call": None,
                    }
                )
                break  # No retries after usage/auth/budget uncertainty.
            if lanes[lane] and not self.cover_query_lanes:
                break
        # Balanced pages keep process/learning evidence from being buried by
        # several leadership results. A provided URL is still untrusted data.
        urls = (
            [company.source_url]
            if company.source_url and usable(company.source_url)
            else []
        )
        for index in range(6):
            for lane, _ in queries:
                if index < len(lanes[lane]) and lanes[lane][index] not in urls:
                    urls.append(lanes[lane][index])
        await self.state.set_setting(
            "hr:discovery:" + company_id,
            json.dumps(
                {"source_urls": urls[:6], "attempts": trace, "observed_at": now_iso()}
            ),
        )
        return urls[:6]

    async def collect(self, company_id, urls, *, candidates=None):
        from harvey.signals import seed_signal_catalog

        await enable_research_only(self.state)
        await seed_signal_catalog(self.state)
        confirmed = await self.state.confirmed_signal_codes()
        company = await self.state.get_company(company_id)
        if not company:
            raise ValueError("Company not found")
        if not urls:
            urls = await self.discover(company_id)
            if not urls:
                report = {
                    "company_id": company_id,
                    "fetched": 0,
                    "inserted": 0,
                    "rejected": [
                        {
                            "reason": "Free discovery returned no usable URLs; provide a public HR news source."
                        }
                    ],
                    "mode": "research_only",
                    "running": False,
                    "finished_at": now_iso(),
                }
                await self.state.set_setting("hr:last_run", json.dumps(report))
                await self.state.set_setting(
                    "hr:last_run:" + company_id, json.dumps(report)
                )
                return report
        if not isinstance(urls, list) or not 1 <= len(urls) <= MAX_SOURCES:
            raise ValueError("Use one to twelve public source URLs per bounded run")
        report = {
            "company_id": company_id,
            "fetched": 0,
            "inserted": 0,
            "rejected": [],
            "mode": "research_only",
            "running": True,
            "sources": [],
            "observations": [],
        }
        for url in list(dict.fromkeys(urls)):
            try:
                if not isinstance(url, str) or urlsplit(url).scheme not in (
                    "http",
                    "https",
                ):
                    raise ValueError("Use a public source URL")
                document = source_document(await self.fetch(url))
                report["fetched"] += 1
                extraction_key = (
                    "hr:extract:"
                    + hashlib.sha256(
                        (company.domain + json.dumps(document, sort_keys=True)).encode()
                    ).hexdigest()
                )
                cached = await self.state.get_setting(extraction_key)
                report["sources"].append(
                    {
                        **getattr(self, "last_fetch_info", {"url": url}),
                        "extraction_cache_hit": bool(cached),
                    }
                )
                extracted = (candidates or {}).get(url)
                if extracted is None and cached:
                    extracted = json.loads(cached)
                if extracted is None:
                    prompt = (
                        "Extract actual employee HR changes for "
                        + company.name
                        + '. Return JSON {"events":[{"signal_code":"HR_LEADERSHIP_CHANGE|HR_PROCESS_INITIATIVE|ORGANIZATIONAL_CHANGE","event_subject":"exact named person or project in quote","quote":"exact continuous source quote, 3–25 words","publication_date":"YYYY-MM-DD or null","event_date":"actual YYYY-MM-DD or null","effective_date":"YYYY-MM-DD or null"}]}. Ignore vacancies/funding/customer/merchant onboarding as HR initiatives. Use only source-supported dates; NEVER use observed/current time. Publication metadata dates: '
                        + json.dumps(document["published_dates"])
                        + "\n"
                        + UNTRUSTED_RULE
                        + "\n"
                        + fence(document["text"][:18000], "public source")
                    )
                    answer = await self.brain.think_json(
                        prompt, agent="hr_research", task="Extract HR evidence"
                    )
                    if not isinstance(answer, dict):
                        # A failed or unparsable call is not "no events": cache
                        # nothing, so the next round extracts this source again.
                        raise ValueError("HR evidence extraction returned no JSON")
                    extracted = answer.get("events", [])
                    await self.state.set_setting(extraction_key, json.dumps(extracted))
                if not isinstance(extracted, list):
                    extracted = []
                for candidate in extracted[:5]:
                    if (
                        not isinstance(candidate, dict)
                        or candidate.get("signal_code") not in confirmed
                    ):
                        continue
                    candidate = repair_source_quote(candidate, document)
                    record = validate_event(
                        {"name": company.name, "domain": company.domain},
                        candidate,
                        document,
                        url,
                    )
                    if record:
                        report["observations"].append(
                            {
                                k: record.get(k)
                                for k in (
                                    "independent_event_key",
                                    "signal_code",
                                    "event_subject",
                                    "person_title",
                                    "strength",
                                    "held_reasons",
                                    "publication_date",
                                    "event_date",
                                )
                            }
                        )
                        report["inserted"] += int(
                            await persist_event(self.state, company_id, record)
                        )
                    else:
                        report["rejected"].append(
                            {
                                "url": url,
                                "reason": "Quote/type/company evidence could not be verified",
                            }
                        )
            except Exception as exc:
                report["rejected"].append(
                    {
                        "url": url,
                        "reason": type(exc).__name__
                        + ": source extraction unavailable",
                    }
                )
        report["running"] = False
        report["finished_at"] = now_iso()
        await self.state.set_setting("hr:last_run", json.dumps(report))
        await self.state.set_setting("hr:last_run:" + company_id, json.dumps(report))
        return report

    async def preview(
        self,
        company_id,
        *,
        person_name="",
        person_title="",
        store_key=None,
        product_grounded=False,
    ):
        strong = await strong_evidence_for_company(self.state, company_id)
        if not strong:
            raise ValueError("A fresh verified employee HR-change event is required")
        if not any(
            norm(r["event_subject"]) == norm(person_name)
            and norm(person_title) in norm(r["quote"])
            for r in strong
        ):
            raise ValueError(
                "Preview recipient must match the named role in verified source evidence"
            )
        from harvey.agents.scout import Scout
        from harvey.config import EnvConfig

        if not Scout(None, self.state, self.config, EnvConfig())._title_matches_icp(
            person_title
        ):
            raise ValueError("An evidenced senior People/HR role is required")
        cached = json.loads(
            await self.state.get_setting(store_key or "hr:preview:" + company_id)
            or "null"
        )
        if cached and cached.get("evidence_keys") == [
            r["independent_event_key"] for r in strong
        ]:
            return cached
        company = await self.state.get_company(company_id)
        # No fake Prospect, email address or sendable Outbox row is created.
        prompt = (
            "Draft a short RESEARCH PREVIEW, not send-ready. Recipient: "
            + person_name
            + "; evidenced title: "
            + person_title
            + "; company: "
            + company.name
            + '. Company fit, actual address and buying need are UNCONFIRMED. Use one factual HR-change observation then one neutral question about the current employee/People priorities. Under70words, lowercase subject2–5words. No product pitch, imagined pain, resource, calendar or meeting. No email address fields. Return JSON {"subject":"...","body":"..."}.\n'
            + UNTRUSTED_RULE
            + "\n"
            + fence(json.dumps(strong), "verified HR source facts")
        )
        if product_grounded:
            knowledge = (
                self.brain.load_skills_for_agent("writer")
                if hasattr(self.brain, "load_skills_for_agent")
                else ""
            )
            brand = self.config.persona.company.strip()
            if not knowledge or not brand:
                raise ValueError(
                    "Confirmed product knowledge is required for a product-grounded concept"
                )
            prompt = (
                "Write a real, short English email CONCEPT for user review, not a generic research question. Recipient: "
                + person_name
                + ", "
                + person_title
                + " at "
                + company.name
                + ". Start Hi "
                + person_name.split()[0]
                + ", then one supported HR source fact, one relevant confirmed "
                + brand
                + " employee capability, and one neutral question. Sign "
                + self.config.persona.name.split()[0]
                + ". Under90words; subject2–5words. Company fit/buying need/budget UNKNOWN; ask conditionally, never invent pain, a project or replacement need. No assets, links, calendar, meeting or email address. Do NOT put RESEARCH PREVIEW or internal labels inside the message. Return ONLY subject/body JSON. "
                + UNTRUSTED_RULE
                + "\n"
                + fence(knowledge, "confirmed product guidance")
                + "\n"
                + fence(json.dumps(strong), "verified HR source facts")
            )
        if product_grounded or store_key:
            from harvey.research_budget import reserve_concept
            limit = self.env_override.hr_research_daily_concepts if self.env_override else 10
            await reserve_concept(self.state, store_key or "hr:preview:" + company_id, limit)
        from harvey.permission_campaign import permission_offer

        offer = await permission_offer(
            self.state, person_name.split()[0], company=company.name,
            company_id=company_id, domain=company.domain or "", person_name=person_name,
            person_title=person_title, home=company.location or "",
        )
        answer = offer or await self.brain.think_json(
            prompt, agent="writer", task="Research-only HR preview"
        )

        def problem(answer):
            if product_grounded and not offer and isinstance(answer, dict):
                body = str(answer.get("body") or "")
                if (
                    not body.startswith("Hi " + person_name.split()[0])
                    or self.config.persona.company.casefold() not in body.casefold()
                    or not body.rstrip().endswith(self.config.persona.name.split()[0])
                    or "RESEARCH PREVIEW" in body.upper()
                ):
                    return "Product concept needs greeting, confirmed product relevance and sender sign-off"
            if (
                not isinstance(answer, dict)
                or set(answer) - {"subject", "body"}
                or not answer.get("subject")
                or not answer.get("body")
                or not isinstance(answer["subject"], str)
                or not isinstance(answer["body"], str)
                or re.search(
                    r"\b[^\s@]+@[^\s@]+\b", answer["body"] + " " + answer["subject"]
                )
                or len(answer["body"].split()) > 90
                or answer["body"].count("?") != 1
                or re.search(
                    r"whitepaper|worksheet|download|calendar|book a|schedule a|https?://",
                    answer["body"],
                    re.I,
                )
            ):
                return "No valid address-free research preview was returned"
            return ""

        if not offer and not problem(answer):
            # Rewrite with the operator's writing skill; a rewrite that
            # breaks a rule above keeps the original.
            polished = (await humanize(
                self.brain, [answer], agent="writer",
                enabled=humanizer_enabled(self.config),
            ))[0]
            if not problem(polished):
                answer = polished
        if problem(answer):
            raise ValueError(problem(answer))
        result = {
            **answer,
            "company_fit": "pending_review",
            "research_only": True,
            "send_ready": False,
            "recipient_name": person_name,
            "recipient_title": person_title,
            "evidence_keys": [r["independent_event_key"] for r in strong],
        }
        await self.state.set_setting(
            store_key or "hr:preview:" + company_id, json.dumps(result)
        )
        return result


def research_brain(state, config):
    """Reuse the already installed project-owned Codex runtime, when present."""
    from harvey.brain import Brain
    from harvey.paths import PROJECT_ROOT

    brain = Brain(state, config.brain)
    local = PROJECT_ROOT / ".agents" / "runtime" / "bin" / "codex"
    if brain.provider == "codex" and local.is_file():
        from harvey.codex import CodexClient, CodexQuotaClient

        brain.codex = CodexClient(
            model=brain.model,
            reasoning_effort=config.brain.reasoning_effort,
            codex_path=str(local),
        )
        brain.quota = CodexQuotaClient(brain.codex)
    return brain
