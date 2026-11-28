"""Guest program: stdlib-only, exact decimal arithmetic, no external services."""
import csv
from decimal import Decimal
from html import escape
import json
from pathlib import Path
import sys


def analyze(source, destination):
    totals = {}
    rows = 0
    with Path(source).open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not {"category", "revenue"} <= set(reader.fieldnames or []):
            raise ValueError("CSV must have category and revenue columns")
        for row in reader:
            category = row["category"].strip()
            amount = Decimal(row["revenue"])
            if not category or not amount.is_finite():
                raise ValueError(f"Invalid category or revenue on row {reader.line_num}")
            totals[category] = totals.get(category, Decimal(0)) + amount
            rows += 1
    if not rows:
        raise ValueError("CSV has no data rows")
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    ordered = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    summary = {"rows": rows, "total_revenue": str(sum(totals.values())),
               "by_category": {k: str(v) for k, v in ordered}}
    (destination / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    with (destination / "totals.csv").open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["category", "revenue"])
        writer.writerows(ordered)
    # Table-based HTML chart supports both positive and negative totals.
    scale = max(abs(v) for v in totals.values()) or Decimal(1)
    bars = "".join(
        f'<tr><th>{escape(k)}</th><td>{v}</td><td><div style="background:teal;height:20px;width:{abs(v)/scale*100:.2f}%"></div></td></tr>'
        for k, v in ordered
    )
    (destination / "report.html").write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>Revenue report</title>'
        '<style>body{font:18px system-ui;max-width:900px;margin:4rem auto}table{width:100%}th,td{text-align:left;padding:12px}td:last-child{width:50%}</style>'
        f'<h1>Revenue by category</h1><p>{rows} rows · Total {summary["total_revenue"]}</p>'
        f'<table><tr><th>Category</th><th>Revenue</th><th>Absolute magnitude</th></tr>{bars}</table></html>'
    )
    return summary


if __name__ == "__main__":
    print(json.dumps(analyze(sys.argv[1], sys.argv[2])))
