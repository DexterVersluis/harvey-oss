"""The operator's campaign pack: audience, copy and optional features.

Everything that belongs to one operator rather than to Harvey lives here:
who lead discovery looks for, the words the signal-hook and follow-up emails
use, the CRM workspace that funding snapshots must come from, the operator's
own time zone, and which optional features are switched on.

The pack is read from ``campaign.local.yaml`` (git-ignored) in the project
root, or from the file ``HARVEY_CAMPAIGN_FILE`` names. Without one, the
example shipped in the package (``harvey/campaign.example.yaml``) is used,
and in it every optional feature is off. Copy it to ``campaign.local.yaml``
in the project root and edit it to make it yours.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from harvey.paths import PROJECT_ROOT

LOCAL_FILE = "campaign.local.yaml"
EXAMPLE_FILE = "campaign.example.yaml"
EXAMPLE_PATH = Path(__file__).resolve().parent / EXAMPLE_FILE
ENV_VAR = "HARVEY_CAMPAIGN_FILE"


class FeatureDisabled(RuntimeError):
    """An optional feature was used while the campaign pack has it off."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Features(_Strict):
    # Every optional feature is off unless the operator's pack turns it on.
    lead_discovery: bool = False       # Context.dev people discovery (discover-leads)
    crm_outbox: bool = False           # stage CRM contacts in the Outbox (stage-crm-contacts)
    funding_intake: bool = False       # CRM funding snapshots → research (funding-intake)
    hr_research: bool = False          # daily HR-change research (hr-daily, dashboard runtime)
    permission_campaign: bool = False  # signal-hook first emails
    follow_ups: bool = False           # due follow-ups drafted into the Outbox


class Operator(_Strict):
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value):
        ZoneInfo(value)
        return value


class CRM(_Strict):
    # A funding-watch handoff must name this source and come from this workspace.
    funding_source: str = "example_crm_fundingwatch"
    workspace_id: str = "workspace"
    workspace_slug: str = "example"
    workspace: str = "Example Workspace"
    # CRM lead sources stage-crm-contacts accepts.
    lead_sources: list[str] = ["MANUAL", "FUNDING"]


class Discovery(_Strict):
    titles: list[str]
    sectors: list[str]
    countries: dict[str, str]          # country name → ISO code
    more_titles: list[str] = []
    more_sectors: list[str] = []
    priority: list[str] = []           # countries whose queries run first
    company_size: str = "150-1500 employees"
    query: str = "{title} at a {sector} ({size}) in {country}"
    # A homepage must contain one of these words for its company to count.
    sector_words: list[str]
    # Extra titles discovery accepts on top of senior HR leaders (regex).
    more_title_pattern: str = ""


class Team(_Strict):
    key: str
    pattern: str
    label: str
    pain: str
    offer: str


class Copy(_Strict):
    plan_offer: str
    teams: list[Team]
    hire_roles: int = 10
    hire_pain: str
    hire_product: str
    hire_offer_raise: str
    hire_offer_pace: str
    abroad_offer: str
    abroad_pain: str
    asks: list[str]
    generic: list[str]
    founder: str
    generic_subjects: list[str]
    new_leader_subject: str
    new_leader_opener: str


class FollowUpCopy(_Strict):
    # Words that tell which signal a first email used, read back from its text.
    markers: dict[str, list[str]]
    things: list[str]
    default_thing: str
    nudge: list[str]
    to_hire: list[str]
    to_onboard: list[str]
    last_note: str
    hire_topic: str = "hiring"
    onboard_topic: str = "onboarding"


class Funding(_Strict):
    # The product capability the funding concept prompt asks Claude to name.
    capability: str = "one relevant confirmed product capability"


class CampaignPack(_Strict):
    features: Features = Features()
    operator: Operator = Operator()
    signature: str = ""                # sign-off; blank → persona first name
    crm: CRM = CRM()
    discovery: Discovery
    copy_: Copy = Field(alias="copy")
    follow_ups: FollowUpCopy
    funding: Funding = Funding()

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @property
    def copy(self):  # noqa: A003 — "copy" is the YAML key
        return self.copy_


def pack_path() -> Path:
    named = os.environ.get(ENV_VAR, "").strip()
    if named:
        return Path(named).expanduser()
    local = PROJECT_ROOT / LOCAL_FILE
    return local if local.exists() else EXAMPLE_PATH


@lru_cache(maxsize=4)
def _load(path: str, mtime: float) -> CampaignPack:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return CampaignPack(**data)


def load_pack() -> CampaignPack:
    path = pack_path()
    return _load(str(path), path.stat().st_mtime)


def enabled(feature: str) -> bool:
    return bool(getattr(load_pack().features, feature))


def require(feature: str) -> None:
    if not enabled(feature):
        raise FeatureDisabled(
            f"'{feature}' is off. Turn on features.{feature} in {LOCAL_FILE} "
            f"(copy harvey/{EXAMPLE_FILE} to start).")


def operator_zone() -> ZoneInfo:
    return ZoneInfo(load_pack().operator.timezone)


def signature(config=None) -> str:
    """The name campaign emails sign with: the pack's, else the persona's first name."""
    pack = load_pack()
    if pack.signature.strip():
        return pack.signature.strip()
    name = getattr(getattr(config, "persona", None), "name", "") if config else ""
    if not name:
        try:
            from harvey.config import load_config
            name = load_config().persona.name
        except Exception:
            name = ""
    return (name or "").split()[0] if (name or "").split() else ""
