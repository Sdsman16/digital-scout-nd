#!/usr/bin/env python3
from dotenv import load_dotenv
load_dotenv(__file__.replace("main_nd.py", ".env"))

"""
main_nd.py — Digital Scout: North Dakota Oil & Gas Permit Intelligence

Run the North Dakota permit intelligence pipeline:
  1. Query ND DMR ArcGIS FeatureServer for recently spudded/drilling wells
  2. Enrich via REST API (formation, HP/H2S/directional classification)
  3. Match against North Dakota prospect database
  4. Synthesize and dispatch Technical Briefs to Slack (#north-dakota-leads channel)

Usage:
  python3 main_nd.py

Cron:
  0 12 * * * /Users/stefansonnier/digital-scout-nd/venv/bin/python3 /Users/stefansonnier/digital-scout-nd/main_nd.py >> /Users/stefansonnier/digital-scout-nd/logs/pipeline.log 2>&1
"""

import logging
import os
import sys
import time
from datetime import datetime

import yaml

from src.nd_downloader import (
    scrape_new_permits,
    scrape_permits_by_county,
    scrape_pre_spud_permits,
    mark_apis_processed,
    get_processed_apis,
    NDPermit,
)
from src.nd_enricher import enrich_lead
from src.nd_lead import NDLead
from src.nd_prospect_matcher import match_prospects
from src.nd_synthesizer import synthesize_brief
from src.nd_dispatcher import send_to_slack

# SaaS layer — write leads to Postgres after Slack dispatch
_saas_path = os.path.expanduser("~/digital-scout-saas/src")
if os.path.isdir(_saas_path):
    sys.path.insert(0, _saas_path)
    from lead_store import store_leads_batch

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(os.path.expanduser("~/digital-scout-nd/logs/pipeline.log")),
    ],
)
log = logging.getLogger(__name__)


RETRY_INTERVAL_SECS = 15 * 60
MAX_RETRIES = 4


def load_config() -> dict:
    with open(os.path.expanduser("~/digital-scout-nd/config.yaml")) as f:
        return yaml.safe_load(f)


def _send_slack_notification(text: str) -> None:
    config = load_config()
    webhook_url = config["slack"]["webhook_url"]
    if not webhook_url:
        log.warning("No Slack webhook configured")
        return
    import requests
    try:
        requests.post(webhook_url, json={"text": text}, timeout=15)
    except Exception as e:
        log.error(f"Slack notification failed: {e}")


def notify_pipeline_started() -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _send_slack_notification(
        f"🌟 *Digital Scout North Dakota started* — {now}\n"
        "Scouting ND DMR for new North Dakota drilling permits..."
    )


def notify_pipeline_failure(message: str) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _send_slack_notification(
        f"⚠️ *Digital Scout North Dakota — Run Failed*\n"
        f"__{message}__\n"
        f"Time: {now}\n"
        "Check logs: `~/digital-scout-nd/logs/pipeline.log`"
    )


def permit_to_lead(permit: NDPermit) -> NDLead:
    """Convert an NDPermit to an NDLead, then enrich with HP/H2S/directional flags."""
    config = load_config()
    target_formations = set(
        f.lower() for f in config.get("thresholds", {}).get("target_formations", [])
    )
    is_pre_spud = permit.status == "PRE-SPUD"

    # Formation from field_name
    formation = ""
    field_lower = (permit.field_name or "").lower()
    for tf in target_formations:
        if tf in field_lower:
            formation = tf.title()
            break

    # HP: target formations or TD >= 10,000
    is_hp = any(tf in field_lower for tf in target_formations) or (permit.total_depth_ft or 0) >= 10000

    # H2S: target formations
    is_h2s = any(tf in field_lower for tf in target_formations)

    # Directional: DRL-HORZ / A-HORZ status, or well_name patterns
    is_dir = False
    if permit.status and "HORZ" in permit.status.upper():
        is_dir = True
    if not is_dir:
        hz_kw = {"HORZ", "HORIZONTAL", "HZ", "TH", "LATERAL"}
        if any(k in (permit.well_name or "").upper() for k in hz_kw):
            is_dir = True

    # PLSS string
    plss_parts = []
    for val in [permit.qq, permit.sec, permit.twp, permit.rng]:
        if val:
            plss_parts.append(str(val))
    plss_str = " ".join(plss_parts) if plss_parts else "N/A"

    notes = (
        f"Status: {permit.status or 'N/A'} | "
        f"Type: {permit.well_type or 'N/A'} | "
        f"Field: {permit.field_name or 'N/A'} | "
        f"County: {permit.county or 'N/A'} | "
        f"TD: {permit.total_depth_ft or 0:,} ft"
    )

    lead = NDLead(
        api_number=permit.api_number,
        fileno=permit.fileno,
        operator=permit.operator,
        well_name=permit.well_name,
        well_type=permit.well_type,
        status=permit.status,
        field_name=formation or permit.field_name,
        county=permit.county,
        qq=permit.qq,
        sec=permit.sec,
        twp=permit.twp,
        rng=permit.rng,
        latitude=permit.latitude,
        longitude=permit.longitude,
        total_depth_ft=permit.total_depth_ft,
        spud_date=permit.spud_date,
        is_pre_spud=is_pre_spud,
        is_high_pressure=is_hp,
        has_h2s_risk=is_h2s,
        is_directional=is_dir,
        analysis_notes=notes,
    )

    try:
        enrich_lead(lead)
    except Exception as e:
        log.warning(f"Enricher update failed for {permit.api_number}: {e}")

    return lead


def run_pipeline():
    """Full North Dakota pipeline for one execution cycle."""
    log.info("=== Digital Scout North Dakota Pipeline started ===")
    start = datetime.now()

    config = load_config()
    target_counties = config.get("thresholds", {}).get("target_counties", [])
    lookback = config.get("processing", {}).get("lookback_days", 7)

    # Step 1: Get drilling/spudding wells from DMR
    try:
        fresh_permits: list[NDPermit] = scrape_new_permits(lookback_days=lookback)
    except Exception as e:
        log.error(f"ND DMR query failed: {e}")
        return False, False, str(e)

    # Also pull pre-spud permits as a separate lead category
    pre_spud_permits: list[NDPermit] = []
    try:
        pre_spud_permits = scrape_pre_spud_permits()
        log.info(f"Found {len(pre_spud_permits)} pre-spud permit(s)")
    except Exception as e:
        log.warning(f"Pre-spud permit query failed: {e}")

    all_permits = fresh_permits + pre_spud_permits

    if not all_permits:
        log.info("No permit records found in ND DMR.")
        if target_counties:
            log.info("Falling back to target county query...")
            try:
                all_permits = scrape_permits_by_county(target_counties)
            except Exception as e:
                log.warning(f"County fallback query failed: {e}")

    if not all_permits:
        log.info("No permit records found in ND DMR.")
        return True, False, None

    log.info(f"Found {len(all_permits)} total permit(s) in ND DMR")

    # Filter to unprocessed
    processed = get_processed_apis()
    fresh = [p for p in all_permits if p.api_number not in processed]
    log.info(f"New (unprocessed): {len(fresh)} permit(s)")

    if not fresh:
        log.info("No new permits found.")
        return True, False, None

    # Step 2: Build leads, match prospects, send to Slack
    lead_items = []
    leads_found = False

    for i, permit in enumerate(fresh):
        try:
            lead = permit_to_lead(permit)
        except Exception as e:
            log.warning(f"Lead creation failed for {permit.api_number}: {e}")
            continue

        try:
            matched = match_prospects(lead)
        except Exception as e:
            log.warning(f"Prospect match failed for {permit.api_number}: {e}")
            matched = []

        try:
            brief = synthesize_brief(lead)
        except Exception as e:
            log.error(f"Brief synthesis failed for {permit.api_number}: {e}")
            brief = None

        lead_items.append({
            "lead": lead,
            "brief": brief,
            "matched": matched,
            "api": permit.api_number,
            "county": permit.county,
        })

        if (i + 1) % 50 == 0:
            log.info(f"  Processed {i+1}/{len(fresh)}...")

    # Sort by county (alphabetical), then API number
    def sort_key(item):
        county = item["county"] or "ZZZ"
        return (county.lower(), item["api"])

    lead_items.sort(key=sort_key)

    # Star top 20 (tier-1 prospect matches)
    starred_indices = set()
    for item in lead_items:
        if item["matched"] and item["matched"][0].get("tier") == 1:
            item["_star_score"] = len(item["matched"])
        else:
            item["_star_score"] = 0

    starred = sorted(
        [item for item in lead_items if item["_star_score"] > 0],
        key=lambda x: -x["_star_score"]
    )
    for item in starred[:20]:
        item["starred"] = True
        starred_indices.add(id(item))

    for item in lead_items:
        item["starred"] = id(item) in starred_indices

    for item in lead_items:
        lead: NDLead = item["lead"]
        brief = item["brief"]
        matched = item["matched"]
        api = item["api"]
        starred = item.get("starred", False)

        if brief:
            try:
                send_to_slack(
                    brief, api, lead.county,
                    matched_prospects=matched, starred=starred
                )
                leads_found = True
                log.info(
                    f"Brief sent to Slack for {api} ({lead.county} County)"
                    f"{' [STARRED]' if starred else ''}"
                )
            except Exception as e:
                log.error(f"Slack dispatch failed for {api}: {e}")

    # ── Write leads to Postgres SaaS layer ────────────────────────────────────
    saas_lead_records = []
    for item in lead_items:
        lead: NDLead = item["lead"]
        saas_lead_records.append({
            "api_number": lead.api_number,
            "state": "ND",
            "operator_name": lead.operator,
            "well_name": lead.well_name,
            "county": lead.county,
            "well_type": lead.well_type,
            "status": lead.status,
            "latitude": lead.latitude,
            "longitude": lead.longitude,
            "total_depth_ft": lead.total_depth_ft,
            "formation": lead.field_name,
            "spud_date": lead.spud_date,
            "is_high_pressure": lead.is_high_pressure,
            "has_h2s_risk": lead.has_h2s_risk,
            "is_directional": lead.is_directional,
            "is_pre_spud": lead.is_pre_spud,
            "raw_data": {},
        })

    if saas_lead_records and os.path.isdir(_saas_path):
        try:
            store_leads_batch(saas_lead_records)
            log.info(f"Wrote {len(saas_lead_records)} leads to SaaS Postgres")
        except Exception as e:
            log.warning(f"Failed to write leads to SaaS Postgres: {e}")

    processed_this_run = [p.api_number for p in fresh]
    if processed_this_run:
        mark_apis_processed(processed_this_run)

    elapsed = (datetime.now() - start).total_seconds()
    log.info(
        f"=== Pipeline complete in {elapsed:.1f}s. "
        f"Leads sent: {leads_found}. "
        f"Processed: {len(processed_this_run)} ==="
    )

    return True, leads_found, None


def main():
    notify_pipeline_started()

    for attempt in range(MAX_RETRIES + 1):
        success, leads_found, error_msg = run_pipeline()

        if not success:
            log.error(f"Unrecoverable error on attempt {attempt + 1}: {error_msg}")
            if attempt == MAX_RETRIES:
                notify_pipeline_failure(
                    f"Pipeline failed {MAX_RETRIES + 1} times. Last error: {error_msg}"
                )
            continue

        if leads_found:
            log.info("Pipeline found leads. Exiting successfully.")
            return

        if attempt < MAX_RETRIES:
            wait_min = (attempt + 1) * (RETRY_INTERVAL_SECS // 60)
            log.info(
                f"No new permits found (attempt {attempt + 1}/{MAX_RETRIES}). "
                f"Waiting {wait_min} min before retry..."
            )
            time.sleep(RETRY_INTERVAL_SECS)
        else:
            log.info("No new permits found after maximum retries.")


if __name__ == "__main__":
    main()
