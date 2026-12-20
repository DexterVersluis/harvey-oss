"""Tests for configuration loading."""


import pytest

from harvey.config import HarveyConfig, EnvConfig


def test_config_from_dict():
    """HarveyConfig can be constructed from a dict (YAML-like)."""
    data = {
        "persona": {
            "name": "Harvey",
            "company": "Acme",
            "role": "BDR",
            "email": "harvey@acme.com",
            "linkedin": "",
            "tone": "professional",
        },
        "product": {
            "name": "Widget",
            "description": "A great widget",
            "pricing": "$99/mo",
            "key_benefits": ["Fast", "Reliable"],
            "objection_responses": {"too expensive": "Consider the ROI"},
        },
        "icp": {
            "industries": ["SaaS"],
            "company_size": "10-200",
            "titles": ["VP of Sales"],
            "geography": ["US"],
        },
    }
    config = HarveyConfig(**data)
    assert config.persona.name == "Harvey"
    assert config.product.name == "Widget"
    assert config.icp.industries == ["SaaS"]
    assert config.channels.email.max_daily_sends == 50  # default
    assert config.usage.heartbeat_interval_minutes == 15  # default


def test_env_config_defaults():
    """EnvConfig has sensible defaults when env vars are unset."""
    env = EnvConfig()
    assert env.instantly_api_key == ""
    assert env.serper_api_key == ""
    assert env.tinyfish_api_key == ""


def test_offer_config_defaults():
    """OfferConfig defaults to book_call via calendar_link."""
    data = {
        "persona": {"name": "H", "company": "A", "role": "B", "email": "e", "linkedin": "", "tone": "t"},
        "product": {"name": "P", "description": "D", "pricing": "$1", "key_benefits": [], "objection_responses": {}},
        "icp": {"industries": [], "company_size": "", "titles": [], "geography": []},
    }
    config = HarveyConfig(**data)
    assert config.product.offer.goal == "book_call"
    assert config.product.offer.booking_method == "calendar_link"
    assert config.product.offer.meeting_duration == "15 minutes"


def test_expanded_research_limits_validate_and_hide_invalid_inputs():
    from harvey.config import EnvConfig
    from pydantic import ValidationError

    assert EnvConfig().context_dev_total_credits == 200
    assert (
        EnvConfig(
            context_dev_total_credits=5000,
            context_dev_source_daily_credits=100,
            hr_research_daily_companies=20,
            hr_research_daily_concepts=10,
        ).hr_research_daily_companies
        == 20
    )
    for fields in (
        {"context_dev_total_credits": 0},
        {"context_dev_total_credits": 100001},
        {"hr_research_company_searches": 4},
        {"context_dev_source_daily_credits": "fictional-secret-invalid"},
    ):
        with pytest.raises(ValidationError) as error:
            EnvConfig(**fields)
        assert "fictional-secret-invalid" not in str(error.value)
