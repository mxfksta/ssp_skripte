"""
Xandr – verfuegbare Columns je Report-Typ anzeigen (Diagnose)
--------------------------------------------------------------
Zeigt, welche Dimensionen und Metriken ein Report-Typ in der API kennt, um den
API-Report zu finden, der einer Ansicht in der Xandr-UI entspricht
(UI "Network Analytics" ~ API network_analytics, "Placement Group" = site).

Aufruf:
    py xandr_report_meta.py                                   # Standard-Typen unten
    py xandr_report_meta.py network_analytics publisher_analytics
"""

import sys

import xandr_publisher_report as base

DEFAULT_TYPES = ["network_analytics", "publisher_analytics", "network_publisher_analytics"]
KEYWORDS = ("imp", "revenue", "rpm", "site", "placement", "buyer", "currency", "publisher", "day")


def main(*report_types):
    session = base.new_session()
    for report_type in report_types or DEFAULT_TYPES:
        try:
            columns = sorted(base.get_report_metadata(session, report_type))
        except RuntimeError as exc:
            print(f"\n=== {report_type}: nicht verfuegbar ({exc})")
            continue
        relevant = [c for c in columns if any(k in c for k in KEYWORDS)]
        print(f"\n=== {report_type}: {len(columns)} Columns, davon relevant:")
        print("  " + "\n  ".join(relevant))


if __name__ == "__main__":
    main(*sys.argv[1:])
