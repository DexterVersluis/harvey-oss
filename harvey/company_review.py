"""Explicit company research approval consumed by native Context Scout.

Review records authorize lookup, never sending. Existing relationships and
company reply/suppression states cannot be overridden by a review checkbox.
"""

import ipaddress
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit


class CompanyReviewError(ValueError):
    pass


def _domain(value):
    if not isinstance(value, str):
        raise CompanyReviewError("A company domain is required.")
    value = value.lower().strip().removeprefix("www.").rstrip(".")
    if (
        len(value) > 253
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", value)
        or "." not in value
    ):
        raise CompanyReviewError("Use the company domain shown on its record.")
    if value.endswith((".local", ".localhost", ".internal")) or ".." in value:
        raise CompanyReviewError("Use a public company domain.")
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return value
    raise CompanyReviewError("Use a public company domain.")


def _evidence(values, domain):
    if not isinstance(values, list) or not 1 <= len(values) <= 10:
        raise CompanyReviewError("Add one to ten public source links.")
    result = []
    firstparty = False
    for value in values:
        if not isinstance(value, str) or len(value) > 2000:
            raise CompanyReviewError("Use valid public HTTPS source links.")
        try:
            url = urlsplit(value.strip())
            host = _domain(url.hostname or "")
            if (
                url.scheme != "https"
                or url.username
                or url.password
                or url.port not in (None, 443)
            ):
                raise ValueError
        except (ValueError, CompanyReviewError):
            raise CompanyReviewError(
                "Use valid public HTTPS source links without credentials."
            ) from None
        firstparty |= host == domain or host.endswith("." + domain)
        if value.strip() not in result:
            result.append(value.strip())
    if not firstparty:
        raise CompanyReviewError("Include a source on the company’s own website.")
    return result


async def approve_company_people(state, company_id, body, config):
    if not isinstance(body, dict) or set(body) - {
        "domain",
        "headcount",
        "company_country",
        "source_urls",
        "confirm_review",
    }:
        raise CompanyReviewError("Check the company review fields.")
    domain = _domain(body.get("domain"))
    headcount = body.get("headcount")
    country = body.get("company_country")
    from harvey.send_window import country_code, _country_names, _clean

    country = country_code(country)
    if not country:
        raise CompanyReviewError(
            "Enter a valid company operating country, such as UK or GB."
        )
    allowed_countries = {
        country_code(c) or _country_names().get(_clean(c), "")
        for c in getattr(config.icp, "geography", [])
    }
    if allowed_countries - {""} and country not in allowed_countries:
        raise CompanyReviewError(
            "The company operating country is outside your configured target geography."
        )
    evidence = str(headcount) if type(headcount) is int else headcount
    match = (
        re.fullmatch(
            r"(?:~|about\s+)?(\d+)(?:\s*[-–]\s*(\d+))?(?:\s*\(estimate\))?",
            evidence.strip(),
            re.I,
        )
        if isinstance(evidence, str)
        else None
    )
    if not match or not 1 <= int(match[1]) <= int(match[2] or match[1]) <= 1000000:
        raise CompanyReviewError(
            "Enter an evidenced employee count, range, or estimate, such as 201–500 or 243 (estimate)."
        )
    low, high = int(match[1]), int(match[2] or match[1])
    size = re.search(r"(\d+)\s*[-–]\s*(\d+)", config.icp.company_size or "")
    if size and not (int(size[1]) <= low and high <= int(size[2])):
        raise CompanyReviewError(
            "The employee count or range is outside your configured target range."
        )
    if body.get("confirm_review") is not True:
        raise CompanyReviewError(
            "Confirm that you reviewed target fit and existing relationships."
        )
    sources = _evidence(body.get("source_urls"), domain)
    record = {
        "approved": True,
        "domain": domain,
        "headcount_evidence": evidence.strip(),
        "company_country": country,
        "source_urls": sources,
        "relationships_screened": True,
        "scope": "people research only; no sending approval",
    }
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(
            "SELECT domain FROM companies WHERE id=?", (company_id,)
        ) as cursor:
            company = await cursor.fetchone()
        if not company:
            raise KeyError("Company not found.")
        if _domain(company[0]) != domain:
            raise CompanyReviewError(
                "The domain changed; reopen the company before approving."
            )
        async with db.execute(
            "SELECT value FROM settings WHERE key='context:relationship_holds'"
        ) as cursor:
            held = await cursor.fetchone()
        try:
            snapshot = json.loads(held[0]) if held else {}
            domains = snapshot["domains"]
            observed = datetime.fromisoformat(
                snapshot["observed_at"].replace("Z", "+00:00")
            )
            age = (datetime.now(timezone.utc) - observed).total_seconds()
            valid = (
                snapshot.get("reviewed") is True
                and isinstance(domains, list)
                and bool(domains)
                and 0 <= age <= 30 * 86400
            )
        except (KeyError, ValueError, TypeError):
            valid = False
        if not valid:
            raise CompanyReviewError(
                "Relationship exclusions need a current review before approving new companies."
            )
        if any(
            domain == _domain(d)
            or domain.endswith("." + _domain(d))
            or _domain(d).endswith("." + domain)
            for d in domains
        ):
            raise CompanyReviewError(
                "This company is held because it matches an existing relationship."
            )
        async with db.execute(
            "SELECT 1 FROM prospects WHERE (company_id=? OR lower(email) LIKE ?) AND status IN ('opted_out','replied','meeting','closed','lost') LIMIT 1",
            (company_id, "%@" + domain),
        ) as cursor:
            answered = await cursor.fetchone()
        if answered:
            raise CompanyReviewError(
                "This company already replied or is suppressed; review it separately."
            )
        key = "context:qualified:" + company_id
        async with db.execute(
            "SELECT value FROM settings WHERE key=?", (key,)
        ) as cursor:
            old = await cursor.fetchone()
        if old:
            try:
                previous = json.loads(old[0])
                if all(previous.get(k) == v for k, v in record.items()):
                    return previous
            except (ValueError, AttributeError):
                pass
        record["reviewed_at"] = datetime.now(timezone.utc).isoformat()
        await db.execute(
            "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP",
            (key, json.dumps(record)),
        )
        await db.commit()
    return record
