"""
nd_enricher.py — Fast well enrichment via North Dakota DMR ArcGIS FeatureServer.

Uses the ND DMR FeatureServer to enrich raw permits:
  - Formation extraction from field_name and well_type
  - High-pressure classification (TD >= 10,000 ft or Bakken/Three Forks)
  - H2S / sour gas risk (Bakken/Shale gas in Williston Basin)
  - Directional/horizontal status (DRL-HORZ or well_name patterns)
"""

import requests
import yaml


DMR_WELLS_FS = (
    "https://gis.dmr.nd.gov/dmrpublicservices/rest/services"
    "/OilGasPublicMapDataVectorTiles/Wells/FeatureServer/0"
)

DMR_HORIZ_FS = (
    "https://gis.dmr.nd.gov/dmrpublicservices/rest/services"
    "/OilGasPublicMapDataVectorTiles/Horizontals/FeatureServer/0"
)


def load_config() -> dict:
    import os
    with open(os.path.expanduser("~/digital-scout-nd/config.yaml")) as f:
        return yaml.safe_load(f)


def _query(base_url: str, where: str, out_fields: str = "*", limit: int = 1, offset: int = 0) -> list[dict]:
    params = {
        "where": where,
        "outFields": out_fields,
        "f": "json",
        "resultRecordCount": limit,
        "resultOffset": offset,
        "returnGeometry": True,
    }
    try:
        r = requests.get(f"{base_url}/query", params=params, timeout=30)
        data = r.json()
    except Exception:
        return []
    if "error" in data:
        return []
    return data.get("features", [])


def _extract_formation(field_name: str, well_type: str) -> str:
    """Extract formation from field_name. ND wells name the field after the formation."""
    if field_name:
        return field_name.strip().title()
    if well_type:
        return well_type.strip().title()
    return ""


def _is_high_pressure(total_depth_ft: int, formation: str) -> bool:
    """Classify HP risk: deep wells (>= 10,000 ft TVD) or Bakken/Three Forks."""
    if total_depth_ft >= 10000:
        return True
    hp_formations = {"bakken", "three forks", "madison", "red river", "duperow", "mission canyon"}
    if formation.lower() in hp_formations:
        return True
    return False


def _is_h2s_risk(formation: str, well_type: str, county: str) -> bool:
    """
    H2S / sour gas risk in ND Williston Basin.
    Bakken and Three Forks produce associated gas with H2S in some areas.
    Sour gas risk elevated in McKenzie, Williams, Mountrail, Dunn counties.
    """
    config = load_config()
    target = config.get("thresholds", {}).get("target_formations", [])
    formation_lower = formation.lower()

    if any(tf.lower() in formation_lower for tf in target):
        return True
    # Gas wells in the Bakken system carry elevated H2S
    if well_type.upper() == "GAS" and formation_lower:
        return True
    return False


def _is_directional(status: str, well_name: str) -> bool:
    """
    Directional or horizontal well classification.
    ND status codes: DRL-HORZ = Drilling Horizontal, A-HORZ = Active Horizontal.
    Also check well_name for HZ/TH/horizontal indicators.
    """
    if status:
        status_upper = status.upper()
        if "HORZ" in status_upper or "HORIZ" in status_upper:
            return True
        # DRL without HORZ is vertical drilling
        if "DRL" in status_upper and "HORZ" not in status_upper:
            return False
    if well_name:
        hz_kw = {"HORZ", "HORIZONTAL", "HZ", "TH", "LATERAL", "DIR", "DIRECT"}
        if any(k in well_name.upper() for k in hz_kw):
            return True
    return False


def enrich_well(api_number: str, permit: "NDPermit | None" = None) -> dict:
    """
    Query DMR for a single well and return enrichment fields for NDLead.
    """
    if permit is None:
        features = _query(
            base_url=DMR_WELLS_FS,
            where=f"api_no = '{api_number}'",
            out_fields=(
                "api_no,fileno,operator,well_name,well_type,status,"
                "field_name,county,qq,sec,twp,rng,feet_ns,feet_ew,"
                "latitude,longitude,td,spud_date"
            ),
            limit=1,
        )
        if not features:
            return {"api": api_number, "enrichment_available": False}
        attrs = features[0].get("attributes", {})
        field_name = str(attrs.get("field_name", "") or "")
        well_type = str(attrs.get("well_type", "") or "")
        status = str(attrs.get("status", "") or "")
        well_name = str(attrs.get("well_name", "") or "")
        total_depth_ft = int(attrs.get("td", 0) or 0)
    else:
        field_name = permit.field_name or ""
        well_type = permit.well_type or ""
        status = permit.status or ""
        well_name = permit.well_name or ""
        total_depth_ft = permit.total_depth_ft or 0

    config = load_config()
    target_formations = config.get("thresholds", {}).get("target_formations", [])

    formation = _extract_formation(field_name, well_type)
    is_hp = _is_high_pressure(total_depth_ft, formation)
    is_h2s = _is_h2s_risk(formation, well_type, "")
    is_dir = _is_directional(status, well_name)

    formation_match = next(
        (tf for tf in target_formations if tf.lower() in formation.lower()),
        formation,
    )

    return {
        "api": api_number,
        "enrichment_available": True,
        "formation": formation_match,
        "is_high_pressure": is_hp,
        "has_h2s_risk": is_h2s,
        "is_directional": is_dir,
        "total_depth_ft": total_depth_ft,
    }


def enrich_lead(lead: "NDLead") -> "NDLead":
    """Enrich an NDLead with HP/H2S/directional flags in-place."""
    enrichment = enrich_well(lead.api_number, permit=None)

    if enrichment.get("enrichment_available"):
        formation = enrichment.get("formation", "")
        if formation:
            lead.field_name = formation
        lead.is_high_pressure = enrichment.get("is_high_pressure", False)
        lead.has_h2s_risk = enrichment.get("has_h2s_risk", False)
        lead.is_directional = enrichment.get("is_directional", False)

    return lead
