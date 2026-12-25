"""E7: are the incident reporting clocks ever later than the law? (managed cloud)

The clocks are a pure function of the managed cloud (core/services/incidents.py,
``deadlines``). This calls it directly for awareness, classification and report
times on every hour over two years (with daylight-saving changes, month ends
and the 29 February of a leap year) and compares each deadline with the latest
moment the legal text allows, counted as Regulation (EEC, Euratom) No 1182/71
counts periods: hours as elapsed time; days and months from the start of the
next day, ending at the end of the last day, months by calendar date (the same
date in the target month, or its last day when there is none). The weekend and
holiday extension of that Regulation is not applied, so the reference is the
latest moment without it, and a clock is "late" only if it is after that.

    python e7_incident_clocks.py /path/to/zizkadb-cloud
"""

from __future__ import annotations

import calendar
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

CLOUD = Path(sys.argv[1] if len(sys.argv) > 1 else "../../../cloud4").resolve()
sys.path.insert(0, str(CLOUD / "core"))
import common  # noqa: E402  (for results; also puts the OSS core first on the path)

sys.path.remove(str(common.CORE))
sys.path.insert(0, str(CLOUD / "core"))
for m in [m for m in sys.modules if m == "services" or m.startswith("services.")]:
    del sys.modules[m]
from services.incidents import deadlines  # noqa: E402


def end_of_day(d: datetime) -> datetime:
    return d.replace(hour=23, minute=59, second=59, microsecond=999999)


def plus_days(t: datetime, n: int) -> datetime:
    """Latest moment of a period of n days running from t (1182/71 Art. 3(1), 3(2)(b))."""
    return end_of_day(t + timedelta(days=n))


def plus_month(t: datetime) -> datetime:
    """Latest moment of a period of one month running from t (Art. 3(2)(c))."""
    y, m = (t.year + (t.month // 12), t.month % 12 + 1)
    day = min(t.day, calendar.monthrange(y, m)[1])
    return end_of_day(t.replace(year=y, month=m, day=day))


def legal(regime: str, name: str, aware, classified, initial, intermediate) -> datetime | None:
    if regime == "ai_act":
        return None  # per kind, below
    if regime == "gdpr":
        return aware + timedelta(hours=72)
    if name.startswith("Initial"):
        return min(aware + timedelta(hours=24), classified + timedelta(hours=4)) if classified else aware + timedelta(hours=24)
    if name.startswith("Intermediate"):
        return initial + timedelta(hours=72)
    if name.startswith("Final"):
        return plus_month(intermediate)
    return None


def parse(s):
    return datetime.fromisoformat(s) if s else None


def main():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    hours = 2 * 366 * 24
    tally = Counter()
    late_examples, worst_late = [], timedelta(0)
    earliness = {}
    for h in range(hours):
        aware = start + timedelta(hours=h, minutes=17)
        classified = aware + timedelta(hours=3, minutes=5)
        initial = classified + timedelta(hours=2)
        intermediate = initial + timedelta(hours=50)
        log = [{"kind": "report_submitted", "at": initial, "detail": {"regime": "dora", "report": "initial"}},
               {"kind": "report_submitted", "at": intermediate, "detail": {"regime": "dora", "report": "intermediate"}}]
        for kind, days in (("standard", 15), ("death", 10), ("widespread", 2)):
            inc = {"aware_at": aware, "classified_at": classified, "regimes": ["ai_act", "dora", "gdpr"],
                   "ai_act_kind": kind, "classification": {}}
            for d in deadlines(inc, log, at=aware):
                due = parse(d["due_at"])
                if due is None:
                    continue
                if d["regime"] == "ai_act":
                    ref = plus_days(aware, days)
                    key = f"ai_act_{kind}"
                elif kind != "standard":
                    continue  # DORA and GDPR do not depend on the AI Act kind
                else:
                    ref = legal(d["regime"], d["obligation"], aware, classified, initial, intermediate)
                    key = d["regime"] + "_" + d["obligation"].split()[0].lower()
                tally[key, "checked"] += 1
                if due > ref:
                    tally[key, "late"] += 1
                    late_examples.append((key, aware.isoformat(), d["due_at"], ref.isoformat()))
                    worst_late = max(worst_late, due - ref)
                else:
                    e = ref - due
                    lo, hi = earliness.get(key, (e, e))
                    earliness[key] = (min(lo, e), max(hi, e))
    rows = []
    for key in sorted({k for k, _ in tally}):
        lo, hi = earliness.get(key, (None, None))
        row = {"type": "clock", "obligation": key, "checked": tally[key, "checked"], "late": tally[key, "late"],
               "earlier_than_legal_min_h": lo.total_seconds() / 3600 if lo is not None else None,
               "earlier_than_legal_max_h": hi.total_seconds() / 3600 if hi is not None else None}
        rows.append(row)
        print(row)
    rows.append({"type": "late_examples", "worst_late_h": worst_late.total_seconds() / 3600,
                 "examples": late_examples[:5]})
    print(rows[-1])
    commit = __import__("subprocess").run(["git", "-C", str(CLOUD), "rev-parse", "--short", "HEAD"],
                                         capture_output=True, text=True).stdout.strip()
    path = common.RESULTS / "e7_incident_clocks.jsonl"
    import json
    with path.open("w") as f:
        f.write(json.dumps({"type": "environment", "edition": "managed cloud", "cloud_commit": commit,
                            "awareness_times": hours}) + "\n")
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")
    print("wrote", path)


if __name__ == "__main__":
    main()
