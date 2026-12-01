"""Recalculate historical flow metrics from the included primary snapshot."""

import argparse
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "flow_metrics", ROOT / "sources/flow_metrics.py"
)
flow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flow)
windows = [
    "2026-10-27T00:00+05:00..2026-11-01T15:07:30+05:00",
    "2026-11-01T15:07:30+05:00..2026-11-01T15:24:00+05:00",
]
raw = json.loads((ROOT / "sources/flow-raw.json").read_text(encoding="utf-8"))
args = argparse.Namespace(tz_offset=5, limits=None, s1=windows[0], s2=windows[1])
_, a, b, _ = flow.run_report(raw, args, datetime(2026, 12, 1, tzinfo=timezone.utc))
rows = []
for n, s in enumerate([a, b], 1):
    start, end = windows[n - 1].split("..")
    rows.append(
        dict(
            sprint=n,
            start=start,
            end=end,
            throughput=s["throughput"],
            mean_days=s["ct_mean"],
            median_days=s["ct_median"],
            p85_days=s["ct_p85"],
            samples=s["ct_n"],
            peak_wip=s["peak_wip"]["In Progress"],
            wip_limit=2,
        )
    )
target = ROOT / "data/flow.json"
target.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
target = ROOT / "data/dashboard.json"
data = json.loads(target.read_text(encoding="utf-8"))
data["flow"] = rows
target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
print(
    "Recalculated both historical sprints. Streamlit reads the updated JSON; HTML remains a dated snapshot."
)
