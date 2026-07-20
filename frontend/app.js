// ── Config ─────────────────────────────────────────────────────────────────
// Port must match the running server (--port flag, default 18899).
// When you open index.html as file://, requests go here instead.
// 8765 AND 8766 avoided (2026-07-13): both are used by the separate Claude
// Science app's daemon. Never touch that process to "free" a port -- always
// move OUR port instead. Picked something far from its range so this stops
// being a recurring collision.
const API_PORT = 18899;
const API_ORIGIN = `http://127.0.0.1:${API_PORT}`;

const POLL_INTERVAL = 10_000; // ms between refreshes when server is online
const POLL_RETRY    =  5_000; // ms between retries when server is offline

// ── Static demo mode (GitHub Pages) ────────────────────────────────────────
// The backend only ever binds 127.0.0.1, so an API can only exist when the
// PAGE ITSELF is local (file:// or a localhost origin). Anything else -- GitHub
// Pages, any remote static host -- has no reachable API, and renders the baked
// snapshot in ./demo.json instead of a permanent "server offline" banner.
//
// Keyed on "is the page local", NOT on protocol: an https:// check would break
// the moment the dashboard sits behind a local TLS terminator (ngrok, Tailscale
// Funnel, caddy), silently swapping fake data in for a live cluster -- the worst
// possible failure for a monitoring tool.
//   ?demo   force static (needed to preview the Pages build over localhost)
//   ?live   force live   (escape hatch)
const _q = new URLSearchParams(location.search);
const LOCAL_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]", "::1", ""]);
const PAGE_IS_LOCAL = location.protocol === "file:" || LOCAL_HOSTS.has(location.hostname);
const STATIC_DEMO = _q.has("live") ? false : (_q.has("demo") || !PAGE_IS_LOCAL);
const DEMO_URL = "./demo.json";

let demoHistory = {};   // { vanda: { "<short_id>": [snap…] }, nscc: {…} }

// ── State ──────────────────────────────────────────────────────────────────

const state = {
  jobs: [],
  selectedJobId: null,
  filterState: "all",
  lastLogText: "",
  serverOnline: false,
  // Multi-cluster support
  activeCluster: "vanda",           // "vanda" | "nscc"
  clusterData: { vanda: null, nscc: null },
};

let countdownTimer = null;
let refreshTimer   = null;
let nextRefreshAt  = 0;
let historyJobId   = null;

// ── DOM refs ───────────────────────────────────────────────────────────────

const els = {
  mode: document.getElementById("mode-pill"),
  refreshButton: document.getElementById("refresh-button"),
  themeToggle: document.getElementById("theme-toggle"),
  countdown: document.getElementById("countdown"),
  demoBanner: document.getElementById("demo-banner"),
  demoCapturedAt: document.getElementById("demo-captured-at"),
  attentionBanner: document.getElementById("attention-banner"),
  attentionMessage: document.getElementById("attention-message"),
  jobsBody:      document.getElementById("jobs-body"),
  jobNote:       document.getElementById("job-note"),
  emptyState:    document.getElementById("empty-state"),
  filterBar:     document.getElementById("filter-bar"),
  detailTitle:   document.getElementById("detail-title"),
  detailMeta:    document.getElementById("detail-meta"),
  detailFiles:   document.getElementById("detail-files"),
  detailLog:     document.getElementById("detail-log"),
  detailHistory: document.getElementById("detail-history"),
  copyLogBtn:    document.getElementById("copy-log-btn"),
  detailTimeBar: document.getElementById("detail-time-bar"),
  dtFill:        document.getElementById("dt-fill"),
  dtElapsed:     document.getElementById("dt-elapsed"),
  dtRemaining:   document.getElementById("dt-remaining"),
  gpuCells:      document.getElementById("gpu-cells"),
  gpuLabel:      document.getElementById("gpu-label"),
  gpuDetail:     document.getElementById("gpu-detail"),
  clusterOnline:   document.getElementById("cluster-online"),
  clusterOffline:  document.getElementById("cluster-offline"),
  userSlots:       document.getElementById("user-slots"),
  balanceFill:     document.getElementById("balance-fill"),
  balanceLabel:    document.getElementById("balance-label"),
  balanceDetail:   document.getElementById("balance-detail"),
  balanceHint:     document.getElementById("balance-hint"),
  balanceBarRow:   document.getElementById("balance-bar-row"),
  resourceRing:    document.getElementById("resource-ring"),
  resourceLoad:    document.getElementById("resource-load"),
  resourceFree:    document.getElementById("resource-free"),
  resourceTotal:   document.getElementById("resource-total"),
  resourceUsed:    document.getElementById("resource-used"),
  resourceHealth:  document.getElementById("resource-health"),
  queuePressureTitle:  document.getElementById("queue-pressure-title"),
  queuePressureDetail: document.getElementById("queue-pressure-detail"),
  queuePressureFill:   document.getElementById("queue-pressure-fill"),
  queueGpuRunning:     document.getElementById("queue-gpu-running"),
  queueAllWaiting:     document.getElementById("queue-all-waiting"),
  queueWaitingUsers:   document.getElementById("queue-waiting-users"),
  queueHeldChip:       document.getElementById("queue-held-chip"),
  queueHeld:           document.getElementById("queue-held"),
  signalTitle:     document.getElementById("signal-title"),
  signalDetail:    document.getElementById("signal-detail"),
  signalWifi:      document.getElementById("signal-wifi"),
  signalRoute:     document.getElementById("signal-route"),
  signalSsh:       document.getElementById("signal-ssh"),
  signalScheduler: document.getElementById("signal-scheduler"),
  cadenceTitle:    document.getElementById("cadence-title"),
  cadenceDetail:   document.getElementById("cadence-detail"),
  dockCount:       document.getElementById("dock-count"),
  dockTrack:       document.getElementById("dock-track"),
};

// ── Utilities ──────────────────────────────────────────────────────────────

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/** Build the API URL — works from both http:// and file:// */
function apiUrl(path) {
  return window.location.protocol === "file:"
    ? `${API_ORIGIN}${path}`
    : path;
}

function fmtTime(value) {
  if (!value) return "--";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function fmtDuration(seconds) {
  if (!seconds) return "--";
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

function fmtBytes(size) {
  if (!size) return "";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function setText(el, value) {
  el.textContent = value == null || value === "" ? "--" : String(value);
}

function pctForJob(job) {
  const stage = job.stage || {};
  const wall = job.walltime_seconds || 0;
  const elapsed = job.elapsed_seconds || 0;
  const done = job.state_label === "completed" || job.state_label === "finished";
  if (done) return 100;
  if (wall > 0) return Math.max(0, Math.min(100, Math.round((elapsed / wall) * 100)));
  if (stage.progress != null) return Math.max(0, Math.min(100, stage.progress));
  return job.state_label === "running" ? 15 : 0;
}

/** Colorize [tag] prefixes and error keywords in log text */
function highlightLog(rawText) {
  if (!rawText) return '<span class="log-tag">No log tail available.</span>';
  return escapeHtml(rawText)
    .split("\n")
    .map((line) => {
      const withTag = line.replace(/^(\[[\w\d_.-]+\])/g, (match) => {
        const tag = match.slice(1, -1).toLowerCase();
        let cls = "log-tag";
        if (["gpu", "cpu", "memory", "ram"].includes(tag)) cls = "log-gpu";
        else if (["pbs", "info", "init", "setup", "start", "done"].includes(tag)) cls = "log-info";
        else if (["screen", "score", "rank", "filter", "select", "mace"].includes(tag)) cls = "log-screen";
        else if (["error", "fail", "warn", "abort"].includes(tag)) cls = "log-error";
        else if (/^\d+$/.test(tag)) cls = "log-step";
        return `<span class="${cls}">${match}</span>`;
      });
      return withTag.replace(
        /\b(error:|traceback|failed|oom|cuda error|abort)\b/gi,
        '<span class="log-error">$1</span>',
      );
    })
    .join("\n");
}

// ── Dark mode ──────────────────────────────────────────────────────────────

function updateThemeIcon(theme) {
  els.themeToggle.textContent = theme === "dark" ? "☀" : "🌙";
  els.themeToggle.title = theme === "dark" ? "Switch to light mode" : "Switch to dark mode";
  els.themeToggle.setAttribute("aria-label", els.themeToggle.title);
}

function initTheme() {
  const saved = localStorage.getItem("vanda-theme") || "light";
  document.documentElement.setAttribute("data-theme", saved);
  updateThemeIcon(saved);
}

function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme");
  const next = current === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("vanda-theme", next);
  updateThemeIcon(next);
}

// ── Countdown ──────────────────────────────────────────────────────────────

function startCountdown(interval) {
  const startedAt = Date.now();
  nextRefreshAt = startedAt + interval;
  if (countdownTimer) clearInterval(countdownTimer);

  const fillEl  = els.countdown.querySelector(".countdown-fill");
  const numEl   = els.countdown.querySelector(".countdown-num");

  countdownTimer = setInterval(() => {
    const now       = Date.now();
    const elapsed   = now - startedAt;
    const pct       = Math.min(100, Math.round((elapsed / interval) * 100));
    const remaining = Math.ceil((nextRefreshAt - now) / 1000);

    fillEl.style.width = `${pct}%`;
    fillEl.className   = "countdown-fill" + (pct >= 90 ? " warn" : "");
    numEl.textContent  = remaining > 0 ? `${remaining}s` : "…";
    numEl.title        = `${pct}% of refresh cycle elapsed`;
  }, 250);
}

// ── Cluster status bar ─────────────────────────────────────────────────────

function renderGpuCells(total, used) {
  if (!els.gpuCells) return;
  const host = els.gpuCells;
  if (!total) { host.replaceChildren(); return; }

  // Diff the grid instead of rebuilding it. This repaints every 10 s, and
  // `innerHTML = ""` re-created all ~82 cells each time, replaying their entry
  // animation roughly 700k times a day. Motion that a user sees hundreds of
  // times a day should not animate at all -- so the cells are now reused and
  // the entry animation plays only on the first paint.
  const had = host.childElementCount;
  if (had > total) {
    while (host.childElementCount > total) host.lastElementChild.remove();
  } else if (had < total) {
    const frag = document.createDocumentFragment();
    for (let i = had; i < total; i++) {
      const cell = document.createElement("span");
      cell.className = "gpu-cell";
      if (had === 0) {
        // First paint only: a gentle stagger, capped so the whole grid has
        // settled well inside the 300 ms UI budget however many GPUs there are.
        cell.style.animationDelay = `${Math.round((i / total) * 240)}ms`;
      } else {
        cell.style.animation = "none";   // cluster grew mid-session: no replay
      }
      frag.appendChild(cell);
    }
    host.appendChild(frag);
  }

  // Only the free/used class changes between refreshes; the nodes persist, so
  // the colour transition is what the user sees rather than a full re-entry.
  let i = 0;
  for (const cell of host.children) {
    const isFree = i >= used;
    const cls = `gpu-cell ${isFree ? "gpu-cell-free" : "gpu-cell-used"}`;
    if (cell.className !== cls) {
      cell.className = cls;
      cell.title = isFree ? "GPU available" : "GPU allocated";
    }
    i++;
  }
}

function renderResourceWidget(cluster) {
  if (!cluster || !cluster.available) {
    if (els.resourceRing) els.resourceRing.style.setProperty("--resource-load", "0%");
    setText(els.resourceLoad, "--");
    setText(els.resourceFree, "-- free");
    setText(els.resourceTotal, "Waiting for GPU telemetry");
    setText(els.resourceUsed, "-- in use");
    setText(els.resourceHealth, "read only");
    setText(els.queuePressureTitle, "--");
    setText(els.queuePressureDetail, "GPU queue status");
    if (els.queuePressureFill) els.queuePressureFill.style.width = "0%";
    setText(els.queueGpuRunning, "--");
    setText(els.queueAllWaiting, "--");
    setText(els.queueWaitingUsers, "--");
    if (els.queueHeldChip) els.queueHeldChip.hidden = true;
    return;
  }

  const total = cluster.gpu_total || 0;
  const used = cluster.gpu_used || 0;
  const free = cluster.gpu_free ?? Math.max(0, total - used);
  const load = total > 0 ? Math.round((used / total) * 100) : 0;
  const queued = cluster.gpu_queued || 0;
  const running = cluster.gpu_running || 0;
  const pop = cluster.population || {};
  const allQueued = pop.all_jobs_queued ?? "--";
  const pressure = Math.min(100, Math.round((queued / Math.max(queued + free, 1)) * 100));
  const clusterName = state.activeCluster === "nscc" ? "NSCC Aspire 2" : "Vanda stdct";

  if (els.resourceRing) els.resourceRing.style.setProperty("--resource-load", `${load}%`);
  setText(els.resourceLoad, `${load}%`);
  setText(els.resourceFree, `${free} free`);
  setText(els.resourceTotal, `${total} total GPU slots on ${clusterName}`);
  setText(els.resourceUsed, `${used} in use`);
  setText(els.resourceHealth, load >= 85 ? "busy" : queued > 0 ? "watch" : "clear");
  setText(els.queuePressureTitle, queued ? `${queued} waiting` : "No wait");
  setText(els.queuePressureDetail, `${running} GPU jobs running`);
  if (els.queuePressureFill) els.queuePressureFill.style.width = `${pressure}%`;
  setText(els.queueGpuRunning, running);
  setText(els.queueAllWaiting, allQueued);
  setText(els.queueWaitingUsers, pop.gpu_queued_users ?? "n/a");
  const held = cluster.gpu_held || 0;
  if (els.queueHeldChip) {
    els.queueHeldChip.hidden = held === 0;
    if (held > 0) setText(els.queueHeld, held);
  }
}

function setSignalPill(el, status, tip) {
  if (!el) return;
  el.classList.remove("ok", "warn", "bad");
  el.classList.add(status);
  el.title = tip || "";
}

function renderSignalWidget(data, routeOk, routeWarn, tips = {}) {
  const clusterBlock = data[state.activeCluster] || data.vanda || {};
  const conn = clusterBlock.conn || {};
  const network = data.network || {};
  const wifi = network.wifi || {};
  const vpn = network.vpn || {};
  const scheduler = state.activeCluster === "nscc" ? "SLURM" : "PBS";
  const sshOk = conn.ssh === "ok" || conn.ssh === "demo";

  setText(els.signalTitle, sshOk ? "Route ready" : "Route degraded");
  setText(
    els.signalDetail,
    sshOk
      ? `${conn.hostname || conn.host || "cluster"} · ${scheduler}`
      : conn.error || "Check VPN, WiFi, or SSH alias",
  );
  setSignalPill(els.signalWifi, wifi.active ? "ok" : wifi.ip ? "warn" : "bad", tips.wifi);
  setSignalPill(els.signalRoute, routeOk ? "ok" : routeWarn ? "warn" : "bad", tips.route);
  if (els.signalRoute) {
    const route = vpn.route || "";
    els.signalRoute.textContent = (route === "campus" || route === "campus_only") ? "Campus" : "VPN";
  }
  setSignalPill(els.signalSsh, sshOk ? "ok" : "bad", tips.ssh);
  setSignalPill(els.signalScheduler, sshOk ? "ok" : "warn");
  if (els.signalScheduler) els.signalScheduler.textContent = scheduler;
  setText(els.cadenceTitle, fmtTime(data.captured_at));
  setText(els.cadenceDetail,
    STATIC_DEMO          ? "Static snapshot · not live"
    : state.serverOnline ? "Live every 10 seconds"
    :                      "Retrying local server");
}

function renderCluster(cluster) {
  if (!cluster || !cluster.available) {
    if (els.gpuLabel)  els.gpuLabel.textContent = "--";
    if (els.gpuDetail) els.gpuDetail.textContent = "Cluster info unavailable";
    if (els.gpuCells)  els.gpuCells.innerHTML = "";
    setText(els.clusterOnline, "--");
    setText(els.clusterOffline, "--");
    renderResourceWidget(cluster);
    return;
  }

  const total = cluster.gpu_total || 0;
  const used  = cluster.gpu_used  || 0;
  const free  = cluster.gpu_free  ?? (total - used);

  if (els.gpuLabel)  els.gpuLabel.textContent = `${free} / ${total}`;
  const clusterTag = state.activeCluster === "nscc" ? "A100 GPU cluster · NSCC Aspire 2" : "A40 GPU cluster · Vanda stdct";
  if (els.gpuDetail) els.gpuDetail.textContent = clusterTag;
  // The heading's GPU model was hardcoded "A40" in the HTML, so the NSCC view
  // (A100s) titled its grid with the wrong hardware. Keep it in step here.
  const gpuModel = document.getElementById("gpu-model");
  if (gpuModel) gpuModel.textContent = state.activeCluster === "nscc" ? "A100" : "A40";
  renderGpuCells(total, used);

  setText(els.clusterOnline,   cluster.gpu_nodes_online  ?? "--");
  setText(els.clusterOffline,  cluster.gpu_nodes_offline ?? "--");

  renderResourceWidget(cluster);
  renderUserSlots(cluster.user_slots  || null);
  renderBalance(cluster.user_balance  || null);
}

// ── User job-slot quota display ────────────────────────────────────────────

const SLOT_LABELS = {
  batch_gpu:       "batch_gpu",
  gpu:             "gpu",
  interactive_gpu: "inter_gpu",
};

function renderUserSlots(userSlots) {
  if (!els.userSlots) return;
  if (!userSlots) { els.userSlots.innerHTML = '<span class="slot-count">--</span>'; return; }

  els.userSlots.innerHTML = "";
  let totalMaxGpu = 0;

  for (const [qname, s] of Object.entries(userSlots)) {
    if (s.max_run == null && s.running === 0 && s.queued === 0) continue;

    const row = document.createElement("div");
    row.className = "slot-row";

    const label = document.createElement("span");
    label.className = "slot-name";
    label.textContent = SLOT_LABELS[qname] || qname;

    const pips = document.createElement("span");
    pips.className = "slot-pips";
    const total = s.max_run || Math.max(s.running + s.queued, 1);
    for (let i = 0; i < total; i++) {
      const pip = document.createElement("span");
      pip.className = "slot-pip" +
        (i < s.running                   ? " used"   :
         i < s.running + (s.queued || 0) ? " queued" : "");
      pips.appendChild(pip);
    }

    const count = document.createElement("span");
    const free = s.free ?? (s.max_run != null ? s.max_run - s.running : null);
    count.className = "slot-count" + (free === 0 ? " full" : "");
    count.textContent = s.max_run != null
      ? `${s.running}/${s.max_run}`
      : `${s.running} running`;

    // GPUs per job badge
    const gpuBadge = document.createElement("span");
    gpuBadge.className = "slot-gpu-badge";
    const maxG = s.max_ngpus || 2;
    gpuBadge.textContent = `×${maxG} GPU`;
    gpuBadge.title = `Max ${maxG} GPU per job`;

    row.append(label, pips, count, gpuBadge);
    els.userSlots.appendChild(row);

    if (s.max_run != null) totalMaxGpu += s.max_run * maxG;
  }

  // Summary: max simultaneous GPUs across all queues
  if (totalMaxGpu > 0) {
    const summary = document.createElement("p");
    summary.className = "slot-summary";
    summary.textContent = `Max ${totalMaxGpu} GPUs simultaneously`;
    els.userSlots.appendChild(summary);
  }

  if (!els.userSlots.children.length) {
    els.userSlots.innerHTML = '<span class="slot-count" style="color:var(--teal)">All slots free</span>';
  }
}

// ── GPU balance (NUS project quota) ────────────────────────────────────────

function renderBalance(bal) {
  if (!bal) {
    if (els.balanceBarRow) els.balanceBarRow.hidden = true;
    if (els.balanceLabel)  els.balanceLabel.textContent = "--";
    if (els.balanceDetail) els.balanceDetail.textContent = "NUS student free allocation";
    if (els.balanceHint)   els.balanceHint.hidden = true;
    return;
  }

  if (els.balanceHint) els.balanceHint.hidden = !bal.needs_login;

  if (!bal.available || bal.balance == null) {
    if (els.balanceBarRow) els.balanceBarRow.hidden = true;
    if (els.balanceLabel)  els.balanceLabel.textContent = bal.needs_login ? "unknown" : "--";
    if (els.balanceDetail) els.balanceDetail.textContent =
      bal.needs_login ? "Token expired — run setup_amgr_keychain.command" : "NUS student free allocation";
    return;
  }

  if (els.balanceBarRow) els.balanceBarRow.hidden = false;

  const remaining = bal.balance;
  const total     = bal.total || 1000;
  const used      = total - remaining;
  const pct       = Math.max(0, Math.min(100, Math.round((remaining / total) * 100)));

  if (els.balanceFill) {
    els.balanceFill.style.width = `${pct}%`;
    els.balanceFill.className   = "gpu-fill" +
      (pct <= 10 ? " danger" : pct <= 25 ? " warn" : "");
    els.balanceFill.setAttribute("aria-valuenow", pct);
  }
  if (els.balanceLabel)  els.balanceLabel.textContent = `${remaining.toFixed(0)}h (${pct}%)`;
  if (els.balanceDetail) els.balanceDetail.textContent =
    `${remaining.toFixed(1)}h left / ${total.toFixed(0)}h · ${used.toFixed(1)}h used`;
}

// ── Offline state ──────────────────────────────────────────────────────────

function renderOffline(err) {
  state.serverOnline = false;
  state.jobs = [];
  state.clusterData.vanda = null;
  state.clusterData.nscc  = null;

  els.mode.textContent = "offline";
  els.mode.className   = "pill bad";

  renderJobs([]);               // calls updateAttentionBanner which bails early (serverOnline=false)
  renderCluster({ available: false });
  renderUserSlots(null);
  renderBalance(null);
  renderSignalWidget({ network: {}, [state.activeCluster]: { conn: {} } }, false, false);

  // Show offline notice in the attention banner. A visitor on the static Pages
  // build has no backend to start, so don't tell them to run Python.
  els.attentionBanner.hidden = false;
  els.attentionMessage.textContent = STATIC_DEMO
    ? `Demo data failed to load (${err.message})`
    : `Server offline — run: python3 backend/server.py  (${err.message})`;
}

// ── Connection rendering ───────────────────────────────────────────────────

/**
 * renderConnection(data) — data is the full merged API payload:
 * { captured_at, network, vanda:{mode,conn,…}, nscc:{mode,conn,…} }
 *
 * The SSH card reflects the *active* cluster's connection status.
 */
function renderConnection(data) {
  const network  = data.network || {};
  const wifi     = network.wifi  || {};
  const vpn      = network.vpn   || {};
  // conn = active cluster's connection struct
  const clusterBlock = data[state.activeCluster] || data.vanda || {};
  const conn     = clusterBlock.conn || {};
  const clusterMode = clusterBlock.mode || "live";
  const preview  = clusterMode === "preview";

  els.mode.textContent = preview
    ? "preview"
    : clusterMode === "demo" ? "demo mode" : "live mode";
  els.mode.className = `pill ${preview ? "neutral" : "ok"}`;

  const wifiTip = `${wifi.active ? "Connected" : "Not active"} · ${wifi.interface || "interface"} ${wifi.ip || "no IP"}${wifi.ssid ? ` / ${wifi.ssid}` : ""}`;

  const route        = vpn.route  || "";
  const routeLabel   = vpn.route_label || "";
  const vpnConnected = vpn.inferred === "connected";
  const vpnPossible  = vpn.inferred === "possible";
  const nusVpnName   = vpn.nus_vpn_name || (vpn.cisco_vpn && vpn.cisco_vpn.server);
  const ciscoProvider = (vpn.cisco_vpn && vpn.cisco_vpn.provider) || "Cisco";

  const routeOk   = ["vpn", "campus", "direct"].includes(route) || vpnConnected;
  const routeWarn = !routeOk && (["vpn_only", "campus_only", "adapter"].includes(route) || vpnPossible);

  // Tooltip text varies by connection path (same branches the old VPN card used)
  let routeTip;
  if (route === "vpn") {
    routeTip = `NUS VPN · ${ciscoProvider} · ${nusVpnName || "vpn.nus.edu.sg"}`;
  } else if (route === "campus") {
    routeTip = `Campus WiFi · ${wifi.ssid || "NUS"} · direct, no VPN needed`;
  } else if (route === "direct") {
    routeTip = `Vanda reachable · ${routeLabel || "Direct connection"}`;
  } else if (route === "vpn_only") {
    routeTip = `NUS VPN (SSH failed) · ${nusVpnName || "VPN active"}`;
  } else if (route === "campus_only") {
    routeTip = `Campus (SSH failed) · ${wifi.ssid ? `${wifi.ssid} · check SSH alias` : "NUS network"}`;
  } else if (vpnPossible) {
    routeTip = `VPN adapter seen · utun: ${(vpn.utun_interfaces || []).join(", ") || "none"}`;
  } else {
    routeTip = "Not reachable · NUS VPN or campus WiFi required";
  }

  const sshOk = conn.ssh === "ok" || conn.ssh === "demo";
  const sshTip = `${sshOk ? (conn.ssh === "demo" ? "Demo" : "Connected") : "Failed"} · ${
    conn.error || `${conn.host || conn.hostname || "cluster"} ${conn.remote_user || ""}`.trim()
  }`;

  // fmtTime() shows only HH:MM:SS, which would read like "just now" on a frozen
  // snapshot. Surface the actual date in the demo banner so nobody mistakes the
  // static build for live cluster state.
  if (STATIC_DEMO && els.demoCapturedAt) {
    els.demoCapturedAt.textContent = (data.captured_at || "").slice(0, 10);
  }

  renderSignalWidget(data, routeOk, routeWarn, { wifi: wifiTip, route: routeTip, ssh: sshTip });
}

// ── Attention banner (job health alerts) ───────────────────────────────────

function updateAttentionBanner(jobs) {
  // When offline, renderOffline() owns the banner — don't touch it
  if (!state.serverOnline) return;

  const attn = jobs.filter((j) => (j.stage || {}).health === "attention");
  if (attn.length) {
    const names = attn.map((j) => j.name || j.short_id || j.id).join(", ");
    els.attentionMessage.textContent =
      `${attn.length} job${attn.length > 1 ? "s" : ""} need${attn.length === 1 ? "s" : ""} attention: ${names}`;
    els.attentionBanner.hidden = false;
  } else {
    els.attentionBanner.hidden = true;
  }
}

// ── Filter chips ───────────────────────────────────────────────────────────

function updateChipCounts(jobs) {
  const counts = { all: jobs.length, running: 0, queued: 0, completed: 0 };
  for (const job of jobs) {
    if (job.state_label === "running")   counts.running++;
    if (job.state_label === "queued")    counts.queued++;
    if (job.state_label === "completed" || job.state_label === "finished") counts.completed++;
  }
  if (state.filterState !== "all" && (counts[state.filterState] || 0) === 0) {
    state.filterState = "all";
  }
  els.filterBar.querySelectorAll(".chip").forEach((chip) => {
    const f = chip.dataset.filter;
    const countEl = chip.querySelector(".chip-count");
    if (countEl) countEl.textContent = counts[f] ?? 0;
    chip.disabled = f !== "all" && (counts[f] || 0) === 0;
    chip.classList.toggle("active", f === state.filterState);
  });
}

function activateChip(filterValue) {
  state.filterState = filterValue;
  els.filterBar.querySelectorAll(".chip").forEach((chip) => {
    chip.classList.toggle("active", chip.dataset.filter === filterValue);
  });
}

function getFilteredJobs() {
  if (state.filterState === "all") return state.jobs;
  return state.jobs.filter((job) => {
    if (state.filterState === "running")   return job.state_label === "running";
    if (state.filterState === "queued")    return job.state_label === "queued";
    if (state.filterState === "completed") return job.state_label === "completed" || job.state_label === "finished";
    return true;
  });
}

function renderTaskDock(jobs) {
  if (!els.dockTrack) return;
  els.dockTrack.innerHTML = "";
  setText(els.dockCount, `${jobs.length} active`);

  if (!jobs.length) {
    const empty = document.createElement("div");
    empty.className = "dock-empty";
    empty.textContent = state.serverOnline ? "Queue clear" : "Waiting for live connection";
    els.dockTrack.appendChild(empty);
    return;
  }

  for (const job of jobs.slice(0, 8)) {
    const shortId = job.short_id || job.id;
    const stage = job.stage || {};
    const progress = pctForJob(job);
    const item = document.createElement("button");
    item.type = "button";
    item.className = `dock-item ${job.state_label || "unknown"}` +
      (shortId === state.selectedJobId ? " active" : "");
    item.title = `${job.name || "PBS job"} · ${stage.label || job.state_label || "unknown"}`;
    item.addEventListener("click", () => {
      state.selectedJobId = shortId;
      state.filterState = "all";
      renderJobs(state.jobs);
    });

    const led = document.createElement("span");
    led.className = "dock-led";
    const copy = document.createElement("span");
    copy.className = "dock-copy";
    const id = document.createElement("strong");
    id.textContent = shortId;
    const label = document.createElement("span");
    label.textContent = job.name || stage.label || "PBS job";
    copy.append(id, label);
    const bar = document.createElement("span");
    bar.className = "dock-progress";
    const fill = document.createElement("span");
    fill.style.width = `${progress}%`;
    bar.appendChild(fill);
    item.append(led, copy, bar);
    els.dockTrack.appendChild(item);
  }
}

// ── Jobs table ─────────────────────────────────────────────────────────────

function renderJobs(allJobs) {
  renderTaskDock(allJobs);
  updateChipCounts(allJobs);
  updateAttentionBanner(allJobs);

  const jobs = getFilteredJobs();
  els.jobsBody.innerHTML = "";
  const hasJobs = Boolean(jobs.length);
  els.emptyState.hidden = hasJobs;
  document.querySelector(".table-wrap").hidden = !hasJobs;

  if (!hasJobs) {
    if (!state.serverOnline) {
      els.jobNote.textContent = "Server not connected";
      els.emptyState.querySelector("h3").textContent = "Server Not Running";
      els.emptyState.querySelector("p").textContent =
        `run: python3 backend/server.py  (port ${API_PORT})`;
    } else if (state.filterState !== "all") {
      els.jobNote.textContent = `No ${state.filterState} jobs`;
      els.emptyState.querySelector("h3").textContent = "No Jobs Match Filter";
      els.emptyState.querySelector("p").textContent = "Try selecting a different filter.";
    } else {
      // Name the scheduler the active cluster actually runs — NSCC is SLURM.
      const sched = state.activeCluster === "nscc" ? "SLURM" : "PBS";
      els.jobNote.textContent = `No active ${sched} jobs found`;
      els.emptyState.querySelector("h3").textContent = `No Active ${sched} Jobs`;
      els.emptyState.querySelector("p").textContent =
        `No running or queued jobs returned by ${sched}.`;
    }
    renderDetail(null);
    return;
  }

  els.jobNote.textContent = state.filterState !== "all"
    ? `${jobs.length} of ${allJobs.length} job${allJobs.length === 1 ? "" : "s"}`
    : `${allJobs.length} active job${allJobs.length === 1 ? "" : "s"}`;

  if (!state.selectedJobId || !jobs.find((j) => (j.short_id || j.id) === state.selectedJobId)) {
    state.selectedJobId = jobs[0].short_id || jobs[0].id;
  }

  for (const job of jobs) {
    const shortId = job.short_id || job.id;
    const tr = document.createElement("tr");
    tr.className = shortId === state.selectedJobId ? "selected" : "";
    tr.addEventListener("click", () => {
      state.selectedJobId = shortId;
      renderJobs(state.jobs);
      renderDetail(job);
    });

    const stage = job.stage || {};
    const stateLabel = job.state_label === "completed" || job.state_label === "finished" ? "completed"
      : job.state_label || "unknown";
    tr.innerHTML = `
      <td><div class="job-id"></div><div class="subtext"></div></td>
      <td><div></div><div class="subtext"></div></td>
      <td><span class="state"></span></td>
      <td><div></div><div class="subtext"></div></td>
      <td><div></div><div class="subtext"></div></td>
      <td><div class="progress"><span></span></div></td>
    `;
    const cells = tr.querySelectorAll("td");
    cells[0].querySelector(".job-id").textContent = shortId;
    cells[0].querySelector(".subtext").textContent = job.name || "--";
    cells[1].children[0].textContent = (job.profile && job.profile.project) || "—";
    cells[1].querySelector(".subtext").textContent = (job.profile && job.profile.kind) || "PBS job";
    const statePill = cells[2].querySelector(".state");
    statePill.classList.add(stateLabel);
    statePill.textContent = stateLabel;
    cells[3].children[0].textContent = stage.label || "--";
    cells[3].querySelector(".subtext").textContent = Object.entries(job.variables || {})
      .slice(0, 3).map(([k, v]) => `${k}=${v}`).join(" ");
    cells[4].children[0].textContent = fmtDuration(job.elapsed_seconds);
    const remaining = job.remaining_seconds ??
      ((job.walltime_seconds || 0) > 0 ? Math.max(0, (job.walltime_seconds || 0) - (job.elapsed_seconds || 0)) : null);
    cells[4].querySelector(".subtext").textContent = remaining != null
      ? `${fmtDuration(remaining)} left`
      : `wall ${fmtDuration(job.walltime_seconds)}`;
    const _wall    = job.walltime_seconds || 0;
    const _elapsed = job.elapsed_seconds  || 0;
    const progress = pctForJob(job);
    const progressBar = cells[5].querySelector(".progress");
    progressBar.setAttribute("aria-label", `${progress}%`);
    progressBar.querySelector("span").style.width = `${progress}%`;
    // Visible percentage label inside the progress cell
    let pctEl = cells[5].querySelector(".progress-pct");
    if (!pctEl) {
      pctEl = document.createElement("span");
      pctEl.className = "progress-pct";
      cells[5].appendChild(pctEl);
    }
    pctEl.textContent = `${progress}%`;
    progressBar.title = _wall > 0
      ? `${fmtDuration(_elapsed)} / ${fmtDuration(_wall)} (${progress}%)`
      : `${stage.label || stateLabel}`;
    els.jobsBody.appendChild(tr);
  }

  const selected = jobs.find((j) => (j.short_id || j.id) === state.selectedJobId) || jobs[0];
  renderDetail(selected);
}

// ── Detail panel ───────────────────────────────────────────────────────────

function renderDetail(job) {
  els.detailMeta.innerHTML  = "";
  els.detailFiles.innerHTML = "";
  if (!job) {
    els.detailTitle.textContent = "No job selected";
    els.detailMeta.innerHTML =
      "<dt>Status</dt><dd>Queue clear</dd><dt>Selection</dt><dd>Waiting for an active PBS job</dd>";
    els.detailFiles.innerHTML = "<li>No output files selected.</li>";
    els.detailLog.innerHTML   = '<span class="log-tag">Select a job to inspect its PBS log tail.</span>';
    els.detailHistory.innerHTML = '<p class="history-empty">Select a job to view its history.</p>';
    if (els.detailTimeBar) els.detailTimeBar.hidden = true;
    state.lastLogText = "";
    return;
  }

  const stage    = job.stage || {};
  const wall     = job.walltime_seconds  || 0;
  const elapsed  = job.elapsed_seconds   || 0;
  const remaining = job.remaining_seconds ?? (wall ? Math.max(0, wall - elapsed) : null);
  const isCompleted = job.state_label === "completed" || job.state_label === "finished";
  const timePct  = isCompleted ? 100 : (wall > 0 ? Math.round((elapsed / wall) * 100) : 0);

  els.detailTitle.textContent = `${job.short_id || job.id} / ${job.name || "PBS job"}`;

  // Time progress bar
  if (els.detailTimeBar && isCompleted) {
    els.detailTimeBar.hidden = false;
    els.dtFill.style.width  = "100%";
    els.dtFill.className    = "dt-fill completed";
    els.dtFill.setAttribute("aria-valuenow", 100);
    els.dtElapsed.textContent   = `${fmtDuration(elapsed)} elapsed · Completed ✓`;
    els.dtRemaining.textContent = "";
  } else if (els.detailTimeBar && wall > 0) {
    els.detailTimeBar.hidden = false;
    els.dtFill.style.width  = `${timePct}%`;
    els.dtFill.className    = "dt-fill" + (timePct >= 90 ? " danger" : timePct >= 75 ? " warn" : "");
    els.dtFill.setAttribute("aria-valuenow", timePct);
    els.dtElapsed.textContent   = `${fmtDuration(elapsed)} elapsed (${timePct}%)`;
    els.dtRemaining.textContent = remaining != null ? `${fmtDuration(remaining)} remaining` : "";
  } else if (els.detailTimeBar) {
    els.detailTimeBar.hidden = true;
  }

  const rows = [
    ["Project",   `${(job.profile && job.profile.project) || "—"} / ${(job.profile && job.profile.kind) || "PBS job"}`],
    ["State",     `${job.state_label || job.state || "--"} / ${stage.label || "--"}`],
    ["Health",    stage.health || "ok"],
    ["Elapsed",   wall
      ? `${fmtDuration(elapsed)} / ${fmtDuration(wall)}${remaining != null ? `  (${fmtDuration(remaining)} left)` : ""}`
      : fmtDuration(elapsed)],
    ["Output",    job.output_path || "--"],
    ["Variables", Object.entries(job.variables || {}).map(([k, v]) => `${k}=${v}`).join(", ") || "--"],
  ];
  for (const [key, value] of rows) {
    const dt = document.createElement("dt"); dt.textContent = key;
    const dd = document.createElement("dd"); dd.textContent = value;
    els.detailMeta.append(dt, dd);
  }

  for (const file of job.files || []) {
    const li = document.createElement("li");
    li.className = file.exists ? "exists" : "";
    li.textContent = `${file.exists ? "present" : "missing"} / ${file.path} ${fmtBytes(file.size)}`;
    els.detailFiles.appendChild(li);
  }
  if (!(job.files || []).length) {
    const li = document.createElement("li");
    li.textContent = "No known output files detected yet.";
    els.detailFiles.appendChild(li);
  }

  state.lastLogText    = job.log_tail || "";
  els.detailLog.innerHTML = highlightLog(job.log_tail);
  loadHistory(job.short_id || job.id);
}

// ── History timeline ───────────────────────────────────────────────────────

async function loadHistory(jobId) {
  historyJobId = jobId;
  if (STATIC_DEMO) {
    // Baked timeline — renderHistory([]) already prints "No snapshots recorded yet."
    const byCluster = demoHistory[state.activeCluster] || {};
    renderHistory(byCluster[jobId] || []);
    return;
  }
  els.detailHistory.innerHTML = '<p class="history-empty">Loading…</p>';
  try {
    const clusterParam = `?cluster=${encodeURIComponent(state.activeCluster)}`;
    const resp = await fetch(apiUrl(`/api/jobs/${encodeURIComponent(jobId)}${clusterParam}`), { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    if (historyJobId !== jobId) return;
    const data = await resp.json();
    renderHistory(data.history || []);
  } catch (err) {
    if (historyJobId === jobId) {
      els.detailHistory.innerHTML =
        `<p class="history-empty">History unavailable: ${escapeHtml(err.message)}</p>`;
    }
  }
}

function renderHistory(history) {
  if (!history.length) {
    els.detailHistory.innerHTML = '<p class="history-empty">No snapshots recorded yet.</p>';
    return;
  }
  const deduped = [];
  for (const snap of history) {
    const key = `${snap.state}|${snap.stage}`;
    if (!deduped.length || deduped[deduped.length - 1]._key !== key) {
      deduped.push({ ...snap, _key: key });
    }
  }
  deduped.reverse();

  els.detailHistory.innerHTML = "";
  for (const snap of deduped) {
    const div   = document.createElement("div");
    div.className = `history-item ${snap.state || ""}`;
    const dot   = document.createElement("span"); dot.className = "history-dot";
    const time  = document.createElement("span"); time.className = "history-time";
    time.textContent = fmtTime(snap.captured_at);
    const stage = document.createElement("span"); stage.className = "history-stage";
    stage.textContent = snap.stage || snap.state || "--";
    if (snap.health === "attention") {
      const warn = document.createElement("span"); warn.className = "history-warn";
      warn.textContent = " ⚠";
      stage.appendChild(warn);
    }
    div.append(dot, time, stage);
    els.detailHistory.appendChild(div);
  }
}

// ── Copy log ───────────────────────────────────────────────────────────────

async function copyLog() {
  const text = state.lastLogText;
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    const orig = els.copyLogBtn.textContent;
    els.copyLogBtn.textContent = "✓ Copied";
    setTimeout(() => { els.copyLogBtn.textContent = orig; }, 1500);
  } catch {
    const range = document.createRange();
    range.selectNodeContents(els.detailLog);
    window.getSelection().removeAllRanges();
    window.getSelection().addRange(range);
  }
}

// ── Data loading ───────────────────────────────────────────────────────────

/** Load the baked snapshot that GitHub Pages serves. Same shape as /api/status. */
async function loadDemoStatus() {
  const response = await fetch(DEMO_URL);
  if (!response.ok) throw new Error(`demo.json HTTP ${response.status}`);
  const payload = await response.json();
  demoHistory = (payload._demo && payload._demo.history) || {};
  return payload;
}

async function loadStatus() {
  if (STATIC_DEMO) return loadDemoStatus();
  const response = await fetch(apiUrl("/api/status"), { cache: "no-store" });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

// ── Main refresh loop ──────────────────────────────────────────────────────

function scheduleNextRefresh() {
  if (refreshTimer) clearTimeout(refreshTimer);
  if (STATIC_DEMO) {
    // Frozen snapshot — nothing to poll. Park the countdown instead of ticking.
    if (countdownTimer) clearInterval(countdownTimer);
    const fillEl = els.countdown.querySelector(".countdown-fill");
    const numEl  = els.countdown.querySelector(".countdown-num");
    fillEl.style.width = "100%";
    fillEl.className   = "countdown-fill";
    numEl.textContent  = "static";
    numEl.title        = "Static snapshot — polling disabled";
    return;
  }
  const interval = state.serverOnline ? POLL_INTERVAL : POLL_RETRY;
  startCountdown(interval);
  refreshTimer = setTimeout(refresh, interval);
}

/** Render the currently-active cluster's panel (jobs + cluster bar). */
function renderActiveCluster() {
  const d = state.clusterData[state.activeCluster];
  if (!d) return;
  state.jobs = d.jobs || [];
  renderCluster(d.cluster || {});
  renderJobs(state.jobs);
}

async function refresh() {
  if (refreshTimer) { clearTimeout(refreshTimer); refreshTimer = null; }
  els.refreshButton.disabled = true;
  try {
    const data = await loadStatus();
    state.serverOnline = true;

    // Store per-cluster data for tab switching
    state.clusterData.vanda = data.vanda || null;
    state.clusterData.nscc  = data.nscc  || null;

    // Update tab badges (total active jobs per cluster)
    const vTotal = ((data.vanda || {}).summary || {});
    const nTotal = ((data.nscc  || {}).summary || {});
    document.getElementById("tab-vanda-count").textContent =
      (vTotal.running || 0) + (vTotal.queued || 0);
    document.getElementById("tab-nscc-count").textContent =
      (nTotal.running || 0) + (nTotal.queued || 0);

    renderConnection(data);
    renderActiveCluster();
  } catch (err) {
    renderOffline(err);
  } finally {
    els.refreshButton.disabled = false;
    scheduleNextRefresh();
  }
}

// ── Init ───────────────────────────────────────────────────────────────────

initTheme();

if (STATIC_DEMO) {
  document.body.classList.add("is-demo");
  if (els.demoBanner) els.demoBanner.hidden = false;
  document.title += " (demo)";
}

// ── Cluster tab switching ─────────────────────────────────────────────────────
document.querySelectorAll(".cluster-tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    if (btn.dataset.cluster === state.activeCluster) return;
    state.activeCluster = btn.dataset.cluster;
    state.selectedJobId = null;   // reset selection when switching cluster

    // ── Theme: switch CSS variable cascade + page identity ─────────────────
    document.documentElement.setAttribute("data-cluster", state.activeCluster);

    const CLUSTER_META = {
      vanda: {
        title:    "NUS Vanda Monitor",
        subtitle: "stdct-login-01 / PBS",
        docTitle: "Vanda — HPC Job Monitor",
      },
      nscc: {
        title:    "NSCC Aspire 2 Monitor",
        subtitle: "aspire2.nscc.sg / SLURM",
        docTitle: "NSCC — HPC Job Monitor",
      },
    };
    const meta = CLUSTER_META[state.activeCluster] || CLUSTER_META.vanda;
    const pageTitle    = document.getElementById("page-title");
    const pageSubtitle = document.getElementById("page-subtitle");
    if (pageTitle)    pageTitle.textContent    = meta.title;
    if (pageSubtitle) pageSubtitle.textContent = meta.subtitle;
    document.title = meta.docTitle;

    // Update tab UI
    document.querySelectorAll(".cluster-tab").forEach((b) => {
      b.classList.toggle("active", b === btn);
      b.setAttribute("aria-selected", String(b === btn));
    });

    // Update scheduler pill unconditionally — even offline (renderConnection's
    // write below only runs when cached data exists for the newly active
    // cluster, which isn't guaranteed here).
    if (els.signalScheduler) {
      els.signalScheduler.textContent = state.activeCluster === "nscc" ? "SLURM" : "PBS";
    }

    // Re-render using cached data (no network round-trip)
    if (state.clusterData[state.activeCluster]) {
      // Rebuild a minimal proxy so renderConnection has what it needs
      renderConnection({
        captured_at: state.clusterData.vanda?.captured_at,
        network: state.clusterData.vanda?.network || {},
        vanda: state.clusterData.vanda,
        nscc:  state.clusterData.nscc,
      });
      renderActiveCluster();
    }
  });
});

els.themeToggle.addEventListener("click", toggleTheme);

els.refreshButton.addEventListener("click", () => {
  if (refreshTimer) { clearTimeout(refreshTimer); refreshTimer = null; }
  refresh();
});

els.filterBar.addEventListener("click", (e) => {
  const chip = e.target.closest(".chip");
  if (!chip || chip.disabled) return;
  activateChip(chip.dataset.filter);
  renderJobs(state.jobs);
});

els.copyLogBtn.addEventListener("click", copyLog);

// Keyboard shortcut: press 'r' to refresh
document.addEventListener("keydown", (e) => {
  if (e.key === "r" && !e.ctrlKey && !e.metaKey && !e.altKey) {
    const tag = (document.activeElement || {}).tagName;
    if (!["INPUT", "TEXTAREA", "SELECT"].includes(tag)) {
      e.preventDefault();
      if (refreshTimer) { clearTimeout(refreshTimer); refreshTimer = null; }
      refresh();
    }
  }
});

refresh();
