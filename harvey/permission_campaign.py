"""Opt-in permission campaign: offer the campaign pack's plan, or a topic
asset when a sourced signal fits better (see signal_hooks).

Off unless ``features.permission_campaign`` is on in the campaign pack AND
the operator switched the campaign on (setting ``campaign:permission_blueprint``).

The asset itself goes out in a later follow-up, never in this first email.
"""

SETTING = "campaign:permission_blueprint"
BODY = """Hi {first_name},

{opener}

{ask}

{signature}"""


def _single_line(value) -> str:
    return value.strip() if isinstance(value, str) and "\n" not in value and "\r" not in value else ""


async def permission_offer(state, first_name, company="", funded=False, founder=False,
                           company_id="", domain="", person_name="", person_title="", home=""):
    """Personal only where it adds something: one relevant, sourced signal
    (see signal_hooks), else a rotating general variant. Funding amounts and
    instruments stay out; funding never becomes a hiring claim beyond
    "more people usually".
    """
    from harvey.signal_hooks import ask, choose_hook

    from harvey.campaign import enabled, signature

    if not enabled("permission_campaign") or await state.get_setting(SETTING) != "1":
        return None
    first_name = _single_line(first_name)
    if not first_name:
        raise ValueError("A known recipient first name is required")
    company = _single_line(company)
    hook = await choose_hook(
        state, company_id=company_id, domain=domain, company=company,
        person_name=_single_line(person_name), person_title=_single_line(person_title),
        home=home, funded=funded and bool(company), founder=founder,
    )
    seed = (domain or company) + ":" + first_name
    return {
        "subject": hook["subject"],
        "body": BODY.format(first_name=first_name, opener=hook["opener"], ask=ask(seed),
                            signature=signature()),
        "hook": hook["kind"],
        "offer": hook["offer"],
    }
