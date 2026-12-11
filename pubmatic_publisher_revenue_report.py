"""
PubMatic Analytics Standard API – Publisher Revenue Report
-----------------------------------------------------------
Docs (Login nötig, help.pubmatic.com/publisher/reference):
- Other Publisher APIs > Analytics Standard API
  GET /v1/analytics/data/publisher/{publisherId}
- Developer Home > Updating the PubMatic API access token

Entspricht im PubMatic-UI: Dimensions Date / Domain / Channel,
Metrics Revenue / Paid Impressions / Net Revenue.

Token (lt. PubMatic-Doku):
- Access Token ist 60 Tage gültig und soll alle 55 Tage per Refresh Token erneuert werden.
- KEIN Login per Passwort bei jedem Lauf: 200 Token-Erzeugungen in 20 min sperren das Konto.
- Erstes Setup: PM_USER_EMAIL, PM_ACCESS_TOKEN, PM_REFRESH_TOKEN und PM_TOKEN_ISSUED
  (Ausstellungsdatum, YYYY-MM-DD) in ssp_skripte/.env eintragen. Beim ersten Lauf wird daraus
  ssp_skripte/pubmatic_token.json; ab dann erneuert das Skript den Token dort selbst.

Aufruf:
    py pubmatic_publisher_revenue_report.py                         # Quartal bis gestern
    py pubmatic_publisher_revenue_report.py 2026-11-01 2026-11-30   # eigener Zeitraum
"""

import json
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import requests
import pandas as pd

from env_utils import load_env_file

# ─────────────────────────────────────────────
# 1. KONFIGURATION
#    Credentials aus Umgebungsvariablen bzw. ssp_skripte/.env (nicht im Code hardcoden!)
# ─────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = SCRIPT_DIR / "output"
TOKEN_FILE = SCRIPT_DIR / "pubmatic_token.json"
load_env_file(SCRIPT_DIR / ".env")

BASE_URL       = "https://api.pubmatic.com"
REFRESH_URL    = f"{BASE_URL}/v1/developer-integrations/developer/refreshToken"
REPORT_URL_FMT = f"{BASE_URL}/v1/analytics/data/publisher/{{pub_id}}"

DIMENSIONS = ["date", "appDomain", "channelId"]          # UI: Date, Domain, Channel
METRICS    = ["revenue", "paidImpressions", "netRevenue"]
# Optional, z.B. Europe/Berlin (API-Default: PST). Mit appDomain lehnt die API das ab (400, Stand 12/2026).
TIMEZONE   = os.environ.get("PM_TIMEZONE")
PAGE_SIZE  = 256000   # Maximum lt. Doku

REFRESH_AFTER_DAYS = 55


# ─────────────────────────────────────────────
# 2. ACCESS TOKEN
#    PUT /v1/developer-integrations/developer/refreshToken
#    Body {"email", "refreshToken"}, Bearer = aktueller Access Token
# ─────────────────────────────────────────────
def _load_token():
    if TOKEN_FILE.exists():
        return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))

    missing = [k for k in ("PM_USER_EMAIL", "PM_ACCESS_TOKEN", "PM_REFRESH_TOKEN") if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"{', '.join(missing)} fehlen (Umgebung bzw. ssp_skripte/.env) und es gibt noch keine {TOKEN_FILE.name}")

    issued = os.environ.get("PM_TOKEN_ISSUED")
    if not issued:
        print(f"  WARNUNG: PM_TOKEN_ISSUED fehlt – nehme heute an. Ist der Token älter, läuft er früher ab als gedacht.")
    token = {
        "userEmail":    os.environ["PM_USER_EMAIL"],
        "accessToken":  os.environ["PM_ACCESS_TOKEN"],
        "refreshToken": os.environ["PM_REFRESH_TOKEN"],
        "issuedAt":     issued or date.today().isoformat(),
    }
    _save_token(token)
    return token


def _save_token(token):
    TOKEN_FILE.write_text(json.dumps(token, indent=2), encoding="utf-8")


def get_access_token():
    token = _load_token()
    age = (date.today() - date.fromisoformat(token["issuedAt"])).days
    if age < REFRESH_AFTER_DAYS:
        return token["accessToken"]

    print(f"  Access Token ist {age} Tage alt – erneuere per Refresh Token ...")
    resp = requests.put(
        REFRESH_URL,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token['accessToken']}"},
        json={"email": token["userEmail"], "refreshToken": token["refreshToken"]},
        timeout=30,
    )
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"PubMatic token refresh failed: {resp.status_code} {resp.text}")

    new = resp.json()
    token = {
        "userEmail":    new.get("userEmail", token["userEmail"]),
        "accessToken":  new["accessToken"],
        "refreshToken": new["refreshToken"],
        "issuedAt":     date.today().isoformat(),
    }
    _save_token(token)
    print(f"  Neuer Token gespeichert in {TOKEN_FILE.name}")
    return token["accessToken"]


# ─────────────────────────────────────────────
# 3. REPORT ABRUFEN
#    GET /v1/analytics/data/publisher/{publisherId}
#    Response: {"columns": [...], "rows": [[...]], "displayValue": {dim: {id: name}}, "currency": "EUR"}
# ─────────────────────────────────────────────
def fetch_report(pub_id, start_date, end_date, dimensions=None, metrics=None, max_retries=5):
    dimensions = dimensions or DIMENSIONS
    metrics    = metrics or METRICS
    params = {
        "fromDate":      f"{start_date}T00:00",
        "toDate":        f"{end_date}T23:59",
        "dateUnit":      "date",
        "dimensions":    ",".join(dimensions),
        "metrics":       ",".join(metrics),
        "pageSize":      PAGE_SIZE,
    }
    if TIMEZONE:
        params["fluidTimezone"] = TIMEZONE
    headers = {"Authorization": f"Bearer {get_access_token()}"}

    for attempt in range(max_retries):
        resp = requests.get(REPORT_URL_FMT.format(pub_id=pub_id), headers=headers, params=params, timeout=120)
        if resp.status_code == 429 or resp.status_code >= 500:
            wait = 5 * 2 ** attempt
            print(f"  HTTP {resp.status_code}, neuer Versuch in {wait}s ...")
            time.sleep(wait)
            continue
        if resp.status_code != 200:
            raise RuntimeError(f"PubMatic report failed: {resp.status_code} {resp.text}")
        break
    else:
        raise RuntimeError(f"PubMatic report failed after {max_retries} attempts: {resp.status_code} {resp.text}")

    data = resp.json()
    if data.get("alert"):
        print(f"  Hinweis von PubMatic: {data['alert']}")

    df = pd.DataFrame(data.get("rows", []), columns=data.get("columns", []))
    if len(df) >= PAGE_SIZE:
        print(f"  WARNUNG: {len(df)} Zeilen = pageSize – Ergebnis vermutlich abgeschnitten, Zeitraum verkleinern.")

    for col, mapping in (data.get("displayValue") or {}).items():
        if col.endswith("Id") and col in df.columns:
            df[col[:-2] + "Name"] = df[col].astype(str).map(mapping)

    return df, data.get("currency", "")


# ─────────────────────────────────────────────
# 4. MAIN: Detail-CSV + Summary pro Domain/Channel
# ─────────────────────────────────────────────
def quarter_to_date():
    yesterday = date.today() - timedelta(days=1)
    quarter_start = date(yesterday.year, 3 * ((yesterday.month - 1) // 3) + 1, 1)
    return quarter_start.isoformat(), yesterday.isoformat()


def main(start_date=None, end_date=None):
    pub_id = os.environ.get("PM_PUB_ID")
    if not pub_id:
        raise RuntimeError("PM_PUB_ID fehlt (Umgebung bzw. ssp_skripte/.env)")

    if not start_date:
        start_date, end_date = quarter_to_date()
    end_date = end_date or start_date

    print(f"PubMatic Analytics: {start_date} bis {end_date} ({TIMEZONE or 'PST, API-Default'}), dimensions={','.join(DIMENSIONS)}")
    df, currency = fetch_report(pub_id, start_date, end_date)

    if df.empty:
        print("Keine Zeilen zurückgegeben.")
        return df, pd.DataFrame()

    df = df.rename(columns={"appDomain": "domain"})
    preferred_order = ["date", "domain", "channelName", "channelId", "revenue", "netRevenue", "paidImpressions"]
    df = df[[c for c in preferred_order if c in df.columns] + [c for c in df.columns if c not in preferred_order]]

    summary = (
        df.groupby(["domain", "channelName"], dropna=False)
        .agg(revenue=("revenue", "sum"), netRevenue=("netRevenue", "sum"), paidImpressions=("paidImpressions", "sum"))
        .reset_index()
        .sort_values("revenue", ascending=False)
    )
    summary["eCpm"] = (summary["revenue"] / summary["paidImpressions"].where(summary["paidImpressions"] > 0) * 1000).round(2)

    OUTPUT_DIR.mkdir(exist_ok=True)
    suffix = f"{start_date}_{end_date}"
    df.to_csv(OUTPUT_DIR / f"pubmatic_detailed_{suffix}.csv", index=False)
    summary.to_csv(OUTPUT_DIR / f"pubmatic_by_domain_channel_{suffix}.csv", index=False)
    print(f"{len(df)} Zeilen, Währung {currency}, CSVs gespeichert in {OUTPUT_DIR}")

    print(f"\nGesamt: Revenue {df['revenue'].sum():,.2f} {currency}, "
          f"Net Revenue {df['netRevenue'].sum():,.2f} {currency}, "
          f"Paid Impressions {int(df['paidImpressions'].sum()):,}")
    print("\nTop 20 Domain/Channel:")
    print(summary.head(20).to_string(index=False))

    return df, summary


if __name__ == "__main__":
    main(*sys.argv[1:3])
