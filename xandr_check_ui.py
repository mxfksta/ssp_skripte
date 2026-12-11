"""
Xandr – API-Output gegen UI-Werte pruefen (Akzeptanzkriterium: Abweichung < 0,5 %)
-----------------------------------------------------------------------------------
1. API-Report ziehen:   py xandr_publisher_report.py 2026-12-11 2026-12-13
2. UI-Werte eintragen:  xandr_ui_werte_vorlage.csv (UI "Network Analytics", je Tag und
                        Placement Group: Imps, Revenue in USD; Zeile GESAMT = Summe aller)
3. Pruefen:             py xandr_check_ui.py 2026-12-11 2026-12-13

Verglichen wird UI "Imps" mit imps_total und UI "Revenue" ($) mit publisher_revenue.
Stimmt die Summe ueber alle Tage, aber nicht die einzelnen Tage, liegt es an der
Zeitzone -> XANDR_TIMEZONE in .env auf die UI-Zeitzone setzen und Schritt 1 wiederholen.
"""

import sys

import pandas as pd

import xandr_publisher_report as base

TOLERANCE_PCT = 0.5


def pct(api, ui):
    return (api - ui) / ui * 100 if ui else float("nan")


def main(start_date, end_date, ui_file="xandr_ui_werte_vorlage.csv"):
    api_path = base.OUTPUT_DIR / f"xandr_publisher_report_{start_date}_{end_date}.csv"
    if not api_path.exists():
        raise SystemExit(f"{api_path} fehlt. Erst: py xandr_publisher_report.py {start_date} {end_date}")
    api = pd.read_csv(api_path, dtype={"site_id": str})
    ui = pd.read_csv(base.SCRIPT_DIR / ui_file, dtype={"site_id": str}).dropna(subset=["imps", "revenue_usd"])
    if ui.empty:
        raise SystemExit(f"In {ui_file} sind noch keine UI-Werte eingetragen.")

    per_site = api.groupby(["day", "site_id"])[["imps_total", "imps_sold", "publisher_revenue"]].sum()
    per_day = api.groupby("day")[["imps_total", "imps_sold", "publisher_revenue"]].sum()

    rows = []
    for r in ui.itertuples(index=False):
        if str(r.site_id).upper() == "GESAMT":
            a = per_day.loc[r.day] if r.day in per_day.index else None
        else:
            a = per_site.loc[(r.day, r.site_id)] if (r.day, r.site_id) in per_site.index else None
        api_imps = a["imps_total"] if a is not None else 0
        api_rev = a["publisher_revenue"] if a is not None else 0
        rows.append({
            "day": r.day, "site_id": r.site_id, "site_name": r.site_name,
            "ui_imps": r.imps, "api_imps_total": api_imps, "diff_imps_%": round(pct(api_imps, r.imps), 3),
            "ui_revenue_usd": r.revenue_usd, "api_revenue_usd": round(api_rev, 2),
            "diff_revenue_%": round(pct(api_rev, r.revenue_usd), 3),
        })
    result = pd.DataFrame(rows)
    result["ok"] = (result["diff_imps_%"].abs() < TOLERANCE_PCT) & (result["diff_revenue_%"].abs() < TOLERANCE_PCT)

    pd.set_option("display.width", 250)
    print(result.to_string(index=False))

    # Zeitzonen-Hinweis: Summe ueber alle Tage je site_id
    totals = result.groupby("site_id")[["ui_imps", "api_imps_total", "ui_revenue_usd", "api_revenue_usd"]].sum()
    totals["diff_imps_%"] = [round(pct(a, u), 3) for a, u in zip(totals.api_imps_total, totals.ui_imps)]
    totals["diff_revenue_%"] = [round(pct(a, u), 3) for a, u in zip(totals.api_revenue_usd, totals.ui_revenue_usd)]
    print("\nSumme ueber alle Tage:")
    print(totals.to_string())

    if result["ok"].all():
        print(f"\nOK: alle Abweichungen < {TOLERANCE_PCT} %.")
    elif (totals[["diff_imps_%", "diff_revenue_%"]].abs() < TOLERANCE_PCT).all().all():
        print("\nTageswerte weichen ab, Gesamtsummen passen -> vermutlich Zeitzone (XANDR_TIMEZONE setzen).")
    else:
        print(f"\nACHTUNG: Abweichungen >= {TOLERANCE_PCT} %, siehe Spalte ok.")

    path = base.OUTPUT_DIR / f"xandr_check_ui_{start_date}_{end_date}.csv"
    result.to_csv(path, index=False)
    print(f"\nCSV: {path}")
    return result


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit("Aufruf: py xandr_check_ui.py START ENDE [ui_datei.csv]")
    main(*sys.argv[1:4])
