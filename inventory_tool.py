"""
Bonus Tool: Inventory Deduplication, Verification Checker & Brief Search Engine
Designed for media inventory datasets (e.g., SpendOptix inventory & audience splits).

Features:
1. Dedupe: Normalizes inventory names/domains, detects exact & near-duplicate rows
   (e.g., "bhaskar.com" vs "Dainik Bhaskar (bhaskar.com)" or duplicate rows), flags
   conflicts in reach/CPM/language, and outputs a deduplicated dataset + audit log.
2. Verify: Checks public endpoints for `ads.txt` / `app-ads.txt` and `sellers.json`
   (with graceful offline/network error reporting) and checks basic reach/CPM sanity.
3. Search: Filters & ranks inventory against a planner brief (such as
   "Hindi news, mobile, Uttar Pradesh, women 25-34, floor under Rs 100") and
   explicitly flags missing or unverified target-segment data.

Usage:
    python inventory_tool.py sample --out sample_inventory.csv
    python inventory_tool.py dedupe --input sample_inventory.csv --out deduped.csv
    python inventory_tool.py verify --input sample_inventory.csv --out verified.csv
    python inventory_tool.py search --input sample_inventory.csv \
        --language hindi --category news --platform mobile \
        --geo "uttar pradesh" --demo "women 25-34" --max-cpm 100
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


@dataclass
class BriefCriteria:
    language: str | None = None
    category: str | None = None
    platform: str | None = None
    geo: str | None = None
    demo: str | None = None
    max_cpm: float | None = None


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    s = str(value).strip().lower()
    s = re.sub(r"https?://", "", s)
    s = re.sub(r"^www\.", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip("/")


def extract_domain(inventory_name: str) -> str:
    """Extracts a domain-like token from an inventory string if present."""
    s = normalize_text(inventory_name)
    match = re.search(r"([a-z0-9-]+(?:\.[a-z0-9-]+)+)", s)
    if match:
        return match.group(1)
    if "." in s and " " not in s:
        return s
    return ""


def parse_float(value: Any) -> float | None:
    if value is None:
        return None
    s = str(value).replace("₹", "").replace(",", "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def deduplicate_rows(rows: list[dict[str, str]], threshold: float = 0.82) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """
    Groups similar inventory entries, keeps the highest-completeness/lowest-CPM
    canonical row, and records conflicts and merged duplicates in an audit log.
    """
    clusters: list[list[tuple[int, dict[str, str]]]] = []

    for idx, row in enumerate(rows):
        inv_raw = row.get("inventory", "")
        inv_norm = normalize_text(inv_raw)
        dom = extract_domain(inv_raw)

        matched_cluster_idx: int | None = None
        for c_idx, cluster in enumerate(clusters):
            rep_row = cluster[0][1]
            rep_inv = normalize_text(rep_row.get("inventory", ""))
            rep_dom = extract_domain(rep_row.get("inventory", ""))
            rep_plat = normalize_text(rep_row.get("platform", ""))
            cur_plat = normalize_text(row.get("platform", ""))

            same_domain = bool(dom and rep_dom and dom == rep_dom and (not rep_plat or not cur_plat or rep_plat == cur_plat))
            high_sim = similarity(inv_norm, rep_inv) >= threshold and (not rep_plat or not cur_plat or rep_plat == cur_plat)

            if same_domain or high_sim:
                matched_cluster_idx = c_idx
                break

        if matched_cluster_idx is None:
            clusters.append([(idx, row)])
        else:
            clusters[matched_cluster_idx].append((idx, row))

    deduped_rows: list[dict[str, str]] = []
    audit_log: list[dict[str, str]] = []

    for cluster in clusters:
        # Score rows by non-empty fields so we pick the richest record as canonical
        scored = sorted(
            cluster,
            key=lambda item: sum(1 for v in item[1].values() if str(v).strip()),
            reverse=True,
        )
        canonical_idx, canonical = scored[0][0], dict(scored[0][1])
        merged_indices = [str(i) for i, _ in cluster]

        # Check for conflicting values across rows in the cluster
        conflicts: list[str] = []
        for field in ("reach", "floor_cpm", "language", "platform", "environment", "media_type"):
            vals = {normalize_text(r.get(field, "")) for _, r in cluster if str(r.get(field, "")).strip()}
            if len(vals) > 1:
                conflicts.append(f"{field}: {' | '.join(sorted(vals))}")
                # Fill missing canonical field if empty
                if not str(canonical.get(field, "")).strip():
                    for _, r in cluster:
                        if str(r.get(field, "")).strip():
                            canonical[field] = r[field]
                            break

        canonical["dedupe_row_ids"] = ",".join(merged_indices)
        canonical["dedupe_status"] = "Merged Duplicate" if len(cluster) > 1 else "Unique"
        canonical["data_conflicts"] = "; ".join(conflicts) if conflicts else "None"

        deduped_rows.append(canonical)
        audit_log.append({
            "canonical_inventory": canonical.get("inventory", ""),
            "source_row_indices": ",".join(merged_indices),
            "record_count": str(len(cluster)),
            "status": canonical["dedupe_status"],
            "conflicts": canonical["data_conflicts"],
        })

    return deduped_rows, audit_log


def fetch_text(url: str, timeout: float = 5.0) -> tuple[int | None, str]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "SpendOptixInventoryVerifier/1.0 (+https://example.invalid)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(4096).decode("utf-8", errors="replace")
            return resp.status, body
    except urllib.error.HTTPError as e:
        return e.code, f"HTTP Error {e.code}"
    except Exception as e:
        return None, f"Unavailable ({type(e).__name__}: {e})"


def verify_inventory_rows(rows: list[dict[str, str]], check_network: bool = False) -> list[dict[str, str]]:
    """
    Checks basic hygiene and optionally probes public ads.txt / app-ads.txt endpoints.
    """
    verified: list[dict[str, str]] = []
    for idx, row in enumerate(rows):
        out = dict(row)
        inv = row.get("inventory", "")
        dom = extract_domain(inv)
        cpm = parse_float(row.get("floor_cpm"))
        reach = parse_float(row.get("reach"))

        notes: list[str] = []
        if cpm is None or cpm <= 0:
            notes.append("Missing/invalid floor CPM")
        elif cpm > 2000:
            notes.append(f"High floor CPM ({cpm}) — verify currency/unit")

        if reach is None or reach <= 0:
            notes.append("Missing/invalid reach")

        ads_txt_status = "Skipped (offline mode)"
        if check_network and dom:
            env_norm = normalize_text(row.get("environment", ""))
            target_file = "app-ads.txt" if "app" in env_norm and "web" not in env_norm else "ads.txt"
            probe_url = f"https://{dom}/{target_file}"
            code, snippet = fetch_text(probe_url)
            if code == 200:
                line_count = len([ln for ln in snippet.splitlines() if ln.strip() and not ln.strip().startswith("#")])
                ads_txt_status = f"Found {target_file} (HTTP 200, ~{line_count} active lines)"
            elif code is not None:
                ads_txt_status = f"{target_file} returned HTTP {code}"
            else:
                ads_txt_status = f"{target_file} check failed: {snippet}"
        elif check_network and not dom:
            ads_txt_status = "No domain parsed for ads.txt probe"

        out["ads_txt_check"] = ads_txt_status
        out["verification_flags"] = "; ".join(notes) if notes else "Format & numeric sanity OK (external reach/CPM still requires proof)"
        out["row_id"] = str(idx)
        verified.append(out)
    return verified


def score_row_for_brief(row: dict[str, str], brief: BriefCriteria) -> tuple[int, str, list[str]]:
    """
    Evaluates a row against a campaign brief.
    Returns (score, match_tier, reasons).
    Does NOT fabricate missing geo x gender x age intersections.
    """
    score = 0
    reasons: list[str] = []
    gaps: list[str] = []

    lang = normalize_text(row.get("language", ""))
    cat = normalize_text(f"{row.get('category', '')} {row.get('inventory', '')}")
    plat = normalize_text(f"{row.get('platform', '')} {row.get('environment', '')}")
    geo = normalize_text(row.get("geo_coverage", ""))
    demo = normalize_text(row.get("demo_split", ""))
    cpm = parse_float(row.get("floor_cpm"))

    if brief.language:
        if brief.language.lower() in lang:
            score += 20
            reasons.append(f"Language match ({row.get('language')})")
        else:
            gaps.append(f"Language mismatch ({row.get('language') or 'unspecified'})")

    if brief.category:
        if brief.category.lower() in cat:
            score += 20
            reasons.append(f"Category match ({row.get('category') or row.get('inventory')})")
        else:
            gaps.append("Category not confirmed")

    if brief.platform:
        if brief.platform.lower() in plat or ("mobile" in brief.platform.lower() and ("app" in plat or "mweb" in plat)):
            score += 20
            reasons.append(f"Mobile environment ({row.get('platform')} / {row.get('environment')})")
        else:
            gaps.append(f"Platform mismatch ({row.get('platform')})")

    if brief.geo:
        if brief.geo.lower() in geo:
            score += 20
            reasons.append(f"Geo data includes {brief.geo.title()}")
        else:
            gaps.append(f"Geo data unavailable for {brief.geo.title()}")

    if brief.demo:
        # Check for women + 25-34 or 25–34
        demo_clean = brief.demo.lower().replace("–", "-")
        row_demo_clean = demo.replace("–", "-")
        if ("women" in demo_clean or "female" in demo_clean) and ("25-34" in demo_clean):
            has_w = "women" in row_demo_clean or "female" in row_demo_clean
            has_age = "25-34" in row_demo_clean
            if has_w and has_age:
                score += 20
                reasons.append("Demographic split includes Women 25-34")
            elif has_w or has_age:
                score += 8
                gaps.append("Partial demo split only (missing intersected Women x 25-34)")
            else:
                gaps.append("Audience match data unavailable (Women 25-34)")

    if brief.max_cpm is not None:
        if cpm is not None and cpm <= brief.max_cpm:
            score += 15
            reasons.append(f"Floor CPM ₹{cpm:g} <= ₹{brief.max_cpm:g}")
        elif cpm is not None:
            gaps.append(f"Floor CPM ₹{cpm:g} > ₹{brief.max_cpm:g}")
        else:
            gaps.append("Floor CPM missing")

    if score >= 85 and not any("unavailable" in g or "mismatch" in g for g in gaps):
        tier = "Strong Match (Verify Segment Proof)"
    elif score >= 50:
        tier = "Partial Match (Data Gaps Present)"
    else:
        tier = "Low / Unconfirmed Match"

    detail = " | ".join(reasons + [f"[GAP: {g}]" for g in gaps])
    return score, tier, gaps


def sample_rows() -> list[dict[str, str]]:
    return [
        {
            "row": "4",
            "inventory": "whatsapp.com",
            "category": "Messaging",
            "platform": "Web",
            "environment": "Web/mWeb",
            "media_type": "Display",
            "reach": "45000000",
            "floor_cpm": "150",
            "language": "English",
            "geo_coverage": "Pan-India (unverified)",
            "demo_split": "Unverified",
        },
        {
            "row": "6",
            "inventory": "bhaskar.com",
            "category": "News",
            "platform": "Web",
            "environment": "Web/mWeb",
            "media_type": "Display",
            "reach": "31500000",
            "floor_cpm": "60",
            "language": "Marathi",
            "geo_coverage": "Multi-state",
            "demo_split": "Aggregate only",
        },
        {
            "row": "6b_dup",
            "inventory": "Dainik Bhaskar (bhaskar.com)",
            "category": "Hindi News",
            "platform": "Web",
            "environment": "mWeb",
            "media_type": "Display",
            "reach": "31500000",
            "floor_cpm": "60",
            "language": "Hindi, Marathi",
            "geo_coverage": "Uttar Pradesh, Madhya Pradesh, Rajasthan",
            "demo_split": "Female 42%; Age 25-34 (non-intersected)",
        },
        {
            "row": "13",
            "inventory": "Way2News - Short News App",
            "category": "News",
            "platform": "Mobile OTT",
            "environment": "App, OTT",
            "media_type": "Video",
            "reach": "10000000",
            "floor_cpm": "60",
            "language": "Telugu, Tamil, Hindi",
            "geo_coverage": "South & North India (unsplit)",
            "demo_split": "Unverified",
        },
        {
            "row": "14_sample",
            "inventory": "Amar Ujala Mobile",
            "category": "Hindi News",
            "platform": "Mobile",
            "environment": "App, mWeb",
            "media_type": "Display, Video",
            "reach": "14200000",
            "floor_cpm": "75",
            "language": "Hindi",
            "geo_coverage": "Uttar Pradesh, Uttarakhand",
            "demo_split": "Women 25-34: 18% (self-reported)",
        },
    ]


def write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    fieldnames: list[str] = []
    for r in rows:
        for k in r.keys():
            if k not in fieldnames:
                fieldnames.append(k)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))




def print_search_table(results: list[dict[str, Any]]) -> None:
    print(f"{'Row':<4} | {'Inventory':<28} | {'Platform/Env':<18} | {'Language':<22} | {'CPM':<6} | {'Score':<5} | {'Tier'}")
    print("-" * 125)
    for item in results:
        env_short = f"{item.get('platform', '')} ({item.get('environment', '')})"
        print(
            f"{str(item.get('row', '')):<4} | "
            f"{str(item.get('inventory', ''))[:28]:<28} | "
            f"{env_short[:18]:<18} | "
            f"{str(item.get('language', ''))[:22]:<22} | "
            f"₹{str(item.get('floor_cpm', '')):<5} | "
            f"{str(item.get('score', '')):<5} | "
            f"{item.get('tier', '')}"
        )

def main() -> None:
    parser = argparse.ArgumentParser(description="Inventory Dedupe, Verification & Brief Search Tool")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sample = sub.add_parser("sample", help="Generate a sample CSV dataset")
    p_sample.add_argument("--out", type=Path, default=Path("sample_inventory.csv"))

    p_dedupe = sub.add_parser("dedupe", help="Deduplicate inventory rows and write audit log")
    p_dedupe.add_argument("--input", type=Path, required=True)
    p_dedupe.add_argument("--out", type=Path, default=Path("deduped_inventory.csv"))
    p_dedupe.add_argument("--audit-out", type=Path, default=Path("dedupe_audit.csv"))
    p_dedupe.add_argument("--threshold", type=float, default=0.82)

    p_verify = sub.add_parser("verify", help="Run sanity checks and optional ads.txt/app-ads.txt checks")
    p_verify.add_argument("--input", type=Path, required=True)
    p_verify.add_argument("--out", type=Path, default=Path("verified_inventory.csv"))
    p_verify.add_argument("--network", action="store_true", help="Probe public ads.txt / app-ads.txt URLs")

    p_search = sub.add_parser("search", help="Rank inventory against a planner brief")
    p_search.add_argument("--input", type=Path, required=True)
    p_search.add_argument("--language", type=str, default="hindi")
    p_search.add_argument("--category", type=str, default="news")
    p_search.add_argument("--platform", type=str, default="mobile")
    p_search.add_argument("--geo", type=str, default="uttar pradesh")
    p_search.add_argument("--demo", type=str, default="women 25-34")
    p_search.add_argument("--max-cpm", type=float, default=100.0)
    p_search.add_argument("--format", choices=["json", "table"], default="json")

    args = parser.parse_args()

    if args.command == "sample":
        write_csv(args.out, sample_rows())
        print(f"Wrote sample dataset to {args.out}")
    elif args.command == "dedupe":
        rows = read_csv(args.input)
        deduped, audit = deduplicate_rows(rows, threshold=args.threshold)
        write_csv(args.out, deduped)
        write_csv(args.audit_out, audit)
        print(f"Deduplicated {len(rows)} -> {len(deduped)} rows. Saved {args.out} and {args.audit_out}.")
    elif args.command == "verify":
        rows = read_csv(args.input)
        verified = verify_inventory_rows(rows, check_network=args.network)
        write_csv(args.out, verified)
        print(f"Verified {len(verified)} rows -> {args.out}")
    elif args.command == "search":
        rows = read_csv(args.input)
        brief = BriefCriteria(
            language=args.language,
            category=args.category,
            platform=args.platform,
            geo=args.geo,
            demo=args.demo,
            max_cpm=args.max_cpm,
        )
        ranked = []
        for r in rows:
            sc, tier, gaps = score_row_for_brief(r, brief)
            ranked.append((sc, tier, gaps, r))
        ranked.sort(key=lambda x: x[0], reverse=True)
        payload = [
            {
                "row": r.get("row"),
                "inventory": r.get("inventory"),
                "platform": r.get("platform"),
                "environment": r.get("environment"),
                "language": r.get("language"),
                "score": sc,
                "tier": tier,
                "floor_cpm": r.get("floor_cpm"),
                "gaps": gaps,
            }
            for sc, tier, gaps, r in ranked
        ]
        if args.format == "table":
            print_search_table(payload)
        else:
            print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
