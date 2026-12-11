"""
Xandr / Microsoft Monetize – Publisher Analytics (ohne Buyer-Filter)
---------------------------------------------------------------------
Ersetzt fuer Tage ab dem Stichtag das alte xandr_buyer_filtered_report.py.
Der Ausschluss der Buyer 9645, 12158 und 11999 ("Prebid-Filter") entfaellt,
damit ist der Umweg ueber `network_publisher_analytics` (+ buyer_member_id,
Re-Aggregation, 1-2 % Abweichung zur UI) nicht mehr noetig. Wir nutzen
`publisher_analytics`, das direkt auf day/site/placement liefert.

Backfills VOR dem Stichtag (mit Buyer-Ausschluss): xandr_publisher_report_combined.py

Ablauf:
1. POST /auth  (Token OHNE "Bearer", 2 h gueltig, max. 10 Auths / 5 min, bei 429 warten)
2. GET  /report?meta=publisher_analytics  (Columns pruefen)
3. POST /report?publisher_id=ID  (je Publisher)
4. GET  /report?id=...  pollen bis execution_status == "ready"
5. GET  /{report.url}  -> CSV
6. Aggregieren, RPM aus Summen berechnen, Publisher-Tags anhaengen

Wichtig:
- end_date der API ist NICHT inklusiv. Auf der Kommandozeile wird (wie bei den anderen
  Skripten im Repo) das letzte Datum INKLUSIV angegeben, das Skript rechnet +1 Tag.
- publisher_currency wird NICHT als Column angefordert (Concat-Problem "EURUSDEURUSD..."),
  sondern aus PUBLISHER_CURRENCY_LOOKUP / Default EUR gesetzt. reporting_currency = USD.
- imps_total (= "Imps" in der UI) ist als letzte Spalte angehaengt; RPMs basieren auf imps_sold.
- Schema: publisher_rpm_pub_curr = EUR, publisher_rpm = USD
  (im alten Skript war publisher_rpm EUR-basiert -> Downstream pruefen!).
- Credentials: XANDR_USER / XANDR_PASSWORD aus Umgebung bzw. ssp_skripte/.env.
- Optional XANDR_TIMEZONE (z. B. Europe/Berlin) -> "timezone" im Report-Request.
  Ohne Angabe gilt der API-Default; erst setzen, wenn der Abgleich mit der UI das nahelegt.

Aufruf:
    py xandr_publisher_report.py                          # gestern (Europe/Berlin)
    py xandr_publisher_report.py 2026-12-11               # ein Tag
    py xandr_publisher_report.py 2026-12-11 2026-12-13    # 11.-13.12. (Ende inklusiv)

Im Notebook die Session wiederverwenden (Auth-Limit):
    df = main("2026-12-11");  df = main("2026-12-12", session=SESSION)
"""

import os
import sys
import time
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from env_utils import load_env_file

# ─────────────────────────────────────────────
# 1. KONFIGURATION
#    Credentials aus Umgebungsvariablen bzw. ssp_skripte/.env (nicht im Code hardcoden!)
# ─────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd()
OUTPUT_DIR = SCRIPT_DIR / "output"
load_env_file(SCRIPT_DIR / ".env")

BASE_URL = "https://api.appnexus.com"
REPORT_TYPE = "publisher_analytics"
LOCAL_TZ = ZoneInfo("Europe/Berlin")
REPORT_TIMEZONE = os.environ.get("XANDR_TIMEZONE")  # None = API-Default

PUBLISHER_LOOKUP = {
    2617203: "express",
    2023343: "ksta",
}
PUBLISHER_CURRENCY_LOOKUP = {}          # z. B. {2617203: "EUR"}; sonst Default
DEFAULT_PUBLISHER_CURRENCY = "EUR"
REPORTING_CURRENCY = "USD"              # Waehrung von `publisher_revenue` (Account-Waehrung)

FINAL_DIMENSIONS = ["day", "site_id", "site_name", "placement_id", "placement_name"]
IMPS_COLUMNS = ["imps_sold", "imps_total"]   # imps_sold = Basis der RPMs, imps_total = UI-"Imps"
REVENUE_COLUMNS = ["publisher_revenue_pub_curr", "publisher_revenue"]  # kein gegenseitiger Fallback
API_RPM_COLUMNS = ["publisher_rpm_pub_curr", "publisher_rpm"]          # nur zur Validierung
UNIQUE_KEY = ["day", "publisherId", "site_id", "placement_id"]

FINAL_COLUMNS = [
    "publisherId", "publisherName", "day", "site_id", "site_name",
    "placement_id", "placement_name", "publisher_currency", "reporting_currency",
    "imps_sold", "publisher_revenue_pub_curr", "publisher_revenue",
    "publisher_rpm_pub_curr", "publisher_rpm",
    "imps_total",   # wie "Imps" in der UI (Network Analytics); am Ende angehaengt, Spalten davor unveraendert
]

POLL_MAX_ATTEMPTS = 60   # x POLL_INTERVAL = max. 10 min (Backfills ueber Wochen brauchen laenger)
POLL_INTERVAL = 10


# ─────────────────────────────────────────────
# 2. HTTP / AUTH / METADATEN
# ─────────────────────────────────────────────
def response_json_or_error(response, action):
    """Prueft HTTP- und Xandr-Status und gibt JSON zurueck."""
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        raise RuntimeError(f"{action} fehlgeschlagen (HTTP {response.status_code}): {response.text[:1000]}") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"{action} lieferte kein gueltiges JSON: {response.text[:1000]}") from exc

    api_status = payload.get("response", {}).get("status")
    if api_status not in (None, "OK"):
        raise RuntimeError(f"{action} von Xandr abgelehnt: {response.text[:1500]}")
    return payload


def authenticate(session, max_attempts=3):
    """Setzt den Authorization-Header (ohne "Bearer"). Bei 429 wird gewartet."""
    user = os.environ.get("XANDR_USER")
    password = os.environ.get("XANDR_PASSWORD")
    if not user or not password:
        raise RuntimeError("XANDR_USER und XANDR_PASSWORD fehlen (Umgebung bzw. ssp_skripte/.env).")

    for attempt in range(1, max_attempts + 1):
        response = session.post(
            f"{BASE_URL}/auth",
            json={"auth": {"username": user, "password": password}},
            timeout=60,
        )
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            try:
                wait_seconds = max(60, int(retry_after)) if retry_after else 300
            except ValueError:
                wait_seconds = 300
            if attempt == max_attempts:
                raise RuntimeError(f"Auth weiterhin HTTP 429. Mindestens {wait_seconds}s warten. {response.text[:500]}")
            print(f"  Auth-Limit (429). Warte {wait_seconds}s (Versuch {attempt}/{max_attempts}) ...")
            time.sleep(wait_seconds)
            continue

        payload = response_json_or_error(response, "Authentifizierung")
        token = payload.get("response", {}).get("token")
        if not token:
            raise RuntimeError(f"Kein Token erhalten: {payload}")
        session.headers.update({"Authorization": token})  # ohne "Bearer"
        print("Xandr-Token erhalten")
        return token

    raise RuntimeError("Authentifizierung konnte nicht abgeschlossen werden.")


def new_session():
    session = requests.Session()
    session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
    authenticate(session)
    return session


def get_report_metadata(session, report_type):
    """Erlaubte Columns des Report-Typs."""
    response = session.get(f"{BASE_URL}/report", params={"meta": report_type}, timeout=60)
    meta = response_json_or_error(response, f"Metadaten fuer {report_type}").get("response", {}).get("meta", {})
    return {c.get("column") for c in meta.get("columns", []) if c.get("column")}


# ─────────────────────────────────────────────
# 3. REPORT BESTELLEN, POLLEN, HERUNTERLADEN
# ─────────────────────────────────────────────
def order_report(session, report_type, publisher_id, report_columns, start, end_exclusive):
    report = {
        "report_type": report_type,
        "columns": report_columns,
        "start_date": start,
        "end_date": end_exclusive,
        "orders": [{"order_by": "day", "direction": "ASC"}],
        "format": "csv",
    }
    if REPORT_TIMEZONE:
        report["timezone"] = REPORT_TIMEZONE
    response = session.post(
        f"{BASE_URL}/report",
        params={"publisher_id": publisher_id} if publisher_id else None,  # None = ganzes Netzwerk
        json={"report": report},
        timeout=120,
    )
    payload = response_json_or_error(response, f"Report-Bestellung {report_type} fuer Publisher {publisher_id}")
    report_id = payload.get("response", {}).get("report_id")
    if not report_id:
        raise RuntimeError(f"Keine Report-ID fuer Publisher {publisher_id}: {payload}")
    return report_id


def wait_for_report(session, report_id, label):
    time.sleep(5)
    for attempt in range(1, POLL_MAX_ATTEMPTS + 1):
        response = session.get(f"{BASE_URL}/report", params={"id": report_id}, timeout=60)
        data = response_json_or_error(response, f"Statusabfrage {label}").get("response", {})
        status = data.get("execution_status")
        print(f"    Versuch {attempt}/{POLL_MAX_ATTEMPTS}: execution_status = {status}")
        if status == "ready":
            url = data.get("report", {}).get("url")
            if not url:
                raise RuntimeError(f"Report {report_id} ready, aber ohne Download-URL.")
            return url
        if status == "error":
            raise RuntimeError(f"Report fuer {label} fehlgeschlagen: {data}")
        time.sleep(POLL_INTERVAL)
    raise TimeoutError(f"Timeout fuer {label} (Report-ID {report_id}).")


def download_report_csv(session, report_url, label):
    response = session.get(f"{BASE_URL}/{report_url.lstrip('/')}", timeout=180)
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        raise RuntimeError(f"Download {label} fehlgeschlagen (HTTP {response.status_code}): {response.text[:1000]}") from exc
    if not response.text.strip():
        return pd.DataFrame()
    return pd.read_csv(StringIO(response.text))


def fetch_report(session, report_type, publisher_id, publisher_name, report_columns, start, end_exclusive):
    report_id = order_report(session, report_type, publisher_id, report_columns, start, end_exclusive)
    url = wait_for_report(session, report_id, publisher_name)
    raw = download_report_csv(session, url, publisher_name)
    print(f"  {len(raw)} Rohzeilen")
    return raw


def build_report_columns(available, extra_dimensions=(), with_api_rpm=True):
    """Columns fuer den Request; bricht ab, wenn der Report-Typ eine Pflicht-Column nicht kennt."""
    columns = FINAL_DIMENSIONS + list(extra_dimensions) + IMPS_COLUMNS + REVENUE_COLUMNS
    missing = sorted(set(columns) - available)
    if missing:
        raise RuntimeError(f"Report-Typ unterstuetzt diese Columns nicht: {missing}")
    if with_api_rpm:
        columns += [c for c in API_RPM_COLUMNS if c in available]
    # KEIN publisher_currency als Column (Concat-Problem).
    return columns


# ─────────────────────────────────────────────
# 4. AUFBEREITUNG
# ─────────────────────────────────────────────
def transform(df, publisher_id, publisher_name, expect_unique=True):
    """Typen bereinigen, auf FINAL_DIMENSIONS aggregieren, RPMs aus Summen, Tags setzen."""
    if df.empty:
        print(f"  Keine Daten fuer {publisher_name}; wird uebersprungen.")
        return pd.DataFrame(columns=FINAL_COLUMNS)

    missing = sorted(set(FINAL_DIMENSIONS + IMPS_COLUMNS + REVENUE_COLUMNS) - set(df.columns))
    if missing:
        raise RuntimeError(f"{publisher_name}: fehlende Spalten {missing}. Vorhanden: {list(df.columns)}")

    df = df.copy()
    for col in IMPS_COLUMNS + REVENUE_COLUMNS + [c for c in API_RPM_COLUMNS if c in df.columns]:
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)

    # publisher_analytics liefert je Placement zusaetzlich reine Nullzeilen (imps/Revenue/RPM = 0,
    # vermutlich interne Aufteilung z. B. nach Imp-Typ). Die stoeren die Summen nicht und werden
    # beim Duplikat-Check ignoriert. Echte Duplikate = mehrere Zeilen MIT Werten je Kombination.
    value_cols = ["imps_sold"] + REVENUE_COLUMNS   # imps_total bewusst nicht: Nullzeilen koennen unverkaufte Imps tragen
    has_values = df[value_cols].ne(0).any(axis=1)
    zero_dups = int(df.duplicated(subset=FINAL_DIMENSIONS).sum()) - int(df[has_values].duplicated(subset=FINAL_DIMENSIONS).sum())
    dup_count = int(df[has_values].duplicated(subset=FINAL_DIMENSIONS).sum())
    if zero_dups:
        print(f"  {zero_dups} zusaetzliche Nullzeilen (unkritisch)")
    if dup_count and expect_unique:
        print(f"  WARNUNG: {dup_count} doppelte Dimensions-Kombinationen mit Werten -> wird aggregiert.")
        example = df[has_values & df.duplicated(subset=FINAL_DIMENSIONS, keep=False)].sort_values(FINAL_DIMENSIONS).head(6)
        print("  Beispiele:\n" + example.to_string(index=False))
        OUTPUT_DIR.mkdir(exist_ok=True)
        raw_path = OUTPUT_DIR / f"xandr_raw_{publisher_name}.csv"
        df.to_csv(raw_path, index=False)
        print(f"  Rohdaten gespeichert: {raw_path}")

    agg = (
        df.groupby(FINAL_DIMENSIONS, dropna=False)
        .agg(
            imps_sold=("imps_sold", "sum"),
            imps_total=("imps_total", "sum"),
            publisher_revenue_pub_curr=("publisher_revenue_pub_curr", "sum"),
            publisher_revenue=("publisher_revenue", "sum"),
        )
        .reset_index()
    )

    imps = agg["imps_sold"].where(agg["imps_sold"] > 0)  # 0 -> NaN, RPM dann 0
    agg["publisher_rpm_pub_curr"] = (agg["publisher_revenue_pub_curr"] / imps * 1000).fillna(0).round(4)
    agg["publisher_rpm"] = (agg["publisher_revenue"] / imps * 1000).fillna(0).round(4)

    # Validierung: berechnete RPM vs. API-RPM (nur Zeilen mit Werten, nur ohne echte Duplikate;
    # die API rundet RPMs auf 3 Nachkommastellen -> Abweichung bis ~0,0005 ist normal)
    if not dup_count and all(c in df.columns for c in API_RPM_COLUMNS):
        api = df.loc[has_values, FINAL_DIMENSIONS + API_RPM_COLUMNS]
        check = agg.merge(api, on=FINAL_DIMENSIONS, suffixes=("", "_api"))
        for c in API_RPM_COLUMNS:
            diff = (check[c] - check[f"{c}_api"]).abs().max()
            print(f"  max. Abweichung {c} berechnet vs. API: {diff:.4f}")

    currency = PUBLISHER_CURRENCY_LOOKUP.get(publisher_id, DEFAULT_PUBLISHER_CURRENCY)
    agg["publisher_currency"] = currency
    agg["reporting_currency"] = REPORTING_CURRENCY
    agg["publisherId"] = publisher_id
    agg["publisherName"] = publisher_name

    print(
        f"  {len(agg)} Zeilen | imps_sold {agg['imps_sold'].sum():,.0f} | imps_total {agg['imps_total'].sum():,.0f} | "
        f"Revenue {agg['publisher_revenue_pub_curr'].sum():,.2f} {currency} / "
        f"{agg['publisher_revenue'].sum():,.2f} {REPORTING_CURRENCY}"
    )
    return agg[FINAL_COLUMNS]


def combine_and_check(frames):
    """Frames zusammenfuehren, sortieren und die Akzeptanzchecks aus dem Briefing loggen."""
    frames = [f for f in frames if not f.empty]
    if not frames:
        return pd.DataFrame(columns=FINAL_COLUMNS)
    df = pd.concat(frames, ignore_index=True)
    df = df.sort_values(["day", "publisherId", "site_id", "placement_id"]).reset_index(drop=True)

    # Briefing 4.6: keine Duplikate auf day + publisherId + site_id + placement_id
    dups = int(df.duplicated(subset=UNIQUE_KEY).sum())
    print(f"\nCheck Duplikate auf {'+'.join(UNIQUE_KEY)}: {dups}" + ("  <- PRUEFEN!" if dups else ""))

    # Briefing 4.5: site_ids, die bei mehreren Publishern auftauchen (Express unter ksta?)
    sites_per_pub = df.groupby("site_id")["publisherName"].nunique()
    shared = sites_per_pub[sites_per_pub > 1].index.tolist()
    if shared:
        print(f"WARNUNG: site_ids bei mehreren Publishern (Doppelzaehlung?): {shared}")

    summary = (
        df.groupby(["publisherId", "publisherName"])
        .agg(sites=("site_id", "nunique"), imps_sold=("imps_sold", "sum"), imps_total=("imps_total", "sum"),
             revenue_pub_curr=("publisher_revenue_pub_curr", "sum"), revenue_usd=("publisher_revenue", "sum"))
        .reset_index()
    )
    print("\nSummen je Publisher (gegen Xandr-UI pruefen, Ziel < 0,5 %):")
    print(summary.to_string(index=False))
    return df


def parse_period(start_date=None, end_date=None):
    """CLI-Datum (Ende inklusiv) -> (start, end_exclusive) als ISO-Strings. Default: gestern."""
    if start_date is None:
        start = datetime.now(LOCAL_TZ).date() - timedelta(days=1)
    else:
        start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date) if end_date else start
    if end < start:
        raise ValueError(f"Ende {end} liegt vor Start {start}.")
    return start.isoformat(), (end + timedelta(days=1)).isoformat()


def save(df, name, start, end_exclusive):
    OUTPUT_DIR.mkdir(exist_ok=True)
    end_inclusive = (date.fromisoformat(end_exclusive) - timedelta(days=1)).isoformat()
    path = OUTPUT_DIR / f"{name}_{start}_{end_inclusive}.csv"
    df.to_csv(path, index=False)
    print(f"\nGesamt: {len(df)} Zeilen, CSV gespeichert: {path}")
    return path


# ─────────────────────────────────────────────
# 5. MAIN
# ─────────────────────────────────────────────
def main(start_date=None, end_date=None, session=None):
    start, end_exclusive = parse_period(start_date, end_date)
    print(f"Xandr {REPORT_TYPE}: {start} bis {end_exclusive} (API-Ende nicht inklusiv), "
          f"timezone={REPORT_TIMEZONE or 'API-Default'}")

    session = session or new_session()
    globals()["SESSION"] = session

    available = get_report_metadata(session, REPORT_TYPE)
    print(f"Metadaten geladen: {len(available)} Columns")
    report_columns = build_report_columns(available)

    frames = []
    for publisher_id, publisher_name in PUBLISHER_LOOKUP.items():
        print(f"\n> {publisher_name} ({publisher_id})")
        raw = fetch_report(session, REPORT_TYPE, publisher_id, publisher_name, report_columns, start, end_exclusive)
        frames.append(transform(raw, publisher_id, publisher_name))

    df = combine_and_check(frames)
    save(df, "xandr_publisher_report", start, end_exclusive)
    print(df.head(20).to_string(index=False))
    return df


if __name__ == "__main__":
    main(*sys.argv[1:3])
