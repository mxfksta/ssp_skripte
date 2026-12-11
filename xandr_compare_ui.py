"""
Xandr – welcher API-Report trifft die UI-Zahlen? (Diagnose)
------------------------------------------------------------
Holt fuer EINEN Tag die Kandidaten-Metriken aus drei Report-Typen und stellt sie je
Site ("Placement Group" in der UI) nebeneinander, zum Abgleich mit der UI-Ansicht
"Network Analytics" (Spalten Imps / Revenue in USD):

  network_analytics            imps, revenue, booked_revenue, reseller_revenue   (ganzes Netzwerk)
  publisher_analytics          imps_total, imps_sold, publisher_revenue(_pub_curr)  (je Publisher)
  network_publisher_analytics  imps_total, imps_sold, network_revenue, publisher_revenue (je Publisher)

Direkt nach einem Refresh der UI laufen lassen, die Zahlen fuer "heute" steigen laufend.
Zeitzone wie im Hauptskript ueber XANDR_TIMEZONE (sollte zur UI-Einstellung passen).

Aufruf:
    py xandr_compare_ui.py                       # heute, Top-15 Sites
    py xandr_compare_ui.py 2026-12-11 5706580    # Tag + eine site_id
"""

import sys
from datetime import date, datetime, timedelta

import pandas as pd

import xandr_publisher_report as base

KEYS = ["site_id", "site_name"]
CANDIDATES = {
    "network_analytics": ["imps", "revenue", "booked_revenue", "reseller_revenue"],
    "publisher_analytics": ["imps_total", "imps_sold", "publisher_revenue", "publisher_revenue_pub_curr"],
    "network_publisher_analytics": ["imps_total", "imps_sold", "network_revenue", "publisher_revenue",
                                    "publisher_revenue_pub_curr"],
}
SHORT = {"network_analytics": "NA", "publisher_analytics": "PA", "network_publisher_analytics": "NPA"}


def fetch(session, report_type, metrics, day, end_exclusive):
    available = base.get_report_metadata(session, report_type)
    metrics = [m for m in metrics if m in available]
    columns = ["day"] + KEYS + metrics
    print(f"\n=== {report_type}: {', '.join(metrics)}")
    if report_type == "network_analytics":
        targets = [(None, "netzwerk")]
    else:
        targets = list(base.PUBLISHER_LOOKUP.items())
    frames = []
    for publisher_id, name in targets:
        raw = base.fetch_report(session, report_type, publisher_id, name, columns, day, end_exclusive)
        if not raw.empty:
            frames.append(raw)
    if not frames:
        return pd.DataFrame(columns=KEYS)
    df = pd.concat(frames, ignore_index=True)
    for m in metrics:
        df[m] = pd.to_numeric(df[m], errors="coerce").fillna(0)
    out = df.groupby(KEYS, dropna=False)[metrics].sum().reset_index()
    return out.rename(columns={m: f"{SHORT[report_type]}_{m}" for m in metrics})


def main(day=None, site_id=None):
    day = day or datetime.now(base.LOCAL_TZ).date().isoformat()
    end_exclusive = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    print(f"Vergleich fuer {day}, timezone={base.REPORT_TIMEZONE or 'API-Default'}")

    session = base.new_session()
    result = None
    for report_type, metrics in CANDIDATES.items():
        part = fetch(session, report_type, metrics, day, end_exclusive).drop(columns=["site_name"])
        result = part if result is None else result.merge(part, on="site_id", how="outer")

    result = result.fillna(0)
    if site_id:
        result = result[result["site_id"].astype(str) == str(site_id)]
    sort_col = "NA_imps" if "NA_imps" in result.columns else result.columns[1]
    result = result.sort_values(sort_col, ascending=False)

    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    print("\nJe site_id (Revenue ohne _pub_curr = USD):")
    print(result.head(15).set_index("site_id").T.round(2).to_string())
    print("\nSumme aller Sites:")
    print(result.drop(columns=["site_id"]).sum().round(2).to_string())

    base.OUTPUT_DIR.mkdir(exist_ok=True)
    path = base.OUTPUT_DIR / f"xandr_compare_ui_{day}.csv"
    result.to_csv(path, index=False)
    print(f"\nCSV: {path}")
    return result


if __name__ == "__main__":
    main(*sys.argv[1:3])
