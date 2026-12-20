"""Stage a research concept in the Outbox for the operator to review.

A research round writes concepts without an address. This finds the
recipient's address and adds the concept as a ``pending_review`` Outbox
item, so the operator approves or rejects it there. Nothing is sent:
the research-only lock and the sending pause still hold delivery.
"""

import json
import logging
from datetime import datetime, timezone

from harvey.integrations import email_finder as ef
from harvey.integrations.email_finder import find_email
from harvey.collectors.people import strip_name_credentials
from harvey.gate import deliverable_statuses, grade_on_domain
from harvey.models.prospect import Prospect
from harvey.outbox_senders import assign_senders
from harvey.sending_mode import initial_outbox_status
from harvey.signal_hooks import PLAN, log_offer

logger = logging.getLogger(__name__)

KEY = "outbox_handoff:"


def _norm(text):
    return " ".join(str(text or "").casefold().split())


async def _pattern_first(first, last, domain, env, state, founder=False):
    """Try the common address patterns with the verifier first; spend a
    Hunter search (find_email) only when none of them is confirmed.
    Founders of small companies are often just first@, so that goes first."""
    mx_host = await ef.get_mx_host(domain)
    if not mx_host:
        return ef.EmailResult(email="", status="invalid", mx_type="none")
    mx_type = ef.classify_mx(mx_host)
    candidates = ef.generate_patterns(first, last, domain)[:5]
    if founder:
        candidates.sort(key=lambda c: c != ef.build_email("{f}", first, last, domain))
    for candidate in candidates:
        status, catch_all = await ef._verify_candidate(candidate, mx_type, env)
        if status == "verified":
            return ef.EmailResult(email=candidate, status=status, mx_type=mx_type)
        if catch_all or status == "risky":
            # Every address "exists" on a catch-all domain; the verifier
            # cannot tell which is right, so let find_email pick the pattern.
            break
    return await find_email(first, last, domain, verify=True, env=env, state=state)


async def stage_concept(
    state, config, env, *, company_id, domain, company_name,
    person_name, person_title, concept, source_url="", email="", founder=False,
):
    """Find the address and add the concept to the Outbox once.

    Returns {"status": "staged" | "already_staged" | "no_address" | "unverified", ...}.
    A verified address is staged with its grade; a risky (catch-all) one
    too only with channels.email.send_to_risky. Anything else (a guess, or
    risky while that is off) is refused by the send gate, so the concept is
    parked with everything needed to stage it once a verifier confirms the
    address (address_retry.retry_parked).
    """
    key = KEY + _norm(domain) + ":" + _norm(person_name)
    done = json.loads(await state.get_setting(key) or "null")
    if done and done.get("status") in ("staged", "already_staged"):
        return {**done, "status": "already_staged"}
    # "Ana Maria Example": addresses use the first and the family name.
    # "Ana Example FCIPD": the qualification is not the family name.
    parts = strip_name_credentials(person_name).split() or person_name.split()
    first, last = parts[0], parts[-1] if len(parts) > 1 else ""
    result = None
    if email:
        # An address already on record (CRM) is verified, not trusted.
        mx_host = await ef.get_mx_host(domain)
        if mx_host:
            status, _ = await ef._verify_candidate(email, ef.classify_mx(mx_host), env)
            if status != "invalid":
                result = ef.EmailResult(email=email, status=status, mx_type=ef.classify_mx(mx_host))
    if result is None:
        result = await _pattern_first(first, last.strip(), domain, env, state, founder=founder)
    if result.email and result.status == "verified" and await state.is_catch_all_domain(result.email):
        # Checked after the search, which records a catch-all domain it meets.
        result = ef.EmailResult(email=result.email, status=grade_on_domain(result.status, True),
                                mx_type=result.mx_type)
    if not result.email or result.status == "invalid":
        outcome = {"status": "no_address", "email_status": result.status}
        await state.set_setting(key, json.dumps(outcome))
        return outcome
    if result.status not in deliverable_statuses(config):
        outcome = {
            "status": "unverified", "to_email": result.email, "email_status": result.status,
            "args": {
                "company_id": company_id, "domain": domain, "company_name": company_name,
                "person_name": person_name, "person_title": person_title, "concept": concept,
                "source_url": source_url, "email": email, "founder": founder,
            },
        }
        await state.set_setting(key, json.dumps(outcome))
        logger.info(f"Outbox handoff: {company_name} / {person_name} → parked, address unverified")
        return outcome
    prospect_id = await state.add_prospect(Prospect(
        company_id=company_id,
        first_name=first,
        last_name=last,
        email=result.email,
        email_verified=result.status == "verified",
        email_status=result.status,
        title=person_title,
        seniority="c_suite" if "chief" in person_title.casefold() else "",
        department="hr",
        source="hr_research",
        source_url=source_url,
        company=company_name,
    ))
    item_id = await state.add_outbox_item(
        prospect_id=prospect_id,
        to_email=result.email,
        subject=concept["subject"],
        body=concept["body"],
        send_at=datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        **initial_outbox_status(config),
        provider=config.channels.email.provider,
    )
    outcome = {
        "status": "staged" if item_id else "already_staged",
        "outbox_id": item_id or "",
        "to_email": result.email,
        "email_status": result.status,
    }
    await state.set_setting(key, json.dumps(outcome))
    if item_id and concept.get("offer") not in (None, PLAN):
        await log_offer(state, concept["offer"], company_name)
    if item_id and await state.list_mailboxes():
        try:
            await assign_senders(state, config, outbox_id=item_id)
        except Exception as exc:
            # The item stays waiting; the daily assign-senders run retries it.
            logger.warning(f"Outbox handoff: sender assignment failed: {exc}")
    logger.info(f"Outbox handoff: {company_name} / {person_name} → {outcome['status']}")
    return outcome
