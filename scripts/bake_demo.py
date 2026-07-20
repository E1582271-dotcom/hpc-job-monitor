#!/usr/bin/env python3
"""Bake frontend/demo.json — the snapshot GitHub Pages serves.

The static page can't run the backend, so it reads a pre-baked payload instead.
That payload is produced by driving the REAL code paths, never by hand-writing
JSON, so it cannot drift from what /api/status actually returns:

    VandaMonitor(demo=True).status()   -> vanda_monitor._demo_status()  (fixtures, no SSH)
    NsccMonitor(demo=True).status()    -> nscc_monitor._demo_status()   (fixtures, no SSH)
    server.build_status_payload(...)   -> the exact /api/status reshape
    save_snapshots() + load_job_history() -> the exact /api/jobs/<id> history shape

It also carries a hard PII gate: if anything identifying reaches the payload the
script exits non-zero, which fails the Pages deploy. That turns the one-time
scrub into a standing invariant.

    python3 scripts/bake_demo.py            # write frontend/demo.json
    python3 scripts/bake_demo.py --check    # verify only, write nothing (CI gate)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import server                                                        # noqa: E402
from nscc_monitor import NsccConfig, NsccMonitor                     # noqa: E402
from vanda_monitor import (                                          # noqa: E402
    MonitorConfig,
    VandaMonitor,
    detect_stage,
    load_job_history,
    save_snapshots,
    utc_now,
)

OUT = ROOT / "frontend" / "demo.json"

HISTORY_POINTS = 6      # synthetic snapshots per job
HISTORY_STEP_S = 600    # 10 min apart

# Nothing matching these may ever reach the public artifact.
# e[1-9]\d{6} matches a real NUS id (e1234567) but NOT the placeholder e0000000,
# so the anonymised fixtures pass while any re-introduced real id fails the build.
FORBIDDEN = [
    (re.compile(r"\be[1-9]\d{6}\b", re.I), "NUS student id"),
    (re.compile(r"10\.249\.\d{1,3}\.\d{1,3}"), "NUS campus subnet"),
    (re.compile(r"/home/svu/e\d{7}"), "NUS home path"),
]


def _snapshot_at(status: dict, fraction: float, captured_at: str, restage: bool) -> dict:
    """Back-date a demo status to `fraction` of the way through each job.

    Truncates the log tail and hides not-yet-written output files, then (for PBS
    jobs) re-runs the REAL detect_stage() over that partial evidence. The baked
    timeline is therefore the stage sequence the live monitor would actually have
    emitted -- not invented history.

    `restage` is False for SLURM/NSCC jobs: detect_stage() is PBS-specific, and
    running it on a SLURM job would relabel it with PBS wording ("Queued in PBS").
    The live NSCC path doesn't call it either -- parse_squeue() already supplies
    the stage. NSCC jobs have no log tail to replay, so only the clock moves.
    """
    snap = {**status, "captured_at": captured_at, "jobs": []}
    for job in status.get("jobs", []):
        j = dict(job)

        elapsed = int((job.get("elapsed_seconds") or 0) * fraction)
        wall = job.get("walltime_seconds")
        j["elapsed_seconds"] = elapsed
        j["remaining_seconds"] = max(0, wall - elapsed) if wall else None

        if restage:
            lines = (job.get("log_tail") or "").splitlines()
            keep = max(1, round(len(lines) * fraction)) if lines else 0
            j["log_tail"] = "\n".join(lines[:keep])

            # Output files only exist once the run has actually produced them.
            j["files"] = job.get("files", []) if fraction >= 0.6 else [
                {**f, "exists": False, "size": None, "mtime": None}
                for f in job.get("files", [])
            ]

            j["stage"] = detect_stage(j, j["log_tail"], j["files"])   # real logic

        snap["jobs"].append(j)
    return snap


def bake_history(status: dict, db: Path, restage: bool = True) -> dict:
    """Replay back-dated snapshots through save_snapshots() + load_job_history() --
    i.e. through the exact code path /api/jobs/<id> uses."""
    now = time.time()
    for k in range(HISTORY_POINTS):
        fraction = (k + 1) / HISTORY_POINTS
        secs_ago = (HISTORY_POINTS - 1 - k) * HISTORY_STEP_S
        captured = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - secs_ago))
        save_snapshots(_snapshot_at(status, fraction, captured, restage), db)

    out: dict = {}
    for job in status.get("jobs", []):
        jid = job.get("short_id") or job.get("id")
        out[jid] = [
            # renderHistory() reads only captured_at/state/stage/health. Dropping
            # "job" shrinks the payload and removes a PII carrier (it holds the
            # full `qstat -f` blob, including remote home paths).
            {k: v for k, v in snap.items() if k != "job"}
            for snap in load_job_history(jid, db)
        ]
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--check", action="store_true",
                    help="verify only, write nothing (CI gate)")
    args = ap.parse_args()

    # Throwaway DBs — the bake must never touch data/*.sqlite3 (real job history).
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        vanda = VandaMonitor(MonitorConfig(demo=True, db_path=tmp / "v.sqlite3"))
        nscc = NsccMonitor(NsccConfig(demo=True, db_path=tmp / "n.sqlite3"))

        vanda_status = vanda.status()   # _demo_status(): fixtures only, no SSH, no network
        nscc_status = nscc.status()

        payload = server.build_status_payload(vanda_status, nscc_status)
        payload["_demo"] = {            # additive; every renderer ignores unknown keys
            "generated_by": "scripts/bake_demo.py",
            "generated_at": utc_now(),
            "source": "fixtures/ (anonymised)",
            "history": {
                "vanda": bake_history(vanda_status, tmp / "hv.sqlite3"),
                # restage=False: detect_stage() is PBS-only (see _snapshot_at).
                "nscc": bake_history(nscc_status, tmp / "hn.sqlite3", restage=False),
            },
        }

    text = json.dumps(payload, ensure_ascii=False, indent=2)

    leaks = sorted({(m.group(0), why) for rx, why in FORBIDDEN for m in rx.finditer(text)})
    if leaks:
        print("FAIL: demo payload contains identifying data:", file=sys.stderr)
        for hit, why in leaks:
            print(f"  {hit}   ({why})", file=sys.stderr)
        print("\nScrub fixtures/ AND the hardcoded remote_user in\n"
              "  backend/vanda_monitor.py / backend/nscc_monitor.py (_demo_status)",
              file=sys.stderr)
        return 1

    n_v = len(payload["vanda"]["jobs"])
    n_n = len(payload["nscc"]["jobs"])
    if args.check:
        print(f"OK: clean ({len(text)} B, {n_v} vanda jobs, {n_n} nscc jobs)")
        return 0

    Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(f"wrote {args.out} ({len(text)} B, {n_v} vanda jobs, {n_n} nscc jobs)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
