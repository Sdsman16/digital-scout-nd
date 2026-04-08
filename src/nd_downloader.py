"""
nd_downloader.py — Query North Dakota DMR well/permit data via ArcGIS FeatureServer REST API.

Primary source: https://gis.dmr.nd.gov/dmrpublicservices/rest/services/OilGasPublicMapDataVectorTiles
ND Department of Mineral Resources (DMR) / Industrial Commission (NDIC) Oil and Gas Division.

Key layers:
  Wells/FeatureServer/0          — All well records (active, drilling, completed, plugged)
  PermitStatusBeforeSpud/FeatureServer/0 — Permits issued but not yet spudded

Well status codes (status field):
  A-OG = Active Oil/Gas, DRL-OG = Drilling Oil/Gas, PA-OG = Plugged & Abandoned,
  DRL = Drilling, AB = Abandoned, EXP = Experimental,
  DUP = Duplicated, EXM = Exempt

Well type codes (well_type field):
  OIL, GAS, SWD (salt water disposal), WI (water injection), PI (produced water injection),
  GWS (gas storage withdrawal), GIN (gas injection), OTH
"""

import os
import json
from dataclasses import dataclass
from datetime import datetime, date, timedelta

import requests
import yaml


@dataclass
class NDPermit:
    """North Dakota well permit record from DMR ArcGIS FeatureServer."""
    api_number: str        # API number (14-digit)
    fileno: int            # DMR file number
    operator: str          # Operating company
    well_name: str         # Well name
    well_type: str         # OIL, GAS, SWD, WI, etc.
    status: str            # Status code (e.g. A-OG, DRL-OG, DRL)
    field_name: str        # Field name
    county: str            # County name
    # PLSS legal location
    qq: str                # QQ (quarter-quarter)
    sec: str               # Section
    twp: str               # Township
    rng: str               # Range
    feet_ns: int           # Feet north-south
    feet_ew: int          # Feet east-west
    latitude: float
    longitude: float
    total_depth_ft: int   # Total depth
    spud_date: str         # Spud date string
    # Directional data (separate layer available)
    # horiz_td_ft: int | None
    # horiz_lateral_ft: int | None


DMR_WELLS_FS = (
    "https://gis.dmr.nd.gov/dmrpublicservices/rest/services"
    "/OilGasPublicMapDataVectorTiles/Wells/FeatureServer/0"
)

DMR_PERMIT_FS = (
    "https://gis.dmr.nd.gov/dmrpublicservices/rest/services"
    "/OilGasPublicMapDataVectorTiles/PermitStatusBeforeSpud/FeatureServer/0"
)


def load_config() -> dict:
    with open(os.path.expanduser("~/digital-scout-nd/config.yaml")) as f:
        return yaml.safe_load(f)


def get_processed_apis() -> set[str]:
    config = load_config()
    path = os.path.expanduser(config["processing"]["processed_apis_file"])
    if not os.path.exists(path):
        return set()
    with open(path) as f:
        return set(json.load(f))


def mark_apis_processed(api_numbers: list[str]) -> None:
    config = load_config()
    path = os.path.expanduser(config["processing"]["processed_apis_file"])
    existing = get_processed_apis()
    updated = existing | set(api_numbers)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(list(updated), f)


def _query_featureserver(
    base_url: str,
    where: str,
    out_fields: str = "*",
    limit: int = 500,
    offset: int = 0,
) -> list[dict]:
    """Query a DMR FeatureServer and return raw feature dicts."""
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


def _parse_date(val) -> str:
    """Parse ArcGIS date value (ms since epoch or ISO string) into YYYY-MM-DD."""
    if not val:
        return ""
    try:
        # ArcGIS can return milliseconds since epoch
        if isinstance(val, (int, float)) and val > 1e9:
            return datetime.fromtimestamp(val / 1000).strftime("%Y-%m-%d")
        # Or ISO string
        if isinstance(val, str):
            return val[:10]
        return str(val)
    except Exception:
        return ""


def _feature_to_permit(feat: dict) -> NDPermit | None:
    """Convert ArcGIS feature dict to NDPermit."""
    attrs = feat.get("attributes", {})

    api = str(attrs.get("api_no", "") or attrs.get("api", "") or "").strip()
    if len(api) < 10:
        return None

    return NDPermit(
        api_number=api,
        fileno=int(attrs.get("fileno", 0) or 0),
        operator=str(attrs.get("operator", "") or ""),
        well_name=str(attrs.get("well_name", "") or ""),
        well_type=str(attrs.get("well_type", "") or ""),
        status=str(attrs.get("status", "") or ""),
        field_name=str(attrs.get("field_name", "") or ""),
        county=str(attrs.get("county", "") or attrs.get("County", "") or ""),
        qq=str(attrs.get("qq", "") or ""),
        sec=str(attrs.get("sec", "") or ""),
        twp=str(attrs.get("twp", "") or ""),
        rng=str(attrs.get("rng", "") or ""),
        feet_ns=int(attrs.get("feet_ns", 0) or 0),
        feet_ew=int(attrs.get("feet_ew", 0) or 0),
        latitude=float(attrs.get("latitude", 0) or 0),
        longitude=float(attrs.get("longitude", 0) or 0),
        total_depth_ft=int(attrs.get("td", 0) or 0),
        spud_date=_parse_date(attrs.get("spud_date")),
    )


def scrape_new_permits(lookback_days: int = 7) -> list[NDPermit]:
    """
    Query DMR Wells layer for recently active/drilling permits.
    Uses spud_date as proxy — wells spudded in the last N days.
    Also catches DRL (drilling) status wells as active new permits.
    """
    cutoff = (date.today() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    # Status codes indicating a new/active permit:
    # DRL = Drilling, DRL-OG = Drilling Oil/Gas, A-OG = Active Oil/Gas (recently started)
    # We query by spud date in lookback window
    where = f"(spud_date >= DATE '{cutoff}') OR (status LIKE 'DRL%')"

    all_permits: list[NDPermit] = []
    offset = 0
    limit = 1000

    while True:
        features = _query_featureserver(
            base_url=DMR_WELLS_FS,
            where=where,
            out_fields=(
                "api_no,fileno,operator,well_name,well_type,status,"
                "field_name,county,qq,sec,twp,rng,feet_ns,feet_ew,"
                "latitude,longitude,td,spud_date"
            ),
            limit=limit,
            offset=offset,
        )
        if not features:
            break

        for feat in features:
            p = _feature_to_permit(feat)
            if p:
                all_permits.append(p)

        if len(features) < limit:
            break
        offset += limit

    return all_permits


def scrape_pre_spud_permits() -> list[NDPermit]:
    """
    Query the PermitStatusBeforeSpud layer for permits issued but not yet spudded.
    This catches the pre-drilling permit window — important for ND where
    permits can sit for months before spudding.
    """
    features = _query_featureserver(
        base_url=DMR_PERMIT_FS,
        where="1=1",
        out_fields="Api,FileNo,Operator,DayRange,TimesRenew,Lat,Lon",
        limit=1000,
    )

    permits = []
    for feat in features:
        attrs = feat.get("attributes", {})
        geom = feat.get("geometry", {})
        api = str(attrs.get("Api", "") or "").strip()
        if len(api) < 10:
            continue

        permit = NDPermit(
            api_number=api,
            fileno=int(attrs.get("FileNo", 0) or 0),
            operator=str(attrs.get("Operator", "") or ""),
            well_name="",  # Not in pre-spud layer
            well_type="",   # Not in pre-spud layer
            status="PRE-SPUD",
            field_name="",
            county="",
            qq="",
            sec="",
            twp="",
            rng="",
            feet_ns=0,
            feet_ew=0,
            latitude=float(geom.get("y", 0) or 0),
            longitude=float(geom.get("x", 0) or 0),
            total_depth_ft=0,
            spud_date="",
        )
        permits.append(permit)

    return permits


def scrape_permits_by_county(counties: list[str]) -> list[NDPermit]:
    """
    Query DMR Wells layer for wells by county.
    Use for targeted prospecting in specific North Dakota counties.
    """
    if not counties:
        return []
    county_clauses = " OR ".join(
        f"county = '{c.upper()}'" for c in counties
    )
    where = f"({county_clauses}) AND (status LIKE 'DRL%' OR status LIKE 'A-%')"

    features = _query_featureserver(
        base_url=DMR_WELLS_FS,
        where=where,
        out_fields=(
            "api_no,fileno,operator,well_name,well_type,status,"
            "field_name,county,qq,sec,twp,rng,feet_ns,feet_ew,"
            "latitude,longitude,td,spud_date"
        ),
        limit=1000,
    )

    permits = []
    for feat in features:
        p = _feature_to_permit(feat)
        if p:
            permits.append(p)
    return permits


def scrape_permits_by_formation(formation_keyword: str) -> list[NDPermit]:
    """
    Query DMR Wells layer by field name keyword.
    """
    where = f"field_name LIKE '%{formation_keyword}%' AND (status LIKE 'DRL%' OR status LIKE 'A-%')"

    features = _query_featureserver(
        base_url=DMR_WELLS_FS,
        where=where,
        out_fields=(
            "api_no,fileno,operator,well_name,well_type,status,"
            "field_name,county,qq,sec,twp,rng,feet_ns,feet_ew,"
            "latitude,longitude,td,spud_date"
        ),
        limit=1000,
    )

    permits = []
    for feat in features:
        p = _feature_to_permit(feat)
        if p:
            permits.append(p)
    return permits


def scrape_permits_by_operator(operator_substring: str) -> list[NDPermit]:
    """Query DMR Wells layer by operator name substring."""
    where = f"operator LIKE '%{operator_substring}%' AND (status LIKE 'DRL%' OR status LIKE 'A-%')"

    features = _query_featureserver(
        base_url=DMR_WELLS_FS,
        where=where,
        out_fields=(
            "api_no,fileno,operator,well_name,well_type,status,"
            "field_name,county,qq,sec,twp,rng,feet_ns,feet_ew,"
            "latitude,longitude,td,spud_date"
        ),
        limit=1000,
    )

    permits = []
    for feat in features:
        p = _feature_to_permit(feat)
        if p:
            permits.append(p)
    return permits
