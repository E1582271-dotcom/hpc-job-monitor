from __future__ import annotations

import argparse
import json
import mimetypes
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from nscc_monitor import NsccConfig, NsccMonitor
from vanda_monitor import DEFAULT_DB, MonitorConfig, VandaMonitor


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"


def _nscc_fallback(host: str, exc: Exception) -> dict:
    """Return a well-formed NSCC status dict when the probe throws unexpectedly."""
    return {
        "captured_at": "",
        "mode": "live",
        "conn": {
            "host": host, "reachable": False,
            "ssh": "failed", "error": f"probe error: {exc}",
        },
        "summary": {"running": 0, "queued": 0, "completed": 0},
        "jobs": [],
        "cluster": {"available": False},
    }


def _fetch_both(vanda: VandaMonitor, nscc: NsccMonitor) -> tuple:
    """Probe both clusters in parallel; return (vanda_data, nscc_data).

    NSCC failures are isolated — a probe exception returns a safe fallback
    so Vanda data is never withheld because of an NSCC SSH problem.
    """
    with ThreadPoolExecutor(max_workers=2) as ex:
        fv = ex.submit(vanda.status)
        fn = ex.submit(nscc.status)
        vanda_data = fv.result()          # Vanda failures propagate (handled by HTTP 500)
        try:
            nscc_data = fn.result()
        except Exception as exc:
            print(f"[server] NSCC probe error (non-fatal): {exc}")
            nscc_data = _nscc_fallback(nscc.config.host, exc)
        return vanda_data, nscc_data


def build_status_payload(vanda_data: dict, nscc_data: dict) -> dict:
    """Reshape the two monitor dicts into the /api/status payload.

    Extracted so scripts/bake_demo.py emits a structurally identical payload
    and cannot drift from the live API.
    """
    return {
        "captured_at": vanda_data["captured_at"],
        "network": vanda_data.get("network", {}),
        "vanda": {
            "mode":    vanda_data.get("mode", "live"),
            # vanda_monitor returns the connection struct under key "vanda"
            "conn":    vanda_data.get("vanda", {}),
            "summary": vanda_data.get("summary", {}),
            "jobs":    vanda_data.get("jobs", []),
            "cluster": vanda_data.get("cluster", {}),
        },
        "nscc": {
            "mode":    nscc_data.get("mode", "live"),
            # nscc_monitor already uses key "conn"
            "conn":    nscc_data.get("conn", {}),
            "summary": nscc_data.get("summary", {}),
            "jobs":    nscc_data.get("jobs", []),
            "cluster": nscc_data.get("cluster", {}),
        },
    }


class MonitorHandler(BaseHTTPRequestHandler):
    monitor: VandaMonitor
    nscc_monitor: NsccMonitor

    def log_message(self, fmt: str, *args) -> None:
        print("[server] " + fmt % args)

    def _cors_headers(self) -> None:
        """Emit CORS headers so the page works when opened as file://."""
        origin = self.headers.get("Origin", "")
        # Allow file:// (origin=null) and any localhost origin.
        # This server only listens on 127.0.0.1, so wildcarding localhost is safe.
        if origin in ("null", "") or origin.startswith(("http://127.", "http://localhost")):
            self.send_header("Access-Control-Allow-Origin", origin if origin else "*")
            self.send_header("Vary", "Origin")

    def do_OPTIONS(self) -> None:
        """Handle CORS preflight requests."""
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path   = parsed.path
        qs     = parse_qs(parsed.query)

        if path == "/":
            self._send_file(FRONTEND / "index.html")
            return

        if path == "/api/status":
            vanda_data, nscc_data = _fetch_both(self.monitor, self.nscc_monitor)
            self._send_json(build_status_payload(vanda_data, nscc_data))
            return

        if path.startswith("/api/jobs/"):
            job_id  = unquote(path.rsplit("/", 1)[-1].split("?")[0])
            cluster = qs.get("cluster", ["vanda"])[0]
            src     = self.nscc_monitor if cluster == "nscc" else self.monitor
            self._send_json({"job_id": job_id, "history": src.history(job_id)})
            return

        candidate = (FRONTEND / path.lstrip("/")).resolve()
        if FRONTEND in candidate.parents and candidate.exists() and candidate.is_file():
            self._send_file(candidate)
            return
        self.send_error(404, "not found")

    def _send_json(self, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._cors_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path) -> None:
        body = path.read_bytes()
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    parser = argparse.ArgumentParser(description="HPC job monitor — Vanda (PBS) + NSCC Aspire 2 (SLURM)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18899)
    parser.add_argument("--demo", action="store_true", help="use fixture data instead of SSH")
    parser.add_argument("--ssh-host", default="vanda")
    parser.add_argument("--user", default=None, help="remote PBS user; defaults to remote $USER")
    parser.add_argument("--wifi-iface", default="en0")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    args = parser.parse_args()

    MonitorHandler.monitor = VandaMonitor(
        MonitorConfig(
            ssh_host=args.ssh_host,
            user=args.user,
            demo=args.demo,
            wifi_iface=args.wifi_iface,
            db_path=Path(args.db),
        )
    )
    MonitorHandler.nscc_monitor = NsccMonitor(
        NsccConfig(
            demo=args.demo,
        )
    )

    server = ThreadingHTTPServer((args.host, args.port), MonitorHandler)
    actual_host, actual_port = server.server_address
    mode = "demo" if args.demo else "live"
    print(f"[server] HPC job monitor ({mode}) -> http://{actual_host}:{actual_port}/", flush=True)
    print("[server] read-only: no qsub/qdel commands are exposed", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[server] stopped")


if __name__ == "__main__":
    main()
