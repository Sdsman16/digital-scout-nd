"""
nd_prospect_matcher.py — Match North Dakota permits against prospect database.
"""

import yaml


def load_config() -> dict:
    import os
    with open(os.path.expanduser("~/digital-scout-nd/config.yaml")) as f:
        return yaml.safe_load(f)


def score_prospect(prospect: dict, lead) -> float:
    """Score a single prospect against an NDLead."""
    score = 0.0

    # County match (+3)
    lead_county = (lead.county or "").lower().strip()
    for region in prospect.get("counties", []):
        if region.lower() == "all":
            score += 1
        elif region.lower() in lead_county or lead_county in region.lower():
            score += 3

    # Formation match (+3)
    lead_form = (lead.field_name or "").lower().strip()
    for formation in prospect.get("formations", []):
        if formation.lower() == "all":
            score += 1
        elif formation.lower() in lead_form or lead_form in formation.lower():
            score += 3

    # H2S bonus (+2)
    if lead.has_h2s_risk and prospect.get("products") and any(
        "h2s" in p.lower() or "sour" in p.lower() for p in prospect["products"]
    ):
        score += 2

    # High pressure bonus (+2)
    if lead.is_high_pressure:
        score += 2

    # Depth bonus (+1)
    if (lead.total_depth_ft or 0) >= 10000:
        score += 1

    # Directional well bonus (+1)
    if lead.is_directional:
        score += 1

    # Tier penalty
    tier = prospect.get("tier", 99)
    if tier <= 3:
        score -= tier * 0.5

    return score


def match_prospects(lead) -> list[dict]:
    """Score all prospects against an NDLead. Returns top 5."""
    config = load_config()
    prospects = config.get("prospects", [])

    if not prospects:
        return []

    scored = []
    for p in prospects:
        s = score_prospect(p, lead)
        scored.append((s, p.get("tier", 99), p))

    scored.sort(key=lambda x: (-x[0], x[1]))
    return [dict(p) for _, _, p in scored[:5]]
