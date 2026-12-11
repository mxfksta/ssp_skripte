"""
Xandr / Microsoft Monetize – kombinierte Version mit Stichtag fuer den Buyer-Filter
-----------------------------------------------------------------------------------
Fuer Backfills und Laeufe ueber den Stichtag hinweg. Fuer Tageslaeufe ab dem
Stichtag reicht xandr_publisher_report.py (Hilfsfunktionen kommen von dort).

Der Zeitraum wird an BUYER_FILTER_END (erster Tag OHNE Filter, inklusiv) geteilt:
  Tage <  BUYER_FILTER_END -> network_publisher_analytics + buyer_member_id,
                              Buyer 9645/12158/11999 entfernen, auf day/site/placement re-aggregieren
  Tage >= BUYER_FILTER_END -> publisher_analytics (kein Buyer-Filter)
Beide Pfade liefern exakt dasselbe Output-Schema.

Stichtag ueberschreibbar per Umgebung / .env: XANDR_BUYER_FILTER_END=2026-12-12

Aufruf (Ende inklusiv):
    py xandr_publisher_report_combined.py 2026-12-08 2026-12-11   # 3 Tage davor + Stichtag
"""

import os
import sys

import pandas as pd

import xandr_publisher_report as base

REPORT_TYPE_FILTERED = "network_publisher_analytics"   # vor dem Stichtag
REPORT_TYPE_SIMPLE = base.REPORT_TYPE                    # ab dem Stichtag

# Erster Tag OHNE Buyer-Filter (inklusiv), bestaetigt: 11.12.2026.
BUYER_FILTER_END = os.environ.get("XANDR_BUYER_FILTER_END", "2026-12-11")
EXCLUDED_BUYER_IDS = {9645, 12158, 11999}


def split_by_cutoff(start, end_exclusive, cutoff):
    """Teilt [start, end) am Stichtag -> Liste von (start, end, report_type). ISO-Strings sind sortierbar."""
    segments = []
    if start < cutoff:
        segments.append((start, min(end_exclusive, cutoff), REPORT_TYPE_FILTERED))
    if end_exclusive > cutoff:
        segments.append((max(start, cutoff), end_exclusive, REPORT_TYPE_SIMPLE))
    return [seg for seg in segments if seg[0] < seg[1]]


def exclude_buyers(df, publisher_name):
    """Entfernt die ausgeschlossenen Buyer (nur Tage vor dem Stichtag). Unbekannte Buyer-IDs bleiben."""
    if df.empty:
        return df
    if "buyer_member_id" not in df.columns:
        raise RuntimeError(f"{publisher_name}: buyer_member_id fehlt im Network-Report.")
    df = df.copy()
    df["buyer_member_id"] = pd.to_numeric(df["buyer_member_id"], errors="coerce")
    rev = pd.to_numeric(df["publisher_revenue_pub_curr"], errors="coerce").fillna(0)
    mask = df["buyer_member_id"].isin(EXCLUDED_BUYER_IDS)
    total, removed = rev.sum(), rev[mask].sum()
    share = f" ({removed / total * 100:.2f}% Revenue)" if total else ""
    print(f"  Buyer-Filter: {int(mask.sum())} Zeilen ausgeschlossen, {removed:,.2f} Revenue Pub-Curr{share}")
    return df.loc[~mask].drop(columns=["buyer_member_id"])


def main(start_date=None, end_date=None, session=None):
    start, end_exclusive = base.parse_period(start_date, end_date)
    print(f"Xandr: {start} bis {end_exclusive} (API-Ende nicht inklusiv)")
    print(f"Buyer-Filter fuer Tage vor {BUYER_FILTER_END}: {sorted(EXCLUDED_BUYER_IDS)}")

    segments = split_by_cutoff(start, end_exclusive, BUYER_FILTER_END)
    for seg_start, seg_end, rtype in segments:
        print(f"  Segment {seg_start} -> {seg_end}: {rtype}")

    session = session or base.new_session()
    globals()["SESSION"] = session

    frames = []
    for seg_start, seg_end, rtype in segments:
        filtered = rtype == REPORT_TYPE_FILTERED
        available = base.get_report_metadata(session, rtype)
        print(f"\n=== {rtype} ({seg_start} -> {seg_end}) | {len(available)} Columns ===")
        report_columns = base.build_report_columns(
            available,
            extra_dimensions=["buyer_member_id"] if filtered else [],
            with_api_rpm=not filtered,   # mit buyer_member_id waeren API-RPMs pro Buyer, nicht vergleichbar
        )

        for publisher_id, publisher_name in base.PUBLISHER_LOOKUP.items():
            print(f"\n> {publisher_name} ({publisher_id})")
            raw = base.fetch_report(session, rtype, publisher_id, publisher_name, report_columns, seg_start, seg_end)
            if filtered:
                raw = exclude_buyers(raw, publisher_name)
            frames.append(base.transform(raw, publisher_id, publisher_name, expect_unique=not filtered))

    df = base.combine_and_check(frames)
    base.save(df, "xandr_publisher_report_combined", start, end_exclusive)
    print(df.head(20).to_string(index=False))
    return df


if __name__ == "__main__":
    main(*sys.argv[1:3])
