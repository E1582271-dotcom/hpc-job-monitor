# HPC Job Monitor

**A local, read-only dashboard for two HPC clusters at once — NUS Vanda (PBS) and NSCC Aspire 2 (SLURM).** One SSH probe per refresh, no agent on the cluster, no dependencies anywhere.

**[▶ Live demo](https://e1582271-dotcom.github.io/HPC-job-monitor/)** — a static, anonymised snapshot. The real thing runs on your own machine and SSHes into the clusters.

It answers the questions you'd otherwise re-type `qstat` for every ten minutes: *is my job still alive, what stage is it at, how many GPUs are free, how much quota have I burned, and is my VPN even up?*

---

## Why it exists

`qstat` tells you a job is `R`. It doesn't tell you the run is 40 % through equilibration, that the trajectory file has stopped growing, or that you're two jobs away from your queue limit. This reads the job's log tail and output files over the same SSH connection and turns that into a stage, a progress bar, and a timeline.

Read-only by construction: no `qsub`, no `qdel`, no `scancel` is ever exposed. The worst it can do is tell you something you didn't want to hear.

---

## Zero dependencies, on purpose

| Layer | Stack |
|---|---|
| Frontend | Vanilla HTML + CSS + JS. No React, no bundler, no build step. |
| Backend | Python **standard library only**. `http.server`, `sqlite3`, `subprocess`. No Flask, no `pip install`. |

There is no `requirements.txt` because there is nothing to install. `python3 backend/server.py` is the whole setup. That constraint is also what makes the static demo possible: the same code that talks to a real cluster can bake a snapshot for a static page.

---

## Quick start

```bash
python3 backend/server.py          # or: scripts/start_monitor.command
open frontend/index.html           # works as file:// — the server sends CORS headers for the null origin
```

```
[server] HPC job monitor (live) -> http://127.0.0.1:18899/
[server] read-only: no qsub/qdel commands are exposed
```

You need SSH access to the clusters — an entry named `vanda` in your `~/.ssh/config`, and reachable `aspire2.nscc.sg`. On NUS campus WiFi that works directly; off campus you need the NUS VPN.

**Optional, once** — GPU-hour balance needs an `amgr` token that expires every ~10 days:

```bash
bash scripts/setup_amgr_keychain.command   # stores your NUS password in the macOS Keychain
```

The monitor then refreshes the token itself when it goes stale. Skip this and everything still works; the balance panel just reads "unavailable". (See *Honest limitations* — this path has a real weakness.)

---

## The three modes

| Mode | Command | Data |
|---|---|---|
| **Live** | `python3 backend/server.py` | Real SSH probe of both clusters |
| **Local demo** | `python3 backend/server.py --demo` | `fixtures/` via the server — no SSH, no VPN |
| **Static demo** | `python3 scripts/bake_demo.py`, then serve `frontend/` | `frontend/demo.json` — no backend at all |

The static mode is what GitHub Pages serves. The page decides which to use by asking *can a backend possibly exist?* — the server only ever binds `127.0.0.1`, so the answer is exactly "is this page itself local?" (`file://` or a localhost origin). Anything else renders the baked snapshot behind a loud DEMO banner.

That rule is deliberately **not** an https check: put the dashboard behind a local TLS terminator (ngrok, Tailscale Funnel) and an https check would silently swap fake data in for a live cluster — the worst possible failure for a monitoring tool. Override either way with `?live` or `?demo`.

Preview the Pages build locally:

```bash
python3 scripts/bake_demo.py
cd frontend && python3 -m http.server 8000
open 'http://127.0.0.1:8000/?demo'   # ?demo needed — localhost counts as local
```

If you fork this, the Pages workflow needs **Settings → Pages → Source → GitHub Actions** set once by hand. `actions/deploy-pages` fails with a bare 404 until it is, and no amount of re-running the workflow fixes it.

---

## Architecture

```
frontend/index.html          opens as file:// or over http
frontend/app.js              all rendering; polls /api/status every 10 s
frontend/styles.css          design tokens + components
frontend/demo.json           baked snapshot for the static build (generated)

backend/server.py            ThreadingHTTPServer + CORS; build_status_payload()
backend/vanda_monitor.py     SSH probe, PBS parsing, GPU quota, SQLite snapshots
backend/nscc_monitor.py      the same shape for SLURM

scripts/bake_demo.py         freezes the demo payload for GitHub Pages
scripts/setup_amgr_keychain.command
scripts/com.hpcjobmonitor.server.plist   LaunchAgent template (placeholders)
fixtures/                    anonymised canned cluster output (drives both demo modes)
data/*.sqlite3               job history (auto-created, never committed)
tests/                       27 unit tests, all on the parsers
```

### One SSH probe per refresh

Each 10-second refresh fires a *single* SSH call per cluster and splits the output on sentinels:

```bash
hostname; whoami; qstat -u $USER;
echo '<<<NODES>>>';   pbsnodes -a;
echo '<<<QSTATQ>>>';  qstat -Q;
echo '<<<BALANCE>>>'; hpc project 2>&1; true
```

Parsed by `parse_qstat()` (job list), `parse_pbsnodes()` (GPU nodes), `parse_qstat_Q()` (queue stats), `parse_hpc_project()` (GPU-hour balance). NSCC gets the SLURM equivalent — `squeue` / `sinfo` / `mybalance`. Running jobs then cost 2–3 extra calls each: `qstat -f`, a log `tail`, and one `python3 -c` file-stat.

Both clusters are probed **in parallel**, and an NSCC failure can never withhold Vanda's data.

### The demo payload cannot drift

`scripts/bake_demo.py` doesn't hand-write JSON. It drives the real code — `VandaMonitor(demo=True).status()`, `NsccMonitor(demo=True).status()`, `server.build_status_payload()`, and the actual `save_snapshots()` / `load_job_history()` pair — so the static payload is structurally identical to what `/api/status` returns. The history timeline is generated by re-running the real `detect_stage()` over progressively truncated fixture logs: it's the stage sequence the live monitor *would* have emitted, not invented history.

It also carries a PII gate. If a NUS id, campus IP, or remote home path ever reaches the payload, the script exits non-zero and the Pages deploy fails.

---

## What it shows

- **Connection strip** — WiFi → VPN → SSH → scheduler, each a live indicator.
- **GPU cell grid** — one square per GPU, teal = free, dim = allocated. The signature view.
- **Queue / node / quota panels** — `qstat -Q` aggregation, online vs offline nodes, your per-queue slot usage against the limit, GPU-hour balance.
- **Jobs table** — filterable; selecting a row opens the detail panel.
- **Detail panel** — walltime bar, known output files (present/missing), syntax-highlighted log tail, and a state/stage timeline reconstructed from SQLite snapshots.

### Per-queue GPU limits (Vanda stdct)

| Queue | Max concurrent jobs / user | Max GPU / job | Max walltime |
|---|---|---|---|
| `batch_gpu` | 4 | 2 | 168 h |
| `gpu` | 2 | 2 | 48 h |
| `interactive_gpu` | — | 2 | 12 h |

Max simultaneous GPUs: 4×2 + 2×2 = **12**.

Vanda bills through Altair Budget Management (`amgr`), not per-second GPU billing. `hpc project` reads the balance; `amgr checkbalance user -n $USER` returns the *personal account* (always 0.0) and is a red herring.

---

## Run it as a background service (macOS)

`python3 backend/server.py` dies with its shell. To keep it up across logout and reboot, install the LaunchAgent. `scripts/com.hpcjobmonitor.server.plist` ships as a template — `__REPO_DIR__` and `__HOME__` must be substituted before launchd will accept it:

```bash
sed -e "s|__REPO_DIR__|$PWD|g" -e "s|__HOME__|$HOME|g" \
    scripts/com.hpcjobmonitor.server.plist \
    > ~/Library/LaunchAgents/com.hpcjobmonitor.server.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.hpcjobmonitor.server.plist
```

Run it from the repo root — `$PWD` is what becomes `WorkingDirectory`.

`RunAtLoad` starts it at login, `KeepAlive` relaunches it within ~10 s if it ever dies. Logs land in `~/Library/Logs/hpc-job-monitor.{out,err}.log`.

```bash
launchctl print  gui/$(id -u)/com.hpcjobmonitor.server   # status
launchctl bootout gui/$(id -u)/com.hpcjobmonitor.server  # stop (frees port 18899)
tail -f ~/Library/Logs/hpc-job-monitor.out.log
```

`bootout` first if you want to run a one-off server on the same port.

---

## Tests

```bash
python3 -m unittest discover -s tests -t tests
```

27 tests, all against the parsers: ifconfig, `qstat` table, `qstat -f` detail, `pbsnodes`, `qstat -Q`, project/stage detection, MD trajectory stage, `squeue`, `sinfo`, GRES GPU counting, SLURM time arithmetic, `mybalance`.

The `-t tests` is required — `tests/` has no `__init__.py`, so a plain `discover -s tests` fails with *"Start directory is not importable"*.

---

## Honest limitations

- **The `amgr` login puts a password in the remote process table.** Refreshing the GPU-balance token runs `amgr login -p <password>` over SSH. The password is `shlex.quote`d and never leaves the encrypted tunnel *in transit* — but on the remote host it is visible in `ps` output and may reach audit logs while the command runs. Piping it over stdin would be correct; that fix needs testing against the live cluster and hasn't landed yet. If this bothers you, skip `setup_amgr_keychain.command` entirely — everything except the balance panel works without it.

- **The job "profile" heuristics are tuned to my own project layout.** `detect_profile()` in `backend/vanda_monitor.py` maps job names to specific research projects and knows where their output files live. On someone else's jobs it will fall back to a generic PBS profile and the "known output files" panel will be empty. That function is ~15 lines; adapt it.

- **NSCC's "GPUs in use" counts only *your* GPUs.** `squeue` is queried user-scoped while `sinfo` is cluster-wide, so `gpu_used / gpu_total` reads as "my allocation against the whole cluster", not cluster utilisation.

- **macOS-only extras.** WiFi SSID detection, Cisco VPN detection, and the Keychain integration shell out to macOS binaries. The core PBS/SLURM monitoring is portable; those three cards will just read "unavailable" elsewhere.

- **The live demo is a frozen snapshot.** Nothing is connected. The jobs, GPU counts, and timeline in it are anonymised fixture data.

---

## Data & privacy

`fixtures/` is anonymised — a placeholder user, an RFC 5737 documentation IP, no real home paths. `scripts/bake_demo.py --check` enforces that mechanically and fails the deploy if anything identifying slips through.

`data/*.sqlite3` is **not** committed and never should be: it accumulates real cluster telemetry — job names, node names, log tails, remote home paths — for whoever runs the monitor.

---

## Design notes

The visual language follows Apple.com: borderless white tiles on the `#F5F5F7` section grey, large concentric radii (18 px tiles), pill controls, and near-black `#1D1D1F` text — never pure black.

- **No borders, no shadows on tiles** — a white face against the grey page separates them by luminance alone, the way Apple.com product tiles do. Only the sticky demo banner, which genuinely floats over content, carries elevation.
- **Controls are alpha-filled pills** — buttons and chips use `rgba(120,120,128,.12)` system fills, so the same pill reads correctly on the grey page and on white tiles alike, in both themes.
- **Colour is split by role** — Apple's link blue `#0071E3` (`#2997FF` in dark) drives UI and progress; systemGreen means *healthy* and nothing else; orange and red mean queued and failed. A colour never does double duty as both brand and status.
- **Status encoding** — an 8 px semantic dot on each connection card, drawn with `::before` so the markup stays untouched; counter numbers carry their own semantic colour. Selecting a job tints the whole row, the way Finder and Mail do.
- **GPU grid** — one 11×11 px cell per GPU; cells sweep in with a staggered pop on each refresh.
- **Concentric radii** — inner radius = outer radius − padding, floored at 4 px. Six radius tokens cover every box in the app.
- **Dark mode** — 🌙/☀ toggle, saved to `localStorage`. Apple.com dark: surfaces get *lighter* as they rise (`#000` page → `#1D1D1F` tile → `#2C2C2E` well), the inverse of light mode.
- **Motion is budgeted, not decorative** — four duration tokens, all at or under the 300 ms UI ceiling, on two strong curves (`ease-out` for entries, `ease-in-out` for on-screen movement; never `ease-in`, which delays the moment you're watching). Pressing anything scales it to 0.97 on pointer-down, because feedback that waits for release feels dead.
- **The GPU grid does not re-animate** — it repaints every 10 s, so replaying an entry animation would mean ~700k animations a day. The cells are diffed and reused; only their colour transitions. Motion a user sees hundreds of times a day should not be motion at all.
- **Keyboard** — `r` refreshes; every control has a visible `:focus-visible` ring.
- **Port 18899** — moved off 8765/8766, both squatted by an unrelated local daemon. Policy: this tool's port moves, never the other process.

## License

MIT — see [LICENSE](LICENSE).
