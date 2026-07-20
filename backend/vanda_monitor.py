from __future__ import annotations

import json
import os
import re
import shlex
import socket
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
DEFAULT_DB = ROOT / "data" / "snapshots.sqlite3"

# Cisco Secure Client / AnyConnect CLI paths (tried in order)
CISCO_VPN_BINS = [
    "/opt/cisco/secureclient/bin/vpn",
    "/opt/cisco/anyconnect/bin/vpn",
]

# WiFi SSIDs that indicate the machine is on the NUS campus network.
# On campus the SSH route to Vanda is direct (no VPN needed).
NUS_CAMPUS_SSIDS = frozenset(
    s.upper() for s in {
        "NUS", "NUS_STU", "NUS_STAFF", "NUSSTU", "NUSSTF",
        "eduroam",          # international academic roaming, counts as campus
        "NUS_Wifi",         # some APs use this variant
    }
)

SSH_OPTIONS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ServerAliveInterval=5",
    "-o",
    "ServerAliveCountMax=1",
]

STATE_LABELS = {
    "Q": "queued",
    "R": "running",
    "E": "exiting",
    "H": "held",
    "C": "completed",
    "F": "finished",
}

READONLY_REMOTE_NOTE = "read-only probe: qstat/qstat -f/tail/stat only"

# macOS Keychain entry used by setup_amgr_keychain.command
KEYCHAIN_SERVICE = "vanda-amgr"
KEYCHAIN_ACCOUNT = "vanda"

# Per-user concurrent job limits on Vanda stdct GPU queues.
# Source: qmgr -c "print queue <name>"  →  max_run = [u:PBS_GENERIC=N]
# Vanda has NO GPU-hour quota system; limits are based on concurrent slots.
GPU_SLOT_LIMITS: Dict[str, Dict[str, Any]] = {
    "batch_gpu":       {"max_run": 4,    "max_ngpus": 2, "max_walltime_h": 168},
    "gpu":             {"max_run": 2,    "max_ngpus": 2, "max_walltime_h": 48},
    "interactive_gpu": {"max_run": None, "max_ngpus": 2, "max_walltime_h": 12},
}
# Derived: per-user max simultaneous GPUs (max_run × max_ngpus, summed across queues)
GPU_MAX_SIMULTANEOUS = sum(
    v["max_run"] * v["max_ngpus"]
    for v in GPU_SLOT_LIMITS.values()
    if v["max_run"] is not None
)


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def run_command(cmd: List[str], timeout: int = 8) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        return 124, exc.stdout or "", exc.stderr or "timeout"
    except OSError as exc:
        return 127, "", str(exc)


def read_fixture(name: str) -> str:
    path = FIXTURES / name
    return path.read_text(encoding="utf-8")


def _split_ifconfig_blocks(text: str) -> Dict[str, str]:
    blocks: Dict[str, List[str]] = {}
    current: Optional[str] = None
    for line in text.splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+):\s+flags=", line)
        if match:
            current = match.group(1)
            blocks[current] = [line]
        elif current:
            blocks[current].append(line)
    return {name: "\n".join(lines) for name, lines in blocks.items()}


def parse_ifconfig(text: str, wifi_iface: str = "en0") -> Dict[str, Any]:
    blocks = _split_ifconfig_blocks(text)
    interfaces = []
    active_utun = []
    wifi_block = blocks.get(wifi_iface, "")
    wifi_ip = None
    wifi_active = False

    for name, block in blocks.items():
        status_match = re.search(r"\bstatus:\s+(\w+)", block)
        status = status_match.group(1) if status_match else None
        inet_match = re.search(r"\binet\s+([0-9.]+)\s+", block)
        ip = inet_match.group(1) if inet_match and not inet_match.group(1).startswith("127.") else None
        flags = block.splitlines()[0] if block else ""
        is_up = "<" in flags and "UP" in flags and "RUNNING" in flags
        active = status == "active" or (name.startswith("utun") and is_up)
        interfaces.append({"name": name, "active": active, "status": status, "ip": ip})
        if name.startswith("utun") and is_up:
            active_utun.append(name)
        if name == wifi_iface:
            wifi_ip = ip
            wifi_active = bool((status == "active" or ip) and is_up)

    if not wifi_block and not wifi_active:
        for item in interfaces:
            if item["ip"] and item["name"].startswith("en") and item["active"]:
                wifi_ip = item["ip"]
                wifi_iface = item["name"]
                wifi_active = True
                break

    return {
        "wifi": {
            "interface": wifi_iface,
            "active": bool(wifi_active),
            "ip": wifi_ip,
            "ssid": None,
        },
        "vpn": {
            "adapter_hint": bool(active_utun),
            "utun_interfaces": active_utun,
            "inferred": "unknown",
        },
        "interfaces": interfaces,
    }


def parse_airport_ssid(text: str) -> Optional[str]:
    for line in text.splitlines():
        match = re.match(r"\s*SSID:\s*(.+?)\s*$", line)
        if match:
            return match.group(1)
    return None


# Queues that submit to GPU nodes on Vanda stdct.
_GPU_QUEUE_NAMES = frozenset({"batch_gpu", "interactive_gpu", "gpu", "batch_gpux"})


def parse_pbsnodes(text: str) -> Dict[str, Any]:
    """Parse ``pbsnodes -a`` output and return GPU node statistics."""
    nodes: Dict[str, Dict[str, str]] = {}
    current: Optional[str] = None
    for line in text.splitlines():
        m = re.match(r"^([a-zA-Z][a-zA-Z0-9_.-]*)\s*$", line)
        if m:
            current = m.group(1)
            nodes[current] = {}
        elif current:
            kv = re.match(r"\s+([\w.]+)\s+=\s+(.+)", line)
            if kv:
                nodes[current][kv.group(1)] = kv.group(2).strip()

    gpu_total = 0
    gpu_used = 0
    online = 0
    offline = 0
    configured_total = 0
    offline_gpu_total = 0
    for props in nodes.values():
        state = props.get("state", "unknown")
        avail = int(props.get("resources_available.ngpus", 0) or 0)
        used = int(props.get("resources_assigned.ngpus", 0) or 0)
        node_pool = props.get("resources_available.node_pool", "")
        gpu_type = props.get("resources_available.gpu-type", "").lower()
        if avail <= 0:
            continue
        if "amd" in node_pool.lower() or gpu_type == "amd":
            continue
        configured_total += avail
        # A node is online when its state is not degraded
        is_online = not any(s in state for s in ("offline", "down", "unknown"))
        if is_online and avail > 0:
            gpu_total += avail
            gpu_used += used
            online += 1
        else:
            offline += 1
            offline_gpu_total += avail

    return {
        "gpu_total": gpu_total,
        "gpu_total_configured": configured_total,
        "gpu_used": gpu_used,
        "gpu_free": max(0, gpu_total - gpu_used),
        "gpu_nodes_online": online,
        "gpu_nodes_offline": offline,
        "gpu_offline_total": offline_gpu_total,
    }


def _strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from text."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def parse_hpc_project(text: str) -> Dict[str, Any]:
    """Parse output of ``hpc project`` to extract GPU quota balance.

    The command prints a table::

        personal-e0000000  |  10000  |  8000.00  |  1000  |  750.000

    Columns: Project-Name | Total CPU | CPU Balance | Total GPU | GPU Balance
    """
    text = _strip_ansi(text)
    lower = text.lower()

    if "amgr login" in lower or "please login" in lower or "enter with your nus" in lower:
        return {"available": False, "needs_login": True,
                "balance": None, "total": None, "unit": "GPU-hours"}

    for line in text.splitlines():
        if "|" not in line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 5:
            continue
        # Skip header / separator rows
        if not parts[0] or parts[0].startswith("-") or "project" in parts[0].lower():
            continue
        try:
            total_gpu     = float(parts[3])
            remaining_gpu = float(parts[4])
            return {
                "available":   True,
                "needs_login": False,
                "balance":     remaining_gpu,
                "total":       total_gpu,
                "unit":        "GPU-hours",
            }
        except (ValueError, IndexError):
            continue

    return {"available": False, "needs_login": False,
            "balance": None, "total": None, "unit": "GPU-hours"}


def parse_qstat_Q(text: str) -> Dict[str, Any]:
    """Parse ``qstat -Q`` output and aggregate GPU queue statistics."""
    queues: Dict[str, Dict[str, int]] = {}
    for line in text.splitlines():
        if not line or line.startswith("Queue") or line.startswith("-"):
            continue
        parts = line.split()
        if len(parts) < 9:
            continue
        name = parts[0]
        try:
            queues[name] = {
                "total": int(parts[2]),
                "queued": int(parts[5]),
                "running": int(parts[6]),
                "held": int(parts[7]),
            }
        except (ValueError, IndexError):
            continue

    gpu_running = sum(q["running"] for n, q in queues.items() if n in _GPU_QUEUE_NAMES)
    gpu_queued = sum(q["queued"] for n, q in queues.items() if n in _GPU_QUEUE_NAMES)
    gpu_held = sum(q["held"] for n, q in queues.items() if n in _GPU_QUEUE_NAMES)
    return {
        "queues": queues,
        "all_running": sum(q["running"] for q in queues.values()),
        "all_queued": sum(q["queued"] for q in queues.values()),
        "all_held": sum(q["held"] for q in queues.values()),
        "gpu_running": gpu_running,
        "gpu_queued": gpu_queued,
        "gpu_held": gpu_held,
    }


def summarize_queue_population(jobs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize global PBS population from ``qstat`` rows.

    ``qstat -Q`` exposes job counts by queue but not user counts.  This helper
    uses the ordinary ``qstat`` table, whose rows include the submitter, to
    estimate how many distinct users are waiting/running in all queues and in
    GPU queues specifically.
    """
    queued_jobs = [j for j in jobs if j.get("state_label") == "queued"]
    running_jobs = [j for j in jobs if j.get("state_label") == "running"]
    gpu_queued_jobs = [j for j in queued_jobs if j.get("queue") in _GPU_QUEUE_NAMES]
    gpu_running_jobs = [j for j in running_jobs if j.get("queue") in _GPU_QUEUE_NAMES]

    def users(rows: List[Dict[str, Any]]) -> List[str]:
        return sorted({j.get("user") for j in rows if j.get("user")})

    return {
        "all_jobs_total": len(jobs),
        "all_jobs_running": len(running_jobs),
        "all_jobs_queued": len(queued_jobs),
        "all_running_users": len(users(running_jobs)),
        "all_queued_users": len(users(queued_jobs)),
        "gpu_jobs_running": len(gpu_running_jobs),
        "gpu_jobs_queued": len(gpu_queued_jobs),
        "gpu_running_users": len(users(gpu_running_jobs)),
        "gpu_queued_users": len(users(gpu_queued_jobs)),
    }


def detect_cisco_vpn() -> Dict[str, Any]:
    """Detect NUS Cisco Secure Client / AnyConnect VPN connection status.

    Uses the CLI bundled with the app (``vpn state``).  The call is harmless
    and read-only; it queries the local vpnagentd daemon without touching the
    network.  Returns a dict with at least:
        provider   – "Cisco Secure Client" or None if not installed
        connected  – True / False
        server     – hostname shown in the "Connected to X" notice, or None
        state      – last state string seen ("Connected", "Disconnected", …)
    """
    vpn_bin: Optional[str] = None
    for candidate in CISCO_VPN_BINS:
        if Path(candidate).exists():
            vpn_bin = candidate
            break

    if not vpn_bin:
        return {"provider": None, "connected": False, "server": None, "state": None}

    code, out, _ = run_command([vpn_bin, "state"], timeout=5)
    # Exit codes 0 and 1 are both normal for this CLI.
    text = out
    connected = False
    server = None
    last_state = None

    for line in text.splitlines():
        stripped = line.strip()
        m = re.match(r">>\s*state:\s*(.+)", stripped)
        if m:
            last_state = m.group(1).strip()
            if last_state == "Connected":
                connected = True
        m2 = re.match(r">>\s*notice:\s*Connected to\s+(.+?)\.", stripped, re.IGNORECASE)
        if m2:
            server = m2.group(1).strip()

    provider = "Cisco Secure Client" if "secureclient" in vpn_bin else "Cisco AnyConnect"
    return {
        "provider": provider,
        "connected": connected,
        "server": server,
        "state": last_state,
    }


def parse_qstat(text: str) -> List[Dict[str, Any]]:
    jobs: List[Dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("-") or line.lower().startswith("job id"):
            continue
        if line.lower().startswith("server:") or line.lower().startswith("job id"):
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        job_id = parts[0]
        if not re.match(r"^[0-9]+", job_id):
            continue
        state = parts[-2] if len(parts[-2]) == 1 else parts[-1]
        queue = parts[-1] if len(parts[-2]) == 1 else None
        time_use = parts[-3] if len(parts) >= 6 else None
        user = parts[-4] if len(parts) >= 6 else None
        name = " ".join(parts[1:-4]) if len(parts) >= 6 else parts[1]
        jobs.append(
            {
                "id": job_id,
                "short_id": job_id.split(".")[0],
                "name": name,
                "user": user,
                "time_use": time_use,
                "state": state,
                "queue": queue,
                "state_label": STATE_LABELS.get(state, "unknown"),
            }
        )
    return jobs


def parse_qstat_f(text: str) -> Dict[str, Any]:
    data: Dict[str, str] = {}
    current_key: Optional[str] = None
    job_id = None
    for raw in text.splitlines():
        if raw.startswith("Job Id:"):
            job_id = raw.split(":", 1)[1].strip()
            data["Job_Id"] = job_id
            current_key = None
            continue
        if "=" in raw:
            key, value = raw.split("=", 1)
            current_key = key.strip()
            data[current_key] = value.strip()
        elif current_key and raw.startswith(("\t", " ")):
            data[current_key] += raw.strip()
    variables = parse_variable_list(data.get("Variable_List", ""))
    output_path = data.get("Output_Path") or data.get("Error_Path")
    if output_path and ":" in output_path:
        output_path = output_path.split(":", 1)[1]
    return {
        "raw": data,
        "id": job_id or data.get("Job_Id"),
        "name": data.get("Job_Name"),
        "state": data.get("job_state"),
        "state_label": STATE_LABELS.get(data.get("job_state", ""), "unknown"),
        "queue": data.get("queue"),
        "owner": data.get("Job_Owner"),
        "output_path": output_path,
        "resources_used": {
            key.replace("resources_used.", ""): value
            for key, value in data.items()
            if key.startswith("resources_used.")
        },
        "resource_list": {
            key.replace("Resource_List.", ""): value
            for key, value in data.items()
            if key.startswith("Resource_List.")
        },
        "variables": variables,
    }


def parse_variable_list(text: str) -> Dict[str, str]:
    variables: Dict[str, str] = {}
    if not text:
        return variables
    cleaned = text.replace("\n", "").replace("\t", "")
    for part in cleaned.split(","):
        if "=" in part:
            key, value = part.split("=", 1)
            variables[key.strip()] = value.strip()
    return variables


def parse_walltime_seconds(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    match = re.match(r"(?:(\d+):)?(\d{1,2}):(\d{2})$", text.strip())
    if not match:
        return None
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    return hours * 3600 + minutes * 60 + seconds


def detect_profile(job: Dict[str, Any]) -> Dict[str, Any]:
    name = (job.get("name") or "").lower()
    variables = job.get("variables") or {}
    output_path = job.get("output_path") or ""
    text = " ".join([name, output_path.lower(), " ".join(variables.keys()).lower()])

    if "p3" in name or "invdesign" in name or "batch" in variables or "NBATCH" in variables:
        return {"project": "Project 3", "kind": "inverse design", "root": "~/AI4SSB/project3_generative"}
    if "qe" in name or "label" in name or "PWARGS" in variables:
        return {"project": "Project 2", "kind": "QE labeling", "root": "~/AI4SSB/project2_mlip_md"}
    if "lead" in name or "LEAD" in variables:
        return {"project": "Project 2", "kind": "lead MD", "root": "~/AI4SSB/project2_mlip_md"}
    if "li6" in name or "md" in name or "TEMPS" in variables or "traj" in text:
        return {"project": "Project 2", "kind": "MLIP-MD", "root": "~/AI4SSB/project2_mlip_md"}
    return {"project": "—", "kind": "PBS job", "root": "~"}


def detect_stage(job: Dict[str, Any], log_tail: str, files: List[Dict[str, Any]]) -> Dict[str, Any]:
    state = job.get("state")
    state_label = STATE_LABELS.get(state or "", job.get("state_label") or "unknown")
    profile = job.get("profile") or detect_profile(job)
    kind = profile["kind"]
    log = log_tail or ""
    lower = log.lower()
    file_map = {item["path"]: item for item in files}

    health = "ok"
    attention_terms = ["traceback", " failed", "error:", "cuda error", "no-gpu", "abort"]
    if any(term in lower for term in attention_terms):
        health = "attention"

    if state_label == "queued":
        return {"label": "Queued in PBS", "progress": 5, "health": health}
    if state_label in ("held", "exiting", "finished", "completed"):
        return {"label": "Completed", "progress": 100, "health": "ok"}

    if kind == "inverse design":
        if any(p.endswith("data/p3_runs.json") and f.get("exists") for p, f in file_map.items()):
            return {"label": "Final shortlist ready", "progress": 100, "health": health}
        if "[screen] done" in lower or "candidates_final.csv" in lower:
            return {"label": "Ranking outputs", "progress": 95, "health": health}
        if "score" in lower or any(p.endswith("data/scored.csv") and f.get("exists") for p, f in file_map.items()):
            return {"label": "Scoring candidates", "progress": 82, "health": health}
        if "screen" in lower or any(p.endswith("data/screened.csv") and f.get("exists") for p, f in file_map.items()):
            return {"label": "MACE screening", "progress": 65, "health": health}
        if "stage b" in lower:
            return {"label": "Stage B: screen + score", "progress": 55, "health": health}
        if "stage a" in lower or "mattergen" in lower:
            return {"label": "Stage A: MatterGen", "progress": 30, "health": health}
        if "[gpu]" in lower:
            return {"label": "GPU visible", "progress": 20, "health": health}
        return {"label": "Running", "progress": 15, "health": health}

    if kind in {"MLIP-MD", "lead MD"}:
        if any(p.endswith(".json") and f.get("exists") for p, f in file_map.items()) or "wrote" in lower:
            return {"label": "MD metadata written", "progress": 100, "health": health}
        if "mean t=" in lower:
            return {"label": "Temperature run finished", "progress": 85, "health": health}
        if any(p.endswith(".traj") and (f.get("size") or 0) > 0 for p, f in file_map.items()):
            return {"label": "Trajectory growing", "progress": 55, "health": health}
        if "[gpu]" in lower:
            return {"label": "GPU visible, MD running", "progress": 30, "health": health}
        return {"label": "Running", "progress": 15, "health": health}

    if kind == "QE labeling":
        if "labelled.xyz" in lower:
            return {"label": "Labels written", "progress": 100, "health": health}
        if "pw.x" in lower or "quantumespresso" in lower:
            return {"label": "QE labeling running", "progress": 45, "health": health}
        return {"label": "Running", "progress": 20, "health": health}

    return {"label": state_label.title(), "progress": 20 if state_label == "running" else 0, "health": health}


def known_result_paths(job: Dict[str, Any]) -> List[str]:
    profile = job.get("profile") or detect_profile(job)
    variables = job.get("variables") or {}
    kind = profile["kind"]
    paths: List[str] = []
    if job.get("output_path"):
        paths.append(job["output_path"])

    if kind == "inverse design":
        base = "~/AI4SSB/project3_generative"
        paths.extend(
            [
                f"{base}/data/generated/manifest.csv",
                f"{base}/data/screened.csv",
                f"{base}/data/scored.csv",
                f"{base}/data/candidates_final.csv",
                f"{base}/data/p3_runs.json",
            ]
        )
    elif kind in {"MLIP-MD", "lead MD"}:
        base = "~/AI4SSB/project2_mlip_md"
        temp = variables.get("TEMPS", "800").split("_")[0]
        mlip = variables.get("MLIP", "mace")
        if kind == "lead MD":
            lead = variables.get("LEAD", "")
            tag = f"_lead_{lead}" if lead else ""
        else:
            tag = variables.get("TRAJ_TAG", "")
        traj_dir = f"{base}/data/traj{tag}"
        paths.append(f"{traj_dir}/{mlip}_{int(float(temp))}K.traj" if temp else f"{traj_dir}/{mlip}_800K.traj")
        paths.append(f"{base}/data/md_runs{tag}.json")
    elif kind == "QE labeling":
        base = "~/AI4SSB/project2_mlip_md"
        paths.append(f"{base}/finetune/data/labelled.xyz")

    return list(dict.fromkeys(paths))


def build_file_stat_command(paths: Iterable[str]) -> str:
    literal = repr(list(paths))
    code = (
        "import json,os,time;"
        f"paths={literal};"
        "out=[];"
        "\nfor p in paths:\n"
        "    q=os.path.expanduser(p)\n"
        "    e=os.path.exists(q)\n"
        "    out.append({'path':p,'expanded':q,'exists':e,'size':os.path.getsize(q) if e else None,"
        "'mtime':time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(os.path.getmtime(q))) if e else None})\n"
        "print(json.dumps(out))"
    )
    return "python3 -c " + shlex.quote(code)


def init_db(path: Path = DEFAULT_DB) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at TEXT NOT NULL,
                job_id TEXT NOT NULL,
                state TEXT,
                stage TEXT,
                health TEXT,
                payload TEXT NOT NULL
            )
            """
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_job ON snapshots(job_id, captured_at)")


def save_snapshots(status: Dict[str, Any], path: Path = DEFAULT_DB) -> None:
    init_db(path)
    with sqlite3.connect(path) as con:
        for job in status.get("jobs", []):
            con.execute(
                "INSERT INTO snapshots (captured_at, job_id, state, stage, health, payload) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    status.get("captured_at"),
                    job.get("short_id") or job.get("id"),
                    job.get("state_label"),
                    (job.get("stage") or {}).get("label"),
                    (job.get("stage") or {}).get("health"),
                    json.dumps(job, ensure_ascii=False),
                ),
            )


def load_job_history(job_id: str, path: Path = DEFAULT_DB, limit: int = 200) -> List[Dict[str, Any]]:
    init_db(path)
    with sqlite3.connect(path) as con:
        rows = con.execute(
            """
            SELECT captured_at, state, stage, health, payload
            FROM snapshots
            WHERE job_id = ?
            ORDER BY captured_at DESC
            LIMIT ?
            """,
            (job_id, limit),
        ).fetchall()
    return [
        {
            "captured_at": captured_at,
            "state": state,
            "stage": stage,
            "health": health,
            "job": json.loads(payload),
        }
        for captured_at, state, stage, health, payload in rows
    ]


@dataclass
class MonitorConfig:
    ssh_host: str = "vanda"
    user: Optional[str] = None
    demo: bool = False
    db_path: Path = DEFAULT_DB
    wifi_iface: str = "en0"


class VandaMonitor:
    def __init__(self, config: MonitorConfig):
        self.config = config
        init_db(config.db_path)

    def status(self) -> Dict[str, Any]:
        if self.config.demo:
            status = self._demo_status()
        else:
            status = self._live_status()
        save_snapshots(status, self.config.db_path)
        return status

    def history(self, job_id: str) -> List[Dict[str, Any]]:
        return load_job_history(job_id, self.config.db_path)

    def _network_status(self) -> Dict[str, Any]:
        code, out, err = run_command(["ifconfig"], timeout=5)
        network = parse_ifconfig(out if code == 0 else "", self.config.wifi_iface)
        network["source"] = "ifconfig"
        network["error"] = err if code != 0 else None

        airport = "/System/Library/PrivateFrameworks/Apple80211.framework/Versions/Current/Resources/airport"
        if Path(airport).exists():
            acode, aout, _ = run_command([airport, "-I"], timeout=3)
            if acode == 0:
                network["wifi"]["ssid"] = parse_airport_ssid(aout)

        # NUS official VPN: Cisco Secure Client / AnyConnect
        cisco = detect_cisco_vpn()
        network["vpn"]["cisco_vpn"] = cisco
        if cisco["connected"]:
            network["vpn"]["nus_vpn_detected"] = True
            network["vpn"]["nus_vpn_name"] = cisco["server"] or "NUS VPN"
        else:
            network["vpn"]["nus_vpn_detected"] = False
            network["vpn"]["nus_vpn_name"] = None

        try:
            resolved = socket.gethostbyname("vanda.nus.edu.sg")
            network["vanda_dns"] = {"ok": True, "address": resolved}
        except OSError as exc:
            network["vanda_dns"] = {"ok": False, "error": str(exc)}
        return network

    def _ssh(self, remote_command: str, timeout: int = 8) -> Tuple[int, str, str]:
        cmd = ["ssh", *SSH_OPTIONS, self.config.ssh_host, remote_command]
        return run_command(cmd, timeout=timeout)

    def _get_keychain_password(self) -> Optional[str]:
        """Read the NUS/amgr password from macOS Keychain (set by setup_amgr_keychain.command)."""
        code, out, _ = run_command(
            [
                "security", "find-generic-password",
                "-s", KEYCHAIN_SERVICE,
                "-a", KEYCHAIN_ACCOUNT,
                "-w",
            ],
            timeout=5,
        )
        pw = out.strip()
        return pw if code == 0 and pw else None

    def _live_status(self) -> Dict[str, Any]:
        captured_at = utc_now()
        network = self._network_status()
        jobs: List[Dict[str, Any]] = []
        cluster: Dict[str, Any] = {"available": False}
        vanda = {
            "host": self.config.ssh_host,
            "reachable": False,
            "ssh": "unknown",
            "note": READONLY_REMOTE_NOTE,
            "error": None,
        }

        # Single SSH call: jobs + cluster info (pbsnodes + qstat -Q)
        user_part = f"-u {shlex.quote(self.config.user)}" if self.config.user else "-u $USER"
        sep_allq   = "<<<QSTAT_ALL>>>"
        sep_nodes  = "<<<NODES>>>"
        sep_qstatq = "<<<QSTATQ>>>"
        sep_bal    = "<<<BALANCE>>>"

        # Build the balance check command:
        # If a Keychain password is stored, auto-login whenever the token expires.
        # The password travels only inside the encrypted SSH tunnel.
        keychain_pw = self._get_keychain_password()
        if keychain_pw:
            # Try hpc project first; only re-login if the token is expired.
            # hpc project always exits 0, so we check output text for the login prompt.
            quoted_pw = shlex.quote(keychain_pw)
            bal_cmd = (
                "_hpc_out=$(hpc project 2>&1); "
                "if echo \"$_hpc_out\" | grep -qi 'amgr login\\|please login\\|enter with your nus'; then "
                f"  amgr login -p {quoted_pw} >/dev/null 2>&1 && hpc project 2>&1; "
                "else "
                "  echo \"$_hpc_out\"; "
                "fi"
            )
        else:
            bal_cmd = "hpc project 2>&1"

        probe_cmd = (
            f"hostname; whoami; qstat {user_part}; "
            f"echo '{sep_allq}'; qstat; "
            f"echo '{sep_nodes}'; pbsnodes -a; "
            f"echo '{sep_qstatq}'; qstat -Q; "
            f"echo '{sep_bal}'; {bal_cmd}; true"
        )
        code, out, err = self._ssh(probe_cmd, timeout=25)
        if code == 0:
            # Split sections
            if sep_allq in out:
                pre, rest_allq = out.split(sep_allq, 1)
            else:
                pre, rest_allq = out, ""
            if sep_nodes in rest_allq:
                allq_text, rest = rest_allq.split(sep_nodes, 1)
            else:
                allq_text, rest = rest_allq, ""
            if sep_qstatq in rest:
                nodes_text, rest2 = rest.split(sep_qstatq, 1)
            else:
                nodes_text, rest2 = rest, ""
            if sep_bal in rest2:
                qstatq_text, balance_text = rest2.split(sep_bal, 1)
            else:
                qstatq_text, balance_text = rest2, ""

            lines = pre.splitlines()
            vanda.update(
                {
                    "reachable": True,
                    "ssh": "ok",
                    "hostname": lines[0].strip() if lines else None,
                    "remote_user": lines[1].strip() if len(lines) > 1 else None,
                    "last_success": captured_at,
                }
            )
            qstat_text = "\n".join(lines[2:]) if len(lines) > 2 else ""
            for job in parse_qstat(qstat_text):
                jobs.append(self._enrich_live_job(job))

            node_stats = parse_pbsnodes(nodes_text)
            queue_stats = parse_qstat_Q(qstatq_text)
            population_stats = summarize_queue_population(parse_qstat(allq_text))
            # Vanda's qstat table can be permission-filtered to the current
            # user even when qstat -Q exposes global queue counts.  In that
            # case job counts from qstat -Q are authoritative, but distinct
            # waiting-user counts are not observable.  Surface them as null
            # instead of inventing a misleading zero.
            qstat_population_complete = (
                population_stats["gpu_jobs_queued"] == queue_stats["gpu_queued"]
                and population_stats["all_jobs_queued"] == queue_stats["all_queued"]
            )
            population_stats.update({
                "all_jobs_running": queue_stats["all_running"],
                "all_jobs_queued": queue_stats["all_queued"],
                "gpu_jobs_running": queue_stats["gpu_running"],
                "gpu_jobs_queued": queue_stats["gpu_queued"],
            })
            if not qstat_population_complete:
                population_stats["all_running_users"] = None
                population_stats["all_queued_users"] = None
                population_stats["gpu_running_users"] = None
                population_stats["gpu_queued_users"] = None
                population_stats["user_counts_available"] = False
            else:
                population_stats["user_counts_available"] = True
            balance = parse_hpc_project(balance_text)
            cluster = {
                "available": True,
                **node_stats,
                "gpu_running": queue_stats["gpu_running"],
                "gpu_queued": queue_stats["gpu_queued"],
                "gpu_held": queue_stats["gpu_held"],
                "population": population_stats,
                "user_balance": balance,
            }
        else:
            vanda.update({"ssh": "failed", "error": (err or out).strip()})

        # ── Infer connection route ──────────────────────────────────────────
        ssid = (network["wifi"].get("ssid") or "").strip()
        on_campus = bool(ssid) and ssid.upper() in NUS_CAMPUS_SSIDS
        nus_vpn_up = network["vpn"].get("nus_vpn_detected", False)
        reachable = vanda["reachable"]

        if reachable and nus_vpn_up:
            # VPN tunnel confirmed active and SSH works through it
            route, route_label = "vpn", "NUS VPN"
        elif reachable and on_campus:
            # On NUS campus network → direct SSH, no VPN needed
            route, route_label = "campus", f"Campus ({ssid})"
        elif reachable:
            # SSH works but neither VPN nor campus SSID detected
            # (wired port, unrecognised SSID, etc.)
            route, route_label = "direct", "Direct"
        elif nus_vpn_up:
            # VPN is on but SSH still failed
            route, route_label = "vpn_only", "NUS VPN (SSH failed)"
        elif on_campus:
            # Campus WiFi detected but SSH failed
            route, route_label = "campus_only", f"Campus ({ssid}) – SSH failed"
        elif network["vpn"]["adapter_hint"]:
            route, route_label = "adapter", "VPN adapter seen"
        else:
            route, route_label = "none", "Not connected"

        network["vpn"]["route"]       = route
        network["vpn"]["route_label"] = route_label
        network["vpn"]["inferred"]    = (
            "connected" if reachable else
            "possible"  if route in ("vpn_only", "campus_only", "adapter") else
            "not connected"
        )
        return self._assemble_status(captured_at, network, vanda, jobs, cluster)

    def _enrich_live_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        job_id = job["id"]
        code, out, err = self._ssh(f"qstat -f {shlex.quote(job_id)}", timeout=8)
        detail = parse_qstat_f(out) if code == 0 else {}
        merged = {**job, **{k: v for k, v in detail.items() if v not in (None, "", {})}}
        merged["variables"] = detail.get("variables", {})
        merged["profile"] = detect_profile(merged)

        log_tail = ""
        if merged.get("output_path"):
            tail_cmd = "tail -n 80 " + shlex.quote(merged["output_path"])
            tcode, tout, terr = self._ssh(tail_cmd, timeout=8)
            log_tail = tout if tcode == 0 else (terr or "")

        files: List[Dict[str, Any]] = []
        paths = known_result_paths(merged)
        if paths:
            fcode, fout, _ = self._ssh(build_file_stat_command(paths), timeout=8)
            if fcode == 0:
                try:
                    files = json.loads(fout)
                except json.JSONDecodeError:
                    files = []

        merged["log_tail"] = log_tail
        merged["files"] = files
        merged["stage"] = detect_stage(merged, log_tail, files)
        merged["walltime_seconds"] = parse_walltime_seconds((merged.get("resource_list") or {}).get("walltime"))
        merged["elapsed_seconds"] = parse_walltime_seconds((merged.get("resources_used") or {}).get("walltime") or job.get("time_use"))
        wall = merged["walltime_seconds"]
        elapsed = merged["elapsed_seconds"] or 0
        merged["remaining_seconds"] = max(0, wall - elapsed) if wall is not None else None
        # If progress is 100% (by walltime or stage), reclassify as completed
        if (wall is not None and wall > 0 and elapsed >= wall) or (merged.get("stage") or {}).get("progress") == 100:
            merged["state_label"] = "completed"
        return merged

    def _demo_status(self) -> Dict[str, Any]:
        captured_at = utc_now()
        network = parse_ifconfig(read_fixture("ifconfig.txt"))
        network["wifi"]["ssid"] = "NUS"
        network["vpn"]["inferred"]        = "connected"
        network["vpn"]["route"]           = "vpn"
        network["vpn"]["route_label"]     = "NUS VPN"
        network["vpn"]["nus_vpn_detected"] = True
        network["vpn"]["nus_vpn_name"]    = "vpn.nus.edu.sg"
        network["vpn"]["cisco_vpn"] = {
            "provider": "Cisco Secure Client",
            "connected": True,
            "server": "vpn.nus.edu.sg",
            "state": "Connected",
        }
        network["vanda_dns"] = {"ok": True, "address": "137.132.1.1", "demo": True}
        vanda = {
            "host": "vanda",
            "reachable": True,
            "ssh": "demo",
            "hostname": "vanda-demo",
            "remote_user": "demo_user",
            "note": "offline demo mode",
            "error": None,
        }
        qstat_jobs = parse_qstat(read_fixture("qstat.txt"))
        detail_by_id = {
            "1215079": parse_qstat_f(read_fixture("qstat_f_p3.txt")),
            "1218362": parse_qstat_f(read_fixture("qstat_f_md.txt")),
        }
        log_by_id = {
            "1215079": read_fixture("pbs_p3.log"),
            "1218362": read_fixture("pbs_md.log"),
        }
        files_by_id = {
            "1215079": json.loads(read_fixture("files_p3.json")),
            "1218362": json.loads(read_fixture("files_md.json")),
        }
        jobs = []
        for job in qstat_jobs:
            short = job["short_id"]
            detail = detail_by_id.get(short, {})
            merged = {**job, **{k: v for k, v in detail.items() if v not in (None, "", {})}}
            merged["variables"] = detail.get("variables", {})
            merged["profile"] = detect_profile(merged)
            merged["log_tail"] = log_by_id.get(short, "")
            merged["files"] = files_by_id.get(short, [])
            merged["stage"] = detect_stage(merged, merged["log_tail"], merged["files"])
            merged["walltime_seconds"] = parse_walltime_seconds((merged.get("resource_list") or {}).get("walltime"))
            merged["elapsed_seconds"] = parse_walltime_seconds((merged.get("resources_used") or {}).get("walltime") or job.get("time_use"))
            wall = merged["walltime_seconds"]
            elapsed = merged["elapsed_seconds"] or 0
            merged["remaining_seconds"] = max(0, wall - elapsed) if wall is not None else None
            if (wall is not None and wall > 0 and elapsed >= wall) or (merged.get("stage") or {}).get("progress") == 100:
                merged["state_label"] = "completed"
            jobs.append(merged)
        # Representative demo cluster snapshot (based on real Vanda proportions)
        cluster: Dict[str, Any] = {
            "available": True,
            "gpu_total": 82,
            "gpu_used": 52,
            "gpu_free": 30,
            "gpu_nodes_online": 41,
            "gpu_nodes_offline": 9,
            "gpu_running": 50,
            "gpu_queued": 15,
            "gpu_held": 1,
            "population": {
                "all_jobs_total": 247,
                "all_jobs_running": 194,
                "all_jobs_queued": 53,
                "all_running_users": 28,
                "all_queued_users": 11,
                "gpu_jobs_running": 50,
                "gpu_jobs_queued": 15,
                "gpu_running_users": 9,
                "gpu_queued_users": 5,
            },
            # Synthetic balance — not the author's real remaining allocation.
            "user_balance": {
                "available": True,
                "needs_login": False,
                "balance": 750.0,
                "total": 1000.0,
                "unit": "GPU-hours",
            },
        }
        return self._assemble_status(captured_at, network, vanda, jobs, cluster)

    def _assemble_status(
        self,
        captured_at: str,
        network: Dict[str, Any],
        vanda: Dict[str, Any],
        jobs: List[Dict[str, Any]],
        cluster: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        counts = {"running": 0, "queued": 0, "completed": 0}
        for job in jobs:
            label = job.get("state_label") or STATE_LABELS.get(job.get("state", ""), "other")
            if label == "running":
                counts["running"] += 1
            elif label == "queued":
                counts["queued"] += 1
            else:
                # held, exiting, finished, completed, attention, other → all completed
                counts["completed"] += 1

        # Per-queue slot usage for this user's jobs
        user_slots: Dict[str, Any] = {}
        for qname, limits in GPU_SLOT_LIMITS.items():
            running = sum(1 for j in jobs
                         if j.get("queue") == qname and j.get("state_label") == "running")
            queued  = sum(1 for j in jobs
                         if j.get("queue") == qname and j.get("state_label") == "queued")
            max_run = limits["max_run"]
            user_slots[qname] = {
                "running": running,
                "queued":  queued,
                "max_run": max_run,
                "free":    (max_run - running) if max_run is not None else None,
                "max_ngpus":      limits["max_ngpus"],
                "max_walltime_h": limits["max_walltime_h"],
            }

        base_cluster = cluster or {"available": False}
        return {
            "captured_at": captured_at,
            "mode": "demo" if self.config.demo else "live",
            "network": network,
            "vanda": vanda,
            "summary": counts,
            "jobs": jobs,
            "cluster": {**base_cluster, "user_slots": user_slots},
        }
