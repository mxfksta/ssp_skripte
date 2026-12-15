"""
Seeding Alliance (nativendo) Reporting API – Publisher Report
--------------------------------------------------------------
Docs: PDF "Seeding Alliance API" (vom Seeding Alliance Account Manager)
  POST https://analytics.nativendo.de:443/query

Ablauf (asynchron):
1. POST mit token, dimensions, metrics, startDate/endDate (Unix-Timestamps), groupBy ...
   -> {"msg": "added to queue", "job": {"id": ..., "status": "PENDING", "result": ""}}
2. Pollen mit {"token", "id"} bis status DONE
   -> job.result = {"data": [{dim..., metric..., "date": "2026-10-3 00:00:00"}], "rows": n}
Rate Limit: 1 gleichzeitige Anfrage pro Token -> Skript fragt strikt nacheinander.

Token:
- Statischer Token (kein OAuth, kein Ablauf dokumentiert). SEEDING_ALLIANCE_TOKEN in ssp_skripte/.env.
- Optional SEEDING_ALLIANCE_WEBSITE_IDS=1,2,3 -> nur diese Websites abfragen.

Aufruf:
    py seeding_alliance_report.py                         # gestern
    py seeding_alliance_report.py 2026-11-01 2026-11-30   # eigener Zeitraum (inkl. Enddatum)
"""

import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import pandas as pd

from env_utils import load_env_file

# ─────────────────────────────────────────────
# 1. KONFIGURATION
#    Credentials aus Umgebungsvariablen bzw. ssp_skripte/.env (nicht im Code hardcoden!)
# ─────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = SCRIPT_DIR / "output"
load_env_file(SCRIPT_DIR / ".env")

QUERY_URL = "https://analytics.nativendo.de:443/query"
TIMEZONE  = "Europe/Berlin"

# Alle lt. Doku verfügbaren Keys
DIMENSIONS = ["website_id", "website", "ad_unit_id", "ad_unit", "device_type"]
METRICS    = [
    "creative_impression",
    "creative_visible_impression",
    "creative_click",
    "ctr",
    "publisher_ecpm",
    "billing_credit",
]
SUM_METRICS = ["creative_impression", "creative_visible_impression", "creative_click", "billing_credit"]

POLL_INTERVAL_S = 5
POLL_TIMEOUT_S  = 15 * 60


# ─────────────────────────────────────────────
# 2. REQUESTS
# ─────────────────────────────────────────────
def _token():
    token = os.environ.get("SEEDING_ALLIANCE_TOKEN")
    if not token:
        raise RuntimeError("SEEDING_ALLIANCE_TOKEN fehlt (Umgebung bzw. ssp_skripte/.env)")
    return token


def _post(body, max_retries=5):
    """POST an /query; 429/5xx -> Backoff + Retry. Gibt das JSON zurück (auch bei Fehlern mit msg)."""
    for attempt in range(max_retries):
        resp = requests.post(QUERY_URL, json=body, timeout=120)
        if resp.status_code == 429 or resp.status_code >= 500:
            wait = 5 * 2 ** attempt
            print(f"  HTTP {resp.status_code}, neuer Versuch in {wait}s ...")
            time.sleep(wait)
            continue
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(f"Seeding Alliance: HTTP {resp.status_code}, keine JSON-Antwort: {resp.text[:500]}")
        if resp.status_code != 200:
            msg = data.get("msg", resp.text)
            hint = ""
            if "no permission" in msg:
                hint = " -> Token ist gültig, aber für diese Datenquelle nicht freigeschaltet (bei Seeding Alliance anfragen)."
            elif "no valid token" in msg:
                hint = " -> SEEDING_ALLIANCE_TOKEN prüfen."
            raise RuntimeError(f"Seeding Alliance: HTTP {resp.status_code} '{msg}'{hint}")
        return data
    raise RuntimeError(f"Seeding Alliance: nach {max_retries} Versuchen weiter HTTP {resp.status_code} {resp.text[:500]}")


def to_unix_range(start_date, end_date):
    """
    Kalendertage (Berliner Zeit, Enddatum inklusive) -> [startDate, endDate) als Unix-Timestamps.
    Wie im Doku-Beispiel: 1773097200 = 10.03.2026 00:00 Berlin, 1773183600 = 11.03.2026 00:00 Berlin (= 1 Tag).
    """
    tz = ZoneInfo(TIMEZONE)
    start = datetime.combine(date.fromisoformat(start_date), datetime.min.time(), tz)
    end   = datetime.combine(date.fromisoformat(end_date) + timedelta(days=1), datetime.min.time(), tz)
    return int(start.timestamp()), int(end.timestamp())


def fetch_report(start_date, end_date, dimensions=None, metrics=None, website_ids=None):
    dimensions = dimensions or DIMENSIONS
    metrics    = metrics or METRICS
    start_ts, end_ts = to_unix_range(start_date, end_date)
    token = _token()

    body = {
        "token":      token,
        "dimensions": dimensions,
        "timezone":   TIMEZONE,
        "metrics":    metrics,
        "startDate":  start_ts,
        "endDate":    end_ts,
        "groupBy":    dimensions,
        "orderBy":    [{"key": "website_id", "value": "ascending"}],
    }
    if website_ids:
        body["filter"] = [{"key": "website_id", "value": [str(w) for w in website_ids]}]

    data = _post(body)
    job = data.get("job") or {}
    job_id = job.get("id")
    if not job_id:
        raise RuntimeError(f"Seeding Alliance: keine Job-ID erhalten: {json.dumps(data)[:500]}")
    print(f"  Job {job_id[:12]}... {job.get('status')} ({data.get('msg')})")

    # Pollen (Methode 1 der Doku: token + Job-ID)
    deadline = time.time() + POLL_TIMEOUT_S
    status = job.get("status")
    while status != "DONE":
        if status not in ("PENDING", "RUNNING"):
            raise RuntimeError(f"Seeding Alliance: Job-Status '{status}': {json.dumps(data)[:500]}")
        if time.time() > deadline:
            raise RuntimeError(f"Seeding Alliance: Job nach {POLL_TIMEOUT_S}s noch nicht fertig (Status {status})")
        time.sleep(POLL_INTERVAL_S)
        data = _post({"token": token, "id": job_id})
        job = data.get("job") or {}
        if job.get("status") != status:
            print(f"  Job {job.get('status')} ({data.get('msg')})")
        status = job.get("status")

    result = job.get("result") or {}
    if isinstance(result, str):
        result = json.loads(result) if result.strip() else {}
    rows = result.get("data") or []
    if result.get("rows") is not None and result["rows"] != len(rows):
        print(f"  WARNUNG: API meldet rows={result['rows']}, erhalten wurden {len(rows)} Zeilen.")

    df = pd.DataFrame(rows)
    if df.empty:
        return df

    # "2026-10-3 00:00:00" -> 2026-10-03
    if "date" in df.columns:
        parsed = pd.to_datetime(df["date"], format="%Y-%m-%d %H:%M:%S", errors="coerce")
        df["date"] = parsed.dt.date.where(parsed.notna(), df["date"])
    for m in metrics:
        if m in df.columns:
            df[m] = pd.to_numeric(df[m], errors="coerce")
    return df


# ─────────────────────────────────────────────
# 3. MAIN: Detail-CSV + Summary pro Website/Ad Unit
# ─────────────────────────────────────────────
def main(start_date=None, end_date=None):
    yesterday  = (date.today() - timedelta(days=1)).isoformat()
    start_date = start_date or yesterday
    end_date   = end_date or start_date

    website_ids = [w.strip() for w in os.environ.get("SEEDING_ALLIANCE_WEBSITE_IDS", "").split(",") if w.strip()]
    print(f"Seeding Alliance: {start_date} bis {end_date} ({TIMEZONE}), dimensions={','.join(DIMENSIONS)}"
          + (f", website_ids={','.join(website_ids)}" if website_ids else ""))
    df = fetch_report(start_date, end_date, website_ids=website_ids)

    if df.empty:
        print("Keine Zeilen zurückgegeben.")
        return df, pd.DataFrame()

    preferred_order = ["date", "website", "ad_unit", "device_type", "website_id", "ad_unit_id"] + METRICS
    df = df[[c for c in preferred_order if c in df.columns] + [c for c in df.columns if c not in preferred_order]]

    keys = [k for k in ["website", "ad_unit", "ad_unit_id"] if k in df.columns]
    summary = (
        df.groupby(keys, dropna=False)[[m for m in SUM_METRICS if m in df.columns]]
        .sum()
        .reset_index()
    )
    imps = summary["creative_impression"].where(summary["creative_impression"] > 0)
    if "billing_credit" in summary.columns:
        summary["eCpm"] = (summary["billing_credit"] / imps * 1000).round(2)
        summary = summary.sort_values("billing_credit", ascending=False)
    if "creative_click" in summary.columns:
        summary["ctr_pct"] = (summary["creative_click"] / imps * 100).round(3)
    if "creative_visible_impression" in summary.columns:
        summary["viewability_pct"] = (summary["creative_visible_impression"] / imps * 100).round(1)

    OUTPUT_DIR.mkdir(exist_ok=True)
    suffix = f"{start_date}_{end_date}"
    df.to_csv(OUTPUT_DIR / f"seeding_alliance_detailed_{suffix}.csv", index=False)
    summary.to_csv(OUTPUT_DIR / f"seeding_alliance_by_ad_unit_{suffix}.csv", index=False)
    print(f"{len(df)} Zeilen, CSVs gespeichert in {OUTPUT_DIR}")

    totals = {m: df[m].sum() for m in SUM_METRICS if m in df.columns}
    print(f"\nGesamt: Billing Credit {totals.get('billing_credit', 0):,.2f}, "
          f"Impressions {int(totals.get('creative_impression', 0)):,}, "
          f"Visible {int(totals.get('creative_visible_impression', 0)):,}, "
          f"Clicks {int(totals.get('creative_click', 0)):,}")
    print("\nTop 20 Ad Units:")
    print(summary.head(20).to_string(index=False))

    return df, summary


if __name__ == "__main__":
    main(*sys.argv[1:3])
