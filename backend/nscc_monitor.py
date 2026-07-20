"""NSCC Aspire 2 (SLURM) monitor — mirrors VandaMonitor's structure but for SLURM."""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Re-use DB and SSH utilities from the existing vanda_monitor module.
from vanda_monitor import (
    ROOT,
    SSH_OPTIONS,
    init_db,
    load_job_history,
    read_fixture,
    run_command,
    save_snapshots,
    utc_now,
)

DEFAULT_NSCC_DB = ROOT / "data" / "nscc_snapshots.sqlite3"

# ── SLURM state → unified label ───────────────────────────────────────────────

SLURM_STATE_LABELS: Dict[str, str] = {
    "RUNNING":       "running",
    "COMPLETING":    "running",    # job finishing, still on node
    "PENDING":       "queued",
    "SUSPENDED":     "other",
    "CANCELLED":     "other",
    "COMPLETED":     "completed",
    "FAILED":        "attention",
    "TIMEOUT":       "attention",
    "NODE_FAIL":     "attention",
    "OUT_OF_MEMORY": "attention",
    "PREEMPTED":     "attention",
    "BOOT_FAIL":     "attention",
    "DEADLINE":      "attention",
}

SEP_SINFO   = "<<<SINFO>>>"
SEP_SACCT   = "<<<SACCT>>>"
SEP_BALANCE = "<<<BALANCE>>>"


# ── Time helpers ──────────────────────────────────────────────────────────────

def _slurm_time_to_sec(text: str) -> Optional[int]:
    """Parse SLURM time strings to total seconds.

    Handles: M:SS | H:MM:SS | HH:MM:SS | D-HH:MM:SS | UNLIMITED | INVALID
    Returns None for unlimited/unparseable values.
    """
    if not text:
        return None
    t = text.strip().upper()
    if t in ("UNLIMITED", "INVALID", "N/A", "NONE", "NOT_SET", ""):
        return None
    # D-HH:MM:SS
    m = re.match(r"^(\d+)-(\d+):(\d+):(\d+)$", t)
    if m:
        d, h, mn, s = (int(x) for x in m.groups())
        return d * 86400 + h * 3600 + mn * 60 + s
    # H:MM:SS
    m = re.match(r"^(\d+):(\d+):(\d+)$", t)
    if m:
        h, mn, s = (int(x) for x in m.groups())
        return h * 3600 + mn * 60 + s
    # M:SS
    m = re.match(r"^(\d+):(\d+)$", t)
    if m:
        mn, s = int(m.group(1)), int(m.group(2))
        return mn * 60 + s
    return None


def _parse_gres_gpu_count(gres: str) -> int:
    """Extract GPU count from a SLURM GRES string.

    Handles formats like:
      gres:gpu:2          (squeue %b column)
      gpu:a100:4          (sinfo %G column)
      gres/gpu:a100:2     (alternate notation)
      (null)              (no GPU)
    """
    if not gres or gres in ("(null)", "N/A", "", "(none)"):
        return 0
    m = re.search(r"gpu(?:[:/]\w+)*[:/](\d+)", gres, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return 0


# ── Parsers ───────────────────────────────────────────────────────────────────

def parse_squeue(text: str) -> List[Dict[str, Any]]:
    """Parse ``squeue --format="%i|%j|%T|%M|%l|%P|%R|%b|%D" --noheader``.

    Columns: job_id | name | state | elapsed | timelimit | partition |
             reason_or_nodelist | gres | nnodes
    """
    jobs: List[Dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split("|")
        if len(parts) < 7:
            continue

        job_id    = parts[0].strip()
        if not re.match(r"^\d+", job_id):
            continue  # skip header remnants

        name      = parts[1].strip()
        state_raw = parts[2].strip()
        elapsed   = parts[3].strip()
        timelimit = parts[4].strip()
        partition = parts[5].strip()
        reason    = parts[6].strip()   # pending reason OR running node list
        gres      = parts[7].strip() if len(parts) > 7 else ""
        nnodes    = int(parts[8].strip()) if len(parts) > 8 and parts[8].strip().isdigit() else 1

        # SLURM can add suffix chars to state (+ = array job, * = node info pending)
        state_clean = re.sub(r"[+*&]", "", state_raw).upper()
        state_label = SLURM_STATE_LABELS.get(state_clean, "other")

        elapsed_sec   = _slurm_time_to_sec(elapsed)
        walltime_sec  = _slurm_time_to_sec(timelimit)
        remaining_sec = (
            max(0, walltime_sec - (elapsed_sec or 0))
            if walltime_sec is not None
            else None
        )
        gpu_count = _parse_gres_gpu_count(gres)

        health = "attention" if state_label == "attention" else "ok"
        progress = {"queued": 5, "running": 50, "completed": 100,
                    "attention": 50, "other": 20}.get(state_label, 10)

        jobs.append({
            "id":               job_id,
            "short_id":         job_id.split("_")[0],   # strip array-job suffix
            "name":             name,
            "state":            state_raw,
            "state_label":      state_label,
            "queue":            partition,
            "elapsed":          elapsed,
            "timelimit":        timelimit,
            "reason":           reason if state_label == "queued" else None,
            "node_list":        reason if state_label == "running" else None,
            "gres":             gres,
            "gpu_count":        gpu_count,
            "nnodes":           nnodes,
            "elapsed_seconds":  elapsed_sec,
            "walltime_seconds": walltime_sec,
            "remaining_seconds": remaining_sec,
            # Fields mirrored from vanda_monitor so the frontend reuses the same renderers
            "user":             None,
            "time_use":         elapsed,
            "variables":        {},
            "profile":          {"project": "NSCC", "kind": "SLURM job", "root": "~/"},
            "stage":            {"label": f"SLURM {state_label}", "progress": progress, "health": health},
            "log_tail":         "",
            "files":            [],
            "output_path":      None,
            "resource_list":    {"walltime": timelimit},
            "resources_used":   {"walltime": elapsed},
        })
    return jobs


def parse_sinfo(
    text: str,
    running_jobs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Parse ``sinfo -N --format="%N|%T|%G|%C" --noheader`` output.

    Uses GPU counts from running_jobs (already parsed squeue output) for
    accurate gpu_used rather than guessing from node state.

    Columns: node_name | state | gres | cpu_alloc/idle/other/total
    """
    gpu_total = 0
    online    = 0
    offline   = 0

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split("|")
        if len(parts) < 3:
            continue

        state = parts[1].strip().lower()
        gres  = parts[2].strip()

        # Only count GPU nodes (have a gpu GRES entry)
        gpu_match = re.search(r"gpu(?:[:/]\w+)*[:/](\d+)", gres, re.IGNORECASE)
        if not gpu_match:
            continue
        ngpu = int(gpu_match.group(1))

        is_down = any(s in state for s in ("drain", "down", "error", "fail", "resv", "maint"))
        if is_down:
            offline += 1
        else:
            online += 1
            gpu_total += ngpu

    # Derive gpu_used from running job GPU allocations (most accurate source)
    if running_jobs is not None:
        gpu_used = sum(
            j.get("gpu_count", 0)
            for j in running_jobs
            if j.get("state_label") == "running"
        )
    else:
        gpu_used = 0

    gpu_used = min(gpu_used, gpu_total)

    return {
        "gpu_total":          gpu_total,
        "gpu_used":           gpu_used,
        "gpu_free":           max(0, gpu_total - gpu_used),
        "gpu_nodes_online":   online,
        "gpu_nodes_offline":  offline,
    }


def parse_mybalance(text: str) -> Dict[str, Any]:
    """Parse NSCC ``mybalance`` command output.

    The format varies by NSCC configuration — implements defensive multi-
    pattern parsing. Falls back to showing raw text for debugging if nothing
    matches.

    Common formats:
      Project | Allocation | Used | Balance       (table)
      Balance: N.NN GPU-hours                     (inline)
      Just a bare number on stdout                (minimal format)
    """
    _null = {"available": False, "balance": None, "total": None, "unit": "GPU-hours"}

    if not text:
        return _null
    clean = text.strip()
    if clean.lower() in ("unavailable", ""):
        return _null

    # Pattern 1: pipe-delimited table (most common NSCC format)
    for line in clean.splitlines():
        if "|" not in line:
            continue
        parts = [p.strip() for p in line.split("|")]
        # Skip header / separator rows
        if not parts[0] or parts[0].startswith("-") or "project" in parts[0].lower():
            continue
        # Find the rightmost float (balance) and largest float (total allocation)
        floats = []
        for col in parts:
            try:
                floats.append(float(col.replace(",", "")))
            except ValueError:
                pass
        if len(floats) >= 2:
            balance = floats[-1]
            total   = max(floats)
            return {
                "available": True,
                "balance": balance,
                "total": total if total != balance else None,
                "unit": "GPU-hours",
            }
        elif len(floats) == 1:
            return {"available": True, "balance": floats[0], "total": None, "unit": "GPU-hours"}

    # Pattern 2: "Balance: N.N" keyword
    m = re.search(r"balance[:\s]+([0-9.,]+)", clean, re.IGNORECASE)
    if m:
        return {
            "available": True,
            "balance": float(m.group(1).replace(",", "")),
            "total": None,
            "unit": "GPU-hours",
        }

    # Pattern 3: bare number
    m = re.search(r"\b(\d+(?:\.\d+)?)\b", clean)
    if m:
        return {"available": True, "balance": float(m.group(1)), "total": None, "unit": "GPU-hours"}

    # Could not parse — surface raw for debugging
    return {
        "available": True,
        "balance": None,
        "total": None,
        "unit": "GPU-hours",
        "raw": clean[:300],
    }


# ── Config + Monitor class ────────────────────────────────────────────────────

@dataclass
class NsccConfig:
    host: str = "aspire2.nscc.sg"
    user: Optional[str] = None           # defaults to remote $USER
    ssh_key: Optional[str] = None        # None = use default ~/.ssh/id_rsa
    demo: bool = False
    db_path: Path = field(default_factory=lambda: DEFAULT_NSCC_DB)


class NsccMonitor:
    """Monitor for NSCC Aspire 2 cluster (SLURM scheduler).

    Does NOT probe network state — the server combines NSCC status with the
    network info already probed by VandaMonitor.
    """

    def __init__(self, config: NsccConfig):
        self.config = config
        init_db(config.db_path)

    def status(self) -> Dict[str, Any]:
        """Return current NSCC cluster status dict.

        Shape: {captured_at, mode, conn, summary, jobs, cluster}
        Note: no 'network' key — network is shared and comes from VandaMonitor.
        """
        result = self._live_status() if not self.config.demo else self._demo_status()
        save_snapshots(result, self.config.db_path)
        return result

    def history(self, job_id: str) -> List[Dict[str, Any]]:
        return load_job_history(job_id, self.config.db_path)

    # ── SSH helper ────────────────────────────────────────────────────────────

    def _ssh(self, remote_command: str, timeout: int = 8) -> Tuple[int, str, str]:
        opts = list(SSH_OPTIONS)
        if self.config.ssh_key:
            opts = ["-i", self.config.ssh_key] + opts
        cmd = ["ssh", *opts, self.config.host, remote_command]
        return run_command(cmd, timeout=timeout)

    # ── Live probe ────────────────────────────────────────────────────────────

    def _live_status(self) -> Dict[str, Any]:
        captured_at = utc_now()
        conn: Dict[str, Any] = {
            "host":      self.config.host,
            "reachable": False,
            "ssh":       "unknown",
            "error":     None,
        }
        jobs:    List[Dict[str, Any]] = []
        cluster: Dict[str, Any]       = {"available": False}

        user_part = f"-u {shlex.quote(self.config.user)}" if self.config.user else "-u $USER"

        probe_cmd = (
            "whoami; hostname; "
            f"squeue {user_part} --format='%i|%j|%T|%M|%l|%P|%R|%b|%D' --noheader 2>/dev/null; "
            f"echo '{SEP_SINFO}'; "
            "sinfo -N --format='%N|%T|%G|%C' --noheader 2>/dev/null; "
            f"echo '{SEP_SACCT}'; "
            f"sacct {user_part} "
            "--format='JobID,JobName,State,Elapsed,AllocGRES,Partition' "
            "--starttime=now-7days --noheader --parsable2 2>/dev/null; "
            f"echo '{SEP_BALANCE}'; "
            "mybalance 2>/dev/null || echo 'unavailable'; "
            "true"
        )

        code, out, err = self._ssh(probe_cmd, timeout=30)

        if code == 0:
            # ── Split output into sections ────────────────────────────────────
            pre = out
            sinfo_text = sacct_text = balance_text = ""

            if SEP_SINFO in pre:
                pre, rest = pre.split(SEP_SINFO, 1)
            else:
                rest = ""
            if SEP_SACCT in rest:
                sinfo_text, rest2 = rest.split(SEP_SACCT, 1)
            else:
                sinfo_text, rest2 = rest, ""
            if SEP_BALANCE in rest2:
                sacct_text, balance_text = rest2.split(SEP_BALANCE, 1)
            else:
                sacct_text = rest2

            lines        = pre.splitlines()
            remote_user  = lines[0].strip() if lines else None
            hostname     = lines[1].strip() if len(lines) > 1 else None
            squeue_text  = "\n".join(lines[2:]) if len(lines) > 2 else ""

            conn.update({
                "reachable":   True,
                "ssh":         "ok",
                "hostname":    hostname,
                "remote_user": remote_user,
                "last_success": captured_at,
            })

            jobs       = parse_squeue(squeue_text)
            # Reclassify 100%-complete running jobs as "completed"
            for job in jobs:
                if job["state_label"] == "running":
                    w = job.get("walltime_seconds") or 0
                    e = job.get("elapsed_seconds") or 0
                    sp = (job.get("stage") or {}).get("progress", 0)
                    if (w > 0 and e >= w) or sp == 100:
                        job["state_label"] = "completed"
                        job["stage"] = {"label": "Completed", "progress": 100, "health": "ok"}
            node_stats = parse_sinfo(sinfo_text, running_jobs=jobs)
            balance    = parse_mybalance(balance_text)

            cluster = {
                "available":          True,
                **node_stats,
                "gpu_running": sum(1 for j in jobs if j["state_label"] == "running"),
                "gpu_queued":  sum(1 for j in jobs if j["state_label"] == "queued"),
                "gpu_held":    0,
                "user_balance": balance,
                # SLURM doesn't have the PBS per-queue slot limits concept;
                # leave user_slots empty so the frontend shows nothing for that section.
                "user_slots":  {},
            }
        else:
            conn.update({"ssh": "failed", "error": (err or out).strip()[:500]})

        return self._assemble(captured_at, conn, jobs, cluster)

    # ── Demo mode ─────────────────────────────────────────────────────────────

    def _demo_status(self) -> Dict[str, Any]:
        captured_at = utc_now()
        conn: Dict[str, Any] = {
            "host":        self.config.host,
            "reachable":   True,
            "ssh":         "demo",
            "hostname":    "aspire2-login-1",
            "remote_user": "demo_user",
            "error":       None,
        }
        # Drive the demo through the same parsers the live probe uses, so the
        # fixture payload cannot drift from the real one and the GPU/job numbers
        # stay mutually consistent. (The previous hardcoded dict returned
        # jobs=[], leaving the NSCC tab blank.)
        jobs = parse_squeue(read_fixture("squeue.txt"))
        cluster: Dict[str, Any] = {
            "available": True,
            **parse_sinfo(read_fixture("sinfo.txt"), running_jobs=jobs),
            "gpu_running":  sum(1 for j in jobs if j["state_label"] == "running"),
            "gpu_queued":   sum(1 for j in jobs if j["state_label"] == "queued"),
            "gpu_held":     0,
            "user_balance": parse_mybalance(read_fixture("mybalance.txt")),
            "user_slots":   {},
        }
        return self._assemble(captured_at, conn, jobs, cluster)

    # ── Assemble ──────────────────────────────────────────────────────────────

    def _assemble(
        self,
        captured_at: str,
        conn: Dict[str, Any],
        jobs: List[Dict[str, Any]],
        cluster: Dict[str, Any],
    ) -> Dict[str, Any]:
        counts = {"running": 0, "queued": 0, "completed": 0}
        for job in jobs:
            label = job.get("state_label", "other")
            if label == "running":
                counts["running"] += 1
            elif label == "queued":
                counts["queued"] += 1
            else:
                counts["completed"] += 1

        return {
            "captured_at": captured_at,
            "mode":        "demo" if self.config.demo else "live",
            # Key is "conn" (not "nscc") so server.py can rename cleanly
            "conn":    conn,
            "summary": counts,
            "jobs":    jobs,
            "cluster": cluster,
        }
