/**
 * Home Climate — sidebar panel (custom element).
 * Properties set by HA: hass, narrow, panel
 */
// Storage can be BLOCKED where the panel runs (sandboxed panel iframe):
// a localStorage throw must never stop the panel from mounting.
function _lsGet(key) {
  try {
    return globalThis.localStorage?.getItem(key) ?? "";
  } catch (_e) {
    return "";
  }
}

function _lsSet(key, val) {
  try {
    globalThis.localStorage?.setItem(key, String(val));
  } catch (_e) { /* unavailable — the hub choice just won't persist */ }
}

class HomeClimatePanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._narrow = false;
    this._status = null;
    this._tab = "rooms";
    // The hub the panel is viewing (multi-hub houses: demo + real).
    // Every command carries it so acting lands on the displayed hub.
    this._hub = String(_lsGet("hcc_hub") || "");
    this._hubMenuOpen = false;
    this._expandedZones = new Set(); // slim-by-default room cards
    this._loading = true;
    this._error = null;
    this._notice = null;
    this._addingRoom = false;
    this._editingZone = null;
    this._schedulingZone = null;
    this._scheduleDraft = [];
    this._busy = {};
    this._poll = null;
    this._otaFast = null;
    this._curveData = null;
    this._curveAt = 0;
    this._drafts = {};
    this._showDebug = false;   // secret Debug tab: toggled from Settings
    this._debugData = null;
  }

  set hass(hass) {
    const first = this._hass == null;
    this._hass = hass;
    if (first) {
      this._wireOnce();
      if (!this._fitRO && typeof ResizeObserver !== "undefined") {
        this._fitRO = new ResizeObserver(() => this._fitScale());
        this._fitRO.observe(this);
      }
      this._render();
      this._refresh();
      // the poll is now a slow safety net — entity changes arrive via the
      // hass stream and refresh within ~300ms (see _pushCheck)
      this._poll = setInterval(() => this._refresh(), 30000);
      this._otaFast = setInterval(() => {
        const active = (this._status?.devices || []).some((d) =>
          HomeClimatePanel.OTA_ACTIVE.has(d.ota_state)
        );
        if (active || this._tab === "system") this._refresh();
      }, 2000);
      return;
    }
    // push: a watched entity changed in the hass stream → instant refresh
    // a reconnect re-fires set hass — retry a pending connection-lost
    // state right away instead of waiting for the retry timer
    if (this._error && this._error.startsWith("Connection lost")) {
      this._handleConnLost();
      return;
    }
    if (this._status && this._pushCheck(hass)) {
      if (this._pushTimer) clearTimeout(this._pushTimer);
      this._pushTimer = setTimeout(() => {
        this._pushTimer = null;
        this._refresh();
      }, 300);
    }
  }

  /** HA's websocket rejects in-flight commands with code 3 when the
     socket to Home Assistant dropped (HA restart, network blip, sleeping
     tab). The rejection arrives as the raw result wrapper, too —
     {"type":"result","success":false,"error":{"code":3,...}}. */
  static _isConnLost(err) {
    const e = err && err.error ? err.error : err;
    if (!e) return false;
    return e.code === 3 ||
      /connection lost/i.test(String(e.message || ""));
  }

  /** Connection-lost is transient: HA reconnects on its own — surface a
      friendly state, keep the last good data on screen, and retry. */
  _setError(err) {
    if (HomeClimatePanel._isConnLost(err)) {
      this._lastErrConnLost = true;
      this._error = "Connection lost — reconnecting…";
      this._showError(this._error);
      // The 2 s retry normally recovers on its own. When the link stays
      // down past the grace window (a stuck socket the frontend never
      // re-fires), the page reloads itself — the same fix a manual
      // refresh does, automated. Reset on every successful refresh.
      if (!this._connLostSince) this._connLostSince = Date.now();
      if (Date.now() - this._connLostSince > 20000) {
        try { window.location.reload(); } catch (_e) { /* never brick */ }
        return;
      }
      if (!this._reconnTimer) {
        this._reconnTimer = setTimeout(() => {
          this._reconnTimer = null;
          this._refresh();
        }, 2000);
      }
      return;
    }
    this._lastErrConnLost = false;
    this._error = HomeClimatePanel._errText(err);
    this._showError(this._error);
  }

  /** Normalise anything a websocket rejection can throw into a string —
      plain objects must never reach the UI as "[object Object]". */
  static _errText(err) {
    if (err == null) return "unknown error";
    if (typeof err === "string") return err;
    if (err.message) return String(err.message);
    if (err.code) return String(err.code);
    try { return JSON.stringify(err).slice(0, 200); } catch (e) { return String(err); }
  }

  /* ── PC proportional fit ─────────────────────────────────────────
     The approved design lives at ~1036px of content width. On a smaller
     PC window the app must keep EXACTLY those proportions — scale the
     whole layout down uniformly instead of reflowing it. Reflow is only
     for real phones (< 420px of content). */
  static FIT_ANCHOR = 1036;
  _fitScale() {
    const wrap = this.shadowRoot && this.shadowRoot.querySelector(".wrap");
    if (!wrap) return;
    const w = this.clientWidth || 0;
    if (w >= HomeClimatePanel.FIT_ANCHOR || w < 420) {
      if (wrap.style.zoom || wrap.style.width) { wrap.style.zoom = ""; wrap.style.width = ""; }
      return;
    }
    const z = w / HomeClimatePanel.FIT_ANCHOR;
    wrap.style.zoom = z.toFixed(4);
    wrap.style.width = Math.round(w / z) + "px";
  }

  /* ── One-time delegated event wiring ──────────────────────────────
     All listeners live on the shadow ROOT, so they survive every
     innerHTML swap (polls, tab switches). No re-binding ever. */
  _wireOnce() {
    const root = this.shadowRoot;

    root.addEventListener("change", (ev) => {
      // Room system selector: swap the radiator/floor field blocks live
      // (<select> widgets emit change, never click).
      const ss = ev.target;
      if (ss && ss.id && /-(system)$/.test(ss.id)) {
        const isFloor = ss.value === "floor";
        const pfx = ss.id.startsWith("nr-") ? "nr" : "er";
        const rad = this.shadowRoot.getElementById(pfx + "-radiator-block");
        const flr = this.shadowRoot.getElementById(pfx + "-floor-block");
        const r2 = this.shadowRoot;
        if (rad) rad.style.display = isFloor ? "none" : "";
        if (flr) flr.style.display = isFloor ? "" : "none";
      }
    });
    // Interactive Energy curves: crosshair + glowing point + tooltip
    // (day · value · unit) following the cursor.
    root.addEventListener("mousemove", (ev) => {
      const chart = ev.target.closest ? ev.target.closest(".e-chart") : null;
      if (this._hoverChart && this._hoverChart !== chart) {
        const h = this._hoverChart;
        h.querySelectorAll(".e-x, .e-hdot, .e-tip").forEach((el) => el.style.display = "none");
        this._hoverChart = null;
      }
      if (!chart) return;
      this._hoverChart = chart;
      const svg = chart.querySelector("svg");
      const rect = svg.getBoundingClientRect();
      const days = JSON.parse(chart.dataset.days || "[]");
      const vals = JSON.parse(chart.dataset.vals || "[]");
      if (!days.length || !vals.length) return;
      const i = Math.max(0, Math.min(days.length - 1,
        Math.round(((ev.clientX - rect.left) / rect.width) * (days.length - 1))));
      const H = Number((svg.getAttribute("viewBox") || "0 0 1000 110").split(" ")[3]) || 110;
      const y1 = Math.max(...vals) * 1.18 || 1;
      const px = 4 + (i / Math.max(1, days.length - 1)) * (1000 - 8);
      const py = H - 6 - (vals[i] / y1) * (H - 16 - 6);
      const line = chart.querySelector(".e-x");
      line.setAttribute("x1", px); line.setAttribute("x2", px);
      line.style.display = "block";
      const dot = chart.querySelector(".e-hdot");
      dot.setAttribute("cx", px); dot.setAttribute("cy", py);
      dot.style.display = "block";
      const tip = chart.querySelector(".e-tip");
      tip.textContent = `${days[i]} · ${vals[i]} ${chart.dataset.unit || ""}`;
      tip.style.display = "block";
      const crect = chart.getBoundingClientRect();
      const lx = Math.min(Math.max(ev.clientX - crect.left, 60), crect.width - 60);
      tip.style.left = lx + "px";
      tip.style.top = Math.max(4, (ev.clientY - crect.top) - 34) + "px";
    });
    root.addEventListener("click", (ev) => {
      const t = ev.target;
      if (this._hubMenuOpen && !t.closest(".hubwrap")) {
        this._hubMenuOpen = false;
        this._render();
      }
      // Advanced/ceiling folds: toggle SYNCHRONOUSLY on the summary click
      // and remember the state at once — the native async toggle could
      // otherwise fire after a re-render swapped the fold out
      const sm = t.closest ? t.closest("summary") : null;
      if (sm && sm.parentElement && sm.parentElement.matches("details.e-fold")) {
        const d = sm.parentElement;
        ev.preventDefault(); // the native async toggle would undo ours
        d.open = !d.open;
        this._foldStates = this._foldStates || {};
        this._foldStates[sm.textContent.trim().slice(0, 40)] = d.open;
        return;
      }
      // Settings switches are controls, never navigation. Stop the click at
      // the panel root so HA or another delegated handler cannot interpret it
      // as a dashboard navigation gesture.
      // Slim room cards: clicking the row expands it to the full card;
      // clicking the name block of a full card collapses it again.
      const collapser = t.closest("[data-zone-collapse]");
      if (collapser) {
        const key = collapser.getAttribute("data-zone-collapse");
        this._expandedZones.delete(key);
        this._render();
        return;
      }
      const slim = t.closest("[data-zone-expand]");
      if (slim && !t.closest("button, input, select, .zc2-tgtchip, .zc2-adj")) {
        this._expandedZones.add(slim.getAttribute("data-zone-expand"));
        this._render();
        return;
      }
      // (the floor-plan click-through was retired with the fold)
      // ONLY the tab buttons may switch tabs: the page wrapper itself
      // carries data-tab (per-tab font scoping), so a bare [data-tab]
      // closest() matched EVERY click on the page and re-rendered the
      // whole panel on each press
      // Settings master gates: the segmented pills drive options directly
      const gate = t.closest("[data-sopt-gate]");
      if (gate) {
        this._setOptions({
          [gate.getAttribute("data-sopt-gate")]:
            gate.getAttribute("data-gate-val") === "true",
        });
        return;
      }
      const fsg = t.closest("[data-fs-gate]");
      if (fsg) {
        const en = this.shadowRoot.getElementById("hcc-fs-en");
        if (en) en.checked = fsg.getAttribute("data-fs-gate") === "1";
        fsg.parentElement.querySelectorAll("button").forEach((b) =>
          b.classList.toggle("a", b === fsg));
        const card = fsg.closest(".card");
        if (card) card.querySelectorAll(".apply").forEach((b) => b.classList.add("pending"));
        return;
      }
      const tab = t.closest("button[data-tab]");
      if (tab) {
        this._tab = tab.getAttribute("data-tab");
        if (this._tab !== "settings") this._soptMsg = null;
        if (this._tab === "stats") this._fetchStats();
        if (this._tab === "debug") this._fetchDebugLog();
        this._render();
        return;
      }
      const sysSel = t.closest && t.closest(`select[id$="-system"]`);
      if (sysSel) {
        // Room system chooser: the dialog adapts to the choice.
        const pfx = sysSel.id.startsWith("nr-") ? "nr" : "er";
        this._adaptRoomForm(pfx);
        return;
      }
      const ctlSel = t.closest && t.closest(`select[id$="-control"]`);
      if (ctlSel) {
        // Heater control chooser: smart/valve show the TRV fields, manual hides them.
        const pfx = ctlSel.id.startsWith("nr-") ? "nr" : "er";
        this._adaptRoomForm(pfx);
        return;
      }
      if (t.closest('[data-action="holiday-open"]')) {
        this._holidayModal = true;
        this._render();
        return;
      }
      if (t.closest('[data-action="holiday-cancel"]')
          || (t.classList && t.classList.contains("modal-back") && this._holidayModal)) {
        this._holidayModal = false;
        this._holUntilDraft = null;
        this._render();
        return;
      }
      if (t.closest('[data-action="holiday-end"]')) {
        this._ws({ type: "home_climate_control/set_holiday", hours: 0 })
          .then(() => this._refresh()).catch(() => {});
        return;
      }
      const durChip = t.closest && t.closest("[data-holiday-dur]");
      if (durChip) {
        // Tonight/Weekend/…: prefill the return datetime
        const inp = this.shadowRoot.getElementById("hol-until");
        if (inp) {
          const d = new Date(Date.now() + parseFloat(durChip.dataset.holidayDur) * 86400000);
          d.setHours(18, 0, 0, 0);
          inp.value = new Date(d.getTime() - d.getTimezoneOffset() * 60000)
            .toISOString().slice(0, 16);
        }
        return;
      }
      const leadChip = t.closest && t.closest("[data-hol-lead]");
      if (leadChip) {
        this._holLead = parseInt(leadChip.dataset.holLead, 10);
        const hid = this.shadowRoot.getElementById("hol-lead");
        if (hid) { hid.value = this._holLead; hid.dispatchEvent(new Event("change", { bubbles: true })); }
        leadChip.parentElement.querySelectorAll(".dur").forEach((b) =>
          b.classList.toggle("a", b === leadChip));
        return;
      }
      if (t.closest('[data-action="holiday-confirm"]')) {
        const inp = this.shadowRoot.getElementById("hol-until");
        const until = inp && inp.value ? new Date(inp.value).getTime() : 0;
        if (!Number.isFinite(until) || until <= Date.now()) {
          this._flashNotice("Pick a return time in the future.");
          return;
        }
        const hours = Math.max(0.25, (until - Date.now()) / 3600000);
        const lead = this._holLead ?? 45;
        this._holidayModal = false;
        this._holUntilDraft = null;
        this._ws({
          type: "home_climate_control/set_holiday",
          hours, preheat_lead_min: lead,
        }).then(() => this._refresh()).catch(() => {});
        return;
      }
      if (t.closest && t.closest('[data-zone-action="sched-copy"]')) {
        const sel = this.shadowRoot.getElementById("hcc-sched-copy");
        const name = sel ? sel.value : "";
        const src = (this._systems()[0]?.zones || []).find((zz) => zz.name === name);
        if (src && Array.isArray(src.schedule) && src.schedule.length) {
          this._scheduleDraft = src.schedule.map((w) => ({
            days: [...(w.days || [])], start: w.start, end: w.end, temp: w.temp,
          }));
          this._render();
        }
        return;
      }
      const boostBtn = t.closest && t.closest("[data-boost-min]");
      if (boostBtn) {
        const id = boostBtn.getAttribute("data-entity");
        const mins = parseInt(boostBtn.getAttribute("data-boost-min"), 10);
        if (id && Number.isFinite(mins)) this._sendBoost(id, mins);
        return;
      }
      if (t.dataset && t.dataset.presetChip) {
        const id = t.dataset.entity;
        if (t.dataset.presetChip === "off") {
          this._setZone(id, { hvac_mode: "off" });
          return;
        }
        if (t.dataset.presetChip === "heat") {
          // the way back from Off (audit H6): heat mode, then the room's
          // own preset/dial applies again
          this._setZone(id, { hvac_mode: "heat" });
          return;
        }
        if (t.dataset.manualRoom != null) {
          const temps = (this._sysSel()?.options?.preset_temps) || {};
          const v = temps[t.dataset.presetChip];
          if (Number.isFinite(v)) this._setZone(id, { temperature: Math.max(5, Math.min(35, v)) });
          return;
        }
        this._setZone(id, { preset_mode: t.dataset.presetChip });
        return;
      }
      const meterApply = t.closest('[data-action="meter-apply"]');
      if (meterApply) {
        this._applyMeterCalibration(meterApply.getAttribute("data-value"));
        return;
      }
      if (t.closest('[data-action="band-add"]')) {        const card = t.closest(".card");
        const idx = card.querySelectorAll(".gas-band").length
          ? Math.max(...[...card.querySelectorAll(".gas-band")].map((b) => parseInt(b.dataset.bi, 10))) + 1
          : 0;
        const row = document.createElement("span");
        row.className = "mini";
        row.innerHTML = `<i>Band ${idx + 1} · from (h)</i><input type="number" class="gas-band" data-bi="${idx}" data-bf="from_hour" step="0.5" min="0" max="23.5" value="22">
          <i>Band ${idx + 1} · to (h)</i><input type="number" class="gas-band" data-bi="${idx}" data-bf="to_hour" step="0.5" min="0" max="24" value="6">
          <i>Band ${idx + 1} · ${this._cur().sym}/kWh</i><input type="number" class="gas-band" data-bi="${idx}" data-bf="price" step="0.01" min="0" max="100" value="">`;
        const flds = card.querySelector("#gas-bands");
        flds.appendChild(row);
        card.querySelectorAll(".apply").forEach((b) => b.classList.add("pending"));
        return;
      }
      if (t.closest('[data-action="band-clear"]')) {
        const card = t.closest(".card");
        card.querySelectorAll(".gas-band").forEach((el) => el.remove());
        card.querySelectorAll(".apply").forEach((b) => b.classList.add("pending"));
        return;
      }
      if (t.closest('[data-action="stats-export"]')) {
        const d = this._statsData;
        const rows = (d && d.rows) || [];
        if (!rows.length) { this._flashNotice("No statistics yet — nothing to export."); return; }
        const cols = ["day", "gas_kwh", "cost", "out_avg", "out_min", "out_max",
          "kwh_per_dd", "heat_degmin", "burner_h", "flow_avg"];
        const head = cols.join(",") + "\n";
        // proper quoting: any value containing a comma, quote or newline
        // is wrapped and its quotes doubled (RFC 4180)
        const cell = (v) => {
          if (v == null) return "";
          const s = String(v);
          return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
        };
        const body = rows.map((r) => cols.map((c) => cell(r[c])).join(",")).join("\n");
        const blob = new Blob([head + body + "\n"], { type: "text/csv" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = `home-climate-daily-${rows[rows.length - 1]?.day || "data"}.csv`;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 5000);
        this._flashNotice(`CSV exported — ${rows.length} daily rows.`);
        return;
      }
      if (t.closest('[data-action="stats-reset"]')) {
        if (!confirm("Reset all statistics?\nClears every day bucket and zeroes the gas meter totals.")) return;
        this._resetStats();
        return;
      }
      if (t.closest('[data-action="debug-open"]')) {
        this._showDebug = true;
        this._tab = "debug";
        this._debugData = null;
        this._render();
        this._fetchDebugLog();
        return;
      }
      if (t.closest('[data-action="debug-refresh"]')) {
        this._fetchDebugLog();
        return;
      }
      if (t.closest('[data-action="train-now"]')) {
        this._ws({ type: "home_climate_control/train_now" });
        this._render();
        return;
      }
      if (t.closest('[data-action="debug-close"]')) {
        this._showDebug = false;
        if (this._tab === "debug") this._tab = "settings";
        this._render();
        return;
      }
      if (t.closest('[data-action="onboard-demo"]')) {
        // deep-link Home Assistant into this integration's config flow —
        // one click from the onboarding to a working demo house
        this._hass?.callService("frontend", "navigate", {
          path: "/config/integrations/integration/home_climate_control",
        });
        return;
      }
      if (t.closest('[data-action="refresh"]')) {
        this._loading = true;
        this._render();
        this._refresh();
        return;
      }
      if (t.closest('[data-action="hubmenu"]')) {
        this._hubMenuOpen = !this._hubMenuOpen;
        this._render();
        return;
      }
      const hubBtn = t.closest('[data-action="hub"]');
      if (hubBtn) {
        const hub = hubBtn.getAttribute("data-hub") || "";
        this._hubMenuOpen = false;
        if (hub && hub !== this._hub) {
          this._hub = hub;
          _lsSet("hcc_hub", hub);
          // per-hub caches must not bleed across the switch
          this._curve = null;
          this._loading = true;
          this._render();
          this._refresh();
        }
        return;
      }
      const za = t.closest("[data-zone-action]");
      if (za) {
        if (za.getAttribute("data-zone-action") === "modal-close") {
          // Only a DIRECT click on the dimmed backdrop closes the room
          // popup; clicks on the form card inside bubble up here too but
          // must not wipe the user's input.
          if (t.classList && t.classList.contains("modal-back")) {
            this._addingRoom = false;
            this._editingZone = null;
            this._schedulingZone = null;
            this._render();
          }
          return;
        }
        this._onZoneAction(za);
        return;
      }
      const board = t.closest("[data-board-action]");
      if (board) {
        this._onBoardAction(board);
        return;
      }
      const fw = t.closest("[data-fw-action]");
      if (fw) {
        this._onFwAction(fw);
        return;
      }
      const otl = t.closest("[data-otlog]");
      if (otl) {
        this._fetchOtLog(otl.getAttribute("data-otlog") === "clear");
        return;
      }
      if (t.closest('[data-action="save-board"]')) {
        this._onSaveBoard();
        return;
      }
      if (t.closest('[data-action="save-failsafe"]')) {
        this._onSaveFailsafe();
        return;
      }
      if (t.closest('[data-action="save-boiler-info"]')) {
        this._onSaveBoilerInfo();
        return;
      }
      const dw = t.closest("[data-devwarn]");
      if (dw) {
        // device tracking: the room's devices-&-links card
        const k = dw.getAttribute("data-devwarn");
        this._devPopOpen = this._devPopOpen || new Set();
        if (this._devPopOpen.has(k)) this._devPopOpen.delete(k);
        else this._devPopOpen.add(k);
        this._render();
        return;
      }
      const sopt = t.closest("[data-sopt-save]");
      if (sopt) {
        this._onSoptSave(sopt.getAttribute("data-sopt-save"));
        return;
      }
      if (t.closest("[data-occ-add]")) {
        this._occAddTracker();
        return;
      }
      const occRm = t.closest("[data-occ-remove]");
      if (occRm) {
        this._occRemoveTracker(occRm.getAttribute("data-occ-remove"));
        return;
      }
      this._onBoardClick(ev); // board/WC controls (no-op when unmatched)
    });

    // <details> folds live inside regions that periodic updates rebuild —
    // remember their open state and re-apply it after every rebuild
    root.addEventListener("toggle", (ev) => {
      const d = ev.target;
      if (d.tagName === "DETAILS" && d.classList.contains("e-fold")) {
        this._foldStates = this._foldStates || {};
        const key = d.getAttribute("data-fold-key")
          || d.querySelector("summary")?.textContent.trim().slice(0, 40) || "fold";
        this._foldStates[key] = d.open;
      }
    }, true);
    root.addEventListener("input", (ev) => {
      const t = ev.target;
      if (t.id === "hol-until") {
        // holiday return-time draft: survives the live rooms swap
        this._holUntilDraft = t.value || null;
      }
      if (t.classList && t.classList.contains("z-bigtemp")) {
        // keep the styled mirror in sync while the user types
        const m = t.parentElement.querySelector(".zc-tgt-mirror");
        if (m) m.innerHTML = HomeClimatePanel._zcTempParts(t.value, "zc-tgt");
      }
      // board settings draft: remember typed values across re-renders
      this._boardDraftFromEvent(ev);
      const el = ev.target;
      if (el.getAttribute && el.getAttribute("data-bs-field")) {
        const node =
          this._bsSel || this.shadowRoot.getElementById("hcc-bs-device")?.value;
        if (!node) return;
        const d =
          this._bsDraft && this._bsDraft.node === node
            ? this._bsDraft
            : (this._bsDraft = { node, v: {} });
        d.v[el.getAttribute("data-bs-field")] = el.value;
      }
    });
    // Settings: touching any control marks its card's Apply pill as
    // pending (cyan) — the switches save live, so they stay unlit
    const markPending = (el) => {
      if (!(el instanceof Element) || el.classList.contains("sopt-live")) return;
      const card = el.closest(".so-root .card");
      if (card) card.querySelectorAll(".apply").forEach((b) => b.classList.add("pending"));
    };
    root.addEventListener("input", (ev) => markPending(ev.target), true);
    root.addEventListener("change", (ev) => markPending(ev.target), true);
    root.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter") return;
      const t = ev.target;
      if (t.classList && t.classList.contains("temp-input")) {
        ev.preventDefault();
        const id = t.getAttribute("data-entity");
        const v = parseFloat(t.value);
        // clamp to the backend's 5-35 range — out-of-range typed values
        // surfaced as a raw error banner instead of a friendly correction
        if (id && Number.isFinite(v)) {
          // mark sent: the change event this Enter also fires must not
          // send the same value twice (audit C3)
          t.dataset.sentTemp = t.value;
          this._setZone(id, { temperature: Math.max(5, Math.min(35, v)) });
        }
      }
    });
    root.addEventListener("change", (ev) => {
      const t = ev.target;
      if (t.classList && t.classList.contains("sopt-live")) {
        this._setOptions({ [t.dataset.sopt]: t.checked });
        return;
      }
      if (t.classList && t.classList.contains("ai-room")) {
        // rebuild the exclusions list from every room checkbox's state
        const boxes = [...this.shadowRoot.querySelectorAll("input.ai-room")];
        const excl = boxes.filter((b) => !b.checked)
          .map((b) => b.getAttribute("data-ai-room"));
        this._setOptions({ ai_room_exclusions: excl });
        return;
      }
      if (t.classList && t.classList.contains("temp-input")) {
        // Enter already sent this exact value — skip the duplicate
        if (t.dataset.sentTemp === t.value) { delete t.dataset.sentTemp; return; }
        delete t.dataset.sentTemp;
        // Typed + committed (blur/Enter) — send like the Set button.
        const id = t.getAttribute("data-entity");
        const v = parseFloat(t.value);
        // clamp to the backend's 5-35 range — out-of-range typed values
        // surfaced as a raw error banner instead of a friendly correction
        if (id && Number.isFinite(v)) this._setZone(id, { temperature: Math.max(5, Math.min(35, v)) });
        return;
      }
      if (t.dataset && t.dataset.rangeLive != null) {
        this._sendCtl(t.dataset.ctlNode, t.dataset.ctlKey, Number(t.value));
        return;
      }
      if (t.matches("[data-zone-mode]")) {
        this._setZone(t.getAttribute("data-entity"), { hvac_mode: t.value });
      } else if (t.matches("[data-zone-preset]")) {
        this._setZone(t.getAttribute("data-entity"), { preset_mode: t.value });
      }
      if (t.id === "hcc-bi-make") {
        this._fillBoilerModels(this._boilerCat, null);
      } else if (t.id === "hcc-bs-device") {
        this._bsSel = t.value;
        this._bsDraft = null;
        this._render();
      } else if (t.id && /-(system|control)$/.test(t.id)) {
        // the room dialog adapts to the chosen heating (popups-a behaviour)
        this._adaptRoomForm(t.id.replace(/-(system|control)$/, ""));
      }
    });

    // board draft capture lives in its own input listener above — the
    // toggle listener at the top of _wireOnce already covers folds; this
    // exact duplicate was removed (2026-12 audit LOW)
  }

  get hass() {
    return this._hass;
  }

  set narrow(v) {
    this._narrow = Boolean(v);
    this._render();
  }

  get narrow() {
    return this._narrow;
  }

  set panel(p) {
    this._panel = p;
  }

  disconnectedCallback() {
    if (this._poll) {
      clearInterval(this._poll);
      this._poll = null;
    }
    if (this._otaFast) {
      clearInterval(this._otaFast);
      this._otaFast = null;
    }
    // the one-shot poll timer and every feature interval must die with
    // the element — a detached panel kept a 1 s schedule tick alive and
    // pinned itself in memory (2026-12 audit M8)
    if (this._pushTimer) {
      clearTimeout(this._pushTimer);
      this._pushTimer = null;
    }
    if (this._boostTimer) {
      clearInterval(this._boostTimer);
      this._boostTimer = null;
    }
    if (this._schedTlTimer) {
      clearInterval(this._schedTlTimer);
      this._schedTlTimer = null;
    }
    if (this._noticeTimer) {
      clearTimeout(this._noticeTimer);
      this._noticeTimer = null;
    }
    if (this._reconnTimer) {
      clearTimeout(this._reconnTimer);
      this._reconnTimer = null;
    }
  }

  connectedCallback() {
    // HA reuses the element across dashboard navigation: it disconnects and
    // reconnects without re-instantiating, but the hass setter only arms the
    // poll on first attach. Re-arm here so the panel doesn't freeze stale.
    if (this._hass != null && !this._poll) {
      // the poll is now a slow safety net — entity changes arrive via the
      // hass stream and refresh within ~300ms (see _pushCheck)
      this._poll = setInterval(() => this._refresh(), 30000);
      this._otaFast = setInterval(() => {
        const active = (this._status?.devices || []).some((d) =>
          HomeClimatePanel.OTA_ACTIVE.has(d.ota_state)
        );
        if (active || this._tab === "system") this._refresh();
      }, 2000);
      this._refresh();
    }
  }

  _boardDraftFromEvent(ev) {
    const t = ev.target;
    if (t.dataset.draftNode && t.dataset.draftKey) {
      this._drafts[`${t.dataset.draftNode}:${t.dataset.draftKey}`] = t.value;
      // keep paired range/number inputs in sync
      if (t.dataset.rangeFor) {
        const root = this.shadowRoot;
        root.querySelectorAll(
          `[data-draft-node="${t.dataset.draftNode}"][data-draft-key="${t.dataset.rangeFor}"]`
        ).forEach((el) => {
          if (el !== t) el.value = t.value;
        });
      }
    }
  }

  _ctlPayload(btn) {
    const node = btn.dataset.ctlNode;
    const key = btn.dataset.ctlKey;
    let value = btn.dataset.ctlValue;
    if (btn.dataset.ctlFromInput) {
      const root = this.shadowRoot;
      const inp = root.querySelector(
        `[data-draft-node="${node}"][data-draft-key="${key}"]`
      );
      value = inp ? inp.value : "";
      if (!value) return null;
    } else if (value === "true") value = true;
    else if (value === "false") value = false;
    else if (/^-?\d+(\.\d+)?$/.test(value ?? "")) value = Number(value);
    return { node, key, value };
  }

  async _sendCtl(node, key, value) {
    let res;
    try {
      res = await this._ws({
        type: "home_climate_control/device_control",
        node_id: node,
        key,
        value,
      });
    } catch (err) {
      this._flashNotice(`Control failed (${key}): ${err.message || err}`);
      return;
    }
    // A refusal (offline board, bad key…) is a NORMAL result, not an
    // exception — showing nothing would repeat the "panel shows state
    // the board never received" disease on the UI side.
    if (res && res.ok === false) {
      this._flashNotice(`Control refused (${key}): ${res.error || "unknown"}`);
    }
  }

  async _onBoardClick(ev) {
    const wcBtn = ev.target.closest("[data-wc-apply]");
    if (wcBtn) {
      const node = wcBtn.dataset.wcApply;
      const q = (k) =>
        this.shadowRoot.querySelector(
          `[data-draft-node="${node}"][data-draft-key="${k}"]`
        );
      const curve = {};
      for (const k of ["wc_ref", "wc_design", "wc_fmax", "wc_fmin"]) {
        const el = q(k);
        if (el && el.value !== "") curve[k] = Number(el.value);
      }
      let res;
      try {
        res = await this._ws({
          type: "home_climate_control/device_control",
          node_id: node,
          key: "weather_comp_cfg",
          curve,
        });
      } catch (err) {
        this._flashNotice(`WC apply failed: ${err.message || err}`);
        return;
      }
      if (res && res.ok === false) {
        this._flashNotice(`WC apply refused: ${res.error || "unknown"}`);
      }
      return;
    }
    const btn = ev.target.closest("[data-ctl-key]");
    if (!btn) return;
    const payload = this._ctlPayload(btn);
    if (!payload) return;
    btn.disabled = true;
    setTimeout(() => { btn.disabled = false; }, 800);
    await this._sendCtl(payload.node, payload.key, payload.value);
  }

  /** Skip re-render while the user is editing board controls. */
  static _boardEditing(root) {
    const scope =
      root && "activeElement" in root ? root : root?.getRootNode?.();
    const a = scope?.activeElement;
    if (
      a &&
      a.dataset &&
      (a.dataset.draftKey != null || a.dataset.rangeLive != null)
    )
      return true;
    return false;
  }

  async _onSaveBoard() {
    const node =
      this._bsSel || this.shadowRoot.getElementById("hcc-bs-device")?.value;
    if (!node || !this._hass) return;
    const fields = {};
    this.shadowRoot.querySelectorAll("[data-bs-field]").forEach((el) => {
      const k = el.getAttribute("data-bs-field");
      const v = el.value.trim();
      // password-type inputs: empty means "unchanged" — never send ""
      if (!v && el.type === "password") return;
      fields[k] = k === "mqtt_port" ? parseInt(v, 10) || 1883 : v;
    });
    if (!Object.keys(fields).length) {
      this._flashNotice("Nothing to save.");
      return;
    }
    try {
      const res = await this._ws({
        type: "home_climate_control/set_device_settings",
        node_id: node,
        settings: fields,
      });
      if (res && res.ok === false) {
        // the board refused (e.g. offline): do NOT claim success and do
        // NOT clear the draft — the user's edits stay for a retry.
        this._flashNotice(
          `Settings refused: ${res.error || "unknown"} — draft kept`
        );
        return;
      }
      this._flashNotice("Settings sent — board is saving and will reboot.");
      this._bsDraft = null;
    } catch (err) {
      this._setError(err);
    }
    setTimeout(() => this._refresh(), 4000);
  }

  async _refresh() {
    if (!this._hass) return;
    // Avoid stacking renders while a flash/reboot is in flight.
    if (Object.keys(this._busy || {}).length) return;
    // Never wipe the DOM while the user is operating a form control
    // (open <select> popup, input being typed in, …) — otherwise the
    // interaction is cancelled by the rebuild.
    const ae = this.shadowRoot.activeElement;
    if (ae && /^(SELECT|INPUT|TEXTAREA)$/.test(ae.tagName)) return;
    try {
      this._status = await this._ws({
        type: "home_climate_control/get_status",
      });
      this._error = null;
      this._connLostSince = null;
      if (this._reconnTimer) {
        clearTimeout(this._reconnTimer);
        this._reconnTimer = null;
      }
      await this._ensureForecast();
      // evaluate the stale-code badge on every refresh, including the
      // first-load path that returns before _applyStatus (audit M4)
      this._computeVersionStale();
    } catch (err) {
      this._setError(err);
    }
    const wasLoading = this._loading;
    this._loading = false;
    if (wasLoading || !this.shadowRoot.getElementById("hcc-ver")) {
      this._render(); // chrome not built yet (first load / Refresh click)
      return;
    }
    this._applyStatus();
    // re-arm the push watchers from the fresh payload
    if (this._hass) this._collectWatchIds(this._systems()[0]);
    this._boostTick();
    this._scheduleTimelineTick_();
    if (this._schedulingZone) this._scheduleTimelinePaint();
  }

  /** Re-apply the remembered open state to rebuilt <details> folds. */
  _reapplyFolds(scope) {
    if (!this._foldStates) return;
    scope.querySelectorAll("details.e-fold").forEach((d) => {
      const key = d.getAttribute("data-fold-key")
        || d.querySelector("summary")?.textContent.trim().slice(0, 40) || "fold";
      if (key in this._foldStates && this._foldStates[key] !== d.open)
        d.open = this._foldStates[key];
    });
  }

  /* True when a form control inside `scope` currently has focus — its
     region must not be swapped while the user is interacting with it. */
  _focusBlocked(scope) {
    const ae = this.shadowRoot.activeElement;
    return Boolean(ae && /^(SELECT|INPUT|TEXTAREA)$/.test(ae.tagName) &&
      (scope === this.shadowRoot || scope.contains(ae)));
  }

  /* ── push: HA already streams every state change to the panel over its
     websocket (set hass fires on each update). After each status fetch we
     collect the entity ids the app renders; a change in any of them then
     triggers a debounced instant refresh — no more waiting for the poll.
     The poll remains as a slow safety net for state no entity reflects. */
  static _ENTITY_RE = /^[a-z_]+\.[a-z0-9_]+$/;
  _collectWatchIds(sys) {
    const ids = new Set();
    const scan = (v, depth) => {
      if (v == null || depth > 6) return;
      if (typeof v === "string") {
        if (HomeClimatePanel._ENTITY_RE.test(v) && this._hass?.states?.[v]) ids.add(v);
        return;
      }
      if (Array.isArray(v)) { for (const x of v) scan(x, depth + 1); return; }
      if (typeof v === "object") { for (const k in v) scan(v[k], depth + 1); }
    };
    scan(sys, 0);
    scan((this._status?.devices || []), 0);
    this._watchIds = [...ids];
    this._watchStates = {};
    for (const id of this._watchIds) {
      const st = this._hass?.states?.[id];
      if (st) this._watchStates[id] = st.state;
    }
  }

  /** Cheap push check on every hass stream update. */
  _pushCheck(hass) {
    if (!this._watchIds || !this._watchIds.length) return false;
    let changed = false;
    for (const id of this._watchIds) {
      const st = hass.states?.[id];
      const s = st ? st.state : undefined;
      if (this._watchStates[id] !== s) {
        this._watchStates[id] = s;
        changed = true;
      }
    }
    return changed;
  }

  /* Poll-time update: refresh only live regions, never forms.
     The static chrome (header/tabs/footer/forms) is left untouched. */
  _applyStatus() {
    const root = this.shadowRoot;
    // The body can be in the "no status yet" state (the first load failed
    // during an HA restart / link blip): the reconnecting card has NONE of
    // the live regions, so patching would update the header pill while the
    // body stayed "Reconnecting…" forever — the exact live incident. A
    // successful refresh must rebuild the body once; from then on the
    // normal live regions exist again.
    if (root.getElementById("hcc-reconn")) {
      this._render();
      return;
    }
    const systems = this._systems();
    if (!systems.some((s) => s.entry_id === this._hub)) {
      this._hub = systems[0]?.entry_id || "";
      if (this._hub) _lsSet("hcc_hub", this._hub);
    }
    const sys = this._sysSel();
    this._computeVersionStale();

    // Chrome-level live bits
    const pill = root.getElementById("hcc-pill");
    if (pill) pill.innerHTML = this._boilerPillHtml(sys);
    const eBox = root.getElementById("hcc-error");
    if (eBox) { eBox.hidden = !this._error; eBox.textContent = this._error || ""; }
    if (!this._notice) {
      const nBox = root.getElementById("hcc-notice");
      if (nBox) { nBox.hidden = true; nBox.textContent = ""; }
    }
    const ver = root.getElementById("hcc-ver");
    if (ver && this._status?.version) {
      // rebuild the whole footer line so the "code not loaded — restart
      // HA" badge appears without waiting for an unrelated full render
      // (audit M4: it was only rendered in the footer template)
      ver.innerHTML = `Home Climate Control${this._status?.version ? ` <span class="sub">· v${this._esc(this._status.version)}</span>` : ""}${this._status?.process_uptime_min != null ? ` <span class="sub">· HA up ${this._esc(String(Math.round(this._status.process_uptime_min)))} min</span>` : ""}`;
    }

    // Per-tab live region
    switch (this._tab) {
      case "rooms": {
        if (this._editingZone) {
          // The edited room may have been renamed/removed by another client
          // or a reload; a stale _editingZone would otherwise freeze the tab
          // (the edit form never renders, but live updates stay suppressed).
          const still = (sys?.zones || []).some(
            (z) => z.name === this._editingZone
          );
          if (!still) this._editingZone = null;
          else return;
        }
        if (this._addingRoom) return;
        const bw = root.getElementById("hcc-boiler-wrap");
        if (bw && !this._focusBlocked(bw)) {
          // boiler strip (flow/return/outdoor/mod, today kWh, the week
          // forecast) + the alerts row live-update with the zones — they
          // used to freeze until an unrelated full render (audit M3)
          bw.innerHTML = this._boilerStripHtml(sys) + this._alertsRow(sys);
        }
        const w = root.getElementById("hcc-zones-wrap");
        if (w && !this._focusBlocked(w)) {
          w.innerHTML = this._zonesHtml(sys);
          this._reapplyFolds(w); // keep the user's open folds (insights) alive
          this._applyRoomFlash(root); // survive polls while animating
        }
        break;
      }
      case "debug": {
        // Auto-refresh the feed while open; also refresh the live TRV
        // table above it (the feed <pre> itself is owned by _fetchDebugLog).
        this._debugTick_();
        const dw = root.getElementById("hcc-debug-live");
        if (dw && !this._focusBlocked(dw)) dw.innerHTML = this._trvTableHtml();
        break;
      }
      case "system": {
        this._otAutoTick_();
        const binding = root.getElementById("hcc-device-wrap");
        if (binding && !HomeClimatePanel._boardEditing(binding)) {
          // a blind rebuild every poll makes the whole page flicker and
          // scroll-jump under the user's cursor — rebuild only when the
          // STATUS DATA behind it actually changed (HTML string diffs are
          // unreliable: the browser re-serialises whitespace and boolean
          // attributes, so identical markup never compared equal)
          // the device region also renders this._status.devices (OTA state,
          // seen/IP) — the change key must cover them too, or device-only
          // updates (OTA progress, failures) would never repaint
          const sysKey = JSON.stringify([sys, this._status?.devices]);
          if (this._sysKeyDev !== sysKey) {
            this._sysKeyDev = sysKey;
            binding.innerHTML = this._deviceHtml();
            this._reapplyFolds(binding);
          }
        }
        const w = root.getElementById("hcc-diag-wrap");
        // The Advanced fold holds the OpenTherm console — rebuilding it on
        // every poll would reset the log scroll. Only the setup checklist
        // is live-updated here; the fold refreshes on full render.
        const setup = w ? w.querySelector("#hcc-setup-wrap") : null;
        if (setup && sys) {
          // update only when the content really changed — a blind rebuild
          // makes the card flicker on every poll
          const setupKey = JSON.stringify(sys.setup);
          if (this._sysKeySetup !== setupKey) {
            this._sysKeySetup = setupKey;
            // replace the NODE, not its contents: the checklist emits a full
            // card that CARRIES this id — innerHTML would nest card-in-card
            // (and duplicate the id) on every setup change
            setup.outerHTML = this._setupChecklistHtml(sys);
          }
        }
        this._reapplyFolds(w);
        this._curveTick_();
        this._wellbeingTick_();
        break;
      }
    }
  }

  async _sendBoost(entityId, minutes) {
    if (!this._hass || !entityId) return;
    try {
      const res = await this._ws({
        type: "home_climate_control/set_zone",
        entity_id: entityId,
        boost_minutes: minutes,
      });
      // defensive: a response without a status payload must not blank the
      // panel into the "Reconnecting…" card until the next poll
      this._status = res.status || this._status;
      this._error = null;
    } catch (err) {
      this._setError(err);
    }
    this._render();
    this._boostTick();
  }

  /** While any visible room is boosting, re-render each minute so the
      countdown stays honest between status updates. */
  _boostTick() {
    const zones = this._systems()[0]?.zones || [];
    const active = zones.some((z) =>
      z.boost_until_ts != null && z.boost_until_ts * 1000 > Date.now());
    if (active && !this._boostTimer) {
      // partial tick: the boost countdown lives in the zone cards — a
      // full render closed open dropdowns and the floor-plan fold
      this._boostTimer = setInterval(() => {
        if (this.shadowRoot.getElementById("hcc-ver")) this._applyStatus();
      }, 60000);
    } else if (!active && this._boostTimer) {
      clearInterval(this._boostTimer);
      this._boostTimer = null;
    }
  }

  async _setZone(entityId, patch) {
    if (!this._hass || !entityId) return;
    try {
      const res2 = await this._ws({
        type: "home_climate_control/set_zone",
        entity_id: entityId,
        ...patch,
      });
      this._status = res2.status || this._status;
      this._error = null;
    } catch (err) {
      this._setError(err);
    }
    this._render();
  }

  _systems() {
    return this._status?.systems || [];
  }

  /** The hub the panel is viewing: the selected entry, else the first. */
  _sysSel() {
    const systems = this._systems();
    return systems.find((s) => s.entry_id === this._hub) || systems[0] || null;
  }

  /** Every command carries the viewed hub's entry_id, so a two-hub
      house acts on the hub being displayed — never blindly on the
      first installed one. */
  async _ws(payload) {
    const p = { ...payload };
    if (!this._hass) return undefined;
    if (this._hub && !p.entry_id) p.entry_id = this._hub;
    return this._hass.callWS(p);
  }

  /** The hub switcher as a header chip: the current hub's name with a
      chevron; opening it drops a small glass menu. Nothing renders at
      all for single-hub houses — the header stays clean. */
  _hubChipHtml() {
    const labels = this._hubLabels();
    if (labels.length <= 1) return "";
    const cur = labels.find(([id]) => id === this._hub) || labels[0];
    const onId = cur[0];
    return `
      <div class="hubwrap">
        <button type="button" class="ghost hubchip ${this._hubMenuOpen ? "open" : ""}"
          data-action="hubmenu" title="Switch hub">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="currentColor" aria-hidden="true"><path d="M4 4h16v3H4zm0 5h16v3H4zm0 5h16v3H4z" opacity=".0"/><path d="M12 3a4 4 0 0 1 4 4c0 1.9-1.3 3.4-2.5 4.6L12 13.2l-1.5-1.6C9.3 10.4 8 8.9 8 7a4 4 0 0 1 4-4zm0 2.2A1.8 1.8 0 1 0 12 8.8 1.8 1.8 0 0 0 12 5.2zM5 15h14l-1.8 6H6.8L5 15z"/></svg>
          <span>${this._esc(cur[1])}</span>
          <svg class="chev" viewBox="0 0 24 24" width="11" height="11" fill="currentColor" aria-hidden="true"><path d="M7 10l5 5 5-5z"/></svg>
        </button>
        ${this._hubMenuOpen ? `
        <div class="hubmenu" role="menu">
          ${labels.map(([id, label]) => `
            <button type="button" role="menuitem" data-action="hub" data-hub="${this._esc(id)}"
              class="${id === onId ? "on" : ""}">
              <span style="flex:1 1 auto">${this._esc(label)}</span>
              ${id === onId ? `<svg viewBox="0 0 24 24" width="13" height="13" fill="currentColor" aria-hidden="true"><path d="M9 16.2L4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z"/></svg>` : ""}
            </button>`).join("")}
        </div>` : ""}
      </div>`;
  }

  /** The money unit follows HA's configured currency — the tiles and
      charts must not hardcode a euro that the user's HA never set. */
  _cur() {
    const code = String(
      this._hass?.config?.currency || "EUR").toUpperCase().trim() || "EUR";
    const map = { EUR: "\u20ac", USD: "$", GBP: "\u00a3", PLN: "z\u0142",
      SEK: "kr", NOK: "kr", DKK: "kr", CHF: "CHF", CZK: "K\u010d",
      HUF: "Ft", RON: "lei", TRY: "\u20ba", UAH: "\u20b4", RUB: "\u20bd",
      JPY: "\u00a5", CNY: "\u00a5", INR: "\u20b9", AUD: "A$",
      CAD: "C$", NZD: "NZ$", BRL: "R$", ZAR: "R", KRW: "\u20a9",
      ILS: "\u20aa", SGD: "S$", HKD: "HK$", THB: "\u0e3f" };
    return { code, sym: map[code] || code };
  }

  /** Deduped human labels for the hub switcher (two entries can share
      a title; the demo one gets marked, repeats get numbered). */
  _hubLabels() {
    const names = new Set();
    return this._systems().map((s) => {
      let label = String(s.hub_name || "").trim() || "Hub";
      if (s.demo && !/demo/i.test(label)) label += " (demo)";
      const base = label;
      let n = 2;
      while (names.has(label)) label = `${base} · ${n++}`;
      names.add(label);
      return [s.entry_id, label];
    });
  }

  /** Unsaved Settings draft: every so-* input/select value plus the
      in-progress gas-band rows. Captured before a render, restored after
      — a re-render triggered by an unrelated action (toggle, train-now,
      stats fetch) no longer wipes typed edits (audit A4). */
  _soDraftCapture() {
    if (!this.shadowRoot.getElementById("so-root") &&
        !this.shadowRoot.querySelector(".so-root, [data-sopt-save]")) return null;
    const vals = {};
    this.shadowRoot.querySelectorAll("[id^='so-']").forEach((el) => {
      if (el.id === "so-root") return;
      if (el.type === "checkbox") vals[el.id] = el.checked;
      else if (el.value != null) vals[el.id] = el.value;
    });
    const bandsEl = this.shadowRoot.getElementById("gas-bands");
    return { vals, bands: bandsEl ? bandsEl.innerHTML : null };
  }

  _soDraftRestore(d) {
    if (!d) return;
    const root = this.shadowRoot;
    for (const [id, v] of Object.entries(d.vals || {})) {
      const el = root.getElementById(id);
      if (!el) continue;
      if (el.type === "checkbox") el.checked = Boolean(v);
      else if (v != null) el.value = v;
    }
    if (d.bands != null) {
      const bandsEl = root.getElementById("gas-bands");
      if (bandsEl && !bandsEl.children.length) bandsEl.innerHTML = d.bands;
    }
  }

  _render() {
    const root = this.shadowRoot;
    const systems = this._systems();
    const sys = this._sysSel();

    const savedRoom = (this._addingRoom || this._editingZone) ? this._saveAddRoomForm() : null;
    // unsaved Settings edits survive re-renders (audit A4): any unrelated
    // action re-rendered the tab and silently wiped typed values
    const soDraft = this._tab === "settings" ? this._soDraftCapture() : null;
    root.innerHTML = `
      <style>
        :host {
          /* Live INSIDE the panel container (in flow), not over the whole
             window: HA's sidebar overlays the window's left edge, and an
             absolutely-positioned host resolves against the viewport —
             the app slid under the sidebar. Relative + full viewport
             height keeps the internal scrolling and the sticky footer. */
          position: relative;
          display: block;
          width: 100%;
          height: 100vh;
          display: flex;
          flex-direction: column;
          overflow-y: auto;
          /* glasshouse palette: the panel owns its canvas so the app looks
             the same regardless of the HA theme the user runs */
          --primary-background-color: #0a0c0e;
          --secondary-background-color: #10141a;
          --card-background-color: #10141a;
          --divider-color: rgba(255,255,255,.08);
          --primary-text-color: #e8ecf1;
          --secondary-text-color: #9aa7b5;
          --primary-color: #00d2f5;
          background: #0a0c0e;
          color: #e8ecf1;
          font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif);
          /* the glasshouse mocks assume a 16px root; HA forces 14px */
          font-size: 16px;
          box-sizing: border-box;
        }
        * { box-sizing: border-box; }
        .shell {
          display: flex;
          flex: 1 0 auto;
          width: 100%;
          max-width: 1440px;
          margin: 0 auto;
          min-height: 0;
        }
        .rail-logo {
          width: 42px; height: 42px; border-radius: 13px; padding: 8px;
          box-sizing: border-box;
          background: rgba(255,255,255,.06);
          border: 1px solid rgba(255,255,255,.09);
          margin-bottom: 8px;
        }
        .rail-logo img { width: 100%; height: 100%; object-fit: contain; }
        .rail .tab {
          width: 68px; padding: 10px 0 9px;
          display: flex; flex-direction: column; align-items: center; gap: 4px;
          border-radius: 14px; font-size: .55rem; letter-spacing: .16em;
          text-transform: uppercase;
        }
        .rail .tab svg { width: 20px; height: 20px; }
        .rail .tab span { line-height: 1; }
        .wrap {
          flex: 1 1 auto;
          display: flex;
          flex-direction: column;
          max-width: 1080px;
          min-width: 0;
          width: 100%;
          margin: 0 auto;      /* centred in the panel area */
          padding: 16px 22px 16px;
          box-sizing: border-box;
        }
        @media (max-width: 900px) {
          .shell { flex-direction: column; }
          .rail {
            flex-direction: row; width: 100%; flex: none;
            border-right: 0; border-bottom: 1px solid rgba(255,255,255,.07);
            overflow-x: auto; padding: 10px 12px; position: static; max-height: none;
          }
          .rail-logo { width: 34px; height: 34px; margin: 0 6px 0 0; }
          .rail .tab { width: auto; flex-direction: row; gap: 6px; padding: 8px 14px; }
        }
        .bp-hero {
          display: flex; gap: 16px; align-items: stretch; margin-bottom: 12px;
        }
        .bp-hero-img {
          flex: 0 0 132px; display: flex; flex-direction: column;
          justify-content: center; text-align: center;
          background: var(--secondary-background-color, #16181c);
          border: 1px solid var(--divider-color, #2a2e33);
          border-radius: 10px; padding: 8px;
        }
        .bp-hero-img img {
          width: 100%; height: auto; max-height: 118px; object-fit: contain;
          filter: drop-shadow(0 3px 6px rgba(0, 0, 0, 0.5));
        }
        .bp-hero-img .bp-cap {
          font-size: 0.75rem; color: var(--secondary-text-color, #bbb);
          margin-top: 4px; line-height: 1.25;
        }
        .bp-hero-stats {
          flex: 1; min-width: 0; display: flex;
          flex-direction: column; justify-content: center; gap: 6px;
        }
        header {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 14px;
          margin: 4px 0 18px;
        }
        .hcc-logo {
          width: 54px; height: 54px; flex: none;
          border-radius: 12px;
          background: transparent; border: none;
          padding: 0; box-sizing: border-box;
        }
        h1 {
          font-size: 1.28em;
          font-weight: 300;
          letter-spacing: .02em;
          margin: 0;
          flex: 1;
        }
        .hdr-alert {
          display: inline-flex;
          align-items: center;
          gap: 7px;
          max-width: 340px;
          overflow: hidden;
          padding: 6px 14px;
          border-radius: 999px;
          font-size: 0.6800em;
          letter-spacing: .16em;
          text-transform: uppercase;
          color: #ff8a80;
          background: rgba(239, 83, 80, 0.10);
          border: 1px solid rgba(239, 83, 80, 0.35);
          white-space: nowrap;
        }
        .hdr-alert-txt {
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .hdr-ok {
          display: inline-flex;
          align-items: center;
          gap: 8px;
          padding: 7px 15px;
          border-radius: 999px;
          font-size: 0.6000em;
          letter-spacing: .24em;
          text-transform: uppercase;
          font-weight: 400;
          color: #3ecf8e;
          background: rgba(62, 207, 142, 0.07);
          border: 1px solid rgba(62, 207, 142, 0.26);
          white-space: nowrap;
        }
        .hdr-ok .dot {
          width: 7px; height: 7px; border-radius: 50%;
          background: currentColor; flex: 0 0 auto;
          box-shadow: 0 0 10px 2px rgba(62, 207, 142, .55);
        }
        .hcc-boiler-strip {
          display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
          padding: 10px 16px; border-radius: 16px;
          background: rgba(255,255,255,.03);
          border: 1px solid rgba(255,255,255,.07);
          margin-bottom: 10px;
        }
        .hcc-boiler-strip .bl-img {
          flex: 0 0 56px; height: 46px; display: flex;
          align-items: center; justify-content: center;
          border-radius: 10px; padding: 3px; box-sizing: border-box;
          background: transparent; border: none;
        }
        .hcc-boiler-strip .bl-img img {
          max-width: 100%; max-height: 100%; object-fit: contain;
          filter: drop-shadow(0 3px 6px rgba(0,0,0,.55));
        }
        .hcc-boiler-strip .bl-name {
          font-size: .62rem; letter-spacing: .18em; text-transform: uppercase;
          color: #9aa7b5; white-space: nowrap; overflow: hidden;
          text-overflow: ellipsis; max-width: 200px;
        }
        .hcc-boiler-strip .bl-state {
          display: inline-flex; align-items: center; gap: 7px;
          font-size: .6rem; letter-spacing: .2em; text-transform: uppercase;
          color: #8a949d;
        }
        .hcc-boiler-strip .bl-state.on { color: #ffb469; }
        .hcc-boiler-strip .bl-state .dot {
          width: 7px; height: 7px; border-radius: 50%;
          background: currentColor; box-shadow: 0 0 10px 2px currentColor;
        }
        .hcc-boiler-strip .bl-stat { display: inline-flex; gap: 14px; flex-wrap: wrap; }
        .hcc-boiler-strip .bl-stat span {
          font-size: .8rem; color: #c7d0d9; font-variant-numeric: tabular-nums;
        }
        .hcc-boiler-strip .bl-stat span i {
          font-style: normal; font-size: .58rem; letter-spacing: .18em;
          text-transform: uppercase; color: #5a6570; margin-right: 5px;
        }
        .hcc-boiler-strip .bl-gas {
          margin-left: auto; font-size: .78rem; color: #67e1f7;
          font-variant-numeric: tabular-nums;
        }
        /* week forecast — tall boiler card (forecast-devices-mock transfer) */
        .hcc-boiler-strip.tall {
          display: flex; align-items: stretch; gap: 18px; flex-wrap: nowrap;
          padding: 14px 18px; position: relative;
        }
        .hcc-boiler-strip .bl-img.tall {
          width: auto; height: auto; flex: 0 0 auto;
          border-radius: 0; padding: 0; box-sizing: border-box;
          background: transparent; border: none;
        }
        .hcc-boiler-strip .bl-img.tall img {
          width: 98px; max-width: none; max-height: none; height: auto;
          object-fit: contain; display: block;
        }
        .hcc-boiler-strip .bl-col { flex: 1; min-width: 0; }
        .hcc-boiler-strip .bl-col .bl-name { white-space: normal; max-width: none; }
        /* state + flow/return/outdoor/mod sit under the name */
        .hcc-boiler-strip .bl-subrow {
          display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
          margin-top: 6px;
        }
        .hcc-boiler-strip .bl-subrow .bl-stat { display: inline-flex; }
        /* today's gas: the pill language, in the card's top-right corner */
        .hcc-boiler-strip .bl-gas-pill {
          position: absolute; top: 12px; right: 14px;
          font-size: .72rem; color: #67e1f7; font-variant-numeric: tabular-nums;
          padding: 6px 14px; border-radius: 999px;
          background: rgba(103,225,247,.08);
          border: 1px solid rgba(103,225,247,.30);
        }
        .tl-cap { display: flex; align-items: baseline; gap: 10px; margin: 10px 0 3px; }
        .tl-cap .t { font-size: .58rem; letter-spacing: .24em; text-transform: uppercase; color: #5a6570; }
        .fcurve { padding: 4px 2px 0; }
        .fcurve svg { width: 100%; height: 44px; display: block; }
        .fhours { display: flex; margin-top: 1px; }
        .fhours span { flex: 1; min-width: 0; overflow: hidden; white-space: nowrap;
          font-size: .58rem; color: #8b98a5; text-align: left; }
        /* 8 day chips never fit a phone-wide card in one row — wrap to a
         * second row instead of running past the card edge */
        .fdays { display: flex; flex-wrap: wrap; gap: 5px; padding: 5px 8px 3px; }
        .fday { flex: 1 1 64px; display: flex; flex-direction: column; align-items: center; gap: 3px;
          border-radius: 9px; padding: 5px 3px; box-sizing: border-box;
          background: rgba(255,255,255,.03); border: 1px solid rgba(255,255,255,.05); }
        .fday.on { background: rgba(0,210,245,.07); border-color: rgba(0,210,245,.3); }
        .fday .dn { font-size: .66rem; color: #c7d0d9; }
        .fday .dt { font-size: .68rem; color: #e8ecf1; font-variant-numeric: tabular-nums; }
        .fday .dt i { font-style: normal; font-size: .62rem; color: #8b98a5; }
        .fday svg { width: 20px; height: 20px; display: block; }
        /* phone: the tall strip stacks — pill, boiler photo (capped),
         * stats + forecast full width. The old override let the pill
         * stretch into a full-height capsule and squeezed the stats
         * column to 41 px (the owner's phone render). */
        @media (max-width: 640px) {
          .hcc-boiler-strip.tall {
            flex-direction: column;
            align-items: stretch;
            gap: 10px;
          }
          .hcc-boiler-strip .bl-gas-pill {
            position: static; order: -1;
            align-self: flex-start;
          }
          .hcc-boiler-strip .bl-img.tall {
            width: 180px; height: auto; aspect-ratio: 2 / 3;
            align-self: center;
          }
          .hcc-boiler-strip .bl-col { width: 100%; }
        }
        .fp-details { margin: 6px 0 4px; }
        .fp-details summary {
          cursor: pointer; list-style: none; display: inline-flex;
          font-size: .62rem; letter-spacing: .28em; text-transform: uppercase;
          color: #5a6570; padding: 4px 0;
        }
        .fp-details summary:hover { color: #9aa7b5; }
        .fp-details[open] summary { color: #9aa7b5; }

        .floor-head {
          font-size: 0.62rem;
          font-weight: 400;
          letter-spacing: 0.28em;
          text-transform: uppercase;
          color: #5a6570;
          margin: 18px 2px 10px;
        }
        .tabs {
          display: flex;
          gap: 8px;
          overflow-x: auto;
          -webkit-overflow-scrolling: touch;
          scrollbar-width: none;
          margin-bottom: 20px;
        }
        .tabs::-webkit-scrollbar { display: none; }
        .tab {
          background: rgba(255,255,255,.045);
          border: 1px solid rgba(255,255,255,.07);
          color: var(--secondary-text-color, #9aa7b5);
          padding: 8px 18px;
          border-radius: 999px;
          cursor: pointer;
          font-size: 0.8600em;
          letter-spacing: .03em;
          white-space: nowrap;
          flex-shrink: 0;
        }
        .tab:hover { color: #e8ecf1; border-color: rgba(255,255,255,.2); }
        .tab.active {
          color: #67e1f7;
          background: rgba(0,210,245,.09);
          border-color: rgba(0,210,245,.35);
          font-weight: 500;
          box-shadow: 0 0 16px rgba(0,210,245,.12);
        }
        @media (max-width: 480px) {
          .tabs { gap: 0; padding-bottom: 4px; }
          .tab { padding: 8px 10px; font-size: 0.85rem; }
        }
        .grid {
          display: grid;
          grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
          gap: 12px;
          margin-bottom: 20px;
        }
        .card {
          background: var(--card-background-color, var(--secondary-background-color, #1c1c1c));
          border-radius: 12px;
          padding: 16px;
          box-shadow: var(--ha-card-box-shadow, none);
          border: 1px solid var(--divider-color, #2a2a2a);
        }
        .modal-back {
          position: fixed; inset: 0;
          background: rgba(2, 6, 14, 0.62);
          z-index: 1000;
          display: flex; align-items: flex-start; justify-content: center;
          padding: 28px 12px; overflow: auto;
        }
        .modal-back {
          background: rgba(2, 6, 14, 0.72); backdrop-filter: blur(5px);
        }
        .modal-card {
          max-width: 640px; width: 100%; margin: 0 auto;
          border-radius: 22px;
          background: linear-gradient(160deg, rgba(255,255,255,.085), rgba(255,255,255,.05) 55%, rgba(0,0,0,.18));
          border: 1px solid rgba(255,255,255,.14);
          box-shadow: 0 30px 80px rgba(0,0,0,.6), inset 0 1px 0 rgba(255,255,255,.1);
          padding: 18px 22px 16px;
          font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;
        }
        /* dialog pieces (popups-a.html transfer; rem ×16/14) */
        .mhead { display: flex; align-items: center; gap: 12px; margin-bottom: 2px; }
        .mchip { width: 40px; height: 40px; border-radius: 12px; background: rgba(255,255,255,.05); border: 1px solid rgba(255,255,255,.09); display: flex; align-items: center; justify-content: center; flex: 0 0 auto; }
        .mtitle { font-size: .971rem; font-weight: 500; color: #e8ecf1; }
        .modal-card .q { font-size: .823rem; color: #6b7784; margin: 4px 0 12px; line-height: 1.45; }
        .msec { font-size: .62rem; letter-spacing: .28em; text-transform: uppercase; color: #5a6570; margin: 14px 0 8px; }
        .modal-card .flds { display: flex; gap: 12px; align-items: flex-end; flex-wrap: wrap; }
        .modal-card .flds2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px 12px; }
        .modal-card .mini { display: inline-flex; flex-direction: column; gap: 3px; min-width: 0; }
        .modal-card .mini i { font-style: normal; font-size: .629rem; letter-spacing: .18em; text-transform: uppercase; color: #5a6570; }
        .modal-card .mini input, .modal-card .mini select { width: 100%; box-sizing: border-box; padding: 7px 10px; background: rgba(255,255,255,.04); border: 1px solid rgba(255,255,255,.12); color: #e8ecf1; border-radius: 10px; font-size: .891rem; }
        .modal-card .mini input::placeholder { color: #5a6570; }
        .modal-card .row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; padding: 7px 0; border-top: 1px solid rgba(255,255,255,.05); }
        .modal-card .row .l { font-size: .914rem; color: #c7d0d9; flex: 0 0 auto; }
        .modal-card .sub { font-size: .823rem; color: #6b7784; line-height: 1.4; margin: 0; }
        .modal-card .act { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; padding-top: 10px; border-top: 1px solid rgba(255,255,255,.05); align-items: center; }
        .modal-card .act.lay { justify-content: flex-start; border-top: 0; padding-top: 2px; }
        .modal-card .meta { font-size: .72rem; color: #6b7784; }
        .wintile { background: rgba(255,255,255,.03); border: 1px solid rgba(255,255,255,.06); border-radius: 12px; padding: 10px 14px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 8px; }
        .wintile .days { display: inline-flex; border: 1px solid rgba(255,255,255,.12); border-radius: 999px; overflow: hidden; }
        .wintile .days button { border: 0; border-radius: 0; background: transparent; padding: 5px 0; width: 30px; font-size: .68rem; color: #5a6570; cursor: pointer; }
        .wintile .days button + button { border-left: 1px solid rgba(255,255,255,.10); }
        .wintile .days button.a { color: #67e1f7; background: rgba(0,210,245,.10); }
        .wintile .mini input[type=time] { width: 92px; }
        .wintile .mini input[type=number] { width: 70px; }
        .unit { font-size: .72rem; color: #8b98a5; margin-left: -4px; }
        .modal-card button.a { background: rgba(0,210,245,.10); border: 1px solid rgba(0,210,245,.40); color: #67e1f7; border-radius: 999px; }
        .modal-card button.ghost { border-radius: 999px; }
        .card h3 {
          margin: 0 0 8px;
          font-size: 0.85rem;
          font-weight: 500;
          color: var(--secondary-text-color, #aaa);
          text-transform: uppercase;
          letter-spacing: 0.04em;
        }
        .metric {
          font-size: 1.75rem;
          font-weight: 400;
          line-height: 1.2;
        }
        .unit { font-size: 1rem; opacity: 0.7; margin-left: 2px; }
        .sub { font-size: 0.85rem; color: var(--secondary-text-color, #aaa); margin-top: 6px; }
        #hcc-diag-wrap .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 14px; }
        #hcc-diag-wrap .card > h3 { font-size: .72rem; margin-bottom: 4px; }
        #hcc-diag-wrap .metric { font-size: 1.25rem; }
        #hcc-diag-wrap .card { padding: 10px 12px; }
        #hcc-diag-wrap .card .unit { font-size: .8rem; }
        .diag-compact { display: flex; flex-direction: column; gap: 12px; }
        .diag-list {
          display: grid;
          grid-template-columns: repeat(auto-fill, minmax(250px, 1fr));
          gap: 3px 22px;
          font-size: .85rem;
        }
        .diag-item {
          display: flex; align-items: baseline; gap: 7px;
          white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
          
        }
        .diag-item .nm {
          cursor: help; text-decoration: underline dotted #666;
          text-underline-offset: 3px;
          overflow: hidden; text-overflow: ellipsis;
        }
        .diag-kv { display: flex; justify-content: space-between; gap: 12px; }
        .diag-kv .k { color: var(--secondary-text-color, #999); font-size: .8rem; }
        .diag-kv .v { font-weight: 600; font-variant-numeric: tabular-nums; }
        .diag-summary { float: right; font-size: .8rem; color: var(--secondary-text-color,#999); }
        .chips {
          display: flex;
          flex-wrap: wrap;
          gap: 6px;
          margin: 6px 0;
        }
        .chip {
          display: inline-flex;
          align-items: center;
          gap: 6px;
          padding: 4px 6px 4px 12px;
          border-radius: 999px;
          background: var(--secondary-background-color, #1c1c1c);
          border: 1px solid var(--divider-color, #2a2a2a);
          font-size: .85rem;
          max-width: 100%;
        }
        .chip button {
          background: none;
          border: none;
          color: var(--secondary-text-color, #999);
          cursor: pointer;
          padding: 0 4px;
          font-size: .95rem;
          line-height: 1;
        }
        .chip button:hover { color: var(--primary-color, #03a9f4); }
        .occ-add-row {
          display: flex;
          gap: 8px;
          align-items: center;
        }
        .occ-add-row select { flex: 1; }
        .occ-add-row button {
          padding: 8px 14px;
          white-space: nowrap;
        }
        @media (max-width: 620px) {
        }
        .badge {
          display: inline-block;
          padding: 2px 8px;
          border-radius: 999px;
          font-size: 0.75rem;
          font-weight: 600;
          text-transform: uppercase;
        }
        .badge.on { background: #1b5e20; color: #c8e6c9; }
        .badge.off { background: #333; color: #bbb; }
        .badge.heat { background: #e65100; color: #ffe0b2; }
        .ota-wrap { margin-top: 10px; }
        .ota-label { font-size: 12px; color: #9fb3c8; margin-bottom: 4px; }
        .ota-bar {
          height: 8px; border-radius: 4px; overflow: hidden;
          background: #22303f; position: relative;
        }
        .ota-bar i {
          display: block; height: 100%; min-width: 6%;
          background: linear-gradient(90deg, #2196f3, #64b5f6);
          transition: width .6s ease;
        }
        .ota-bar.ind i {
          width: 35% !important;
          animation: ota-slide 1.1s ease-in-out infinite alternate;
        }
        @keyframes ota-slide {
          from { transform: translateX(-40%); }
          to   { transform: translateX(220%); }
        }
        .ota-fail {
          margin-top: 8px; padding: 8px 10px; border-radius: 8px;
          background: #3a1b1b; border: 1px solid #ef5350; color: #ffcdd2;
          font-size: 13px; display: flex; gap: 8px; align-items: flex-start;
        }
        .ota-done { color: #a5d6a7; font-size: 13px; margin-top: 8px; }
        .zones { display: flex; flex-direction: column; gap: 12px; }
        /* Rooms tab — compact cards */

        /* ── PROPOSAL F: glasshouse glow card ───────────────────────────── */
        #hcc-zones-wrap .card.zone.zc2::before {
          content:""; position:absolute; top:-90px; left:8%; width:55%; height:200px;
          border-radius:50%; filter:blur(60px); opacity:.34; pointer-events:none;
        }
        #hcc-zones-wrap .card.zone.zc2 > * { position: relative; z-index: 1; }
        #hcc-zones-wrap .card.zone.zc2-heating::before { background:#ff9d3c; }
        #hcc-zones-wrap .card.zone.zc2-attgt::before   { background:#3ecf8e; opacity:.22; }
        #hcc-zones-wrap .card.zone.zc2-window::before  { background:#4fc3f7; }
        #hcc-zones-wrap .card.zone.zc2-over::before    { background:#4fc3f7; opacity:.16; }
        #hcc-zones-wrap .card.zone.zc2-manual::before  { background:#c9a227; opacity:.18; }
        #hcc-zones-wrap .card.zone.zc2-off::before     { background:#555; opacity:.12; }
        #hcc-zones-wrap .card.zone.zc2.slim {
          padding: 8px 18px 8px 12px; border-radius: 18px;
        }
        #hcc-zones-wrap .card.zone.zc2.slim::before { opacity: .16; }
        /* device tracking — badge + devices-&-links card (mock transfer).
           The badge and the detail card live on the wrapper: the card's
           overflow:hidden clips its own glow and must not clip them. */
        #hcc-zones-wrap .zc2-wrap { position: relative; }
        #hcc-zones-wrap .devwarn {
          position: absolute; top: -10px; right: 14px; width: 28px; height: 28px;
          z-index: 3; display: flex; align-items: center; justify-content: center;
          cursor: pointer;
          filter: drop-shadow(0 0 6px rgba(239,83,80,.4));
        }
        #hcc-zones-wrap .devwarn svg { width: 28px; height: 28px; display: block; }
        #hcc-zones-wrap .devwarn:hover::after {
          content: attr(data-tip); position: absolute; top: 24px; right: -4px; z-index: 70;
          background: rgba(10,14,18,.97); border: 1px solid rgba(239,83,80,.4);
          border-radius: 10px; padding: 8px 12px;
          font-size: .78rem; color: #e8ecf1; white-space: pre; line-height: 1.5;
          box-shadow: 0 10px 30px rgba(0,0,0,.5); text-align: left;
          width: max-content; max-width: 420px;
        }
        #hcc-zones-wrap .devpop {
          position: absolute; top: -12px; right: 36px; z-index: 60;
          width: min(420px, calc(100vw - 48px)); border-radius: 14px;
          background: rgba(10,14,18,.97); border: 1px solid rgba(239,83,80,.4);
          padding: 12px 14px;
          box-shadow: 0 16px 40px rgba(0,0,0,.55);
          text-align: left; font-size: .78rem;
        }
        #hcc-zones-wrap .devpop h4 {
          margin: 0 0 8px; font-size: .6rem; letter-spacing: .2em;
          text-transform: uppercase; color: #ef5350; font-weight: 600;
        }
        #hcc-zones-wrap .devpop .d {
          display: flex; justify-content: space-between; gap: 10px;
          padding: 3px 0; color: #c7d0d9;
        }
        #hcc-zones-wrap .devpop .bad { color: #ef5350; }
        #hcc-zones-wrap .devpop .ok { color: #3ecf8e; }
        #hcc-zones-wrap .zc2-slim-ico {
          width: 32px; height: 32px; border-radius: 10px;
        }
        #hcc-zones-wrap .zc2-slim-ico img.zc-img,
        #hcc-zones-wrap .zc2-slim-ico .zc-vec svg { width: 19px; height: 19px; }
        #hcc-zones-wrap .zc2-slim-ico + .zc2-idcol { min-width: 0; }
        #hcc-zones-wrap .zc2-slim-ico + .zc2-idcol .zc-name { font-size: 1.45rem; }
        #hcc-zones-wrap .card.zone.zc2.slim .zc2-big { font-size: 2rem; }
        #hcc-zones-wrap .card.zone.zc2.slim .zc2-big i.dec { font-size: 1rem; margin-top: .4em; }
        #hcc-zones-wrap .card.zone.zc2.slim .zc2-big i { font-size: .72rem; margin-top: .6em; }
        #hcc-zones-wrap .zc2-tgtchip.slim { padding: 4px 10px; border-radius: 12px; }
        #hcc-zones-wrap .zc2-tgtchip.slim .v { font-size: .95rem; }
        #hcc-zones-wrap .zc2-tgtchip.slim .lbl { font-size: .48rem; }
        #hcc-zones-wrap .card.zone.zc2.slim .zc2-adj button { width: 27px; height: 27px; font-size: .95rem; }
        #hcc-zones-wrap .zc2-chev {
          flex: 0 0 auto; font-size: 1.1rem; color: #5a6570;
          transition: transform .18s ease; line-height: 1;
        }
        #hcc-zones-wrap .zc2-chev.open { transform: rotate(-90deg); color: #8b98a5; }
        #hcc-zones-wrap [data-zone-collapse] { cursor: pointer; }
        #hcc-zones-wrap .card.zone.zc2.slim { cursor: pointer; }
        #hcc-zones-wrap .zc2-head { display: flex; align-items: center; gap: 13px; }
        #hcc-zones-wrap .zc2-head .zc-ico {
          flex: 0 0 auto; width: 44px; height: 44px; border-radius: 14px;
          display: flex; align-items: center; justify-content: center;
          background: rgba(255,255,255,.06); border: 1px solid rgba(255,255,255,.09);
        }
        #hcc-zones-wrap .zc2-head .zc-ico img.zc-img,
        #hcc-zones-wrap .zc2-head .zc-ico .zc-vec svg { width: 26px; height: 26px; }
        #hcc-zones-wrap .zc2-idcol { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
        #hcc-zones-wrap .zc2-head .zc-name {
          font-size: 1.8rem; font-weight: 300; letter-spacing: .02em; line-height: 1.15;
          white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
        }
        #hcc-zones-wrap .zc2-state {
          display: inline-flex; align-items: center; gap: 7px;
          font-size: .6rem; letter-spacing: .26em; text-transform: uppercase; color: #9aa7b5;
        }
        #hcc-zones-wrap .zc2-state .dot {
          width: 7px; height: 7px; border-radius: 50%; background: currentColor;
          box-shadow: 0 0 10px 2px currentColor; flex: 0 0 auto;
        }
        #hcc-zones-wrap .card.zc2-heating .zc2-state { color: #ffb469; }
        #hcc-zones-wrap .card.zc2-attgt .zc2-state   { color: #3ecf8e; }
        #hcc-zones-wrap .card.zc2-window .zc2-state  { color: #4fc3f7; }
        #hcc-zones-wrap .card.zc2-manual .zc2-state  { color: #e0c469; }
        #hcc-zones-wrap .card.zc2-off .zc2-state     { color: #8a949d; }
        #hcc-zones-wrap .zc2-head .spacer { flex: 1; }
        #hcc-zones-wrap .zc2-temp { flex: 0 0 auto; display: flex; align-items: center; gap: 13px; }
        #hcc-zones-wrap .zc2-big {
          font-size: 3.4rem; font-weight: 200; letter-spacing: -.03em; line-height: .95;
          color: #e8ecf1; font-variant-numeric: tabular-nums;
          display: flex; align-items: flex-start; gap: 2px;
        }
        #hcc-zones-wrap .zc2-big i { font-style: normal; font-size: 1rem; font-weight: 200; color: #8b98a5; margin-top: .55em; }
        #hcc-zones-wrap .zc2-big i.dec { font-size: 1.7rem; font-weight: 200; margin-top: .4em; color: #e8ecf1; }
        #hcc-zones-wrap .zc2-tgtchip {
          position: relative; display: inline-flex; flex-direction: column;
          align-items: center; justify-content: center; gap: 0;
          background: rgba(0,210,245,.08); border: 1px solid rgba(0,210,245,.28); border-radius: 16px;
          padding: 7px 14px; cursor: text; align-self: center; box-sizing: border-box;
        }
        #hcc-zones-wrap .zc2-tgtchip .v {
          display: flex; align-items: baseline; gap: 0;
          color: #67e1f7; font-weight: 250; font-size: 1.35rem; line-height: 1.05;
        }
        #hcc-zones-wrap .zc2-tgtchip .v i.dec { font-size: .85rem; }
        #hcc-zones-wrap .zc2-tgtchip .lbl {
          font-size: .55rem; letter-spacing: .24em; text-transform: uppercase;
          color: #67e1f7; margin-top: 1px;
        }
        #hcc-zones-wrap .zc2-tgtchip.muted { border-color: rgba(255,255,255,.1); background: rgba(255,255,255,.03); }
        #hcc-zones-wrap .zc2-tgtchip.muted .v { color: #aeb9c5; }
        #hcc-zones-wrap .zc2-tgtchip.muted .lbl { color: #8b98a5; }
        #hcc-zones-wrap .zc2-adj { display: flex; flex-direction: row; gap: 8px; margin-left: 2px; }
        #hcc-zones-wrap .zc2-adj button {
          width: 34px; height: 34px; border-radius: 50%;
          border: 1px solid rgba(255,255,255,.12); background: rgba(255,255,255,.05);
          color: #e8ecf1; font-size: 1.15rem; font-weight: 300; cursor: pointer;
          display: inline-flex; align-items: center; justify-content: center;
          padding: 0; line-height: 1; flex: 0 0 auto;
        }
        #hcc-zones-wrap .zc2-adj button:hover { background: rgba(255,255,255,.11); border-color: rgba(255,255,255,.25); }
        #hcc-zones-wrap .zc2-chartwrap { margin-top: 4px; }
        #hcc-zones-wrap .zc2-chartwrap svg {
          background: transparent !important;   /* wave sits on the glass, no box */
        }
        #hcc-zones-wrap .zc2-pills { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; }
        #hcc-zones-wrap .zc2-fpill {
          display: inline-flex; align-items: center; gap: 6px;
          font-size: .68rem; color: #aeb9c5;
          background: rgba(255,255,255,.05); border: 1px solid rgba(255,255,255,.075);
          border-radius: 999px; padding: 4px 11px;
        }
        #hcc-zones-wrap .zc2-fpill .pdot { width: 6px; height: 6px; border-radius: 50%; background: #4fc3f7; flex: 0 0 auto; }
        #hcc-zones-wrap .zc2-fpill .v { color: #e8ecf1; font-weight: 500; }
        #hcc-zones-wrap .zc2-fpill.low { color: #ff9d9d; }
        #hcc-zones-wrap .zc2-fpill.dim { color: #8b98a5; opacity: .75; }
        #hcc-zones-wrap .zc2-fpill.low .pdot { background: #ef5350; box-shadow: 0 0 8px 1px #ef535088; }
        #hcc-zones-wrap .zc2-fpill.warn { color: #ffcc80; }
        #hcc-zones-wrap .zc2-fpill.warn .pdot { background: #ffb74d; box-shadow: 0 0 8px 1px #ffb74d88; }
        #hcc-zones-wrap .zc-chart { min-width: 0; }
        #hcc-zones-wrap .zc-chart-cap { display: none; }
        #hcc-zones-wrap .zc-chips { display: flex; gap: 7px; flex-wrap: wrap; }
        #hcc-zones-wrap .zc-chip {
          background: rgba(255,255,255,.045); border: 1px solid rgba(255,255,255,.08);
          color: #c7d0d9; border-radius: 999px;
          font-size: .72rem; padding: 5px 14px; cursor: pointer;
        }
        #hcc-zones-wrap .zc-chip:hover { border-color: rgba(255,255,255,.22); color: #fff; }
        #hcc-zones-wrap .zc-chip.on { background: #67e1f714; border-color: #67e1f766; color: #67e1f7; }
        #hcc-zones-wrap .zc2-foot { display: flex; align-items: center; gap: 10px; margin-top: 12px; flex-wrap: wrap; }
        #hcc-zones-wrap .zc2-foot .spacer { flex: 1; }
        #hcc-zones-wrap .zc2-foot .acts { display: flex; gap: 7px; }
        #hcc-zones-wrap .zc2-foot .acts .z-tg {
          background: rgba(255,255,255,.045); border: 1px solid rgba(255,255,255,.08);
          color: #c7d0d9; border-radius: 999px; font-size: .72rem; padding: 5px 14px; cursor: pointer;
        }
        #hcc-zones-wrap .zc2-foot .acts .z-tg:hover { border-color: rgba(255,255,255,.25); color: #fff; }
        #hcc-zones-wrap .zc2-headacts { display: flex; gap: 7px; align-items: center; }
        #hcc-zones-wrap .zc2-icobtn {
          width: 34px; height: 34px; border-radius: 50%; cursor: pointer;
          background: rgba(255,255,255,.055); border: 1px solid rgba(255,255,255,.09);
          color: #aeb9c5; font-size: 1rem;
          display: inline-flex; align-items: center; justify-content: center;
        }
        #hcc-zones-wrap .zc2-icobtn svg {
          width: 15px; height: 15px; display: block; margin: 0 !important;
        }
        #hcc-zones-wrap .zc2-icobtn:hover { background: rgba(255,255,255,.1); color: #fff; }
        #hcc-zones-wrap .zc2-icobtn.red:hover { color: #ff8a80; border-color: #ef535055; }
        /* The insights fold, collapsed to its icon button: the fold's
           card chrome (the .e-fold tile + border + padding) painted a
           SQUARE BOX around the round icon while its siblings are
           circles. Shed the chrome while closed; the open fold keeps
           the card look for the insights panel. */
        #hcc-zones-wrap .zc2 details.zc-ins.e-fold:not([open]) {
          background: none; border: none; padding: 0;
        }
        #hcc-zones-wrap .zc2 details.zc-ins.e-fold:not([open]) summary {
          width: 34px; height: 34px;
        }

        #hcc-zones-wrap .card.zone {
          display: block;
          position: relative;
          overflow: hidden;
          border-radius: 26px;
          padding: 20px 24px 16px;
          background: linear-gradient(160deg, rgba(255,255,255,.055), rgba(255,255,255,.018) 55%, rgba(0,0,0,.14));
          border: 1px solid rgba(255,255,255,.075);
          box-shadow: 0 18px 50px rgba(0,0,0,.45), inset 0 1px 0 rgba(255,255,255,.09);
        }

        /* mode pill — passive indicator, top-right */
        .mode-pill {
          position: absolute; top: 10px; right: 12px;
          font-size: .68rem; letter-spacing: .06em; text-transform: uppercase;
          padding: 3px 10px; border-radius: 999px;
          border: 1px solid var(--divider-color, #333);
          background: var(--secondary-background-color, #16181c);
          opacity: .9; pointer-events: none; z-index: 2;
        }
        .mode-pill.smart { color: #4fc3f7; border-color: #4fc3f755; }
        .mode-pill.valve { color: #9fce6a; border-color: #9fce6a55; }
        .mode-pill.floor { color: #ce93d8; border-color: #ce93d855; }
        .mode-pill.manual { color: #ffb74d; border-color: #ffb74d55; }

        /* 3-col: info | centered tall thermostat | rail under pill */
        /* ── room card per the 2026-12-03 approved design ─────────── */
        #hcc-zones-wrap .zc-head {
          display: flex; align-items: flex-start; gap: 6px; min-width: 0;
        }
        #hcc-zones-wrap .zc-ico { margin-top: 0; }
        #hcc-zones-wrap .zc-name { margin-top: 0; }
        #hcc-zones-wrap .zc-heat {
          margin-top: 3px;   /* sits on the upper side of the name text */
          font-size: 7px; padding: 1px 6px;
        }
        #hcc-zones-wrap .zc-window {
          margin-top: 3px;   /* next to the HEATING pill, same size */
          font-size: 7px; padding: 1px 6px;
          border-radius: 999px; letter-spacing: .04em;
        }
        #hcc-zones-wrap .zc-ico {
          width: 30px; height: 34px; flex: 0 0 auto;
          display: flex; align-items: center; justify-content: center;
        }
        #hcc-zones-wrap .zc-vec {
          display: inline-flex; width: 100%; height: 100%;
        }
        #hcc-zones-wrap .zc-ico img, #hcc-zones-wrap .zc-ico svg,
        #hcc-zones-wrap .zc-img, #hcc-zones-wrap .zc-vec svg {
          width: 100%; height: 100%; object-fit: contain;
        }
        #hcc-zones-wrap .zc-name {
          font-size: 1.55rem; font-weight: 700; line-height: 34px;
          white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
        }
        #hcc-zones-wrap .zc-heat {
          border-radius: 999px;
          letter-spacing: .04em;
        }
        #hcc-zones-wrap .zc-sub {
          font-size: 11px; color: var(--secondary-text-color, #999);
          margin: 2px 0 6px; display: flex; flex-wrap: wrap; gap: 0 4px;
          align-items: center;
        }
        #hcc-zones-wrap .zc-groups { display: flex; gap: 10px; flex-wrap: wrap; }
        #hcc-zones-wrap .zc-gcard {
          border: 1px dashed #333a42; border-radius: 8px;
          padding: 4px 8px 6px; min-width: 104px;
        }
        #hcc-zones-wrap .zc-gcap {
          display: block; text-align: center; text-transform: uppercase;
          font-size: 10px; font-weight: 700; letter-spacing: .07em;
          color: #6d7883; margin-bottom: 4px;
        }
        #hcc-zones-wrap .zc-info-rows {
          display: flex; flex-direction: column; gap: 2px;
        }
        #hcc-zones-wrap .zc-grow {
          font-size: 9px; color: var(--secondary-text-color, #999);
          line-height: 14px; white-space: nowrap;
        }
        #hcc-zones-wrap .zc-grow.zc-low { color: #ef9a9a; }
        #hcc-zones-wrap .zc-stack {
          display: flex; flex-direction: column; gap: 6px;
          align-items: stretch;
        }
        #hcc-zones-wrap .zc-stack > button,
        #hcc-zones-wrap .zc-stack > details { width: 110px; }
        #hcc-zones-wrap .zc-stack > button { height: 30px; padding: 0 12px; }
        #hcc-zones-wrap .zc-stack > details,
        #hcc-zones-wrap .zc-stack > details > summary {
          list-style: none;
        }
        #hcc-zones-wrap .zc-stack > details > summary::-webkit-details-marker,
        #hcc-zones-wrap .zc-stack > details > summary::marker {
          content: ""; display: none;
        }
        #hcc-zones-wrap .zc-stack > details > summary {
          display: flex; align-items: center; justify-content: center;
          white-space: nowrap; padding: 0 12px; cursor: pointer;
          font-size: 16px;
          height: 30px; box-sizing: border-box;
        }
        #hcc-zones-wrap .zc-stack > details > summary::-webkit-details-marker {
          display: none;
        }
        #hcc-zones-wrap .zc-ins { position: relative; }
        #hcc-zones-wrap .zc-ins .z-ins-panel {
          position: absolute; bottom: calc(100% + 10px); right: 0; top: auto; z-index: 20;
          width: min(320px, 78vw); background: rgba(10,14,18,.97);
          border: 1px solid rgba(255,255,255,.12); border-radius: 14px;
          padding: 10px 14px; font-size: .72rem;
          color: #aeb9c5; line-height: 1.55;
          box-shadow: 0 18px 40px rgba(0,0,0,.5);
        }
        #hcc-zones-wrap .zc-red { border-color: #ef5350; color: #ef5350; }
        #hcc-zones-wrap .zc-red:hover { background: rgba(239, 83, 80, .12); }

        #hcc-zones-wrap .z-main {
          display: grid;
          /* two equal slack columns: the temperature cluster (middle,
             auto) sits exactly on the card's horizontal centre, while
             the info column hugs the left edge and the rail the right */
          grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
          align-items: center;
          gap: 12px;
          min-height: 0;
          min-width: 0;
        }
        #hcc-zones-wrap .z-info {
          justify-self: start;
          align-self: stretch;
          min-width: 0;
          max-width: 100%;
          padding-right: 8px;
          display: flex;
          flex-direction: column;
          justify-content: space-between;
          gap: 8px;
        }
        #hcc-zones-wrap .z-left {
          justify-self: center;
          align-self: center;
          display: flex;
          align-items: center;
        }
        /* right area: MODE/PROFILE column | button stack — side by side,
           vertically centred, as the approved design lays them */
        #hcc-zones-wrap .z-rail {
          justify-self: end;
          align-self: center;
          display: grid;
          grid-template-columns: auto auto;
          gap: 8px 20px;
          align-items: center;
          box-sizing: border-box;
        }
        #hcc-zones-wrap .z-ddcol { display: flex; flex-direction: column; gap: 6px; }
        #hcc-zones-wrap .z-ddrow {
          display: grid;
          grid-template-columns: 130px;
          gap: 6px 8px;
          align-items: end;
        }
        #hcc-zones-wrap .z-ddrow > div {
          min-width: 0;
        }
        /* Schedule chip lives INSIDE the Mode cell (before the dropdown):
           the z-ddrow grid keeps its two columns and the card's row
           structure is untouched — the icon only narrows the select a
           little within its own cell. */
        #hcc-zones-wrap .z-mode-row {
          display: flex;
          gap: 6px;
          align-items: center;
        }
        #hcc-zones-wrap .z-mode-row .sched-chip {
          flex: 0 0 30px;
          width: 30px;
          min-width: 30px;
          box-sizing: border-box;
          padding: 3px 0; font-size: .78rem; height: 24px;
          text-align: center;
          white-space: nowrap;
          background: var(--secondary-background-color, #16181c);
        }
        #hcc-zones-wrap .z-mode-row select {
          flex: 1;
          min-width: 0;
        }
        #hcc-zones-wrap .z-ddrow button {
          width: 72px;
          box-sizing: border-box;
          padding: 3px 6px; font-size: .78rem; height: 24px;
          white-space: nowrap;
          background: var(--secondary-background-color, #16181c);
        }
        #hcc-zones-wrap .z-ddrow select {
          width: 100%;
          max-width: 100%;
          box-sizing: border-box;
          height: 24px; padding-top: 0; padding-bottom: 0;
        }
        .z-lbl {
          font-size: .62rem; letter-spacing: .07em; text-transform: uppercase;
          color: var(--secondary-text-color, #999); margin-top: 0;
          display: block;
        }
        #hcc-zones-wrap .z-insights { max-width: 100%; }
        @media (max-width: 720px) {
          /* ── room card per the 2026-12-03 approved design ─────────── */
        #hcc-zones-wrap .zc-head {
          display: flex; align-items: flex-start; gap: 6px; min-width: 0;
        }
        #hcc-zones-wrap .zc-ico { margin-top: 0; }
        #hcc-zones-wrap .zc-name { margin-top: 0; }
        #hcc-zones-wrap .zc-heat {
          margin-top: 3px;   /* sits on the upper side of the name text */
          font-size: 7px; padding: 1px 6px;
        }
        #hcc-zones-wrap .zc-window {
          margin-top: 3px;   /* next to the HEATING pill, same size */
          font-size: 7px; padding: 1px 6px;
          border-radius: 999px; letter-spacing: .04em;
        }
        #hcc-zones-wrap .zc-ico {
          width: 30px; height: 34px; flex: 0 0 auto;
          display: flex; align-items: center; justify-content: center;
        }
        #hcc-zones-wrap .zc-vec {
          display: inline-flex; width: 100%; height: 100%;
        }
        #hcc-zones-wrap .zc-ico img, #hcc-zones-wrap .zc-ico svg,
        #hcc-zones-wrap .zc-img, #hcc-zones-wrap .zc-vec svg {
          width: 100%; height: 100%; object-fit: contain;
        }
        #hcc-zones-wrap .zc-name {
          font-size: 1.55rem; font-weight: 700; line-height: 34px;
          white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
        }
        #hcc-zones-wrap .zc-heat {
          border-radius: 999px;
          letter-spacing: .04em;
        }
        #hcc-zones-wrap .zc-sub {
          font-size: 11px; color: var(--secondary-text-color, #999);
          margin: 2px 0 6px; display: flex; flex-wrap: wrap; gap: 0 4px;
          align-items: center;
        }
        #hcc-zones-wrap .zc-groups { display: flex; gap: 10px; flex-wrap: wrap; }
        #hcc-zones-wrap .zc-gcard {
          border: 1px dashed #333a42; border-radius: 8px;
          padding: 4px 8px 6px; min-width: 104px;
        }
        #hcc-zones-wrap .zc-gcap {
          display: block; text-align: center; text-transform: uppercase;
          font-size: 10px; font-weight: 700; letter-spacing: .07em;
          color: #6d7883; margin-bottom: 4px;
        }
        #hcc-zones-wrap .zc-info-rows {
          display: flex; flex-direction: column; gap: 2px;
        }
        #hcc-zones-wrap .zc-grow {
          font-size: 9px; color: var(--secondary-text-color, #999);
          line-height: 14px; white-space: nowrap;
        }
        #hcc-zones-wrap .zc-grow.zc-low { color: #ef9a9a; }
        #hcc-zones-wrap .zc-stack {
          display: flex; flex-direction: column; gap: 6px;
          align-items: stretch;
        }
        #hcc-zones-wrap .zc-stack > button,
        #hcc-zones-wrap .zc-stack > details { width: 110px; }
        #hcc-zones-wrap .zc-stack > button { height: 30px; padding: 0 12px; }
        #hcc-zones-wrap .zc-stack > details,
        #hcc-zones-wrap .zc-stack > details > summary {
          list-style: none;
        }
        #hcc-zones-wrap .zc-stack > details > summary::-webkit-details-marker,
        #hcc-zones-wrap .zc-stack > details > summary::marker {
          content: ""; display: none;
        }
        #hcc-zones-wrap .zc-stack > details > summary {
          display: flex; align-items: center; justify-content: center;
          white-space: nowrap; padding: 0 12px; cursor: pointer;
          font-size: 16px;
          height: 30px; box-sizing: border-box;
        }
        #hcc-zones-wrap .zc-stack > details > summary::-webkit-details-marker {
          display: none;
        }
        #hcc-zones-wrap .zc-ins { position: relative; }
        #hcc-zones-wrap .zc-ins .z-ins-panel {
          position: absolute; bottom: calc(100% + 10px); right: 0; top: auto; z-index: 20;
          width: min(320px, 78vw); background: rgba(10,14,18,.97);
          border: 1px solid rgba(255,255,255,.12); border-radius: 14px;
          padding: 10px 14px; font-size: .72rem;
          color: #aeb9c5; line-height: 1.55;
          box-shadow: 0 18px 40px rgba(0,0,0,.5);
        }
        #hcc-zones-wrap .zc-red { border-color: #ef5350; color: #ef5350; }
        #hcc-zones-wrap .zc-red:hover { background: rgba(239, 83, 80, .12); }

        #hcc-zones-wrap .z-main {
            grid-template-columns: 1fr;
            min-height: 0;
          }
          #hcc-zones-wrap .z-left { justify-self: center; }
          #hcc-zones-wrap .z-rail {
            width: 100%;
            padding-top: 8px;
            align-self: stretch;
          }
        }

        /* thermostat-style 2-row button cluster — fills card height */
        #hcc-zones-wrap .temp-input,
        #hcc-zones-wrap input[type="number"].z-bigtemp {
          -moz-appearance: textfield;
          appearance: textfield;
        }
        #hcc-zones-wrap .temp-input::-webkit-outer-spin-button,
        #hcc-zones-wrap .temp-input::-webkit-inner-spin-button,
        #hcc-zones-wrap input[type="number"]::-webkit-outer-spin-button,
        #hcc-zones-wrap input[type="number"]::-webkit-inner-spin-button {
          -webkit-appearance: none; margin: 0;
        }
        .z-temp-grid {
          display: flex;
          gap: 5px;
          align-items: stretch;
          width: fit-content;
        }
        /* the button columns are FIXED: 88px wide, 97px tall (two 46px
           rows + the 5px gap). Nothing inside .zc-tile can resize them
           — the tile is an independent sibling block. */
        #hcc-zones-wrap .zc-col {
          display: flex; flex-direction: column; gap: 5px;
          width: 80px; flex: 0 0 80px; height: 81px;
        }
        #hcc-zones-wrap .zc-col button {
          width: 100%; flex: 1 1 0; min-height: 0;
          padding: 2px 4px;
        }
        .z-temp-grid .zc-tile {
          position: relative;
          height: 81px; min-width: 96px;
          display: flex; flex-direction: column;
          align-items: center; justify-content: flex-start;
          background: #0d0f12; border-radius: 8px;
          padding-top: 6px;
        }
        #hcc-zones-wrap .zc-tile-temps {
          display: flex; align-items: baseline; justify-content: center;
          gap: 4px; width: 100%;
        }
        #hcc-zones-wrap .zc-cur-int {
          font-size: 2.2rem; font-weight: 600; color: #fff; line-height: 1;
        }
        #hcc-zones-wrap .zc-cur-dec {
          font-size: 1.1rem; font-weight: 600; color: #fff; line-height: 1.2;
        }
        #hcc-zones-wrap .zc-slash {
          color: var(--secondary-text-color, #999); font-size: 1rem;
          align-self: center;
        }
        #hcc-zones-wrap .zc-tgt-wrap { position: relative; display: inline-block; }
        #hcc-zones-wrap .zc-tgt-mirror {
          display: inline-block; white-space: nowrap;
        }
        #hcc-zones-wrap .zc-tgt-int {
          font-size: 2.2rem; font-weight: 600;
          color: var(--cyan, #00b8d9); line-height: 1;
        }
        #hcc-zones-wrap .zc-tgt-dec {
          font-size: 1.1rem; font-weight: 600;
          color: var(--cyan, #00b8d9); line-height: 1.2;
        }
        #hcc-zones-wrap input.z-bigtemp {
          position: absolute; top: 0; left: 0; width: 100%; height: 100%;
          background: transparent; border: none; padding: 0; margin: 0;
          color: transparent; caret-color: var(--cyan, #00b8d9);
          font-size: 2.2rem; font-weight: 600; text-align: center;
        }
        .z-temp-grid .zc-tile-temps {
          display: flex; align-items: center; justify-content: center;
          gap: 2px; width: 100%;
        }

        .z-temp-grid .zc-tile-meta {
          position: absolute; bottom: 5px; left: 4px; right: 4px;
          text-align: center; font-size: 9px; line-height: 12px;
          color: var(--secondary-text-color, #999); pointer-events: none;
        }
        .z-temp-grid .z-tg { padding: 2px 8px; }
        .z-row2 {
          display: flex; gap: 6px; align-items: center;
          margin-top: 8px; flex-wrap: wrap;
        }
        .z-row2 select { padding: 4px 8px; }

        #hcc-zones-wrap .zones { gap: 14px; }
        #hcc-zones-wrap .floor-head { margin-bottom: 6px; }
        #hcc-zones-wrap .card {
          padding: 10px 14px;
        }
        #hcc-zones-wrap .zone-title { font-size: 1rem; }
        #hcc-zones-wrap .zone-meta { margin-top: 2px; font-size: 0.8rem; }
        #hcc-zones-wrap .controls button,
        #hcc-zones-wrap .temp-row button { padding: 4px 10px; }
        #hcc-zones-wrap .controls select { padding: 4px 8px; }
        .z-insights { margin-top: 2px; font-size: .78rem; color: var(--secondary-text-color,#aaa); }
        .z-guidance { font-size: .78rem; }
        .z-insights summary {
          cursor: pointer; user-select: none;
          list-style: none;
        }

        .zone {
          display: grid;
          grid-template-columns: 1fr auto;
          gap: 12px;
          align-items: center;
        }
        @media (max-width: 640px) {
          .zone { grid-template-columns: 1fr; }
          .controls { flex-wrap: wrap; }
          .temp-row { flex-wrap: wrap; }
          .row { flex-wrap: wrap; }
          .row label { flex: 0 0 100%; margin-bottom: 4px; }
          header { gap: 8px; }
          h1 { font-size: 1.2rem; }
        }
        .board-binding .row {
          background: rgba(255,255,255,.03);
          border: 1px solid rgba(255,255,255,.06);
          border-radius: 12px;
          padding: 10px 14px;
        }
        .board-binding .row label { flex: 0 0 130px; font-size: .82rem; color: #c7d0d9; }
        .board-binding .zone-title {
          font-weight: 300; letter-spacing: .02em; font-size: 1.2rem;
        }
        .badge {
          background: rgba(255,255,255,.05); border: 1px solid rgba(255,255,255,.1);
          color: #9aa7b5; border-radius: 999px; padding: 2px 10px;
          font-size: .6rem; letter-spacing: .16em; text-transform: uppercase;
        }
        .badge.on { color: #3ecf8e; border-color: rgba(62,207,142,.35); background: rgba(62,207,142,.08); }
        .zone-title { font-size: 1.1rem; font-weight: 500; }
        .zone-meta { font-size: 0.85rem; color: var(--secondary-text-color, #aaa); margin-top: 4px; }
        .batt {
          font-size: 0.72rem;
          opacity: 0.85;
          white-space: nowrap;
          cursor: default;
        }
        .batt.low { color: #ef9a9a; opacity: 1; font-weight: 600; }
        .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
        button, select, input[type="number"] {
          font: inherit;
        }
        button {
          cursor: pointer;
          background: var(--primary-color, #03a9f4);
          color: var(--text-primary-color, #fff);
          border: none;
          font-weight: 500;
        }
        button.ghost,
        summary.ghost {
          background: transparent;
          color: var(--primary-color, #03a9f4);
          border: 1px solid var(--primary-color, #03a9f4);
        }
        summary.ghost { border-radius: 8px; }
        button:disabled { opacity: 0.5; cursor: default; }
        .row { display: flex; align-items: center; gap: 10px; margin-top: 8px; }
        .row label { flex: 0 0 130px; font-size: 0.9rem; }
        .row input, .row select {
          flex: 1; min-width: 0;
          font: inherit;
        }
        .temp-row { display: flex; align-items: center; gap: 6px; }
        .temp-row input { width: 72px; }
        .error {
          background: #b71c1c33;
          border: 1px solid #ef5350;
          color: #ffcdd2;
          padding: 12px 16px;
          border-radius: 8px;
          margin-bottom: 16px;
        }
        .notice {
          background: #1b5e2033;
          border: 1px solid #66bb6a;
          color: #c8e6c9;
          padding: 12px 16px;
          border-radius: 8px;
          margin-bottom: 16px;
        }
        .empty {
          text-align: center;
          padding: 48px 16px;
          color: var(--secondary-text-color, #aaa);
        }
        .placeholder {
          opacity: 0.85;
          line-height: 1.5;
        }
        .placeholder ul { text-align: left; max-width: 480px; margin: 16px auto; }
        footer {
          margin-top: auto;
          position: sticky;
          bottom: 0;
          padding: 14px 20px;
          background: rgba(10,12,14,.92);
          backdrop-filter: blur(10px);
          border-top: 1px solid rgba(255,255,255,.07);
          font-size: 0.85rem;
          color: var(--secondary-text-color, #aaa);
          display: flex;
          flex-wrap: wrap;
          gap: 12px 20px;
        }
        footer a { color: var(--primary-color, #03a9f4); }
        .refresh { margin-left: auto; }

        /* ── Floor plan ─────────────────────────────────────────── */
        .fp-floor-label {
          font-size: .8rem; letter-spacing: .08em; text-transform: uppercase;
          color: var(--secondary-text-color, #aaa); margin: 14px 0 4px;
        }
        .fp-svg { width: 100%; height: auto; display: block; }
        .fp-room { cursor: pointer; }
        .fp-room rect.r {
          rx: 10; ry: 10;
          stroke: var(--divider-color, #333); stroke-width: 1.5;
          transition: filter .15s;
        }
        .fp-room:hover rect.r { filter: brightness(1.35); }
        .fp-room.manual rect.r { stroke-dasharray: 6 4; }
        .fp-name { font-size: 13px; font-weight: 600; fill: #fff; }
        .fp-temp { font-size: 20px; font-weight: 700; fill: #fff; }
        .fp-sub  { font-size: 11px; fill: rgba(255,255,255,.75); }
        .fp-badge { font-size: 11px; }
        .fp-batt { font-size: 10px; fill: rgba(255,255,255,.8); }
        .fp-batt-low { fill: #ff9e9e; font-weight: 600; }
        .fp-flash { animation: fpflash 1.6s ease-out 2; }
        @keyframes fpflash { 0%,100% { outline: none; } 40% { box-shadow: 0 0 0 3px var(--primary-color,#03a9f4) inset; } }

        /* ── month heatmap (Energy) ── */
        .hm-card { padding: 12px 16px; overflow: hidden; }
        #hcc-stats-wrap { font-family: system-ui, -apple-system, 'Segoe UI', sans-serif; }
        #hcc-live { font-family: system-ui, -apple-system, 'Segoe UI', sans-serif; }
        .hm-row { display: flex; gap: 4px; }
        .hm-cell {
          flex: 0 0 30px; width: 30px; height: 34px; border-radius: 7px;
          outline: 1px solid rgba(255,255,255,.05);
          transition: transform .12s ease;
        }
        .hm-cell:hover { transform: scale(1.14); outline-color: rgba(255,255,255,.35); }
        .hm-cap {
          display: flex; justify-content: space-between; margin-top: 8px;
          font-size: .55rem; letter-spacing: .22em; text-transform: uppercase; color: #5a6570;
        }

        /* ── the primary action, in the Rooms language ── */
        .e-primary {
          background: rgba(0,210,245,.10);
          border: 1px solid rgba(0,210,245,.40);
          color: #67e1f7;
          border-radius: 999px;
          padding: 9px 20px;
          font-size: .82rem;
          transition: background .15s, border-color .15s;
        }
        .e-primary:hover { background: rgba(0,210,245,.18); border-color: rgba(0,210,245,.6); }

        /* ── System cockpit: strip, deck tiles, gauges ── */
        .sys-strip {
          display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
          padding: 12px 18px; border-radius: 16px;
          background: rgba(255,255,255,.03); border: 1px solid rgba(255,255,255,.07);
          margin-bottom: 12px;
        }
        #hcc-device-wrap, #hcc-diag-wrap {
          font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;
        }
        /* the chrome is shared markup — one style on every tab */
        .wrap header,
        .wrap .tabs,
        .wrap footer,
        #hcc-tab-hint {
          font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;
        }
        /* the Diagnostics region renders at the mock's sizes: its rem values
           were authored for a 16px root; scoped rescale ×16/14 */
        #hcc-diag-wrap .card { border-radius: 12px; }
        #hcc-diag-wrap .card h3 { font-size: .971rem; }
        #hcc-diag-wrap .diag-summary { font-size: .914rem; }
        #hcc-diag-wrap p.sub, #hcc-diag-wrap .sub { font-size: .823rem; color: #6b7784; }
        #hcc-diag-wrap table { font-size: .937rem; }
        #hcc-diag-wrap .diag-item { font-size: .937rem; }
        #hcc-diag-wrap .metric { font-size: 1.097rem; font-weight: 400; }

        /* badge.heat (DEMO) in the glasshouse amber — every tab */
        .badge.heat {
          color: #ffb469; background: rgba(255,157,60,.12);
          border-color: rgba(255,157,60,.35);
        }
        .sys-strip { flex-direction: column; align-items: stretch; gap: 10px; }
        .sys-strip .ghost { font-size: .891rem; color: #e8ecf1; border-radius: 999px; padding: 8px 16px; }   /* the mock's .78rem @16px root */
        .strip-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
        .strip-row.actions { margin-top: -4px; }
        .sys-strip .bname { font-size: 1.314rem; font-weight: 300; }
        /* reference sliders: cyan fill · white track · white thumb */
        .sys-deck input[type="range"] {
          flex: 0 1 194px; min-width: 120px;  /* shrinks so "now" stays on the line */
          accent-color: #00d2f5;
          padding: 0; border: 0; background: transparent;
        }
        .sys-strip .sys-meta { font-size: 0.823rem; color: #6b7784; letter-spacing: .04em; }
        .sys-strip .zc-red { border-color: rgba(239,83,80,.45); color: #ef5350; }
        .sys-strip .zc-red:hover { background: rgba(239,83,80,.12); border-color: #ef5350; color: #ff8a80; }
        .sys-strip .sp { margin-left: auto; }
        .sys-cols { display: grid; grid-template-columns: 1.15fr .85fr; gap: 12px; align-items: stretch; }
        .sys-cols .card.deck {
          padding: 14px 18px; border-radius: 18px;
          background: linear-gradient(160deg, rgba(255,255,255,.04), rgba(255,255,255,.016) 55%, rgba(0,0,0,.1));
          border: 1px solid rgba(255,255,255,.07);
        }
        .sys-cols > div:first-child { display: flex; flex-direction: column; }
        .sys-deck { flex: 1; align-content: space-between; }
        .col-right { display: flex; flex-direction: column; justify-content: space-between; }
        .col-right .sub { color: #6b7784; font-size: .823rem; }
        .col-right .card.gauge {
          padding: 14px 18px; border-radius: 18px;
        }
        .col-right .card.gauge .gcap b { color: #c7d0d9; }
        .col-right .card.gauge .gcap { margin-bottom: 4px; }
        .col-right .card.gauge p.sub { margin: 2px 0; }
        .col-right .card.gauge { margin-bottom: 12px; }
        .col-right .card.gauge {
          background: linear-gradient(160deg, rgba(255,255,255,.045), rgba(255,255,255,.02) 55%, rgba(0,0,0,.1));
          border: 1px solid rgba(255,255,255,.07);
        }
        .sys-deck .tile {
          background: rgba(255,255,255,.03);
          border: 1px solid rgba(255,255,255,.06);
        }
        .col-right .metric {
          font-size: 30.4px; font-weight: 200; letter-spacing: -.02em;
          color: #e8ecf1; font-variant-numeric: tabular-nums; line-height: 1.15;
        }
        .col-right .metric .unit { font-size: 0.971rem; color: #8b98a5; }
        .gcap {
          display: flex; align-items: baseline; justify-content: space-between;
          gap: 10px; margin-bottom: 6px;
          font-size: 0.663rem; letter-spacing: .22em; text-transform: uppercase; color: #5a6570;
        }
        .gcap b { color: #e8ecf1; font-weight: 500; letter-spacing: .02em; text-transform: none;
          font-size: 0.914rem; font-variant-numeric: tabular-nums; }
        .sys-deck { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
        .sys-deck .tile {
          background: rgba(255,255,255,.03); border: 1px solid rgba(255,255,255,.06);
          border-radius: 12px; padding: 10px 14px;
          display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
        }
        .sys-deck .tile.col { flex-direction: column; align-items: stretch; gap: 6px; }
        /* setpoint rows: one line at desktop width — the slider shrinks into
           the slack instead of pushing "now" onto its own line (the mock's
           row fits its 546px content; the bench gives the tile ~520px) */
        .sys-deck .tile.wide:not(.col) { flex-wrap: nowrap; }
        .sys-deck .tile.wide .now { flex: 0 0 auto; white-space: nowrap; }
        .sys-deck .tile-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
        .sys-deck .l { font-size: 0.914rem; color: #c7d0d9; flex: 0 0 128px; }
        .sys-deck .now { margin-left: auto; font-size: 0.823rem; color: #8b98a5; }
        .sys-deck .now b { color: #e8ecf1; font-weight: 500; }
        .sys-deck .seg { display: inline-flex; border: 1px solid rgba(255,255,255,.12); border-radius: 999px; overflow: hidden; align-self: flex-start; }
        .sys-deck .seg button {
          border: 0; border-radius: 0; background: transparent;
          padding: 7px 18px; font-size: 0.891rem; color: #9aa7b5;
        }
        .sys-deck .seg button + button { border-left: 1px solid rgba(255,255,255,.12); }
        .sys-deck .seg button:hover { color: #e8ecf1; background: rgba(255,255,255,.05); }
        .sys-deck .seg button.a { color: #67e1f7; background: rgba(0,210,245,.10); }

        .sys-deck .tile.wide { grid-column: 1 / -1; }
        .sys-deck .tile button { font-size: .893rem; }   /* the mock's .78rem @16px root */
        .sys-deck .curve-row { flex-direction: column; align-items: stretch; gap: 6px; }
        .sys-deck .curve-row .l { flex: 0 0 auto; }
        .curve-fields { display: flex; gap: 14px; align-items: flex-end; flex-wrap: wrap; }
        .curve-fields .mini { display: inline-flex; flex-direction: column; gap: 3px; }
        .curve-fields .mini i {
          font-style: normal; font-size: 0.629rem; letter-spacing: .18em;
          text-transform: uppercase; color: #5a6570;
        }
        .curve-fields .mini input { width: 62px; min-width: 0; padding: 7px 8px; }
        .curve-fields .a { padding: 8px 14px; margin-left: auto; }
        @media (max-width: 850px) { .sys-cols { grid-template-columns: 1fr; } }

        /* ── compact control deck (System) ── */
        .ctl-grid {
          display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
          gap: 10px;
        }
        .ctl-grid .row {
          margin-top: 0 !important;
          flex-wrap: wrap;          /* never spill outside the tile */
          row-gap: 6px;
        }
        .ctl-grid .row input[type="number"],
        .ctl-grid .row button,
        .ctl-grid .row span { flex: 0 0 auto; }
        .ctl-grid .row:has(input[type="range"]) { grid-column: 1 / -1; }
        /* ── Glasshouse controls: the whole app speaks one language ── */
        button {
          cursor: pointer;
          background: rgba(255,255,255,.05);
          border: 1px solid rgba(255,255,255,.12);
          color: #e8ecf1;
          font-weight: 400;
          border-radius: 999px;
          padding: 7px 14px;
          transition: border-color .15s, background .15s, color .15s;
        }
        button:hover {
          background: rgba(255,255,255,.09);
          border-color: rgba(255,255,255,.25);
        }
        button.ghost,
        summary.ghost {
          background: transparent;
          color: #c7d0d9;
          border: 1px solid rgba(255,255,255,.12);
          font-size: .893rem;   /* the mock's .78rem at its 16px root */
        }
        button.ghost:hover,
        summary.ghost:hover { color: #fff; border-color: rgba(255,255,255,.3); }
        /* engaged state (CH on / WC on / …) → cyan tint + glow */
        button.a {
          color: #67e1f7;
          background: rgba(0,210,245,.10);
          border-color: rgba(0,210,245,.40);
        }
        button.a:hover { background: rgba(0,210,245,.16); border-color: rgba(0,210,245,.55); }
        input, select, textarea {
          background: rgba(255,255,255,.04);
          border: 1px solid rgba(255,255,255,.12);
          color: #e8ecf1;
          border-radius: 999px;
          padding: 7px 10px;
        }
        input:focus, select:focus, textarea:focus {
          outline: none;
          border-color: rgba(0,210,245,.5);
          box-shadow: 0 0 0 2px rgba(0,210,245,.14);
        }
        input::placeholder { color: #5a6570; }
        input[type="range"] {
          accent-color: #00d2f5;
          padding: 0; border: 0; background: transparent;
        }
        input[type="checkbox"] { accent-color: #00d2f5; }
        * {
          scrollbar-color: rgba(255,255,255,.16) transparent;
          scrollbar-width: thin;
        }
        /* ── Energy page ── */
        .e-page { max-width: 1100px; }
        .e-empty {
          position: relative; overflow: hidden; text-align: left;
        }
        .e-empty-glow {
          position: absolute; top: -60px; left: 30%; width: 40%; height: 140px;
          border-radius: 50%; filter: blur(50px);
          background: rgba(0,210,245,.10); pointer-events: none;
        }
        .e-tiles {
          display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
          gap: 12px; margin-bottom: 14px;
        }
        .e-tile {
          position: relative; overflow: hidden;
          border-radius: 18px; padding: 14px 18px 12px;
          background: linear-gradient(160deg, rgba(255,255,255,.05), rgba(255,255,255,.02) 55%, rgba(0,0,0,.12));
          border: 1px solid rgba(255,255,255,.075);
          box-shadow: inset 0 1px 0 rgba(255,255,255,.08);
        }
        .e-tile::before {
          content: ""; position: absolute; top: -46px; left: 12%; width: 55%; height: 110px;
          border-radius: 50%; filter: blur(34px); opacity: .28; pointer-events: none;
        }
        .e-t-cyan::before  { background: #00d2f5; }
        .e-t-green::before { background: #3ecf8e; }
        .e-t-amber::before { background: #ff9d3c; }
        .e-tile-k {
          display: block; font-size: .58rem; letter-spacing: .24em;
          text-transform: uppercase; color: #5a6570; margin-bottom: 6px;
        }
        .e-tile-v {
          font-size: 2rem; font-weight: 200; letter-spacing: -.02em;
          color: #e8ecf1; font-variant-numeric: tabular-nums;
          display: flex; align-items: baseline; gap: 4px; line-height: 1.05;
        }
        .e-tile-v i { font-style: normal; font-size: .8rem; font-weight: 200; color: #8b98a5; }
        .e-tile-s {
          display: block; font-size: .68rem; color: #6b7784; margin-top: 3px;
        }
        .e-tile-s .e-cost, .e-cost { color: #67e1f7; }
        .e-badge{display:inline-flex;align-items:center;gap:7px;font-size:.55rem;letter-spacing:.16em;
          text-transform:uppercase;border-radius:999px;padding:2px 10px;border:1px solid rgba(255,255,255,.1);
          color:#9aa7b5;background:rgba(255,255,255,.05);align-self:flex-start}
        .e-badge.down{color:#3ecf8e;border-color:rgba(62,207,142,.35);background:rgba(62,207,142,.08)}
        .e-badge.up{color:#ffb469;border-color:rgba(255,157,60,.35);background:rgba(255,157,60,.08)}
        .e-badge .dot{width:7px;height:7px;border-radius:50%;background:currentColor;box-shadow:0 0 10px 2px currentColor}
        /* boiler wellbeing (wellbeing-mock.html transfer) */
        .bwb-card { text-align: left; }
        .bwb-row { display: flex; gap: 12px; flex-wrap: wrap; margin: 10px 0; }
        .bwb-stat { flex: 1; min-width: 130px; }
        .bwb-k { display: block; font-size: .58rem; letter-spacing: .24em; text-transform: uppercase; color: #5a6570; margin-bottom: 4px; }
        .bwb-v { font-size: 1.9rem; font-weight: 200; font-variant-numeric: tabular-nums; color: #e8ecf1; line-height: 1.05; display: inline-flex; align-items: baseline; gap: 4px; }
        .bwb-v i { font-style: normal; font-size: .8rem; font-weight: 200; color: #8b98a5; }
        .bwb-v.bwb-cy { color: #67e1f7; }
        .bwb-v.bwb-gr { color: #3ecf8e; }
        .bwb-s { display: block; font-size: .68rem; color: #6b7784; margin-top: 3px; }
        /* schedule timeline (schedtl-mock.html transfer) */
        .tl-cap { display: flex; align-items: baseline; gap: 10px; margin: 12px 0 4px; }
        .tl-t { font-size: .58rem; letter-spacing: .24em; text-transform: uppercase; color: #5a6570; }
        .tl-capv { margin-left: auto; font-size: .8rem; color: #c7d0d9; font-variant-numeric: tabular-nums; }
        #hcc-sched-tl { position: relative; height: 26px; border-radius: 8px;
          background: rgba(255,255,255,.05); border: 1px solid rgba(255,255,255,.06);
          background-color: #10151c; padding: 3px 0; }
        #hcc-sched-tl .tl-win { position: absolute; top: 3px; bottom: 3px; border-radius: 6px;
          background: rgba(0,210,245,.18); border: 1px solid rgba(0,210,245,.45);
          display: flex; align-items: center; justify-content: center;
          font-size: .68rem; color: #67e1f7; font-variant-numeric: tabular-nums;
          overflow: hidden; white-space: nowrap; }
        #hcc-sched-tl .tl-win.night { background: rgba(62,207,142,.14); border-color: rgba(62,207,142,.4); color: #3ecf8e; }
        .tl-hours { display: flex; margin-top: 4px; }
        .tl-hours span { flex: 1; font-size: .58rem; color: #5a6570; text-align: left; }
        .copy { display: flex; align-items: center; gap: 8px; margin-top: 12px;
          padding-top: 10px; border-top: 1px solid rgba(255,255,255,.05); flex-wrap: wrap; }
        .copy .l { font-size: .62rem; letter-spacing: .28em; text-transform: uppercase; color: #5a6570; }
        /* holiday (holiday-mock.html transfer) */
        #hcc-live .hol-banner { display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
          padding: 10px 16px; border-radius: 16px; margin: 2px 0 10px;
          background: rgba(255,157,60,.08); border: 1px solid rgba(255,157,60,.35); color: #ffb469; }
        #hcc-live .hol-dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor;
          box-shadow: 0 0 10px 2px rgba(255,157,60,.55); animation: zcBoost 1.6s ease-in-out infinite; flex: 0 0 auto; }
        #hcc-live .hol-banner b { color: #e8ecf1; font-weight: 500; }
        #hcc-live .hol-stop { margin-left: auto; }
        .hol-flds { display: flex; gap: 12px; flex-wrap: wrap; }
        .hol-preview { display: flex; align-items: center; gap: 10px; padding: 7px 14px; border-radius: 12px;
          background: rgba(255,255,255,.03); border: 1px solid rgba(255,255,255,.06); margin-top: 12px;
          font-size: .823rem; color: #9aa7b5; }
        .hol-preview b { color: #e8ecf1; font-weight: 500; }
        .e-trow{display:flex;gap:26px;flex-wrap:wrap;padding:6px 0 2px}
        .e-trow .e-hstat{display:flex;flex-direction:column;gap:2px}
        .e-t-sub{font-size:.72rem;color:#6b7784;line-height:1.5;margin:10px 0 0}
        .e-t-honest{font-size:.72rem;color:#5a6570;line-height:1.45;margin:8px 0 0;
          border-top:1px solid rgba(255,255,255,.05);padding-top:8px}
        .e-hero {
          position: relative; padding: 0 !important; overflow: hidden;
          min-height: 250px;
        }
        .e-hero svg { display: block; width: 100%; height: 250px; }
        .e-hero-ui {
          position: absolute; top: 18px; left: 22px; display: flex; gap: 26px;
          pointer-events: none; flex-wrap: wrap;
        }
        /* without a curve there is nothing to float over — flow normally */
        .e-hero.nochart { min-height: 0; }
        .e-hero.nochart .e-hero-ui,
        .e-hero.nochart .e-hero-side {
          position: static; pointer-events: auto;
        }
        .e-hero.nochart .e-hero-side { flex-direction: row; text-align: left; gap: 26px; }
        .e-hero.nochart .e-hstat.side .e-tile-v { font-size: 2rem; justify-content: flex-start; }
        .e-hero.nochart .e-hero-cap { position: static; margin-top: 8px; }
        .e-hero-side {
          position: absolute; top: 18px; right: 22px; display: flex;
          flex-direction: column; gap: 14px; text-align: right;
          pointer-events: none;
        }
        .e-hstat.side .e-tile-v { font-size: 1.4rem; justify-content: flex-end; }
        .e-hstat.side .e-tile-k { color: #6b7784; }
        .e-hero-cap {
          position: absolute; bottom: 12px; left: 22px;
          font-size: .55rem; letter-spacing: .26em; text-transform: uppercase;
          color: #5a6570; pointer-events: none;
        }
        .e-card {
          border-radius: 18px; padding: 14px 18px;
          background: linear-gradient(160deg, rgba(255,255,255,.04), rgba(255,255,255,.015) 55%, rgba(0,0,0,.1));
          border: 1px solid rgba(255,255,255,.07);
          margin-bottom: 12px;
        }
        .e-duo {
          display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
          gap: 12px;
        }
        .e-duo .e-card { margin-bottom: 12px; }
        .e-cap {
          display: flex; align-items: baseline; gap: 10px; margin-bottom: 4px;
        }
        .e-cap-t {
          font-size: .58rem; letter-spacing: .24em; text-transform: uppercase;
          color: #5a6570;
        }
        .e-cap-v {
          margin-left: auto; font-size: .8rem; color: #c7d0d9;
          font-variant-numeric: tabular-nums;
        }
        .e-chart { position: relative; cursor: crosshair; }
        .e-tip {
          position: absolute; z-index: 6; transform: translateX(-50%);
          background: rgba(10,14,18,.96); border: 1px solid rgba(255,255,255,.14);
          border-radius: 9px; padding: 5px 10px;
          font-size: .74rem; color: #e8ecf1; white-space: nowrap;
          font-variant-numeric: tabular-nums;
          box-shadow: 0 8px 24px rgba(0,0,0,.45);
          pointer-events: none;
        }
        .e-fold {
          margin: 10px 0; border-radius: 14px;
          border: 1px solid rgba(255,255,255,.06);
          background: rgba(255,255,255,.02); padding: 8px 14px;
        }
        .e-fold summary {
          cursor: pointer; list-style: none;
          font-size: .58rem; letter-spacing: .24em; text-transform: uppercase;
          color: #5a6570;
        }
        .e-fold summary:hover { color: #9aa7b5; }
        .ha-offroute {
          border: 1px solid rgba(255,255,255,.07); border-radius: 12px;
          padding: 8px 12px; margin-bottom: 8px;
          background: rgba(255,255,255,.02);
        }
        .ha-or-head { display: flex; align-items: baseline; gap: 10px; margin-bottom: 4px; }
        .ha-or-card { padding: 6px 0 6px 2px; border-top: 1px solid rgba(255,255,255,.05); }
        .e-fold[open] summary { color: #9aa7b5; margin-bottom: 8px; }
        .e-table { width: 100%; font-size: .8rem; border-collapse: collapse; }
        .e-table th {
          text-align: left; font-weight: 400; font-size: .58rem;
          letter-spacing: .14em; text-transform: uppercase; color: #5a6570;
          padding: 6px 8px; border-bottom: 1px solid rgba(255,255,255,.08);
        }
        .e-table td {
          padding: 6px 8px; border-bottom: 1px solid rgba(255,255,255,.045);
          color: #c7d0d9; font-variant-numeric: tabular-nums;
        }
              /* ── phone: same design, everything stacks and wraps ── */
        @media (max-width: 640px) {
          .sys-deck { grid-template-columns: 1fr; }
          .sys-deck .l { flex: 0 0 auto !important; }
          .sys-deck input[type="range"] { flex: 1 1 110px; min-width: 110px; width: auto; }
          .sys-strip .row1, .sys-strip .row2 { flex-wrap: wrap; gap: 6px; }
          .sys-cols .card.deck { padding: 12px 14px; border-radius: 14px; }
          .col-right .card.gauge { padding: 12px 14px; border-radius: 14px; }
          .wrap { min-width: 0; }
          .wrap > * { min-width: 0; }
          /* Energy hero: the floating stats collide with the curve on a
             narrow card — flow them above/below the chart instead */
          .e-hero { min-height: 0; }
          .e-hero svg { height: 150px; }
          .e-hero-ui, .e-hero-side, .e-hero-cap {
            position: static; pointer-events: auto;
          }
          .e-hero-ui { flex-wrap: wrap; gap: 14px; padding: 10px 14px 0; }
          .e-hero-side { flex-direction: row; text-align: left; gap: 14px; padding: 6px 14px; }
          .e-hstat.side .e-tile-v { justify-content: flex-start; }
          .e-hero-cap { margin: 2px 14px 10px; }
          /* month strip: cells shrink to fit instead of overflowing */
          .hm-cell { flex: 1 1 0; width: auto; min-width: 0; }
        }
        /* ── SETTINGS — the policy desk (settings-a.html transfer;
           rem values rescaled ×16/14 for HA's 14px root) ── */
        .so-root { min-width: 0; font-family: system-ui, -apple-system, 'Segoe UI', sans-serif; }
        .so-root .band { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; align-items: start; }
        .so-root .band .wide { grid-column: 1/-1; }
        .so-root .card { border-radius: 18px; padding: 14px 18px; background: linear-gradient(160deg, rgba(255,255,255,.04), rgba(255,255,255,.015) 55%, rgba(0,0,0,.1)); border: 1px solid rgba(255,255,255,.07); margin: 0 0 0; }
        .so-root .card h3 { font-size: .971rem; font-weight: 500; margin: 0 0 2px; color: #e8ecf1; }
        .so-root .q { font-size: .823rem; color: #6b7784; margin: 0 0 10px; line-height: 1.45; }
        .so-root .row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; padding: 7px 0; border-top: 1px solid rgba(255,255,255,.05); }
        .so-root .row:first-of-type { border-top: 0; }
        .so-root .row .l { font-size: .914rem; color: #c7d0d9; flex: 0 0 auto; }
        .so-root .row .now { margin-left: auto; font-size: .823rem; color: #8b98a5; }
        .so-root .row .now b { color: #e8ecf1; font-weight: 500; }
        .so-root .mini { display: inline-flex; flex-direction: column; gap: 3px; }
        .so-root .mini i { font-style: normal; font-size: .629rem; letter-spacing: .18em; text-transform: uppercase; color: #5a6570; }
        .so-root .mini input, .so-root .mini select { width: 86px; padding: 7px 9px; min-width: 0; background: rgba(255,255,255,.04); border: 1px solid rgba(255,255,255,.12); color: #e8ecf1; border-radius: 10px; font-size: .891rem; }
        .so-root .mini.w input { width: 110px; }
        .so-root .flds { display: flex; gap: 12px; align-items: flex-end; flex-wrap: wrap; padding: 8px 0; }
        .strip-row .upd {
          color: #3ecf8e; background: rgba(62,207,142,.10);
          border-color: rgba(62,207,142,.42); font-weight: 500;
          font-size: 0.86em; padding: 6px 14px; border-radius: 999px; cursor: pointer;
        }
        .strip-row .upd:hover { background: rgba(62,207,142,.18); border-color: #3ecf8e; }
        .ha-log { font-family: ui-monospace, "SFMono-Regular", Menlo, monospace;
          font-size: .72rem; line-height: 1.6; max-height: 280px; overflow-y: auto;
          background: rgba(0,0,0,.30); border: 1px solid rgba(255,255,255,.07);
          border-radius: 10px; padding: 10px 12px; }
        .ha-lrow { display: flex; gap: 10px; align-items: baseline; }
        .ha-ts { color: #5a6570; flex: 0 0 auto; }
        .ha-room { color: #67e1f7; flex: 0 0 auto; min-width: 110px; }
        .upd-banner { display: flex; align-items: center; gap: 12px;
          font-size: 0.823rem;
          padding: 10px 14px; margin-bottom: 12px;
          border: 1px solid rgba(0,210,245,.30);
          background: linear-gradient(160deg, rgba(0,210,245,.07), rgba(0,210,245,.02) 60%, rgba(0,0,0,.08));
          box-shadow: 0 0 22px rgba(0,210,245,.07); }
        .upd-ic { flex: 0 0 auto; width: 34px; height: 34px; border-radius: 12px;
          display: flex; align-items: center; justify-content: center;
          color: #67e1f7; background: rgba(0,210,245,.10);
          border: 1px solid rgba(0,210,245,.35); }
        .upd-banner .sub { color: var(--secondary-text-color, #9aa7b5); }
        .hubwrap { position: relative; display: inline-block; }
        .hubchip { display: inline-flex; align-items: center; gap: 7px; padding: 6px 12px;
          border-radius: 999px; border: 1px solid rgba(255,255,255,.14);
          background: rgba(255,255,255,.05); color: var(--primary-text-color,#eee);
          font-size: .8rem; cursor: pointer; white-space: nowrap; }
        .hubchip:hover { border-color: rgba(0,210,245,.45); color: #4fc3f7; }
        .hubchip .chev { transition: .15s; opacity: .7; }
        .hubchip.open .chev { transform: rotate(180deg); }
        .hubmenu { position: absolute; top: calc(100% + 8px); right: 0; min-width: 250px;
          background: linear-gradient(160deg, rgba(22,28,34,.98), rgba(10,14,18,.98));
          border: 1px solid rgba(255,255,255,.1); border-radius: 14px; padding: 6px;
          z-index: 80; box-shadow: 0 18px 50px rgba(0,0,0,.55); }
        .hubmenu button { display: flex; width: 100%; align-items: center; gap: 8px;
          padding: 9px 12px; border: 0; background: none;
          color: var(--primary-text-color,#ddd); font-size: .85rem;
          border-radius: 9px; cursor: pointer; text-align: left; }
        .hubmenu button:hover { background: rgba(255,255,255,.06); }
        .hubmenu button.on { color: #4fc3f7; }
        .so-root .sw { display: inline-flex; align-items: center; gap: 10px; cursor: pointer; flex: 0 0 auto; }
        .so-root .sw input { position: absolute; opacity: 0; pointer-events: none; }
        .so-root .sw i { width: 34px; height: 20px; border-radius: 999px; background: rgba(255,255,255,.08); border: 1px solid rgba(255,255,255,.14); position: relative; transition: .15s; flex: 0 0 auto; }
        .so-root .sw i::after { content: ""; position: absolute; top: 2px; left: 2px; width: 14px; height: 14px; border-radius: 50%; background: #99a3ac; transition: .15s; }
        .so-root .sw input:checked + i { background: rgba(0,210,245,.16); border-color: rgba(0,210,245,.45); }
        .so-root .sw input:checked + i::after { left: 16px; background: #00d2f5; box-shadow: 0 0 8px rgba(0,210,245,.6); }
        .so-root .sw span { font-size: .914rem; color: #c7d0d9; }
        .so-root .sub { font-size: .823rem; color: #6b7784; line-height: 1.4; margin: 4px 0 0; }
        .so-root .row .sub { flex: 1 1 100%; margin: 0; }
        .so-root .subrow .sub { flex: 1 1 auto; margin: 0; }
        .so-root .seg { display: inline-flex; border: 1px solid rgba(255,255,255,.12); border-radius: 999px; overflow: hidden; }
        .so-root .seg button { border: 0; border-radius: 0; background: transparent; padding: 7px 18px; font-size: .891rem; color: #9aa7b5; cursor: pointer; }
        .so-root .seg button + button { border-left: 1px solid rgba(255,255,255,.12); }
        .so-root .seg button.a { color: #67e1f7; background: rgba(0,210,245,.10); }
        .so-root .subrow { display: flex; align-items: center; gap: 10px; padding: 7px 0 7px 10px; border-top: 1px solid rgba(255,255,255,.05); flex-wrap: wrap; }
        .so-root .gate.off .subrow { opacity: .38; pointer-events: none; }
        .so-root select { background: rgba(255,255,255,.04); border: 1px solid rgba(255,255,255,.12); color: #e8ecf1; border-radius: 10px; padding: 7px 10px; font-size: .891rem; max-width: 210px; }
        .so-root .act { display: flex; justify-content: flex-end; gap: 8px; margin-top: 10px; padding-top: 8px; border-top: 1px solid rgba(255,255,255,.05); align-items: center; }
        .so-root .apply { background: rgba(255,255,255,.05); border: 1px solid rgba(255,255,255,.12); color: #e8ecf1; border-radius: 999px; padding: 7px 18px; font-size: .891rem; cursor: pointer; transition: .15s; }
        .so-root .apply.pending { color: #67e1f7; background: rgba(0,210,245,.12); border-color: rgba(0,210,245,.5); box-shadow: 0 0 14px rgba(0,210,245,.18); }
        .so-root .badge.cy { color: #67e1f7; border-color: rgba(0,210,245,.35); background: rgba(0,210,245,.08); }
        .so-root .bchip { width: 44px; height: 44px; border-radius: 12px; background: rgba(255,255,255,.05); border: 1px solid rgba(255,255,255,.09); display: flex; align-items: center; justify-content: center; flex: 0 0 auto; font-size: 1.1rem; color: #9aa7b5; }
        .sopt-banner { border-color: rgba(62,207,142,.35) !important; color: #3ecf8e; font-size: .891rem; margin-bottom: 12px; }
        /* the shared .sys-strip is column-layout on System — the policy
           strip is a row of pills; the generic .badge is block-wide and a
           generic rule uppercases h3 — both overridden here */
        .so-root .sys-strip { flex-direction: row; align-items: center; flex-wrap: wrap; }
        .so-root .sys-strip > * { width: auto; }
        .so-root .badge { display: inline-flex; align-items: center; }
        .so-root .card h3 { text-transform: none; letter-spacing: normal; }
        .so-root .row select { flex: 1 1 140px; min-width: 120px; }

        /* ── ONBOARDING — the first-run empty state (onboarding-a transfer) ── */
        .onb-hero { text-align: center; padding: 30px 26px 20px; }
        .onb-stat { display: inline-flex; align-items: center; gap: 8px; font-size: .62rem; letter-spacing: .28em; text-transform: uppercase; color: #ef5350; }
        .onb-dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; box-shadow: 0 0 10px 2px rgba(239,83,80,.55); animation: onbBreathe 3s ease-in-out infinite; }
        @keyframes onbBreathe { 0%,100% { opacity: .5; } 50% { opacity: 1; } }
        .onb-big { font-size: 2.171rem; font-weight: 200; letter-spacing: -.02em; margin: 10px 0 6px; color: #e8ecf1; }
        .onb-lede { font-size: .823rem; color: #9aa7b5; max-width: 560px; margin: 0 auto; line-height: 1.55; }
        .onb-steps { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-top: 22px; text-align: left; }
        .onb-tile { background: rgba(255,255,255,.03); border: 1px solid rgba(255,255,255,.06); border-radius: 12px; padding: 12px 14px; display: flex; flex-direction: column; gap: 8px; }
        .onb-thead { display: flex; align-items: center; gap: 9px; }
        .onb-n { width: 24px; height: 24px; border-radius: 50%; background: rgba(0,210,245,.10); border: 1px solid rgba(0,210,245,.4); color: #67e1f7; display: flex; align-items: center; justify-content: center; font-size: .72rem; font-weight: 600; flex: 0 0 auto; }
        .onb-l { font-size: .971rem; font-weight: 500; color: #e8ecf1; }
        .onb-tile p { font-size: .823rem; color: #6b7784; line-height: 1.5; margin: 0; }
        .onb-where { font-size: .629rem; letter-spacing: .18em; text-transform: uppercase; color: #5a6570; margin-top: auto; padding-top: 6px; border-top: 1px solid rgba(255,255,255,.05); }
        .onb-strip { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; padding: 10px 14px; border-radius: 12px; background: rgba(255,255,255,.02); border: 1px solid rgba(255,255,255,.06); margin-top: 10px; text-align: left; }
        .onb-t { font-size: .823rem; color: #9aa7b5; }
        .onb-dim { color: #5a6570; }
        .onb-after { text-align: center; margin-top: 12px; }
        .onb-after b { color: #c7d0d9; font-weight: 500; }
        .onb-stat.onb-cyan { color: #00d2f5; }
        /* timed boost row (boost-mock.html transfer) */
        #hcc-zones-wrap .zc2-boostrow { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 10px; padding-top: 10px; border-top: 1px solid rgba(255,255,255,.05); }
        #hcc-zones-wrap .zc-boostlbl { font-size: .629rem; letter-spacing: .28em; text-transform: uppercase; color: #5a6570; margin-left: auto; }
        #hcc-zones-wrap .zc-booststate { display: inline-flex; align-items: center; gap: 9px; background: rgba(255,157,60,.1); border: 1px solid rgba(255,157,60,.4); color: #ffb469; border-radius: 999px; padding: 5px 14px; font-size: .891rem; }
        #hcc-zones-wrap .zc-boostdot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; box-shadow: 0 0 10px 2px rgba(255,157,60,.55); animation: zcBoost 1.6s ease-in-out infinite; }
        @keyframes zcBoost { 0%,100% { opacity: .5; } 50% { opacity: 1; } }
        .onb-stat.onb-cyan .onb-dot { box-shadow: 0 0 10px 2px rgba(0,210,245,.55); }
        .onb-connect { text-align: center; padding: 26px; }
        @media (max-width: 720px) {
          .onb-steps { grid-template-columns: 1fr; }
        }

        /* ── width-aware rules: container queries react to the element's
           real available width, so they behave identically under the PC
           fit-scale and on phones ── */
        .sys-deck, #hcc-zones-wrap, .hm-card { container-type: inline-size; }
        @container (max-width: 500px) {
          /* setpoint tiles: label + "now" share the top line, slider and
             buttons below — "now" never drops to its own line */
          .sys-deck .tile.wide:not(.col) { flex-wrap: wrap; row-gap: 8px; }
          .sys-deck .tile.wide:not(.col) .l { order: 1; }
          .sys-deck .tile.wide:not(.col) .now { order: 2; margin-left: auto; }
          .sys-deck .tile.wide:not(.col) input[type="range"] { order: 3; flex: 1 1 55%; min-width: 0; }
          .sys-deck .tile.wide:not(.col) button { order: 4; }
          .sys-deck .curve-row .curve-fields { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
        }
        @container (max-width: 430px) {
          /* slim room cards: the state line must not wrap into the temp,
             and the name must never collapse — the temp block condenses
             (number-only chip, meaning kept on hover; smaller adjusters) */
          #hcc-zones-wrap .zc2-temp { gap: 6px; }
          #hcc-zones-wrap .zc2-tgtchip.slim .lbl { display: none; }
          #hcc-zones-wrap .zc2-tgtchip.slim { padding: 3px 8px; }
          #hcc-zones-wrap .zc2-tgtchip.slim .v { font-size: .95rem; }
          #hcc-zones-wrap .card.zone.zc2.slim .zc2-adj { gap: 4px; }
          #hcc-zones-wrap .card.zone.zc2.slim .zc2-adj button { width: 20px; height: 20px; font-size: .8rem; }
          #hcc-zones-wrap .zc2-head { gap: 8px; }
          #hcc-zones-wrap .zc2-idcol,
          #hcc-zones-wrap .zc2-slim-ico + .zc2-idcol { min-width: 58px; }
          #hcc-zones-wrap .card.zone.zc2.slim .zc2-big { font-size: 1.6rem; }
          #hcc-zones-wrap .card.zone.zc2.slim .zc2-big i.dec { font-size: .85rem; margin-top: .35em; }
          #hcc-zones-wrap .card.zone.zc2.slim .zc2-big i { font-size: .62rem; }
          #hcc-zones-wrap .zc2-head { gap: 9px; }
          #hcc-zones-wrap .zc2-state { letter-spacing: .14em; white-space: nowrap; }
          #hcc-zones-wrap .zc2-tgtchip.slim { padding: 3px 8px; }
          #hcc-zones-wrap .card.zone.zc2.slim .zc2-adj button { width: 24px; height: 24px; }
        }
        @container (max-width: 480px) {
          /* month strip: cells shrink to fit instead of overflowing */
          .hm-card .hm-cell { flex: 1 1 0; width: auto; min-width: 0; }
        }
        @container (max-width: 310px) {
          /* ultra-narrow: the temp block drops to its own line — the name
             and the controls can never collide or clip */
          #hcc-zones-wrap .zc2-head { flex-wrap: wrap; }
          #hcc-zones-wrap .zc2-temp { flex: 1 1 100%; justify-content: flex-end; }
          #hcc-zones-wrap .zc2-chev { display: none; }
        }
</style>
      <div class="wrap" data-tab="${this._tab}">
        <header>
          <img class="hcc-logo" src="/home_climate_control_static/brand/icon.png" alt="Home Climate Control logo">
          <h1>Home Climate ${sys?.demo ? '<span class="badge heat" style="font-size:0.7rem;vertical-align:middle">DEMO</span>' : ""}</h1>
          <span id="hcc-pill">${this._boilerPillHtml(sys)}</span>
          ${this._hubChipHtml()}
          <button class="ghost refresh" type="button" data-action="refresh">Refresh</button>
        </header>
        <nav class="tabs">
          ${this._tabBtn("rooms", "Rooms")}
          ${this._tabBtn("heatangel", "HeatAngel")}
          ${this._tabBtn("stats", "Energy")}
          ${this._tabBtn("system", "System")}
          ${this._tabBtn("settings", "Settings")}
          ${this._showDebug ? this._tabBtn("debug", "Debug") : ""}
        </nav>
        ${HomeClimatePanel.TAB_HINTS[this._tab] ? `<div class="sub" id="hcc-tab-hint" style="margin:-6px 0 8px">${this._esc(HomeClimatePanel.TAB_HINTS[this._tab])}</div>` : ""}
        <div id="hcc-error" class="error" ${this._error ? "" : "hidden"}>${this._esc(this._error || "")}</div>
        <div id="hcc-notice" class="notice" ${this._notice ? "" : "hidden"}>${this._esc(this._notice || "")}</div>
        ${this._loading ? `<div class="empty">Loading…</div>` : this._body(sys, systems)}
        <footer>
          <span id="hcc-ver">Home Climate Control${this._status?.version ? ` <span class="sub">· v${this._esc(this._status.version)}</span>` : ""}${this._status?.process_uptime_min != null ? ` <span class="sub">· HA up ${this._esc(String(Math.round(this._status.process_uptime_min)))} min</span>` : ""}</span>
          <a href="https://github.com/ALeXXBody/home-climate-control" target="_blank" rel="noopener">Software</a>
          <a href="https://github.com/ALeXXBody/home-climate-system" target="_blank" rel="noopener">Hardware</a>
          <a href="https://buymeacoffee.com/alexxbody" target="_blank" rel="noopener">Buy me a coffee</a>
        </footer>
      </div>
    `;
    if (savedRoom) this._restoreAddRoomForm(savedRoom);
    if (soDraft) this._soDraftRestore(soDraft);
    this._applyRoomFlash(root);
    this._populateBoilerCatalog();
    this._reapplyFolds(root); // a full render must not close open folds
    if (this._holidayModal) this._holidayPreview();
    if (this._addingRoom) this._adaptRoomForm("nr");
    if (this._editingZone) this._adaptRoomForm("er");
    this._fitScale();
    this._scheduleTimelineTick_();
    if (this._schedulingZone) this._scheduleTimelinePaint();
    // the poll's change keys start in sync with what was just rendered —
    // otherwise the first poll after any render rebuilds identically
    if (sys) {
      this._sysKeyDev = JSON.stringify([sys, this._status?.devices]);
      this._sysKeySetup = JSON.stringify(sys.setup);
      // every render path passes here — the push watchers stay armed
      if (this._hass) this._collectWatchIds(sys);
    }
  }

  async _populateBoilerCatalog() {
    const makeSel = this.shadowRoot.getElementById("hcc-bi-make");
    if (!makeSel || makeSel.options.length > 1) return; // already populated
    try {
      if (!this._boilerCat) {
        this._boilerCat = await this._ws({
          type: "home_climate_control/get_boiler_catalog",
        });
      }
      const cat = this._boilerCat;
      const sys = (this._sysSel() || {});
      const bi = sys.boiler_info || {};
      for (const mk of cat.makes) {
        const o = document.createElement("option");
        o.value = mk;
        o.textContent = mk;
        makeSel.appendChild(o);
      }
      makeSel.value = bi.make || "";
      this._fillBoilerModels(cat, bi);
      if (!makeSel.dataset.wired) {
        makeSel.dataset.wired = "1";
        makeSel.addEventListener("change", () =>
          this._fillBoilerModels(this._boilerCat, null)
        );
      }
    } catch (err) {
      /* catalog unavailable */
    }
  }

  _fillBoilerModels(cat, bi) {
    const makeSel = this.shadowRoot.getElementById("hcc-bi-make");
    const modelSel = this.shadowRoot.getElementById("hcc-bi-model");
    const models =
      (cat.models && cat.models[makeSel.value]) ||
      (bi ? bi.models_available : []) ||
      [];
    modelSel.innerHTML = '<option value="">—</option>';
    for (const m of models) {
      const o = document.createElement("option");
      o.value = m;
      o.textContent = m;
      modelSel.appendChild(o);
    }
    if (bi) modelSel.value = bi.model || "";
  }

  async _onSaveBoilerInfo() {
    try {
      await this._ws({
        type: "home_climate_control/set_boiler_info",
        make: this.shadowRoot.getElementById("hcc-bi-make").value || null,
        model: this.shadowRoot.getElementById("hcc-bi-model").value || null,
      });
      await this._refresh(); // rebuild DOM, then show the message on the fresh node
      const msg = this.shadowRoot.getElementById("hcc-bi-msg");
      if (msg) msg.textContent = "Saved";
      setTimeout(() => {
        const m = this.shadowRoot.getElementById("hcc-bi-msg");
        if (m) m.textContent = "";
      }, 3000);
    } catch (err) {
      const msg = this.shadowRoot.getElementById("hcc-bi-msg");
      if (msg) msg.textContent = "Failed: " + (HomeClimatePanel._errText(err));
    }
  }

  async _onSaveFailsafe() {
    const msg = this.shadowRoot.getElementById("hcc-fs-msg");
    try {
      await this._ws({
        type: "home_climate_control/set_failsafe",
        enable: this.shadowRoot.getElementById("hcc-fs-en").checked,
        flow: parseFloat(this.shadowRoot.getElementById("hcc-fs-flow").value),
        grace_min: parseInt(
          this.shadowRoot.getElementById("hcc-fs-grace").value,
          10
        ),
      });
      if (msg) msg.textContent = "Saved to device";
    } catch (err) {
      if (msg) msg.textContent = "Failed: " + (HomeClimatePanel._errText(err));
    }
    setTimeout(() => {
      if (msg) msg.textContent = "";
    }, 3000);
  }

  _tabBtn(id, label) {
    return `<button type="button" class="tab ${this._tab === id ? "active" : ""}" data-tab="${id}">${label}</button>`;
  }


  _body(sys, systems) {
      // no status AT ALL means the backend is unreachable (HA restarting,
      // connection dropped) — a different state from "installed and
      // unconfigured": it must never show the onboarding
      if (this._status == null) {
        // no status AT ALL — two different truths: a transient transport
        // failure (HA restarting, connection dropped) returns by itself;
        // a real error from the app must be shown verbatim, never dressed
        // up as a self-healing reconnect. id="hcc-reconn" lets
        // _applyStatus() detect this state: none of the live regions
        // exist here, so the recovery refresh must REBUILD the body —
        // patching it silently left the "Reconnecting…" card on screen
        // forever while the header pill showed live data (the live
        // reconnect-stuck incident).
        if (this._error && this._lastErrConnLost === false) {
          return `
          <div class="card onb-hero" id="hcc-reconn">
            <span class="onb-stat onb-cyan"><span class="onb-dot"></span>Home Climate Control is not answering</span>
            <p class="onb-lede" style="margin-top:8px">${this._esc(String(this._error))}</p>
            <p class="onb-lede" style="margin-top:4px">This does not recover on its own — check the HA log, or try again:</p>
            <button class="ghost" type="button" data-action="refresh" style="margin-top:10px">Try again</button>
          </div>`;
        }
        return `
          <div class="card onb-hero" id="hcc-reconn">
            <span class="onb-stat onb-cyan"><span class="onb-dot"></span>Reconnecting…</span>
            <p class="onb-lede" style="margin-top:8px">The connection to Home Climate Control is down — it returns by itself when the link is back.</p>
          </div>`;
      }
      if (!systems.length) {
      return `
        <div class="card onb-hero">
          <span class="onb-stat"><span class="onb-dot"></span>Not configured yet</span>
          <div class="onb-big">Welcome to Home Climate</div>
          <p class="onb-lede">One system for every room: the boiler gateway, per-room intelligence and the numbers that prove it works. Three steps and the house is on its own.</p>
          <div class="onb-steps">
            <div class="onb-tile">
              <div class="onb-thead"><span class="onb-n">1</span><span class="onb-l">Add the system</span></div>
              <p>The integration brought you this panel — it's installed and waiting for its first system. A board that's already announcing itself may be waiting right there.</p>
              <div class="onb-where">Home Assistant · Devices &amp; services → Add</div>
            </div>
            <div class="onb-tile">
              <div class="onb-thead"><span class="onb-n">2</span><span class="onb-l">Connect the board</span></div>
              <p>A powered-on board announces itself on MQTT — Home Assistant offers it automatically. No announcement yet? Enter the node id shown on the board's own web UI. No hardware? Pick the demo.</p>
              <div class="onb-where">In the config flow · mqtt hcs/&lt;node&gt;/…</div>
            </div>
            <div class="onb-tile">
              <div class="onb-thead"><span class="onb-n">3</span><span class="onb-l">Create your rooms</span></div>
              <p>One entry per room: its TRV, an optional external temperature sensor, window sensors. Add as many as the house needs — more later with “+ Add room”.</p>
              <div class="onb-where">In the config flow · + add another</div>
            </div>
          </div>
          <div class="onb-strip">
            <span class="onb-t">No hardware yet?</span>
            <button type="button" class="ghost" data-action="onboard-demo">Set up the demo instead</button>
            <span class="onb-t onb-dim">a full simulated house — everything works, nothing is real</span>
          </div>
        </div>
        <p class="sub onb-after">Once configured, the <b>Setup &amp; suggestions</b> card on this page takes over — it ticks items off as you finish them.</p>`;
    }
    switch (this._tab) {
      case "heatangel":
        return `<div class="so-root">${this._soptMsg ? `<div class="card sopt-banner">${this._esc(this._soptMsg)}</div>` : ""}${this._heatAngelHtml(sys)}</div>`;
      case "stats":
        return `<div id="hcc-stats-wrap">${this._statsHtml(this._statsData)}</div>`;
      case "system":
        return `<div id="hcc-device-wrap" class="board-binding compact" style="margin-bottom:14px">${this._deviceHtml()}</div>
          <div id="hcc-diag-wrap" style="margin-top:16px">
            ${this._settingsLiveHtml(sys)}
          </div>
          <details class="e-fold" style="margin-top:16px">
            <summary>Board settings — name, MQTT, OTA password</summary>
            <div id="hcc-board-settings" style="margin-top:10px">${this._boardSettingsHtml()}</div>
          </details>`;
      case "settings":
        return `${this._soptMsg ? `<div class="so-root"><div class="card sopt-banner">${this._esc(this._soptMsg)}</div></div>` : ""}${this._settingsHtml(sys)}`;
      case "debug":
        return `<div id="hcc-debug-root">${this._debugHtml()}</div>`;
      default: // rooms — the main view: update banner, boiler strip, room cards
        this._maybeFetchRoomHistory();
        return `<div id="hcc-live">${this._updateBannerHtml(sys)}<div id="hcc-boiler-wrap">${this._boilerStripHtml(sys)}${this._alertsRow(sys)}</div>
          <div id="hcc-zones-wrap">${this._zonesHtml(sys)}</div></div>`;
    }
  }

  async _fetchStats() {
    if (this._statsLoading) return;
    this._statsLoading = true;
    try {
      const res = await this._ws({
        type: "home_climate_control/get_stats",
      });
      this._statsData = res;
      this.hass.callWS({ type: "home_climate_control/get_meter_comparison" })
        .then((mres) => {
          this._meterData = mres;
          if (this._tab === "stats") this._render();
        })
        .catch(() => {});
      this._error = null;
    } catch (err) {
      this._setError(err);
    }
    this._statsLoading = false;
    this._render();
  }

  /** Meter-comparison calibration apply (audit M5: the button existed
      with no handler; the old unreachable `_applyMeterCalibration` also
      nested the patch under an `options` key the backend rejects). */
  async _applyMeterCalibration(value) {
    if (!this._hass || !Number.isFinite(Number(value))) return;
    try {
      await this._setOptions({ gas_calibration: Number(value) });
      this._notice = `Gas calibration set to ${value} — future days are scaled accordingly; past days keep their recorded values.`;
      this._meterData = null;
      this._fetchStats();
      this._render();
    } catch (err) {
      this._setError(err);
      this._render();
    }
  }

  async _resetStats() {
    try {
      const res = await this._ws({
        type: "home_climate_control/reset_stats",
      });
      this._statsData = res;
      this.hass.callWS({ type: "home_climate_control/get_meter_comparison" })
        .then((mres) => {
          this._meterData = mres;
          if (this._tab === "stats") this._render();
        })
        .catch(() => {});
      this._error = null;
    } catch (err) {
      this._setError(err);
    }
    this._render();
  }

  _statsHtml(d) {
    if (this._tab !== "stats") return "";
    if (!d || !d.available) {
      return `<div class="e-empty card">
        <div class="e-empty-glow"></div>
        <div class="floor-head" style="margin:0">Energy</div>
        <p class="sub">No statistics yet — data appears after a control loop
        has run with the HCC controller active.</p></div>`;
    }
    const sm = d.summary || {};
    const price = sm.price_per_kwh != null;
    const rows = d.rows || [];
    const fmtCost = (c) => (c != null && price) ? ` <span class="e-cost">${c}</span>` : "";

    // ── the four tiles: today · 30 days · efficiency · burner ──
    const tiles = [
      { k: "Today", v: `${sm.today?.gas_kwh ?? 0}`, u: "kWh", s: price && sm.today?.cost != null ? `${sm.today.cost}` : "", cls: "e-t-cyan" },
      { k: "30 days", v: `${sm.gas_kwh_30d}`, u: "kWh", s: price && sm.cost_30d != null ? `${sm.cost_30d}` : "", cls: "e-t-cyan" },
      { k: "Efficiency", v: sm.kwh_per_dd_30d != null ? `${sm.kwh_per_dd_30d}` : "—", u: "kWh/°D",
        s: "weather-honest · base 15.5°", tip: "Gas normalised by heating degree days (base 15.5 °C) — the weather-honest efficiency number. Days warmer than the base are excluded.", cls: "e-t-green" },
      { k: "Burner", v: `${sm.burner_h_30d}`, u: "h", s: "runtime · 30 d", cls: "e-t-amber" },
    ];
    const tilesHtml = `<div class="e-tiles">${tiles.map((x) =>
      `<div class="e-tile ${x.cls}"${x.tip ? ` title="${this._esc(x.tip)}"` : ""}>
        <span class="e-tile-k">${x.k}</span>
        <span class="e-tile-v">${x.v}<i>${x.u}</i></span>
        ${x.s ? `<span class="e-tile-s">${this._esc(x.s)}</span>` : ""}
      </div>`).join("")}</div>`;

    // ── this month's money: spent so far, trend-based month-end projection,
    // and the honest "did the tuning bend the curve" gauge ──
    let moneyHtml = "";
    const banded = Array.isArray(sm.price_bands) && sm.price_bands.length;
    if ((price || banded) && rows.length >= 7) {
      const today = new Date();
      const ym = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}`;
      const mtdRows = rows.filter((r) => (r.day || "").startsWith(ym) && r.cost != null);
      const spent = +mtdRows.reduce((a2, r) => a2 + (r.cost || 0), 0).toFixed(2);
      const last7 = rows.slice(-7).filter((r) => r.cost != null);
      const avg7 = last7.length ? last7.reduce((a2, r) => a2 + (r.cost || 0), 0) / last7.length : 0;
      const dayOfMonth = today.getDate();
      const dim = new Date(today.getFullYear(), today.getMonth() + 1, 0).getDate();
      const remaining = Math.max(0, dim - dayOfMonth);
      const projected = +(spent + remaining * avg7).toFixed(2);
      // the weather-inclusive expectation for the last week: the trend
      // model (gas vs outdoor) evaluated at each day's own mean temp
      const tr = d.trend || {};
      let expected = null, delta = null;
      if (tr.slope != null && rows.length >= 10) {
        const last7full = rows.slice(-7).filter((r) => r.gas_kwh != null);
        const act = last7full.reduce((a2, r) => a2 + r.gas_kwh, 0) / Math.max(1, last7full.length);
        const exp = last7full.reduce((a2, r) =>
          a2 + (tr.intercept + tr.slope * (r.out_avg ?? 0)), 0) / Math.max(1, last7full.length);
        if (exp > 0.5) {
          expected = +exp.toFixed(1);
          delta = Math.round(((act - exp) / exp) * 1000) / 10;
        }
      }
      const monthName = today.toLocaleDateString([], { month: "long" });
      const costSeries = rows.filter((r) => r.cost != null).map((r) => ({
        day: r.day, cost: r.cost,
      }));
      const cur = this._cur();
      const costChart = this._glowSeries(costSeries, "cost", "#67e1f7", {
        unit: cur.sym, days: 30, h: 110,
      });
      const badge = delta == null ? "" : delta <= 0
        ? `<span class="e-badge down"><span class="dot"></span>7 days ${delta}% vs the 30-day trend</span>`
        : `<span class="e-badge up"><span class="dot"></span>7 days +${delta}% vs the 30-day trend</span>`;
      moneyHtml = `
        <div class="floor-head">This month's money</div>
        <div class="e-tiles">
          <div class="e-tile e-t-cyan">
            <span class="e-tile-k">Cost so far · ${monthName}</span>
            <div class="e-trow">
              <div class="e-hstat">
                <span class="e-tile-k">Spent so far</span>
                <span class="e-tile-v">${spent}<i>${cur.sym}</i></span>
                <span class="e-tile-s">${ym}-01 – today</span>
              </div>
              <div class="e-hstat">
                <span class="e-tile-k">Projected month end</span>
                <span class="e-tile-v">${projected}<i>${cur.sym}</i></span>
                <span class="e-tile-s">trend-based, updated daily</span>
              </div>
              <div class="e-hstat">
                <span class="e-tile-k">Last 7 days</span>
                <span class="e-tile-v">${avg7.toFixed(2)}<i>${cur.sym}/day</i></span>
              </div>
            </div>
            <div class="e-card" style="margin:10px 0 0;padding:10px 14px">
              ${costChart || `<div class="e-cap"><span class="e-cap-t">Daily cost · ${cur.sym}</span></div>`}
            </div>
          </div>
          <div class="e-tile e-t-green">
            <span class="e-tile-k">Did the tuning bend the curve?</span>
            <div style="display:flex;flex-direction:column;gap:16px;padding:8px 0 4px">
              ${badge || `<span class="e-badge"><span class="dot"></span>not enough weather/gas data yet</span>`}
              ${delta == null ? "" : `
              <div class="e-hstat">
                <span class="e-tile-k">Last 7 days average</span>
                <span class="e-tile-v">${(function () {
                  const lf = rows.slice(-7).filter((r) => r.gas_kwh != null);
                  return lf.length ? (lf.reduce((a2, r) => a2 + r.gas_kwh, 0) / lf.length).toFixed(1) : "—";
                })()}<i>kWh/day</i></span>
              </div>
              <div class="e-hstat">
                <span class="e-tile-k">The trend expects</span>
                <span class="e-tile-v">${expected}<i>kWh/day</i></span>
              </div>`}
            </div>
            <p class="e-t-sub">Balancing, curve tuning and setbacks all show up here: the last week against the 30-day trend, weather included.</p>
            <p class="e-t-honest">An honest read, not a lab: weather swings still move this number. Treat it as a direction, not a receipt.</p>
          </div>
        </div>`;
    }

    // ── glow charts: gas (full width), efficiency + heat demand (two-up) ──
    const gasChartBig = this._glowSeries(rows, "gas_kwh", "#ffb469", {
      unit: "kWh/day", days: 30, h: 250,
    });
    const ddRows = rows.filter(r => r.kwh_per_dd != null);
    const effChart = this._glowSeries(ddRows, "kwh_per_dd", "#3ecf8e", {
      title: "Efficiency", unit: "kWh/°D", days: 30, minPts: 3,
      empty: "appears once ≥3 days have degree-day data (warmer days excluded)",
    });
    const hdRows = rows.map(r => ({
      day: r.day,
      heat_pct: typeof r.heat_degmin === "number" ? +(r.heat_degmin / 864).toFixed(2) : null,
    }));
    const hdChart = this._glowSeries(hdRows, "heat_pct", "#4fc3f7", {
      title: "Heat demand", unit: "% of full demand/day", days: 30, minPts: 3,
      empty: "how hard the house called for heat, day by day",
    });

    // ── meter comparison, fused ──
    const meter = this._meterCard();

    // ── advanced: scatter + recent days, folded away ──
    const pts = rows.filter(r => r.out_avg != null);
    const W = 640, H = 220, PAD = 36;
    let scatter = "";
    if (pts.length >= 3) {
      const xs = pts.map(p => p.out_avg);
      const ys = pts.map(p => p.gas_kwh);
      // axis floor must come from the DATA, not a fixed 30 °C — the old
      // `Math.max(30, …)` made x0 > x1 for any real climate, pushing
      // every dot ~124 000 px off-canvas (2026-12 audit H5)
      let x0 = Math.floor(Math.min(...xs) - 2);
      let x1 = Math.ceil(Math.max(...xs) + 2);
      if (x1 - x0 < 1) x1 = x0 + 1;
      const y1 = Math.max(...ys) * 1.15 + 0.5;
      const sx = (v) => PAD + ((v - x0) / Math.max(0.1, x1 - x0)) * (W - PAD * 2);
      const sy = (v) => H - PAD / 2 - (v / Math.max(0.1, y1)) * (H - PAD * 2);
      const dots = pts.map(p =>
        `<circle cx="${sx(p.out_avg).toFixed(1)}" cy="${sy(p.gas_kwh).toFixed(1)}" r="3" fill="#67e1f7">` +
        `<title>${this._esc(p.day)}: ${this._esc(p.gas_kwh)} kWh @ ${this._esc(p.out_avg)}°C</title></circle>`).join("");
      let line = "";
      const tr = d.trend || {};
      if (tr.slope != null) {
        line = `<line x1="${sx(x0).toFixed(1)}" y1="${sy(tr.intercept + tr.slope * x0).toFixed(1)}"
          x2="${sx(x1).toFixed(1)}" y2="${sy(tr.intercept + tr.slope * x1).toFixed(1)}"
          stroke="#ffb469" stroke-opacity=".7" stroke-dasharray="5 4"/>`;
      }
      scatter = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;max-width:${W}px">
        <text x="${PAD}" y="${PAD - 12}" fill="#5a6570" font-size="11" style="letter-spacing:.08em">gas kWh / day vs outdoor °C — slope ${tr.slope != null ? tr.slope : "?"} kWh/°C (${tr.points} points)</text>
        ${line}${dots}
      </svg>`;
    }
    const rowsHtml = rows.slice().reverse().slice(0, 21).map(r => `
      <tr><td>${this._esc(r.day)}</td><td>${r.gas_kwh}</td>${price ? `<td>${r.cost != null ? r.cost : "—"}</td>` : ""}
      <td>${r.out_avg != null ? r.out_avg : "—"}/ ${r.out_min != null ? r.out_min : "—"}/${r.out_max != null ? r.out_max : "—"}</td>
      <td>${r.kwh_per_dd != null ? r.kwh_per_dd : "—"}</td>
      <td>${typeof r.heat_degmin === "number" ? (r.heat_degmin / 864).toFixed(1) : "—"}</td><td>${this._esc(r.burner_h)}</td><td>${r.flow_avg != null ? this._esc(r.flow_avg) : "—"}</td></tr>`).join("");

    return `
      <div class="e-page">
        <div class="row" style="margin:0 0 10px">
          <div class="floor-head" style="margin:0">Energy</div>
          <span style="margin-left:auto;display:flex;gap:8px">
            <button type="button" class="ghost" data-action="stats-export"
              title="Download every daily row as a CSV file">Export CSV</button>
            <span title="Persisted locally (survives HA restarts and integration updates). Reset clears all history and zeroes the gas meter.">
              <button type="button" class="ghost" data-action="stats-reset">Reset</button>
            </span>
          </span>
        </div>
        <div class="e-hero e-card ${gasChartBig ? "" : "nochart"}">
          ${gasChartBig || `<p class="sub" style="margin:20px 0">The curve appears once ≥2 days of gas data exist.</p>`}
          <div class="e-hero-ui">
            <div class="e-hstat">
              <span class="e-tile-k">Today</span>
              <span class="e-tile-v">${sm.today?.gas_kwh ?? 0}<i>kWh</i></span>
              ${price && sm.today?.cost != null ? `<span class="e-tile-s">${sm.today.cost}</span>` : ""}
            </div>
            <div class="e-hstat">
              <span class="e-tile-k">7 days</span>
              <span class="e-tile-v">${sm.gas_kwh_7d}<i>kWh</i></span>
              ${price && sm.cost_7d != null ? `<span class="e-tile-s">${sm.cost_7d}</span>` : ""}
            </div>
            <div class="e-hstat">
              <span class="e-tile-k">30 days</span>
              <span class="e-tile-v">${sm.gas_kwh_30d}<i>kWh</i></span>
              ${price && sm.cost_30d != null ? `<span class="e-tile-s">${sm.cost_30d}</span>` : ""}
            </div>
          </div>
          <div class="e-hero-side">
            <div class="e-hstat side">
              <span class="e-tile-k">Efficiency</span>
              <span class="e-tile-v">${sm.kwh_per_dd_30d != null ? sm.kwh_per_dd_30d : "—"}<i>kWh/°D</i></span>
              <span class="e-tile-s">30 d · weather-honest</span>
            </div>
            <div class="e-hstat side">
              <span class="e-tile-k">Burner</span>
              <span class="e-tile-v">${sm.burner_h_30d}<i>h</i></span>
              <span class="e-tile-s">30 d runtime</span>
            </div>
          </div>
          <div class="e-hero-cap">GAS · kWh per day</div>
        </div>
        ${moneyHtml}
        ${this._hmHtml(rows)}
        <div class="e-duo">
          <div class="e-card">${effChart || `<div class="e-cap"><span class="e-cap-t">Efficiency</span></div><p class="sub" style="margin:6px 0 0">${"appears once ≥3 days have degree-day data (warmer days excluded)"}</p>`}</div>
          <div class="e-card">${hdChart || `<div class="e-cap"><span class="e-cap-t">Heat demand</span></div><p class="sub" style="margin:6px 0 0">how hard the house called for heat, day by day</p>`}</div>
        </div>
        ${meter}
        <details class="e-fold">
          <summary>Weather sensitivity — gas vs outdoor</summary>
          ${scatter || `<p class="sub">Not enough outdoor/gas data yet — appears once ≥3 days have both.</p>`}
        </details>
        <details class="e-fold">
          <summary>Recent days</summary>
          <table class="e-table">
            <tr><th>Day</th>${price ? "<th>Cost</th>" : ""}<th>kWh</th><th>Out °C (avg/min/max)</th><th>kWh/°D</th><th>Heat demand</th><th>Burner h</th><th>Flow °C</th></tr>
            ${rowsHtml}
          </table>
        </details>
      </div>`;
  }

  /** Month strip: one cell per day, colour = gas intensity. */
  _hmHtml(rows) {
    if (!rows || !rows.length) return "";
    const gs = rows.map(r => r.gas_kwh ?? 0);
    const gmax = Math.max(...gs), gmin = Math.min(...gs);
    const span = Math.max(0.1, gmax - gmin);
    const mix = (a, b, f) => Math.round(a + (b - a) * f);
    const cells = rows.map((r) => {
      const f = Math.pow(Math.max(0, Math.min(1, ((r.gas_kwh ?? 0) - gmin) / span)), 0.85);
      const col = `rgb(${mix(24, 255, f)},${mix(29, 180, f)},${mix(36, 105, f)})`;
      const tip = `${r.day} · ${r.gas_kwh} kWh` +
        (r.out_avg != null ? ` · ${r.out_avg}°C outside` : "") +
        (r.cost != null ? ` · ${r.cost}` : "");
      return `<span class="hm-cell" style="background:${col}" title="${this._esc(tip)}"></span>`;
    }).join("");
    return `<div class="e-card hm-card">
      <div class="hm-row">${cells}</div>
      <div class="hm-cap"><span>the month at a glance · gas intensity</span><span>low → high</span></div>
    </div>`;
  }

  /** Glasshouse series chart: a thin glowing curve over daily rows with a
      gradient area — the same language as the room graphs. */
  _glowSeries(rows, key, color, { title = "", unit = "", days = 30, minPts = 2, empty = "", h = 110 } = {}) {
    // keep the day labels aligned with the drawn values for hover readout
    const pairs = rows.filter(r => r[key] != null).map(r => [r[key], r.day]);
    if (pairs.length < minPts) return "";
    const n = Math.min(days, pairs.length);
    const vis = pairs.slice(-n);
    const vals = vis.map(p => p[0]);
    const labels = vis.map(p => p[1]);
    const W = 1000, H = h, PADT = 16, PADB = 6;
    const y1 = Math.max(...vals) * 1.18 || 1;
    const X = (i) => (i / Math.max(1, vals.length - 1)) * (W - 8) + 4;
    const Y = (v) => H - PADB - (v / y1) * (H - PADT - PADB);
    const scaled = vals.map((v, i) => [X(i), Y(v)]);
    const line = HomeClimatePanel._smoothPath(scaled);
    const area = `${line} L${X(vals.length - 1).toFixed(1)},${H - PADB} L${X(0).toFixed(1)},${H - PADB} Z`;
    const last = vals[vals.length - 1];
    const cap = title
      ? `<div class="e-cap"><span class="e-cap-t">${this._esc(title)}</span>
         <span class="e-cap-v">${last} ${this._esc(unit)}</span></div>` : "";
    return `${cap}
      <div class="e-chart" data-days="${this._esc(JSON.stringify(labels))}" data-vals="${this._esc(JSON.stringify(vals))}" data-unit="${this._esc(unit)}">
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%;height:${H}px;display:block">
        <defs><linearGradient id="eg-${this._esc(key)}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${color}" stop-opacity=".28"/>
          <stop offset="100%" stop-color="${color}" stop-opacity="0"/>
        </linearGradient></defs>
        <path d="${area}" fill="url(#eg-${this._esc(key)})"/>
        <path d="${line}" fill="none" stroke="${color}" stroke-width="1.8"
          style="filter:drop-shadow(0 0 5px ${color}66)"/>
        <line class="e-x" style="display:none" y1="0" y2="${H}" stroke="rgba(255,255,255,.28)" stroke-dasharray="3 3"/>
        <circle class="e-hdot" r="4" fill="#fff" style="display:none"/>
        <circle cx="${X(vals.length - 1).toFixed(1)}" cy="${Y(last).toFixed(1)}" r="3" fill="#fff"/>
      </svg>
      <div class="e-tip" style="display:none"></div>
      </div>`;
  }

  _maybeFetchRoomHistory() {
    if (this._roomHistFetching) return;
    const now = Date.now();
    if (this._roomHistAt && now - this._roomHistAt < 60000) return;
    this._roomHistFetching = true;
    this.hass.callWS({ type: "home_climate_control/get_room_history" })
      .then((res) => {
        this._roomHistAt = Date.now();
        if (res && res.available) {
          this._roomHistData = res;
          if (this._tab === "rooms") this._render();
        }
      })
      .catch(() => {})
      .finally(() => { this._roomHistFetching = false; });
  }

  /** PROPOSAL C: preset chips (one-tap profiles). Manual rooms: a chip
      sets the room's reference target. */
  _presetChipsHtml(z, manual = false) {
    const manualAttr = manual ? ' data-manual-room="1"' : "";
    let cur = z.preset_mode || "none";
    if (manual) {
      const temps = (this._sysSel()?.options?.preset_temps) || {};
      const ref = z.target_temperature;
      cur = "none";
      let best = Infinity;
      for (const k of ["comfort", "eco", "boost", "away"]) {
        if (!Number.isFinite(temps[k]) || !Number.isFinite(ref)) continue;
        const d = Math.abs(temps[k] - ref);
        if (d <= 0.25 && d < best) { cur = k; best = d; }
      }
    }
    const chips = [["comfort","Comfort"],["eco","Eco"],["boost","Boost"],["away","Away"]];
    const out = chips.map(([v, label]) =>
      `<button type="button" class="zc-chip${cur === v ? " on" : ""}"
        data-preset-chip="${v}" data-entity="${this._esc(z.entity_id || "")}"${manualAttr}
        title="Profile ${label}${manual ? " — sets the reference target" : " — writes its temperature to the dial"}">${label}</button>`).join("");
    const off = `<button type="button" class="zc-chip${z.hvac_mode === "off" ? " on" : ""}"
      data-preset-chip="off" data-entity="${this._esc(z.entity_id || "")}"${manualAttr}
      title="Room off">Off</button>`;
    // Off is one-way without this: a preset chip only writes preset_mode,
    // which an off climate entity ignores — the room stayed off with no
    // control anywhere that could bring it back (2026-12 audit H6).
    const heat = String(z.hvac_mode) === "off"
      ? `<button type="button" class="zc-chip heat-on"
          data-preset-chip="heat" data-entity="${this._esc(z.entity_id || "")}"${manualAttr}
          title="Turn the room back on">Heat on</button>`
      : "";
    return `<div class="zc-chips">${heat}${out}${off}</div>`;
  }

  /** PROPOSAL C: the big card chart — comfort band, gradient area,
      predicted tail. opts: {h, predicted, band, tgt}. */
  _chartC(z, ctx, opts) {
    const data = (ctx && ctx.rooms && ctx.rooms[z.name]) || null;
    const H = opts.h, W = 1000, PADL = 4, PADR = 4, PADT = 6, PADB = 4;
    if (!data || !data.points || data.points.length < 6) {
      return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%;height:${H}px;display:block">
        <text x="${PADL + 4}" y="${H / 2}" fill="#5a6a78" font-size="12">learning this room — the curve appears after an hour of data</text></svg>`;
    }
    const pts = data.points;
    const now = pts[pts.length - 1][0];
    const window = 12 * 3600;
    let vis = pts.filter(([t0]) => now - t0 <= window);
    if (vis.length < 6) vis = pts.slice(-40);
    const predicted = opts.predicted;
    const spanX = window + (predicted ? 3 * 3600 : 0);
    const X = (t) => PADL + ((t - (now - window)) / spanX) * (W - PADL - PADR);
    const tgt = opts.tgt != null ? opts.tgt : (z.effective_setpoint ?? z.target_temperature);
    let lo = Infinity, hi = -Infinity;
    for (const [, v] of vis) { if (v < lo) lo = v; if (v > hi) hi = v; }
    if (tgt != null) { lo = Math.min(lo, tgt - 0.5); hi = Math.max(hi, tgt + 0.5); }
    const span = Math.max(0.6, hi - lo);
    lo -= span * 0.12; hi += span * 0.12;
    const Y = (v) => PADT + (1 - (v - lo) / (hi - lo)) * (H - PADT - PADB);
    const band = opts.band && tgt != null
      ? `<rect x="${PADL}" y="${Y(tgt + 0.5).toFixed(1)}" width="${W - PADL - PADR}" height="${(Y(tgt - 0.5) - Y(tgt + 0.5)).toFixed(1)}" fill="#66d19e" opacity="0.10"/>` : "";
    const scaled = vis.map(([t, v]) => [X(t), Y(v)]);
    const line = HomeClimatePanel._smoothPath(scaled);
    const area = `${line} L${X(now).toFixed(1)},${H - PADB} L${X(vis[0][0]).toFixed(1)},${H - PADB} Z`;
    // gid must be unique per ROOM entity — name-based sanitization
    // collapsed "Bath 1" and "Bath.1" to the same gradient id, and the
    // second chart silently inherited the first's gradient
    const gid = "cgrad" + String(z.entity_id || z.name || "r").replace(/[^a-zA-Z0-9_-]/g, "_");
    let pred = "";
    if (predicted && tgt != null) {
      const last = vis[vis.length - 1][1];
      const drift = [[now, last]];
      for (let k = 1; k <= 36; k++) {
        drift.push([now + k * 300, last + (tgt - last) * Math.min(1, (k / 36) * 1.4)]);
      }
      const pl = HomeClimatePanel._smoothPath(drift.map(([t, v]) => [X(t), Y(v)]));
      pred = `<path d="${pl}" fill="none" stroke="#aed581" stroke-width="1.5" stroke-dasharray="5 4" opacity=".8" style="filter:drop-shadow(0 0 4px #aed58155)"/>`;
    }
    const stroke = opts.color || "#00d2f5";
    const tot = data.time_on_target;
    const cap = (opts.onTargetBar && tot != null)
      ? `<div class="zc2-totbar"><span class="bar"><i style="width:${Math.round(tot * 100)}%"></i><span class="lbl">${Math.round(tot * 100)}% on target · 12 h</span></span></div>`
      : (tot != null ? `<div class="zc-chart-cap"><span>${Math.round(tot * 100)}% on target · 12 h</span></div>` : "");
    return `<div class="zc-chart">${cap}
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%;height:${H}px;display:block">
        ${band}
        ${tgt != null ? `<line x1="${PADL}" y1="${Y(tgt).toFixed(1)}" x2="${W - PADR}" y2="${Y(tgt).toFixed(1)}" stroke="${stroke}" stroke-opacity=".35" stroke-dasharray="4 4"/>` : ""}
        <defs><linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${stroke}" stop-opacity=".30"/>
          <stop offset="100%" stop-color="${stroke}" stop-opacity="0"/>
        </linearGradient></defs>
        <path d="${area}" fill="url(#${gid})"/>
        <path d="${line}" fill="none" stroke="${stroke}" stroke-width="1.8" style="filter:drop-shadow(0 0 5px ${stroke}66)"/>
        ${pred}
        <circle cx="${X(now).toFixed(1)}" cy="${Y(vis[vis.length - 1][1]).toFixed(1)}" r="3" fill="#fff"/>
      </svg></div>`;
  }

  static _zcTempParts2(v) {
    const s = String(v);
    const dot = s.indexOf(".");
    const esc = (x) => String(x).replace(/&/g, "&amp;").replace(/</g, "&lt;");
    const int_ = dot >= 0 ? s.slice(0, dot) : s;
    const dec = dot >= 0 ? s.slice(dot) : "";
    return esc(int_) + (dec ? `<i class="dec">${esc(dec)}</i>` : "");
  }

  static _smoothPath(pts) {
    if (pts.length < 2) return "";
    let d = `M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
    for (let i = 1; i < pts.length - 1; i++) {
      const xc = (pts[i][0] + pts[i + 1][0]) / 2;
      const yc = (pts[i][1] + pts[i + 1][1]) / 2;
      d += ` Q${pts[i][0].toFixed(1)},${pts[i][1].toFixed(1)} ${xc.toFixed(1)},${yc.toFixed(1)}`;
    }
    const last = pts[pts.length - 1];
    d += ` T${last[0].toFixed(1)},${last[1].toFixed(1)}`;
    return d;
  }

  /** 12 h temp-vs-target sparkline for a room card (from room history). */

  _meterCard() {
    const m = this._meterData;
    if (!m || !m.available) return "";
    const sm = (this._statsData && this._statsData.summary) || {};
    const cur = sm.price_per_kwh != null || m.current_calibration != null
      ? m.current_calibration : null;
    const rows = (m.days || []).slice().reverse().map(r => `
      <tr><td>${this._esc(r.day)}</td><td>${this._esc(r.estimated)}</td><td>${this._esc(r.metered)}</td>
      <td>${this._esc(r.ratio)}</td></tr>`).join("");
    const sug = m.suggested;
    const applyBtn = sug != null && cur != null && Math.abs(sug - cur) > 0.01
      ? `<button type="button" class="ghost" data-action="meter-apply"
          data-value="${sug}">Apply ${sug}</button>`
      : "";
    return `<div class="card" style="margin-top:12px">
      <div class="row"><h3 style="margin:0">Meter comparison</h3>
        <span style="margin-left:auto">${applyBtn}</span></div>
      <p class="sub">Estimated gas vs the real meter (sensor reading per day).
      The suggested calibration is the median of the ratios — it is never
      applied automatically; Apply writes it once. Past days keep their
      recorded values.</p>
      ${m.enough_data ? "" : `<p class="sub">Need ${5 - (m.pairs || 0)} more valid day(s) before a calibration can be suggested.</p>`}
      ${rows ? `<table style="width:100%;font-size:.85rem;border-collapse:collapse">
        <tr style="opacity:.6;text-align:left"><th>Day</th><th>Estimated kWh</th><th>Metered kWh</th><th>Metered/estimated</th></tr>
        ${rows}</table>`
        : '<p class="sub">No comparable days yet — the meter sensor needs a second day of readings.</p>'}
    </div>`;
  }

  /** Inline-SVG bar chart for one per-day series (rows sorted by day asc). */

  _otAutoTick_() {
    const now = Date.now();
    if (now - (this._otlogLastMs || 0) < 5000) return;
    this._otlogLastMs = now;
    this._fetchOtLog();
  }

  async _fetchOtLog(clear = false) {
    const node = this._otlogNodeId;
    if (!node || !this._hass || this._otlogBusy) return;
    this._otlogBusy = true;
    const pre = this.shadowRoot.getElementById("hcc-otlog-pre");
    try {
      const res = await this._ws({
        type: "home_climate_control/get_ot_log",
        node_id: node,
        clear,
      });
      if (res?.ok) {
        const stick = pre
          ? pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 4
          : true;
        this._otlogLines = res.lines || [];
        if (pre) {
          pre.textContent = this._otlogLines.length
            ? this._otlogLines.join("\n")
            : "(no frames yet)";
          if (stick) pre.scrollTop = pre.scrollHeight;
        }
      } else if (pre) {
        pre.textContent = "error: " + (res?.error || "unknown");
      }
    } finally {
      this._otlogBusy = false;
    }
  }

  /* ── Secret debug screen (opened from Settings) ────────────────────
     Rolling HCC event feed: control ticks (CH/flow/demand/temps),
     real TRV actions (setpoint + mode pushes, with trigger), valve
     opening/closing moves, and balance valve-cap writes. */
  _debugHtml() {
    const events = this._debugData == null
      ? null
      : Array.isArray(this._debugData) ? this._debugData : [];
    const color = { tick: "#7fd3ff", trv: "#ffd479", valve: "#8ef58e",
      "valve-cap": "#f5a68e", boiler: "#f58ea8" };
    const body = events == null
      ? "loading…"
      : (events.length
        ? events.map((e) =>
          `<div><span style="opacity:.55">${this._esc(e.t || "")}</span> `
          + `<b style="color:${color[e.k] || "#ccc"}">[${this._esc(e.k || "")}]</b> `
          + `<span>${this._esc(e.m || "")}</span></div>`)
        : "(no events yet — the feed fills within a minute)");
    return `
      <div id="hcc-debug-live">${this._trvTableHtml()}</div>
      <div class="card wide">
        <div class="row">
          <h3 style="margin:0">Debug feed</h3>
          <span style="margin-left:auto;display:flex;gap:6px">
            <button type="button" class="ghost" data-action="debug-refresh">⟳ Refresh</button>
            <button type="button" class="ghost" data-action="debug-close">Close debug</button>
          </span>
        </div>
        <p class="sub">Rolling event log (newest first), capped server-side. Lines: tick = control loop, trv = real TRV actions (target/mode pushes + trigger), valve = valve-position moves, valve-cap = auto-balance writes, boiler = CH on/off.</p>
        <pre id="hcc-debug-pre" style="max-height:430px;overflow:auto;font-size:.72rem;line-height:1.4;margin:8px 0 0;white-space:pre-wrap">${body}</pre>
      </div>`;
  }

  /* Live per-room TRV state at a glance — read from the same status the
     panel polls, so the table refreshes with every poll on this tab. */
  /* Valve display helpers — the TRV number entity is an opening *limit*,
     not a live position (frozen 24 h across a 15→23 °C swing; 59 % beside
     a cold radiator), so no UI surface may render it as a position.
     Valve-direct rooms are the exception: HCC writes their opening every
     tick, so that number is live. */
  _valveStateText(z) {
    if (!z || !z.valve_state) return null;
    // valve-direct rooms: HCC writes the opening every tick — the
    // commanded % is real there; TRV rooms show the drive state only
    if (z.heat_control === "valve" && z.valve_pct != null && !Number.isNaN(z.valve_pct))
      return `${z.valve_state} · ${Math.round(z.valve_pct)}%`;
    return z.valve_state;
  }

  _valveCapText(z) {
    if (!z || z.heat_control === "manual") return "—";
    if (z.heat_control === "valve") {
      if (z.valve_pct == null || Number.isNaN(z.valve_pct)) return "—";
      return `${Math.round(z.valve_pct)}%`;
    }
    if (z.valve_pct != null && z.valve_pct < 100)
      return `cap ${Math.round(z.valve_pct)}%`;
    return z.valve_state ?? "—";
  }

  _trvTableHtml() {
    const sys = (this._sysSel() || {});
    const zones = sys.zones || [];
    let rows = "";
    for (const z of zones) {
      const manual = z.heat_control === "manual";
      const src = z.temp_source === "trv" && !z.temp_sensor
        ? "TRV internal"
        : (z.temp_sensor ? this._esc(String(z.temp_sensor)) : "—");
      const valve = `${this._valveCapText(z)}${z.valve_failover ? " ⚡failover" : ""}`;
      const trv = z.trv ? this._esc(String(z.trv)) : "—";
      const demand = (!manual && z.demand_level != null)
        ? `${Math.round(z.demand_level * 100)}%`
        : "—";
      const target = (!manual && z.effective_setpoint != null)
        ? `${this._fmt(z.effective_setpoint)}°C`
        : ("—");
      rows += `<tr>
        <td>${this._esc(z.name || "?")}</td>
        <td>${this._esc(z.heat_control || "smart")}</td>
        <td>${trv}</td>
        <td>${this._esc(String(z.hvac_mode || "?"))}</td>
        <td>${this._fmt(z.current_temperature)}°C</td>
        <td>${target}</td>
        <td>${demand}</td>
        <td>${valve}${z.trv_action ? `<span class="sub" style="margin-left:.35rem">· ${this._esc(String(z.trv_action))}</span>` : ""}</td>
        <td>${src}</td>
        <td>${z.window_open ? "🪟" : ""}</td>
      </tr>`;
    }
    if (!rows) rows = `<tr><td colspan="10" class="sub">No rooms.</td></tr>`;
    return `
      <div class="card wide" style="margin-bottom:12px">
        <h3>Rooms — live TRV state</h3>
        <div style="overflow:auto">
          <table class="hcc-table" style="width:100%;font-size:.78rem;border-collapse:collapse">
            <thead>
              <tr style="text-align:left;opacity:.7">
                <th>Room</th><th>Control</th><th>TRV</th><th>Mode</th>
                <th>Room °C</th><th>Target</th><th>Demand</th>
                <th>Valve</th><th>Temp source</th><th>Window</th>
              </tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>`;
  }

  _computeVersionStale() {
    const st = this._status || {};
    const run = st.version, inst = st.installed_version;
    this._versionStale = !!(run && inst && run !== inst);
  }

  _debugTick_() {
    const now = Date.now();
    if (now - (this._debugLastMs || 0) < 3000) return;
    this._debugLastMs = now;
    this._fetchDebugLog();
  }

  async _fetchDebugLog() {
    if (!this._hass || this._debugBusy) return;
    this._debugBusy = true;
    const pre = this.shadowRoot.getElementById("hcc-debug-pre");
    try {
      const res = await this._ws({
        type: "home_climate_control/get_debug_log",
      });
      if (res?.ok) {
        this._debugData = res.events || [];
        if (pre) {
          const stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 4;
          // Render newest first is server-side; refill here without wiping focus.
          pre.innerHTML = (this._debugData.length
            ? this._debugData
            : [{ t: "", k: "", m: "(no events yet — the feed fills within a minute)" }]
          ).map((e) =>
            `<div><span style="opacity:.55">${this._esc(e.t || "")}</span> `
            + `<b style="color:${{ tick: "#7fd3ff", trv: "#ffd479", valve: "#8ef58e",
              "valve-cap": "#f5a68e", boiler: "#f58ea8" }[e.k] || "#ccc"}">[${this._esc(e.k || "")}]</b> `
            + `<span>${this._esc(e.m || "")}</span></div>`
          ).join("");
          pre.scrollTop = 0;
        }
      } else if (pre) {
        pre.textContent = "error: " + (res?.error || "failed");
      }
    } catch (err) {
      if (pre) pre.textContent = "error: " + (HomeClimatePanel._errText(err));
    } finally {
      this._debugBusy = false;
    }
  }

  /* Highlight + scroll to a room card on the Rooms tab. Survives the
     poll: _fpFlashName stays set until the animation completes and is
     re-applied after every live swap of the zones list. */
  _applyRoomFlash(root) {
    const name = this._fpFlashName;
    if (!name || this._tab !== "rooms") return;
    for (const el of root.querySelectorAll(".zone-title, .zc-name")) {
      if (!el.textContent.includes(name)) continue;
      const card = el.closest(".card") || el;
      if (card.classList.contains("fp-flash")) break; // already animating
      card.classList.add("fp-flash");
      requestAnimationFrame(() => {
        if (card.scrollIntoView)
          card.scrollIntoView({ behavior: "smooth", block: "center" });
      });
      setTimeout(() => {
        card.classList.remove("fp-flash");
        if (this._fpFlashName === name) this._fpFlashName = null;
      }, 3400);
      break;
    }
  }

  /* ── Floor plan ────────────────────────────────────────────────────
     SVG bands per floor (highest floor first, ground at bottom).
     Room fill encodes comfort delta: blue=cold, green=at-target,
     orange=over. Zero backend dependencies — everything comes from
     get_status zones + this._hass states. */
  static FP_TEMP_SPAN = 2.0; // °C around setpoint mapped to full color sweep

  static _fpColor(delta) {
    const span = HomeClimatePanel.FP_TEMP_SPAN;
    const x = Math.max(-span, Math.min(span, delta)); // -2..+2
    // three-stop lerp: 210°(blue) → 130°(green) → 30°(orange)
    let h;
    if (x < 0) h = 210 + (130 - 210) * ((x + span) / span);
    else h = 130 + (30 - 130) * (x / span);
    return `hsl(${h.toFixed(0)}, 55%, 26%)`;
  }

  static _fpEsc(s) {
    return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  _floorplanHtml(sys) {
    const zones = sys?.zones || [];
    if (!zones.length)
      return this._placeholder("Floor plan", "No rooms configured yet.");
    const byFloor = new Map();
    for (const z of zones) {
      const f = Number.isFinite(z.floor) ? z.floor : 0;
      if (!byFloor.has(f)) byFloor.set(f, []);
      byFloor.get(f).push(z);
    }
    const floors = [...byFloor.keys()].sort((a, b) => a - b);

    const RH = 124, GAP = 10, PAD = 6;   // room height / gaps
    // Same canonical width for EVERY floor → every band scales identically,
    // so all room tiles render at the same height and floors stack without
    // ragged sizes or large gaps. Room count only widens/narrows tiles inside
    // that floor; the map still scales responsively to the container. Each
    // band is its OWN <svg>, so coordinates are LOCAL per floor (no shared
    // y-cursor — a shared cursor left dead band-height above lower floors).
    const W = 1000;
    const bands = [];
    for (let i = floors.length - 1; i >= 0; i--) {   // top floor rendered first
      const f = floors[i];
      const rooms = byFloor.get(f);
      const rectY = 20;
      let rects = "";
      let x = PAD;
      const w = (W - PAD * 2 - GAP * (rooms.length - 1)) / rooms.length;
      for (const z of rooms) {
        const cur = typeof z.current_temperature === "number" ? z.current_temperature : null;
        const tgt = z.effective_setpoint ?? z.target_temperature;
        const delta = cur != null && typeof tgt === "number" ? cur - tgt : null;
        const fill = delta == null ? "#3a3f44" : HomeClimatePanel._fpColor(delta);
        const heating = String(z.hvac_action || "") === "heating";
        const demandPct = z.demand_level != null ? Math.round(z.demand_level * 100) : 0;
        const manual = z.heat_control === "manual";
        const cx = x + w / 2;
        const tempTxt = cur != null ? `${cur.toFixed(1)}°` : "—";
        const subBits = [];
        if (typeof tgt === "number") subBits.push(`→ ${tgt.toFixed(0)}°`);
        if (manual) subBits.push("✋ manual");
        if (z.window_open) subBits.push("🪟 window");
        if (z.humidity != null) subBits.push(`${Math.round(z.humidity)}%`);
        const badges = [];
        if (heating) badges.push(`<tspan class="fp-badge" fill="#ff8a65">🔥</tspan>`);
        if (demandPct > 0) badges.push(`<tspan class="fp-badge" fill="#4fc3f7">${demandPct}%</tspan>`);
        const battBits = (Array.isArray(z.batteries) ? z.batteries : []).map((b) => {
          const icon = HomeClimatePanel.BATT_ICONS[b.kind === "trv" ? "trv" : "temp"];
          const lvl = b.level == null ? "?" : b.level;
          return `<tspan${b.low ? ' class="fp-batt-low"' : ""}>${icon} ${lvl}%</tspan>`;
        });
        rects += `
        <g class="fp-room${manual ? " manual" : ""}" data-fp-zone="${HomeClimatePanel._fpEsc(z.name)}">
          <rect class="r" x="${x.toFixed(1)}" y="${rectY}" width="${w.toFixed(1)}" height="${RH}"
            rx="12" ry="12" fill="${fill}"></rect>
          <text class="fp-name" x="${cx}" y="${rectY + 24}" text-anchor="middle">${HomeClimatePanel._fpEsc(z.name)}</text>
          <text class="fp-temp" x="${cx}" y="${rectY + 52}" text-anchor="middle">${tempTxt}</text>
          <text class="fp-sub" x="${cx}" y="${rectY + 72}" text-anchor="middle">${HomeClimatePanel._fpEsc(subBits.join(" · "))}</text>
          ${battBits.length ? `<text class="fp-batt" x="${cx}" y="${rectY + 90}" text-anchor="middle">${battBits.join("\u2002")}</text>` : ""}
          <text class="fp-sub" x="${cx}" y="${rectY + RH - 14}" text-anchor="middle">${badges.join(" ")}</text>
        </g>`;
        x += w + GAP;
      }
      bands.push(`
        <div class="fp-floor-label">${HomeClimatePanel.FLOOR_LABEL(f)}</div>
        <svg class="fp-svg" viewBox="0 0 ${W} ${rectY + RH + PAD}" role="img"
             aria-label="Floor plan, ${HomeClimatePanel.FLOOR_LABEL(f)}">${rects}
        </svg>`);
    }
    return `<div class="card wide" style="padding:14px">
        <p class="sub" style="margin-top:0">Live comfort map — click a room to manage it.
        <span style="opacity:.7">Blue = below target · Green = at target · Orange = above.</span></p>
      ${bands.join("\n")}
      </div>`;
  }

  /* ── Home tab: status-only dashboard ───────────────────────────── */
  _boilerStripHtml(sys) {
    // Compact fused boiler status — lives at the top of the Rooms tab.
    // The real selected boiler's product photo stays visible (same look-up
    // as the settings catalog: www/boilers/<make>_<model>.<ext>).
    const b = sys?.boiler || {};
    const gas = sys?.gas;
    const bi = sys?.boiler_info || {};
    const bMake = bi.make || bi.detected_make || "";
    const bModel = bi.model || "";
    const bImg = bi.image
      ? `<span class="bl-img" title="${this._esc(bMake)}${bModel ? " " + this._esc(bModel) : ""}"><img src="${this._esc(bi.image)}" alt="${this._esc(bMake)} ${this._esc(bModel)}"></span>`
      : "";
    const hot = b.ch_active || b.flame_on;
    const mod = this._fmt(b.modulation_level);
    const flowT = this._fmt(b.flow_temp);
    const retT = this._fmt(b.return_temp);
    const outdoorNow = sys.outdoor_temp ?? b.outdoor_temp;
    if (outdoorNow != null && !Number.isNaN(Number(outdoorNow)))
      this._lastOutdoor = outdoorNow;
    const outdoor = outdoorNow ?? this._lastOutdoor;
    const stats = [
      ["flow", `${flowT}°`],
      ["return", `${retT}°`],
      ["outdoor", `${this._fmt(outdoor)}°`],
      ["mod", `${mod}%`],
    ].filter(([, v]) => v && !v.startsWith("—"));
    const state = hot
      ? '<span class="bl-state on"><span class="dot"></span>Heating</span>'
      : '<span class="bl-state"><span class="dot"></span>Idle</span>';
    const fc = this._forecast;
    if (fc && (fc.daily?.length || fc.hourly?.length)) {
      // tall card: the week ahead rides along (forecast-devices-mock)
      const statsHtml = stats
        .map(([k, v]) => `<span><i>${k}</i>${v}</span>`)
        .join("");
      return `<div class="hcc-boiler-strip tall">
      <span class="bl-img tall" title="${this._esc(bMake)}${bModel ? " " + this._esc(bModel) : ""}">${bi.image ? `<img src="${this._esc(bi.image)}" alt="${this._esc(bMake)} ${this._esc(bModel)}">` : HomeClimatePanel.BOILER_VEC_SVG}</span>
      ${gas ? `<span class="bl-gas-pill">${this._esc(gas.today_kwh)} kWh today</span>` : ""}
      <div class="bl-col">
        <span class="bl-name">${this._esc(bMake)}${bModel ? " " + this._esc(bModel) : ""}</span>
        <span class="bl-subrow">${state}<span class="bl-stat">${statsHtml}</span></span>
        <div class="tl-cap"><span class="t">The week ahead · outdoor forecast</span></div>
        <div class="fcurve">${this._forecastChartHtml(fc)}</div>
        <div class="fdays">${(fc.daily || []).slice(0, 8).map((d, i) => this._forecastDayHtml(d, i)).join("")}</div>
      </div>
    </div>`;
    }
    // No forecast data: the app says WHY (the endpoint self-diagnoses —
    // no weather entity / all unavailable / unusable rows)
    const why = this._forecast?.reason;
    const whyLine = why
      ? `<div class="bl-col"><span class="bl-name">The week ahead · outdoor forecast</span><span class="bl-subrow"><span class="sub" style="margin:0">${this._esc(why)}</span></span></div>`
      : "";
    if (whyLine && bMake) {
      return `<div class="hcc-boiler-strip tall">
      <span class="bl-img" title="${this._esc(bMake)}${bModel ? " " + this._esc(bModel) : ""}">${bi.image ? `<img src="${this._esc(bi.image)}" alt="${this._esc(bMake)} ${this._esc(bModel)}">` : HomeClimatePanel.BOILER_VEC_SVG}</span>
      ${gas ? `<span class="bl-gas-pill">${this._esc(gas.today_kwh)} kWh today</span>` : ""}
      <div class="bl-col">
        <span class="bl-name">${this._esc(bMake)}${bModel ? " " + this._esc(bModel) : ""}</span>
        <span class="bl-subrow">${state}<span class="bl-stat">${stats.map(([k, v]) => `<span><i>${k}</i>${v}</span>`).join("")}</span></span>
        <div class="tl-cap"><span class="t">The week ahead · outdoor forecast</span></div>
        <div class="fcurve"><span class="sub" style="margin:0">${this._esc(why)}</span></div>
      </div>
    </div>`;
    }
    return `<div class="hcc-boiler-strip">
      ${bImg}
      ${bMake || bModel ? `<span class="bl-name">${this._esc(bMake)}${bModel ? " " + this._esc(bModel) : ""}</span>` : ""}
      ${state}
      <span class="bl-stat">${stats.map(([k, v]) => `<span><i>${k}</i>${v}</span>`).join("")}</span>
      ${gas ? `<span class="bl-gas">${this._esc(gas.today_kwh)} kWh today</span>` : ""}
      ${whyLine}
    </div>`;
  }

  static BOILER_VEC_SVG = `<svg viewBox="0 0 60 90" style="width:60px"><rect x="10" y="6" width="40" height="78" rx="7" fill="#232a33" stroke="#3a4250"/><rect x="18" y="14" width="24" height="30" rx="3" fill="#12161c"/><circle cx="30" cy="58" r="7" fill="#67e1f7" opacity=".8"/><rect x="22" y="70" width="16" height="6" rx="2" fill="#3a4250"/></svg>`;

  /* curve colour follows the temperature: cold → blue, mild → the app's
     cyan, warm → amber, hot → orange (forecast-devices-mock transfer) */
  static _tempColor(t) {
    const stops = [
      [-10, [79, 195, 247]],
      [0,   [79, 195, 247]],
      [8,   [103, 225, 247]],
      [14,  [255, 180, 105]],
      [22,  [255, 157, 60]],
    ];
    if (t <= stops[0][0]) return `rgb(${stops[0][1].join(",")})`;
    for (let i = 0; i < stops.length - 1; i++) {
      const [t0, c0] = stops[i], [t1, c1] = stops[i + 1];
      if (t <= t1) {
        const f = (t - t0) / (t1 - t0);
        const c = c0.map((v, j) => Math.round(v + f * (c1[j] - v)));
        return `rgb(${c.join(",")})`;
      }
    }
    return `rgb(${stops[stops.length - 1][1].join(",")})`;
  }

  _forecastChartHtml(fc) {
    // one source of truth for the curve AND its hour ticks: both walk the
    // same filtered points, so labels sit exactly under the points they
    // describe (audit B3: the old separate tick builder walked the raw
    // hourly list — visually offset from the curve)
    const pts = (fc.hourly || []).filter((h) => Number.isFinite(h.t));
    const svg = this._forecastCurveSvg(fc);
    const n = pts.length;
    // label density: 12+ hour stamps jam together on a phone-wide card
    // (the "01:0003:0005:00…" render) — keep ≤ 7 labels so each keeps
    // ~40 px on the narrowest card
    const step = n > 20 ? 4 : n > 10 ? 3 : n > 8 ? 2 : 1;
    const spans = [];
    for (let i = 0; i < n; i += step) {
      const dt = pts[i]?.dt ? new Date(pts[i].dt) : null;
      spans.push(`<span>${dt && !isNaN(dt) ? dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : ""}</span>`);
    }
    return `${svg}<div class="fhours">${spans.join("")}</div>`;
  }

  _forecastCurveSvg(fc) {
    const temps = (fc.hourly || []).map((h) => h.t).filter((t) => Number.isFinite(t));
    if (temps.length < 2) return "";
    const gid = `w${HomeClimatePanel._fcGid = (HomeClimatePanel._fcGid || 0) + 1}`;
    const W = 660, H = 44, PADT = 12, PADB = 8;
    const tMin = Math.min(...temps), tMax = Math.max(...temps);
    const span = Math.max(1, tMax - tMin);
    const y1 = tMax + span * 0.25, y0 = tMin - span * 0.25;
    const X = (i) => (i / (temps.length - 1)) * (W - 28) + 14;
    const Y = (v) => H - PADB - ((v - y0) / (y1 - y0)) * (H - PADT - PADB);
    const pts = temps.map((v, i) => [X(i), Y(v)]);
    let d = `M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
    for (let i = 1; i < pts.length - 1; i++) {
      const xc = (pts[i][0] + pts[i + 1][0]) / 2;
      const yc = (pts[i][1] + pts[i + 1][1]) / 2;
      d += ` Q${pts[i][0].toFixed(1)},${pts[i][1].toFixed(1)} ${xc.toFixed(1)},${yc.toFixed(1)}`;
    }
    const lastP = pts[pts.length - 1];
    d += ` T${lastP[0].toFixed(1)},${lastP[1].toFixed(1)}`;
    const area = `${d} L${lastP[0].toFixed(1)},${H} L${pts[0][0].toFixed(1)},${H} Z`;
    const grad = temps
      .map((v, i) => `<stop offset="${((X(i) / W) * 100).toFixed(1)}%" stop-color="${HomeClimatePanel._tempColor(v)}"/>`)
      .join("");
    const labels = temps
      .map((v, i) => `<text x="${X(i).toFixed(1)}" y="${(Y(v) - 4).toFixed(1)}" fill="${HomeClimatePanel._tempColor(v)}" font-size="9.5" text-anchor="middle" font-variant-numeric="tabular-nums">${Math.round(v)}°</text>`)
      .join("");
    return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <defs>
        <linearGradient id="${gid}-wline" x1="0" y1="0" x2="1" y2="0">${grad}</linearGradient>
        <linearGradient id="${gid}-warea" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#ffb469" stop-opacity=".24"/>
          <stop offset="100%" stop-color="#ffb469" stop-opacity="0"/>
        </linearGradient>
      </defs>
      <path d="${area}" fill="url(#${gid}-warea)"/>
      <path d="${d}" fill="none" stroke="url(#${gid}-wline)" stroke-width="2" style="filter:drop-shadow(0 0 4px rgba(103,225,247,.35))"/>
      ${labels}
    </svg>`;
  }

  _forecastHours(fc) {
    const hs = fc.hourly || [];
    const step = hs.length > 8 ? 2 : 1;
    const out = [];
    for (let i = 0; i < hs.length; i += step) {
      const dt = hs[i]?.dt ? new Date(hs[i].dt) : null;
      out.push(`<span>${dt && !isNaN(dt) ? dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : ""}</span>`);
    }
    return out.join("");
  }

  static WEATHER_ICONS = {
    sunny: `<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="5" fill="#ffb469"/><g stroke="#ffb469" stroke-width="1.4"><path d="M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6l1.4 1.4M17 17l1.4 1.4M18.4 5.6L17 7M7 17l-1.4 1.4"/></g></svg>`,
    "clear-night": `<svg viewBox="0 0 24 24"><path d="M15.5 3.5A9 9 0 1 1 9 20.5 7.5 7.5 0 0 0 15.5 3.5z" fill="#8b98a5"/></svg>`,
    partlycloudy: `<svg viewBox="0 0 24 24"><circle cx="9" cy="9" r="4" fill="#ffb469"/><path d="M8 19a4 4 0 0 1-.3-8A5.4 5.4 0 0 1 18 12.5a3.6 3.6 0 0 1-.3 6.5z" fill="#8b98a5"/></svg>`,
    cloudy: `<svg viewBox="0 0 24 24"><path d="M6.5 18a4.5 4.5 0 0 1-.4-9A6 6 0 0 1 17.8 10a3.9 3.9 0 0 1-.3 7.8z" fill="#8b98a5"/></svg>`,
    fog: `<svg viewBox="0 0 24 24"><path d="M6.5 18a4.5 4.5 0 0 1-.4-9A6 6 0 0 1 17.8 10a3.9 3.9 0 0 1-.3 7.8z" fill="#8b98a5"/><path d="M5 21h14M7 23h10" stroke="#5a6570" stroke-width="1.4" stroke-linecap="round"/></svg>`,
    rainy: `<svg viewBox="0 0 24 24"><path d="M6.5 16a4.5 4.5 0 0 1-.4-9A6 6 0 0 1 17.8 8a3.9 3.9 0 0 1-.3 7.8z" fill="#8b98a5"/><path d="M8 19v2.4M12 18.5v2.4M16 19v2.4" stroke="#4fc3f7" stroke-width="1.4" fill="none" stroke-linecap="round"/></svg>`,
    pouring: `<svg viewBox="0 0 24 24"><path d="M6.5 16a4.5 4.5 0 0 1-.4-9A6 6 0 0 1 17.8 8a3.9 3.9 0 0 1-.3 7.8z" fill="#8b98a5"/><path d="M8 19v3M12 18.5v3.5M16 19v3" stroke="#4fc3f7" stroke-width="1.6" fill="none" stroke-linecap="round"/></svg>`,
    snowy: `<svg viewBox="0 0 24 24"><path d="M6.5 16a4.5 4.5 0 0 1-.4-9A6 6 0 0 1 17.8 8a3.9 3.9 0 0 1-.3 7.8z" fill="#8b98a5"/><g fill="#cfe9f5"><circle cx="9" cy="20" r="1"/><circle cx="13" cy="19.4" r="1"/><circle cx="16.5" cy="20" r="1"/></g></svg>`,
    lightning: `<svg viewBox="0 0 24 24"><path d="M6.5 15a4.5 4.5 0 0 1-.4-9A6 6 0 0 1 17.8 7a3.9 3.9 0 0 1-.3 7.8z" fill="#8b98a5"/><path d="M13 14l-3 5h2.6L11.6 22l4-6h-2.6L14 14z" fill="#ffd54f"/></svg>`,
    windy: `<svg viewBox="0 0 24 24"><path d="M6.5 16a4.5 4.5 0 0 1-.4-9A6 6 0 0 1 17.8 8a3.9 3.9 0 0 1-.3 7.8z" fill="#8b98a5"/><path d="M4 20c3 0 3-2 6-2s3 2 6 2" stroke="#5a6570" stroke-width="1.4" fill="none" stroke-linecap="round"/></svg>`,
  };

  _forecastDayHtml(d, i) {
    const dt = d.dt ? new Date(d.dt) : null;
    const dn = dt && !isNaN(dt)
      ? dt.toLocaleDateString([], { weekday: "short" })
      : `D${i + 1}`;
    const icon =
      HomeClimatePanel.WEATHER_ICONS[d.cond] || HomeClimatePanel.WEATHER_ICONS.cloudy;
    return `<div class="fday${i === 0 ? " on" : ""}"><span class="dn">${this._esc(dn)}</span>
      ${icon}
      <span class="dt">${d.hi != null ? `${Math.round(d.hi)}°` : "—"} <i>${d.lo != null ? `${Math.round(d.lo)}°` : ""}</i></span></div>`;
  }

  async _ensureForecast() {
    if (this._forecast && Date.now() - (this._forecastAt || 0) < 30 * 60000) return;
    try {
      const fc = await this._ws({ type: "home_climate_control/get_forecast" });
      this._forecastAt = Date.now();
      this._forecast = fc && (fc.daily?.length || fc.hourly?.length) ? fc : null;
    } catch {
      this._forecast = null;
      // backoff: retry in ~6 min, not on every 30 s poll
      this._forecastAt = Date.now() - 24 * 60000;
    }
  }

  _alertsRow(sys) {
    let updateBanner = "";
    const alerts = [];
    // one alert per flagged room — the unconditional `break` after the
    // first entry meant only room #1 was ever examined (audit M9)
    for (const [name, r] of Object.entries(sys?.boiler?.health?.rooms || {})) {
      if (r.flag)
        alerts.push(`⚠ ${this._esc(name)} struggles to reach target — check radiators/TRV`);
    }
    for (const d of this._status?.devices || []) {
      if (!d.online)
        alerts.push(`⚠ Board offline: ${this._esc(d.name || d.node_id)}`);
      if (HomeClimatePanel.OTA_ACTIVE.has(d.ota_state))
        alerts.push(`⏳ Update running on ${this._esc(d.name || d.node_id)} (${this._esc(d.ota_state)})`);
    }
    for (const w of sys?.warnings || []) {
      alerts.push(`⚠ ${this._esc(w.title.replace(/^Home Climate — /, ""))}`);
    }
    const fs = sys?.boiler?.failsafe;
    if (fs && !["OFF", "connected"].includes(fs))
      alerts.push(`🚨 Failsafe ${this._esc(fs)}`);
    if (!alerts.length) return "";
    return `<div class="card wide" style="border-color:#a33;margin-bottom:12px;padding:10px 14px">
      ${alerts.map((a) => `<div class="sub" style="margin:2px 0">${a}</div>`).join("")}
    </div>`;
  }

  /** The firmware-update announcement: ABOVE the boiler card, in the
      app's own type — same text colour/size as every other surface. */
  _updateBannerHtml(sys) {
    if (!sys?.update_info?.available) return "";
    const ver = this._esc(sys.update_info.latest_version || "");
    const outdated = (sys.update_info.outdated_devices || [])
      .filter((d) => d.node_id && d.node_id !== "demo")
      .map((d) => this._esc(d.name || d.node_id)).join(", ");
    return `
      <div class="card wide upd-banner">
        <div class="upd-ic">
          <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" aria-hidden="true"><path d="M12 3l4 4h-3v6h-2V7H8l4-4zm-7 12h14v2H5v-2zm0 4h14v2H5v-2z"/></svg>
        </div>
        <div style="flex:1 1 auto;min-width:180px">
          <div><b>Board firmware update</b>${ver ? ` — <b>v${ver}</b>` : ""} available${outdated ? ` for <span class="sub" style="margin:0">${outdated}</span>` : ""}</div>
          <div class="sub" style="font-size:.78rem;margin:2px 0 0">Signed image, verified on the board before it boots. The board restarts itself once — CH control pauses for about a minute.</div>
        </div>
        <button type="button" class="a" data-tab="system" style="flex:0 0 auto">Update →</button>
      </div>`;
  }

  static FLOOR_LABEL = (f) =>
    f === 0 ? "Ground floor" : `${f}${f === 1 ? "st" : f === 2 ? "nd" : f === 3 ? "rd" : "th"} floor`;

  static ZONE_PRESET_OPTS = ["comfort", "eco", "away", "boost"];

  // One plain line under the nav: what each tab is for.
  static TAB_HINTS = {
    rooms: "Every room at a glance — the house, one card per room.",
    heatangel: "The AI keeper — what it may do, and where it may do it.",
    stats: "What the house burns and pays — gas use, efficiency, meter comparison.",
    system: "The board, firmware and engineering telemetry in one place.",
    settings: "The brain of the system — policies, learning and safety.",
  };

  _addRoomHeaderHtml() {
    // "+ Add room" row shown over the room list (and the empty state);
    // includes the add/edit popup when one is open, and the Holiday
    // control (house-wide away with return planning).
    const s = this._systems()[0] || {};
    const holidayActive = s.holiday_until_ts != null && s.holiday_until_ts > Date.now() / 1000;
    const suitcase = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" style="width:15px;height:15px">
        <rect x="4" y="8" width="16" height="11" rx="2.5"/>
        <path d="M9.5 8V6.5A2.5 2.5 0 0 1 12 4v0a2.5 2.5 0 0 1 2.5 2.5V8"/>
        <path d="M4 13h16"/></svg>`;
    let out = "";
    if (holidayActive) {
      const until = new Date(s.holiday_until_ts * 1000).toLocaleString([], {
        weekday: "short", hour: "2-digit", minute: "2-digit" });
      const preheat = s.holiday_preheat_at
        ? ` · pre-heating starts <b>${new Date(s.holiday_preheat_at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</b>`
        : "";
      out += `
        <div class="hol-banner">
          <span class="hol-dot"></span>
          <span>Holiday — house away until <b>${this._esc(until)}</b>${preheat} · every room on away</span>
          <button type="button" class="ghost hol-stop" data-action="holiday-end">End holiday</button>
        </div>`;
    } else {
      out += `
        <div style="display:flex;justify-content:flex-end;margin:2px 0 10px;gap:10px">
          <button type="button" class="ghost" data-action="holiday-open"
            style="display:inline-flex;align-items:center;gap:7px">${suitcase}Holiday</button>
          <button type="button" class="a" data-zone-action="add"
            style="display:inline-flex;align-items:center;font-size:.891rem">+ Add room</button>
        </div>`;
    }
    if (this._holidayModal) {
      // a typed return time must survive the rooms live-update swap —
      // keep it in a draft, reset only on cancel/confirm (audit A3)
      const dflt = new Date(Date.now() + 7 * 86400000);
      dflt.setMinutes(0, 0, 0);
      const iso = this._holUntilDraft || new Date(dflt.getTime() - dflt.getTimezoneOffset() * 60000)
        .toISOString().slice(0, 16);
      out += `
      <div class="modal-back" data-zone-action="holiday-close"><div class="modal-card">
        <div class="mhead"><div class="mchip">
          <svg viewBox="0 0 24 24" fill="none" stroke="#9aa7b5" stroke-width="1.6" style="width:20px;height:20px">
            <rect x="4" y="8" width="16" height="11" rx="2.5"/>
            <path d="M9.5 8V6.5A2.5 2.5 0 0 1 12 4v0a2.5 2.5 0 0 1 2.5 2.5V8"/>
            <path d="M4 13h16"/></svg></div>
          <div class="mtitle">Holiday — house-wide away</div></div>
        <p class="q">Every controlled room drops to the away preset until you're back. Heating restarts before the return so the house is warm when you walk in — schedule and occupancy wait until then.</p>
        <div class="hol-flds">
          <span class="mini"><i>Away for</i>
            <span style="display:flex;gap:6px;flex-wrap:wrap;padding-top:2px">
              ${[["Tonight", 1], ["Weekend", 3], ["1 week", 7], ["2 weeks", 14]].map(([l, d]) =>
                `<button type="button" class="dur" data-holiday-dur="${d}">${l}</button>`).join("")}
            </span></span>
          <span class="mini"><i>…or until (date &amp; time)</i><input type="datetime-local" id="hol-until" value="${iso}"></span>
          <span class="mini"><i>Pre-heat lead</i>
            <span style="display:flex;gap:6px;padding-top:2px">
              ${[[30, "30 min"], [45, "45 min"], [60, "1 h"], [0, "Off"]].map(([m, l]) =>
                `<button type="button" class="dur ${m === (this._holLead ?? 45) ? "a" : ""}" data-hol-lead="${m}">${l}</button>`).join("")}
            </span></span>
        </div>
        <div class="hol-preview"><span id="hol-preview-text"></span></div>
        <input type="hidden" id="hol-lead" value="${this._holLead ?? 45}">
        <div class="act">
          <button type="button" class="ghost" data-action="holiday-cancel">Cancel</button>
          <button type="button" class="a" data-action="holiday-confirm">Away</button>
        </div>
      </div></div>`;
    }
    if (this._addingRoom) {
      out += `
      <div class="modal-back" data-zone-action="modal-close"><div class="modal-card">${this._roomFormHtml(null)}</div></div>`;
    }
    return out;
  }

  _zonesHtml(sys, compact = false) {
    const zones = sys.zones || [];
    if (!zones.length) {
      let out = `<div class="card empty">No rooms configured. Add a room now (TRV + optional temp sensor).</div>`;
      if (!compact) {
        // Zero rooms: the empty card is the only body; still render the
        // "+ Add room" header plus the add popup when open.
        out += this._addRoomHeaderHtml(sys);
      }
      return out;
    }
    const ctx = {
      compact,
      cal: sys.boiler?.calibration || {},
      rates: sys.boiler?.setbacks?.rooms || {},
      dts: sys.boiler?.deadtime?.rooms || {},
      health: sys.boiler?.health?.rooms || {},
      insul: sys.boiler?.insulation?.rooms || {},
      hist: this._roomHistData || { rooms: {} },
    };
    // Group rooms by floor (0 = ground); stable order inside each floor.
    const byFloor = new Map();
    for (const z of zones) {
      const f = Number.isFinite(z.floor) ? z.floor : 0;
      if (!byFloor.has(f)) byFloor.set(f, []);
      byFloor.get(f).push(z);
    }
    const floors = [...byFloor.keys()].sort((a, b) => a - b);
    const body = floors
      .map((f) => `
        ${compact ? "" : `<div class="floor-head">${HomeClimatePanel.FLOOR_LABEL(f)}</div>`}
        <div class="zones">
          ${byFloor.get(f).map((z) => this._zoneCard(z, ctx)).join("")}
        </div>`)
      .join("");
    if (compact) return body;
    // "+ Add room" lives at the top of the Rooms tab, above the first
    // shown floor; add/edit forms open as a popup over the list.
    let modal = "";
    if (this._schedulingZone) {
      const sz = zones.find((zz) => zz.name === this._schedulingZone);
      if (!sz) {
        this._schedulingZone = null;   // stale target — drop silently
      } else {
        modal = `<div class="modal-back" data-zone-action="modal-close"><div class="modal-card">${this._scheduleFormHtml(sz)}</div></div>`;
      }
    }
    if (!modal && this._editingZone) {
      const ez = zones.find((zz) => zz.name === this._editingZone);
      if (!ez) {
        this._editingZone = null;   // stale edit target — drop silently
      } else {
        modal = `<div class="modal-back" data-zone-action="modal-close"><div class="modal-card">${this._roomFormHtml(ez)}</div></div>`;
      }
    }
    return `${this._addRoomHeaderHtml()}${body}${modal}`;
  }

  _collectScheduleDraft() {
    // Read the current inputs back into the draft so add/delete re-renders
    // keep the user's in-progress edits.
    const r = this.shadowRoot;
    this._scheduleDraft = this._scheduleDraft.map((seg, i) => {
      const dayBtns = [...r.querySelectorAll(`[data-zone-action="sched-day"][data-idx="${i}"]`)];
      return {
        days: dayBtns.filter((b) => b.classList.contains("a"))
          .map((b) => parseInt(b.getAttribute("data-day"), 10)),
        start: r.getElementById(`sched-start-${i}`)?.value || seg.start,
        end: r.getElementById(`sched-end-${i}`)?.value || seg.end,
        temp: parseFloat(r.getElementById(`sched-temp-${i}`)?.value) || seg.temp,
      };
    });
  }

  _scheduleFormHtml(z) {
    const DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"];
    const wrows = this._scheduleDraft.map((s, i) => `
      <div class="wintile">
        <span class="days">
          ${DAYS.map((d, di) => `
            <button type="button" class="${s.days.includes(di) ? "a" : ""}" data-zone-action="sched-day" data-idx="${i}" data-day="${di}"
              title="Toggle ${d}">${d}</button>`).join("")}
        </span>
        <span class="mini"><i>From</i><input type="time" id="sched-start-${i}" value="${this._esc(s.start)}"></span>
        <span class="mini"><i>To</i><input type="time" id="sched-end-${i}" value="${this._esc(s.end)}"></span>
        <span class="mini"><i>Target</i><input type="number" id="sched-temp-${i}" step="0.5" min="5" max="30" value="${s.temp}"></span>
        <span class="unit">°C</span>
        <button type="button" class="ghost" data-zone-action="sched-del" data-idx="${i}" title="Remove this window" style="margin-left:auto;padding:5px 12px">✕</button>
      </div>`).join("");
    return `
      <div class="mhead"><div class="mchip">🗓</div>
        <div class="mtitle">Schedule — ${this._esc(z.name || "")}</div>
        <span class="meta" style="margin-left:auto">${this._scheduleDraft.length} window${this._scheduleDraft.length === 1 ? "" : "s"}</span></div>
      <p class="q">Windows set the room's target while they run; outside them the room holds its set temperature. A window past midnight (e.g. 22:00 → 06:00) belongs to its start day. Away / Eco / Boost still override the program.</p>
      <div class="tl-cap"><span class="tl-t">The day, drawn — every window's span</span>
        <span class="tl-capv">${this._scheduleDraft.some((s) => (s.temp ?? 21) < 20) ? "setback windows in green" : "comfort windows in cyan"}</span></div>
      <div class="tl-bar" id="hcc-sched-tl"></div>
      <div class="tl-hours">${["00h", "03h", "06h", "09h", "12h", "15h", "18h", "21h"].map((h) => `<span>${h}</span>`).join("")}</div>
      ${wrows || '<p class="sub" style="margin:4px 0">No windows — the room heats at its set temperature around the clock.</p>'}
      <div class="act lay"><button type="button" class="ghost" data-zone-action="sched-add">+ Add window</button></div>
      <div class="copy">
        <span class="l">Copy from</span>
        <select id="hcc-sched-copy" ${""}>
          <option value="">— choose a room —</option>
          ${(this._systems()[0]?.zones || [])
            .filter((zz) => zz.name !== z.name && (zz.schedule || []).length)
            .map((zz) => `<option value="${this._esc(zz.name || "")}">${this._esc(zz.name || "")}</option>`).join("")}
        </select>
        <button type="button" class="ghost" data-zone-action="sched-copy">Copy its windows here</button>
      </div>
      <div class="act"><span class="meta" style="margin-right:auto">overlapping windows are rejected before saving</span>
        <button type="button" class="ghost" data-zone-action="sched-cancel">Cancel</button>
        <button type="button" class="a" data-zone-action="sched-save">Save</button></div>`;
  }

  /** Draw the schedule timeline from the draft: one bar, every window
      placed where it runs (midnight wraps draw both halves). */
  _scheduleTimelinePaint() {
    const root = this.shadowRoot;
    const bar = root.getElementById("hcc-sched-tl");
    if (!bar) return;
    const pct = (hhmm) => {
      const [h, m] = String(hhmm || "0:0").split(":").map(Number);
      return ((h || 0) * 60 + (m || 0)) / 1440 * 100;
    };
    const wins = this._scheduleDraft
      .map((s) => ({ start: s.start, end: s.end, temp: s.temp ?? 21 }))
      .filter((w) => w.start != null && w.end != null);
    const blocks = [];
    for (const w of wins) {
      const a2 = pct(w.start), b = pct(w.end);
      const cls = w.temp < 20 ? "tl-win night" : "tl-win";
      const label = `${w.temp}°`;
      if (b > a2) blocks.push(`<span class="${cls}" style="left:${a2.toFixed(2)}%;width:${(b - a2).toFixed(2)}%">${label}</span>`);
      else {
        blocks.push(`<span class="${cls}" style="left:${a2.toFixed(2)}%;width:${(100 - a2).toFixed(2)}%">${label}</span>`);
        blocks.push(`<span class="${cls}" style="left:0%;width:${b.toFixed(2)}%">${label}</span>`);
      }
    }
    bar.innerHTML = blocks.join("") || '<span style="font-size:.72rem;color:#5a6570">no windows — the room heats around the clock</span>';
  }

  /** While the schedule popup is open, keep the timeline honest: the draft
      lives partly in the DOM inputs, so a light tick re-reads them. */
  _scheduleTimelineTick_() {
    if (!this._schedulingZone) {
      if (this._schedTlTimer) { clearInterval(this._schedTlTimer); this._schedTlTimer = null; }
      return;
    }
    if (this._schedTlTimer) return;
    this._schedTlTimer = setInterval(() => {
      if (!this._schedulingZone) return;
      // fold the DOM input values into the draft views without a render
      this._collectScheduleDraft();
      this._scheduleTimelinePaint();
    }, 1000);
  }

  async _saveSchedule() {
    if (!this._schedulingZone) return;
    this._collectScheduleDraft();
    const zone = this._schedulingZone;
    const draft = this._scheduleDraft;
    // client-side sanity so the user sees the mistake, not a silent drop
    for (const s of draft) {
      if (!s.days.length) {
        this._error = `A window has no days selected — tick at least one day.`;
        this._render(); return;
      }
      if (s.start === s.end) {
        this._error = `A window runs ${s.start} → ${s.end}: zero length.`;
        this._render(); return;
      }
      if (!(s.temp >= 5 && s.temp <= 30)) {
        this._error = `Window temperature must be between 5 and 30 °C.`;
        this._render(); return;
      }
    }
    // overlap check mirrors the backend (HH:MM compare, midnight wrap)
    const mins = (t) => { const [h, m] = t.split(":").map(Number); return h * 60 + m; };
    const spans = [];
    for (const s of draft) {
      const a = mins(s.start), b = mins(s.end);
      for (const d of s.days) {
        if (a < b) spans.push([d, a, b]);
        else if (a > b) { spans.push([d, a, 1440]); spans.push([d, 0, b]); }
      }
    }
    for (let i = 0; i < spans.length; i++)
      for (let j = i + 1; j < spans.length; j++) {
        const [d1, a1, b1] = spans[i], [d2, a2, b2] = spans[j];
        if (d1 === d2 && a1 < b2 && a2 < b1) {
          this._error = "Two windows overlap on the same day — adjust the times.";
          this._render(); return;
        }
      }
    try {
      await this._ws({
        type: "home_climate_control/set_zone_schedule", zone,
        schedule: draft.map((s) => ({
          days: [...new Set(s.days)].sort(),
          start: s.start, end: s.end, temp: Math.round(s.temp * 2) / 2,
        })),
      });
      this._schedulingZone = null;
      this._scheduleDraft = [];
      this._flashNotice(`Schedule saved for ${zone}.`);
    } catch (err) {
      this._setError(err);
    }
    await this._refresh();
    this._render();
  }

  _saveAddRoomForm() {
    const r = this.shadowRoot;
    const prefix = this._editingZone ? "er" : "nr";
    // Only capture when the form is actually in the DOM. The Edit/Add click
    // sets _editingZone/_addingRoom BEFORE the form renders, so the previous
    // DOM is still the room list — reading it produces an all-empty draft
    // that _restoreAddRoomForm would overwrite on top of a correct prefill,
    // blanking the user's saved TRV/temp/floor/humidity on every edit open.
    if (!r.getElementById(prefix + "-floor") || !r.getElementById(prefix + "-trv")) {
      return null;
    }
    return {
      // Identity of the room THIS snapshot came from, so the restore can tell
      // whether the draft still belongs to the form about to be rendered.
      roomKey: r.getElementById(prefix + "-form-room")?.value || "",
      prefix,
      name: r.getElementById(prefix + "-name")?.value || "",
      control: r.getElementById(prefix + "-control")?.value || "smart",
      floor: r.getElementById(prefix + "-floor")?.value || "0",
      trv: r.getElementById(prefix + "-trv")?.value || "",
      sensor: r.getElementById(prefix + "-sensor")?.value || "",
      humidity: r.getElementById(prefix + "-humidity")?.value || "",
      window: r.getElementById(prefix + "-window")?.value || "",
      lux: r.getElementById(prefix + "-lux")?.value || "",
      co2: r.getElementById(prefix + "-co2")?.value || "",
      valve: r.getElementById(prefix + "-valve")?.value || "",
      radkw: r.getElementById(prefix + "-radkw")?.value || "",
      target: r.getElementById(prefix + "-target")?.value || "",
    };
  }

  _restoreAddRoomForm(s) {
    const r = this.shadowRoot;
    // The draft is only valid for the room it was captured on. When the
    // current form belongs to a DIFFERENT room (edit-switched rooms, or the
    // add form after an edit), restoring here would stomp the fresh, correct
    // prefill of the new room with stale values from the previous form.
    const marker = r.getElementById(s.prefix + "-form-room");
    if (marker && marker.value !== s.roomKey) return;
    const set = (id, v) => { const e = r.getElementById(id); if (e) e.value = v; };
    set(s.prefix + "-name", s.name);
    set(s.prefix + "-control", s.control);
    set(s.prefix + "-floor", s.floor);
    set(s.prefix + "-trv", s.trv);
    set(s.prefix + "-sensor", s.sensor);
    set(s.prefix + "-humidity", s.humidity);
    set(s.prefix + "-window", s.window);
    set(s.prefix + "-lux", s.lux);
    set(s.prefix + "-co2", s.co2);
    set(s.prefix + "-valve", s.valve);
    set(s.prefix + "-radkw", s.radkw);
    set(s.prefix + "-target", s.target);
  }

  _modeLabel(manual, valveMode, floorMode) {
    if (floorMode) return { cls: "floor", text: "⬛ floor" };
    if (manual) return { cls: "manual", text: "✋ manual" };
    if (valveMode) return { cls: "valve", text: "🎛 valve" };
    return { cls: "smart", text: "⚡ smart" };
  }

  /** Keep the holiday popup's return plan in sync with the chosen time. */
  _holidayPreview() {
    const root = this.shadowRoot;
    const inp = root.getElementById("hol-until");
    const lead = root.getElementById("hol-lead");
    const out = root.getElementById("hol-preview-text");
    if (!inp || !out) return;
    const update = () => {
      const until = inp.value ? new Date(inp.value) : null;
      const leadH = parseFloat(lead && lead.value) || 0;
      if (!until || Number.isNaN(until.getTime())) { out.textContent = ""; return; }
      const untilStr = until.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
      const warm = new Date(until.getTime() - leadH * 3600000);
      const warmStr = leadH > 0 ? ` · house starts warming <b>${warm.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</b>` : " · no pre-heat";
      out.innerHTML = `Return <b>${this._esc(untilStr)}</b>${warmStr} · rooms revert to their own schedules after`;
    };
    if (!inp.dataset.bound) {
      inp.dataset.bound = "1";
      inp.addEventListener("input", update);
      inp.addEventListener("change", update);
      const leadEl = root.getElementById("hol-lead");
      if (leadEl) leadEl.addEventListener("change", update);
    }
    update();
  }

  /** Show only the fields that mean something for the chosen heating —
      the behaviour approved in popups-a.html: underfloor rooms get the
      loop fields and lose the TRV/valve/radiator rows; manual radiator
      rooms lose the TRV climate and valve position. */
  _adaptRoomForm(prefix) {
    const r = this.shadowRoot;
    const sys = r.getElementById(prefix + "-system");
    if (!sys) return;
    const ctl = r.getElementById(prefix + "-control");
    const floor = sys.value === "floor";
    const mode = ctl ? ctl.value : "smart";
    const show = (id, on) => { const el = r.getElementById(id); if (el) el.style.display = on ? "" : "none"; };
    show(prefix + "-radiator-block", !floor);
    show(prefix + "-floor-block", floor);
    const card = r.querySelector(".modal-card");
    if (card) {
      const set = (sel, on) => card.querySelectorAll(sel).forEach((el) => el.style.display = on ? "" : "none");
      set(".f-trv", !floor && mode !== "manual");
      set(".f-valve", !floor && mode !== "manual");
      set(".f-rad", !floor);
      set(".f-uf", floor);
    }
  }

  _roomFormHtml(z) {
    const isEdit = z != null;
    const prefix = isEdit ? "er" : "nr";
    const hass = this._hass?.states || {};
    const friendly = (id) => hass[id]?.attributes?.friendly_name || id;
    const climates = Object.keys(hass)
      .filter((id) => id.startsWith("climate."))
      .sort((a, b) => friendly(a).localeCompare(friendly(b)));
    const tempSensors = Object.keys(hass)
      .filter((id) => id.startsWith("sensor.")
        && (hass[id]?.attributes?.device_class === "temperature"
          || hass[id]?.attributes?.state_class === "measurement"))
      .sort((a, b) => friendly(a).localeCompare(friendly(b)));
    const windowSensors = Object.keys(hass)
      .filter((id) => id.startsWith("binary_sensor.")
        && hass[id]?.attributes?.device_class === "opening")
      .sort((a, b) => friendly(a).localeCompare(friendly(b)));
    const luxSensors = Object.keys(hass)
      .filter((id) => id.startsWith("sensor.")
        && hass[id]?.attributes?.device_class === "illuminance")
      .sort((a, b) => friendly(a).localeCompare(friendly(b)));
    const co2Sensors = Object.keys(hass)
      .filter((id) => id.startsWith("sensor.")
        && hass[id]?.attributes?.device_class === "carbon_dioxide")
      .sort((a, b) => friendly(a).localeCompare(friendly(b)));
    const valveSensors = Object.keys(hass)
      .filter((id) => /^(sensor|number)\./.test(id)
        && /valve|position/i.test(id + " " + (hass[id]?.attributes?.friendly_name || "")))
      .sort((a, b) => friendly(a).localeCompare(friendly(b)));
    const humSensors = Object.keys(hass)
      .filter((id) => id.startsWith("sensor.")
        && (hass[id]?.attributes?.device_class === "humidity"
            || /humid/i.test(id + " " + (hass[id]?.attributes?.friendly_name || ""))))
      .sort((a, b) => friendly(a).localeCompare(friendly(b)));
    const curTrv = isEdit
      ? ((z.trv_climates && z.trv_climates.length)
          ? z.trv_climates.join(", ")
          : (z.trv || ""))
      : "";
    const curSensor = isEdit ? (z.temp_sensor || "") : "";
    const curWindows = isEdit ? (z.window_sensors || []).join(", ") : "";
    const curLux = isEdit ? (z.lux_sensor || "") : "";
    const curCo2 = isEdit ? (z.co2_sensor || "") : "";
    const curValve = isEdit ? (z.trv_position_entity || "") : "";
    const curHumidity = isEdit ? (z.humidity_sensor || "") : "";
    const curRadW = isEdit && z.radiator_kw != null ? Math.round(z.radiator_kw * 1000) : "";
    const curName = isEdit ? (z.name || "") : "";
    const curControl = isEdit ? (z.heat_control || "smart") : "smart";
    const curFloor = isEdit ? String(z.floor ?? 0) : "0";
    const curTarget = (isEdit && z.target_temperature != null)
      ? z.target_temperature : 20;
    const action = isEdit ? "save-edit" : "create";
    return `
      <input type="hidden" id="${prefix}-form-room" value="${isEdit ? this._esc(z.name || "") : "new"}">
      <div class="mhead"><div class="mchip">${isEdit ? "✎" : "🏠"}</div>
        <div class="mtitle">${isEdit ? "Edit room — " + this._esc(z.name || "") : "New room"}</div></div>
      <p class="q">A room is a name, a way of heating, and the sensors it listens to. Everything else is optional.</p>

      <div class="msec">Identity</div>
      <div class="flds">
        ${isEdit ? `<span class="mini" style="flex:0 1 200px"><i>Name</i><input id="${prefix}-name" type="text" value="${this._esc(curName)}"></span>`
                 : `<span class="mini" style="flex:1 1 220px"><i>Name</i><input id="${prefix}-name" type="text" placeholder="e.g. Kitchen" value="${this._esc(curName)}"></span>`}
        <span class="mini" style="flex:0 1 170px"><i>Floor</i><select id="${prefix}-floor">
            ${[0, 1, 2, 3].map((f) => `<option value="${f}" ${curFloor === String(f) ? "selected" : ""}>${HomeClimatePanel.FLOOR_LABEL(f)}</option>`).join("")}
          </select></span>
      </div>

      <div class="msec">How it heats</div>
      <div class="flds">
        <span class="mini" style="flex:1 1 220px"><i>Heating system</i><select id="${prefix}-system">
            <option value="radiator" ${curControl !== "floor" ? "selected" : ""}>Radiators (TRV-driven)</option>
            <option value="floor" ${curControl === "floor" ? "selected" : ""}>Underfloor heating (beta)</option>
          </select></span>
        <span class="mini" style="flex:1 1 220px" id="${prefix}-radiator-block"><i>Heater control</i><select id="${prefix}-control">
            <option value="smart" ${curControl === "smart" ? "selected" : ""}>Smart TRV (controlled)</option>
            <option value="valve" ${curControl === "valve" ? "selected" : ""}>Valve direct (HCC drives opening)</option>
            <option value="manual" ${curControl === "manual" ? "selected" : ""}>Manual radiator (observed)</option>
          </select></span>
      </div>

      <div class="msec">Target</div>
      <div class="flds">
        <span class="mini" style="flex:0 0 110px"><i>Reference °C</i><input id="${prefix}-target" type="number" step="0.5" min="5" max="30" value="${curTarget}"></span>
        <p class="sub" style="flex:1 1 220px;align-self:center;margin:0">What the room should sit at — manual rooms use it as the comfort-map reference.</p>
      </div>

      <div class="msec">Sensors · optional, the room falls back to its TRV's own</div>
      <div class="flds2">
        <span class="mini f-trv"><i>TRV climate · required for smart/valve</i>
          <input id="${prefix}-trv" list="${prefix}-climates" value="${this._esc(curTrv)}" placeholder="climate.… (blank for manual)">
          <datalist id="${prefix}-climates">${climates.map((c) => `<option value="${this._esc(c)}">${this._esc(friendly(c))}</option>`).join("")}</datalist></span>
        <span class="mini"><i>Temp sensor</i>
          <input id="${prefix}-sensor" list="${prefix}-sensors" value="${this._esc(curSensor)}" placeholder="sensor… (else TRV's own)">
          <datalist id="${prefix}-sensors">${tempSensors.map((c) => `<option value="${this._esc(c)}">${this._esc(friendly(c))}</option>`).join("")}</datalist></span>
        <span class="mini"><i>Humidity sensor</i>
          <input id="${prefix}-humidity" list="${prefix}-hums" value="${this._esc(curHumidity)}" placeholder="sensor.… % (else TRV's own)">
          <datalist id="${prefix}-hums">${humSensors.map((c) => `<option value="${this._esc(c)}">${this._esc(friendly(c))}</option>`).join("")}</datalist></span>
        <span class="mini"><i>Window / door · comma-sep</i>
          <input id="${prefix}-window" list="${prefix}-windows" value="${this._esc(curWindows)}" placeholder="binary_sensor.…">
          <datalist id="${prefix}-windows">${windowSensors.map((c) => `<option value="${this._esc(c)}">${this._esc(friendly(c))}</option>`).join("")}</datalist></span>
        <span class="mini"><i>Lux sensor · solar gain</i>
          <input id="${prefix}-lux" list="${prefix}-luxs" value="${this._esc(curLux)}" placeholder="sensor.…">
          <datalist id="${prefix}-luxs">${luxSensors.map((c) => `<option value="${this._esc(c)}">${this._esc(friendly(c))}</option>`).join("")}</datalist></span>
        <span class="mini"><i>CO₂ sensor · ventilation flag</i>
          <input id="${prefix}-co2" list="${prefix}-co2s" value="${this._esc(curCo2)}" placeholder="sensor.… ppm">
          <datalist id="${prefix}-co2s">${co2Sensors.map((c) => `<option value="${this._esc(c)}">${this._esc(friendly(c))}</option>`).join("")}</datalist></span>
        <span class="mini f-valve"><i>TRV valve position</i>
          <input id="${prefix}-valve" list="${prefix}-valves" value="${this._esc(curValve)}" placeholder="sensor.°/number.… 0-100%">
          <datalist id="${prefix}-valves">${valveSensors.map((c) => `<option value="${this._esc(c)}">${this._esc(friendly(c))}</option>`).join("")}</datalist></span>
        <span class="mini f-rad"><i>Radiator nominal power W · at ΔT50</i>
          <input id="${prefix}-radkw" type="text" inputmode="numeric" value="${this._esc(curRadW)}" placeholder="e.g. 1800"></span>
      </div>

      <div class="msec f-uf">Underfloor loop</div>
      <div class="flds2 f-uf" id="${prefix}-floor-block">
        <span class="mini"><i>Floor loop entity · required</i>
          <input id="${prefix}-floor-loop" value="${this._esc(isEdit && z.floor_loop_entity || "")}" placeholder="switch.… / number.… 0-100"></span>
        <span class="mini"><i>Mixing valve · mixed-loop retrofits</i>
          <input id="${prefix}-floor-mixer" value="${this._esc(isEdit && z.floor_mixer_entity || "")}" placeholder="number.…"></span>
        <span class="mini"><i>Surface sensor · cap protection, default 29 °C</i>
          <input id="${prefix}-floor-surface" value="${this._esc(isEdit && z.floor_surface_sensor || "")}" placeholder="sensor.…"></span>
        <span class="mini"><i>Flow sensor · hard 45 °C flow cap</i>
          <input id="${prefix}-floor-flow" value="${this._esc(isEdit && z.floor_flow_sensor || "")}" placeholder="sensor.…"></span>
        <span class="mini"><i>Pump entity · never heat a dry loop</i>
          <input id="${prefix}-floor-pump" value="${this._esc(isEdit && z.floor_pump_entity || "")}" placeholder="switch.…"></span>
      </div>

      <div class="act"><button type="button" class="ghost" data-zone-action="${isEdit ? "cancel-edit" : "cancel-add"}">Cancel</button>
        <button type="button" class="a" data-zone-action="${action}" ${isEdit ? `data-zone-name="${this._esc(z.name || "")}"` : ""}>${isEdit ? "Save changes" : "Create room"}</button></div>
      `;
  }

  /* Chip icons: a knob for the TRV head, a thermometer for the room sensor. */
  static BATT_ICONS = { trv: "🔘", temp: "🌡" };

  static ZAP_SVG = '<svg viewBox="0 0 24 24" fill="currentColor" style="width:100%;height:100%"><path d="M15.914 4a1.5 1.5 0 0 0-2.474-1.561l-9 9A1.5 1.5 0 0 0 5.5 14h4.002a.5.5 0 0 1 .471.666L8.086 20a1.5 1.5 0 0 0 2.475 1.56l9-9A1.5 1.5 0 0 0 18.5 10h-3.997a.5.5 0 0 1-.472-.667z"/></svg>';
  static FLOOR_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" style="width:100%;height:100%"><path d="M3 19.5h18"/><path d="M3 11.5c3-2.2 6 2.2 9 0s6 2.2 9 0" transform="translate(0,-4)"/><path d="M3 15.5c3-2.2 6 2.2 9 0s6 2.2 9 0" transform="translate(0,-4)"/></svg>';

  /* Temperature split for the tile: the integer part renders large, the
     decimals at half size ("22" + ".2"). */
  static _zcTempParts(v, cls) {
    const esc = (x) => String(x == null ? "" : x)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    const s = String(v);
    const dot = s.indexOf(".");
    const int_ = dot >= 0 ? s.slice(0, dot) : s;
    const dec = dot >= 0 ? s.slice(dot) : "";
    return '<span class="' + cls + '-int">' + esc(int_) + '</span>'
      + '<span class="' + cls + '-dec">' + esc(dec) + '</span>';
  }

  _zcIconHtml(z) {
    // The device defines the picture: a room with a smart TRV shows its
    // real TRV photo — also in valve-direct mode (driving the valve
    // degrees does not turn a Sonoff TRVZB into a dumb manual valve).
    // The manual-valve glyph is only for rooms that have NO TRV.
    const manual = z.heat_control === "manual" && !z.trv_model;
    const model = z.trv_model;
    if (model)
      return '<img class="zc-img" src="https://www.zigbee2mqtt.io/images/devices/'
        + encodeURIComponent(model) + '.png" alt="" data-zcfb="zap" title="'
        + this._esc(model) + '" onerror="hccZcIconError(this)">';
    if (manual)
      return '<img class="zc-img" src="/home_climate_control_static/mode-valve-manual.png" alt="" data-zcfb="zap" onerror="hccZcIconError(this)">';
    if (z.heat_control === "floor")
      return '<span class="zc-vec">' + HomeClimatePanel.FLOOR_SVG + '</span>';
    return '<span class="zc-vec">' + HomeClimatePanel.ZAP_SVG + '</span>';
  }

  /* ── device tracking (forecast-devices-mock transfer) ──────────────
     Problems = a linked device unavailable/unknown, a low battery, or
     humidity not configured. The badge hangs on the card's top edge;
     hover lists the problems, click opens the devices-&-links card. */
  static DEV_WARN_SVG = `<svg viewBox="0 0 24 24"><path d="M10.2 2.6 1.5 17.7c-.8 1.4.2 3.1 1.8 3.1h17.4c1.6 0 2.6-1.7 1.8-3.1L13.8 2.6c-.8-1.4-2.8-1.4-3.6 0z" fill="#ef5350" stroke="#0a0c0e" stroke-width="1.6"/><rect x="11" y="8.2" width="2" height="6.4" rx="1" fill="#fff"/><circle cx="12" cy="17" r="1.3" fill="#fff"/></svg>`;

  _devProblems(z) {
    const probs = [];
    const label = (k) =>
      k === "trv" ? "TRV" : k.charAt(0).toUpperCase() + k.slice(1);
    for (const d of z.linked_devices || []) {
      if (d.state === "unavailable" || d.state === "unknown")
        probs.push(`${label(d.kind)} — unavailable`);
    }
    for (const b of z.batteries || []) {
      if (b.low && b.level != null)
        probs.push(`${b.kind === "trv" ? "TRV" : "Sensor"} battery — ${Math.round(b.level)} %`);
    }
    if (!(z.linked_devices || []).some((d) => d.kind === "humidity") && z.humidity == null)
      probs.push("Humidity sensor — not configured");
    return probs;
  }

  _devStateText(d) {
    const s = d.state;
    if (s === "unavailable" || s === "unknown") return null;
    // every returned string lands in innerHTML — escape at the source:
    // a state string is integration-provided text, never trusted markup
    if (d.kind === "temperature" || d.kind === "humidity") {
      const v = parseFloat(s);
      if (!Number.isFinite(v)) return this._esc(s);
      return d.kind === "humidity" ? `${Math.round(v)} %` : `${this._fmt(v)} °C`;
    }
    if (d.kind === "trv") {
      const bits = [];
      if (s === "heat") bits.push("heating");
      else if (s === "off") bits.push("off");
      else bits.push(this._esc(s));
      if (d.temperature != null && Number.isFinite(Number(d.temperature)))
        bits.push(`${this._fmt(Number(d.temperature))} °C`);
      return bits.join(" · ");
    }
    return this._esc(s); // window: closed / open
  }

  _devWarnHtml(z, zkey) {
    const probs = this._devProblems(z);
    if (!probs.length) return "";
    const tip = `${probs.length} device${probs.length > 1 ? "s" : ""} with problems:\n${probs
      .map((p) => `· ${p}`)
      .join("\n")}`;
    const open = (this._devPopOpen || new Set()).has(zkey);
    const rows = [];
    const row = (name, val, ok) =>
      rows.push(
        `<div class="d"><span>${name}</span><span class="${ok ? "ok" : "bad"}">${this._esc(val)}</span></div>`
      );
    for (const d of z.linked_devices || []) {
      const txt = this._devStateText(d);
      row(
        d.kind === "trv" ? "🔥 TRV climate" : d.kind === "window" ? "🪟 Window sensor"
        : d.kind === "humidity" ? "💧 Humidity sensor" : "🌡 Temperature sensor",
        txt ?? (d.state === "unknown" ? "unknown" : "unavailable"),
        txt != null
      );
    }
    if (!z.linked_devices?.some((d) => d.kind === "humidity") && z.humidity == null)
      row("💧 Humidity sensor", "not configured", false);
    if (z.valve_pct != null)
      row("🎛 Valve position", `${Math.round(z.valve_pct)} %`, true);
    for (const b of z.batteries || []) {
      if (b.level == null) continue;
      row(
        b.kind === "trv" ? "🔋 TRV battery" : "🔋 Sensor battery",
        `${Math.round(b.level)} %`,
        !b.low
      );
    }
    const tempDev = (z.linked_devices || []).find((d) => d.kind === "temperature");
    const tempOut =
      !tempDev || tempDev.state === "unavailable" || tempDev.state === "unknown";
    const foot = tempOut
      ? "The room is using the TRV's own reading — expect slower response and less accurate control."
      : probs.length
        ? `${probs.length} device${probs.length > 1 ? "s" : ""} need attention.`
        : "All devices reporting.";
    return `${open ? `<div class="devpop" data-devpop="${this._esc(zkey)}">
      <h4>${this._esc(z.name || "Room")} — devices &amp; links</h4>
      ${rows.join("")}
      <div class="d" style="margin-top:6px;color:#6b7784">${foot}</div>
    </div>` : ""}
    <span class="devwarn" data-devwarn="${this._esc(zkey)}" data-tip="${this._esc(tip)}"
      title="">${HomeClimatePanel.DEV_WARN_SVG}</span>`;
  }

  _zoneCard(z, ctx) {
    const { compact, cal, rates, dts, health, insul, hist } = ctx;    const heat =
      String(z.hvac_action).includes("heat") || z.hvac_action === "heating";
    const rate = rates[z.name]?.warm_rate;
    const dt = dts[z.name]?.minutes;
    const ins = insul[z.name];
    const manual = z.heat_control === "manual";
    const calHere = cal.active && cal.zone === z.name;
    // Schedule chip: live label while a window is in force. The zone's
    // scheduled temp IS its effective setpoint inside a window, so the
    // effective target double-checks the program's arithmetic.
    const sched = (() => {
      const prog = z.schedule || [];
      if (manual || !prog.length) return null;
      const eff = z.effective_setpoint;
      const inWin = eff != null && z.target_temperature != null &&
        Math.abs(eff - z.target_temperature) > 0.05;
      const next = prog
        .map((s) => s.start)
        .sort()
        .find((s) => s > new Date().toTimeString().slice(0, 5));
      return {
        active: inWin,
        label: inWin
          ? `${Math.round(eff * 2) / 2}°`
          : (next ? `→${next}` : "Schedule"),
      };
    })();
    const trvBatt = (z.batteries || []).find((b) => b.kind === "trv");
    const sensBatt = (z.batteries || []).find((b) => b.kind === "temp");
    const gRow = (txt, low) =>
      `<div class="zc-grow${low ? " zc-low" : ""}"${low ? ' title="battery low"' : ""}>${this._esc(txt)}</div>`;
    const infoRows = [];
    if (z.humidity != null)
      infoRows.push(gRow(`Humidity: ${Math.round(z.humidity)}%`));
    if (sensBatt && sensBatt.level != null)
      infoRows.push(gRow(`Sensor Battery: ${Math.round(sensBatt.level)}%`, sensBatt.low));
    if (!manual && trvBatt && trvBatt.level != null)
      infoRows.push(gRow(`Valve Battery: ${Math.round(trvBatt.level)}%`, trvBatt.low));
    const infoRowsHtml = infoRows.length
      ? `<div class="zc-info-rows">${infoRows.join("")}</div>` : "";
        const railHtml = `
                  <div class="z-rail">
                    <div class="z-ddcol">
                      <div class="z-ddrow">
                        ${manual ? "<div></div>" : `
                        <div>
                          <span class="z-lbl">Mode</span>
                          <select data-zone-mode data-entity="${this._esc(z.entity_id || "")}" style="width:100%">
                            <option value="heat" ${String(z.hvac_mode) === "heat" ? "selected" : ""}>Heat</option>
                            <option value="off" ${String(z.hvac_mode) === "off" ? "selected" : ""}>Off</option>
                          </select>
                        </div>`}
                      </div>
                      <div class="z-ddrow">
                        ${manual ? "<div></div>" : `
                        <div>
                          <span class="z-lbl">Profile</span>
                          <select data-zone-preset data-entity="${this._esc(z.entity_id || "")}">
                            ${["none", "away", "eco", "comfort", "boost"]
                              .map(
                                (p) =>
                                  `<option value="${p}" ${z.preset_mode === p ? "selected" : ""}>${p}</option>`
                              )
                              .join("")}
                          </select>
                        </div>`}
                        ${z.heat_control === "valve" && z.trv_position_entity ? `
                        <button type="button" class="ghost" data-zone-action="exercise-valve"
                          data-zone-name="${this._esc(z.name || "")}"
                          title="Anti-stick sweep (min → max → back), ~2 min, only while idle">Ex. valve</button>` : ""}
                      </div>
                    </div>
                    <div class="zc-stack">
                      <details class="z-insights zc-ins e-fold">
                        <summary class="ghost" title="Per-room learning state"><svg viewBox="0 0 24 24" width="15" height="15" fill="currentColor" aria-hidden="true" style="margin-right:5px;flex:0 0 auto"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm0 18c-4.41 0-8-3.59-8-8s3.59-8 8-8 8 3.59 8 8-3.59 8-8 8zm-1-5h2v2h-2v-2zm0-8h2v6h-2V7z"/></svg>Insights</summary>
                        <div class="z-ins-panel">
                          ${!manual && rate ? `warms ${rate} °C/h · ` : ""}
                          ${z.model?.coef ? `AI model: ${(z.model.n ?? 0) >= 1000 ? Math.round((z.model.n ?? 0) / 1000 * 10) / 10 + "k" : Intl.NumberFormat().format((z.model.n ?? 0))} samples · RMSE ${this._esc(z.model.rmse ?? "?")} °C<br>` : ""}
                          ${!manual && dt != null ? `responds ~${dt} min · ` : ""}
                          ${!manual && z.lead_time_s != null && z.lead_time_s > 0 ? `lead ~${Math.round(z.lead_time_s / 60)} min · ` : ""}
                          ${!manual && ins?.label ? `insulation ${this._esc(ins.label)} (k=${ins.k}) · ` : ""}
                          temp source: ${z.temp_sensor ? this._esc(z.temp_sensor) : (!manual && z.temp_source === "trv" ? "TRV internal" : "—")}<br>
                          ${z.coast_deg ? `coast +${this._esc(z.coast_deg)}° after close${z.coast_pushed_sp ? ` · <b style="color:#4fc3f7">early-stop: valve closes at ${this._esc(z.coast_pushed_sp)}°</b>` : ""}<br>` : ""}
                          ${(z.guidance || []).map(g => `
                            <div class="z-guidance" data-gid="${this._esc(g.id || "")}">
                              <div style="display:flex;align-items:center;gap:6px;margin-top:4px">
                                <span style="color:${g.id === "coast" ? "#4fc3f7" : "#ffb74d"};flex:0 0 auto">◈</span>
                                <b style="color:#ffb74d">${this._esc(g.title || "")}</b>
                              </div>
                              <div style="color:var(--secondary-text-color,#aaa);margin:2px 0 4px 18px">${this._esc(g.detail || "")}</div>
                              ${g.action === "retest_ceiling" ? `<div style="margin:0 0 4px 18px"><button type="button" class="ghost" data-zone-action="goto-device" data-zone-name="${this._esc(z.name || "")}" title="Open the Device tab — Re-test boiler ceiling">Raise the ceiling → Device tab</button></div>` : ""}
                              ${g.applied_auto ? `<div style="margin:0 0 4px 18px;color:#81c784">✓ auto-applied this fix</div>` : ""}
                            </div>`).join("")}
                          ${!manual && z.trv ? `TRV: ${this._esc(z.trv)}<br>` : ""}
                          ${(z.window_sensors || []).length ? `window sensors: ${this._esc((z.window_sensors || []).join(", "))}<br>` : "no window sensors<br>"}
                          ${z.solar_gain ? `<span style="color:#ffd54f">☀️ solar gain</span> · ` : ""}${z.co2_ppm != null ? `CO₂ ${this._esc(z.co2_ppm)} ppm${z.needs_ventilation ? " ⚠ ventilate" : ""} · ` : ""}${this._valveStateText(z) ? `valve ${this._valveStateText(z)} · ` : ""}${z.radiator_kw_est != null ? `radiator ~${this._esc(z.radiator_kw_est)} kW · ` : ""}${z.balance && z.balance.state !== "learning" && z.balance.state !== "ok" ? `<span style="color:#ef9a9a">balance: ${this._esc(z.balance.state)}${z.balance.suggested_cap_pct ? ` — cap ≈ ${z.balance.suggested_cap_pct}%` : ""}</span>` : ""}
                        </div>
                      </details>
                      <button type="button" class="ghost" data-zone-action="edit"
                        data-zone-name="${this._esc(z.name || "")}"
                        title="Edit this room's settings">✎ Edit</button>
                      ${z.heat_control === "valve" && z.trv_position_entity ? `
                      <button type="button" class="ghost" data-zone-action="exercise-valve"
                        data-zone-name="${this._esc(z.name || "")}"
                        title="Anti-stick sweep (min → max → back), ~2 min, only while idle">Ex. valve</button>` : ""}
                      <button type="button" class="ghost zc-red" data-zone-action="remove"
                        data-zone-name="${this._esc(z.name || "")}"
                        title="Remove this room">🗑 Delete</button>
                    </div>
                  </div>`;
    
    // PROPOSAL F: glasshouse glow card body
    let boostLeft = null;
    if (z.boost_until_ts != null) {
      const mins = Math.max(0, Math.ceil((z.boost_until_ts * 1000 - Date.now()) / 60000));
      if (mins > 0 || z.preset_mode === "boost") boostLeft = mins;
    }
    const stInfo = manual ? { cls: "zc2-manual", label: "Manual", color: "#e0c469" }
      : String(z.hvac_mode) === "off" ? { cls: "zc2-off", label: "Off", color: "#4fc3f7" }
      : z.blocked_by ? { cls: "zc2-off", label: "No data", color: "#4fc3f7" }
      : z.window_open ? { cls: "zc2-window", label: "Open", color: "#4fc3f7" }
      : heat ? { cls: "zc2-heating", label: "Heating", color: "#ffb469" }
      : (z.current_temperature != null && z.effective_setpoint != null
          && z.current_temperature > z.effective_setpoint + 0.5
          ? { cls: "zc2-over", label: "Over target", color: "#4fc3f7" }
          : (z.demand_level === 0 ? { cls: "zc2-attgt", label: "At target", color: "#3ecf8e" }
            : { cls: "zc2-heating", label: "Heating", color: "#ffb469" }));
    const histCtx = hist;
    const insightDetails = railHtml.match(/<details[\s\S]*?<\/details>/);
    const fPills = [];
    const fPill = (label, val, opts = {}) =>
      fPills.push(`<span class="zc2-fpill${opts.cls ? " " + opts.cls : ""}"><span class="pdot"></span>${this._esc(label)}${val != null ? ` <span class="v">${this._esc(val)}</span>` : ""}</span>`);
    if (z.humidity != null) fPill("Humidity", `${Math.round(z.humidity)}%`);
    if (sensBatt && sensBatt.level != null) fPill("Sensor batt", `${Math.round(sensBatt.level)}%`, { cls: sensBatt.low ? "low" : "" });
    if (!manual && trvBatt && trvBatt.level != null) fPill("Valve batt", `${Math.round(trvBatt.level)}%`, { cls: trvBatt.low ? "low" : "" });
    if (!manual && z.valve_pct != null) {
      // the bound entity decides what the number MEANS: a sensor is the
      // TRV's live reported position — show it. A number is the
      // opening-degree LIMIT — showing it as a position lied about the
      // valve; the drive state is the truth for those rooms.
      if ((z.trv_position_entity || "").startsWith("sensor."))
        fPill("Valve position", `${Math.round(z.valve_pct)}%`);
      else {
        fPill("Valve", z.valve_state ?? "—");
        // valve-direct rooms: the Sonoff TRVZB remains the smart device
        // with its own motor — HCC SETS its valve position through the
        // device's opening/closing degrees every cycle. The label says
        // exactly that: a smart TRV whose valve HCC commands.
        const driving = z.heat_control === "valve";
        if (driving && z.valve_pct != null) {
          const model = z.trv_model ? ` (${z.trv_model})` : "";
          fPill(`TRV valve${model}`, `HCC sets ${Math.round(z.valve_pct)}%`);
        } else if (z.valve_pct > 0 && z.valve_pct < 100)
          fPill("Opening limit", `${Math.round(z.valve_pct)}%`, { cls: "dim" });
      }
    }
    if (!manual && z.preheat) fPill("pre-heat", null, { cls: "warn" });
    if (!manual && health[z.name]?.flag) fPill("struggling", null, { cls: "low" });
    if (!manual && health[z.name]?.block) fPill("TRV satisfied, room cold?", null, { cls: "warn" });
    if (!manual && calHere) fPill("calibrating… keep the room closed", null, { cls: "warn" });
    if (!manual && z.blocked_by === "no_temperature") fPill("no temperature data", null, { cls: "low" });
    const zkey = z.entity_id || z.name || "";
    const expanded = this._expandedZones.has(zkey);
    if (!expanded && !compact) {
      // ── SLIM card: one row, the essentials ──
      const slimBody = `                <div class="zc2-head">
                  <span class="zc-ico zc2-slim-ico">${this._zcIconHtml(z)}</span>
                  <div class="zc2-idcol">
                    <span class="zc-name">${this._esc(z.name || z.entity_id || "Room")}</span>
                    <span class="zc2-state"${boostLeft != null ? ' style="color:#ffb469"' : ""}><span class="dot"></span>${boostLeft != null ? `Boost · ${Math.max(1, boostLeft)} min` : stInfo.label}</span>
                  </div>
                  <span class="spacer"></span>
                  <div class="zc2-temp">
                    <span class="zc2-big">${HomeClimatePanel._zcTempParts2(z.current_temperature != null ? this._fmt(z.current_temperature) : "--")}<i>°C</i></span>
                    ${manual
                      ? (z.target_temperature != null
                          ? `<span class="zc2-tgtchip slim muted"><span class="v">${HomeClimatePanel._zcTempParts2(this._fmt(z.target_temperature))}</span><span class="lbl">ref</span></span>` : "")
                      : `<span class="zc2-tgtchip slim"><span class="v"><span class="zc-tgt-mirror">${HomeClimatePanel._zcTempParts2(z.effective_setpoint ?? z.target_temperature ?? 20)}</span></span>
                         <span class="lbl">target</span>
                         <input type="number" step="0.5" min="5" max="30" value="${z.effective_setpoint ?? z.target_temperature ?? 20}"
                           data-entity="${this._esc(z.entity_id || "")}" class="temp-input z-bigtemp" style="position:absolute;opacity:0;width:2px;height:2px" /></span>`}
                    ${!manual ? `<div class="zc2-adj">
                      <button type="button" class="z-tg" data-zone-action="dec" data-entity="${this._esc(z.entity_id || "")}" data-temp="${z.target_temperature ?? 20}">−</button>
                      <button type="button" class="z-tg" data-zone-action="inc" data-entity="${this._esc(z.entity_id || "")}" data-temp="${z.target_temperature ?? 20}">+</button>
                    </div>` : ""}
                  </div>
                  <span class="zc2-chev" title="Expand">›</span>
                </div>`;
      return `<div class="zc2-wrap"><div class="card zone zc2 slim ${stInfo.cls}" data-zone-expand="${this._esc(zkey)}">${slimBody}</div>${this._devWarnHtml(z, zkey)}</div>`;
    }
    const cardBody = `                <div class="zc2-head">
                  <span class="zc-ico">${this._zcIconHtml(z)}</span>
                  <div class="zc2-idcol" data-zone-collapse="${this._esc(zkey)}" title="Collapse">
                    <span class="zc-name">${this._esc(z.name || z.entity_id || "Room")}<span class="zc2-chev open">⌄</span></span>
                    <span class="zc2-state"><span class="dot"></span>${stInfo.label}</span>
                  </div>
                  <span class="spacer"></span>
                  <div class="zc2-temp">
                    <span class="zc2-big">${HomeClimatePanel._zcTempParts2(z.current_temperature != null ? this._fmt(z.current_temperature) : "--")}<i>°C</i></span>
                    ${manual
                      ? (z.target_temperature != null
                          ? `<span class="zc2-tgtchip muted"><span class="v">${HomeClimatePanel._zcTempParts2(this._fmt(z.target_temperature))}</span><span class="lbl">reference</span></span>` : "")
                      : `<span class="zc2-tgtchip"><span class="v"><span class="zc-tgt-mirror">${HomeClimatePanel._zcTempParts2(z.effective_setpoint ?? z.target_temperature ?? 20)}</span></span>
                         <span class="lbl">target</span>
                         <input type="number" step="0.5" min="5" max="30" value="${z.effective_setpoint ?? z.target_temperature ?? 20}"
                           data-entity="${this._esc(z.entity_id || "")}" class="temp-input z-bigtemp" style="position:absolute;opacity:0;width:2px;height:2px" /></span>`}
                    ${!manual ? `<div class="zc2-adj">
                      <button type="button" class="z-tg" data-zone-action="dec" data-entity="${this._esc(z.entity_id || "")}" data-temp="${z.target_temperature ?? 20}">−</button>
                      <button type="button" class="z-tg" data-zone-action="inc" data-entity="${this._esc(z.entity_id || "")}" data-temp="${z.target_temperature ?? 20}">+</button>
                    </div>` : ""}
                  </div>
                </div>
                <div class="zc2-chartwrap">
                  ${this._chartC(z, histCtx, { h: 86, predicted: manual ? false : true, band: true, tgt: z.effective_setpoint ?? z.target_temperature ?? null, color: stInfo.color })}
                </div>
                ${fPills.length ? `<div class="zc2-pills">${fPills.join("")}</div>` : ""}
                <div class="zc2-foot">
                  ${!manual ? `${this._presetChipsHtml(z, manual)}
` : ""}
                  <span class="spacer"></span>
                  ${!manual ? `<div class="zc2-boostrow">
                    ${boostLeft != null
                      ? `<span class="zc-booststate"><span class="zc-boostdot"></span>Boost until
                           ${new Date(z.boost_until_ts * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})}
                           — reverts by itself</span>
                         <button type="button" class="z-tg" data-boost-min="0" data-entity="${this._esc(z.entity_id || "")}"
                           title="Stop the boost and revert now">Stop boost</button>`
                      : `<span class="zc-chips" style="gap:6px">
                           ${[["30 min", 30], ["1 h", 60], ["2 h", 120], ["3 h", 180]].map(([label, m]) =>
                             `<button type="button" class="zc-chip" data-boost-min="${m}" data-entity="${this._esc(z.entity_id || "")}"
                               title="Boost this room for ${label}, then it reverts by itself">${label}</button>`).join("")}
                         </span>
                         <span class="zc-boostlbl">timed boost</span>`}
                  </div>` : ""}
                  ${!manual ? `<div class="acts">
                    <button type="button" class="z-tg" data-zone-action="schedule"
                      data-zone-name="${this._esc(z.name || "")}"
                      title="${sched?.active ? `Schedule — holding ${this._esc(sched.label)}` : (sched?.label ? `Schedule — next window ${this._esc(sched.label)}` : "Schedule — time program for this room. Empty = constant temperature.")}">Schedule</button>
                    <button type="button" class="z-tg" data-zone-action="calibrate"
                      data-entity="${this._esc(z.entity_id || "")}" data-zone-name="${this._esc(z.name || "")}"
                      title="Measure how fast this room heats up">Calibrate</button>
                  </div>` : ""}
                  <div class="zc2-headacts">
                    ${insightDetails
                      ? insightDetails[0]
                          .replace("<details", `<details data-fold-key="insights-${this._esc(zkey)}"`)
                          .replace(/<summary[\s\S]*?<\/summary>/,
                          `<summary class="zc2-icobtn" title="Per-room learning state">${(insightDetails[0].match(/<svg[\s\S]*?<\/svg>/) || ["ⓘ"])[0]}</summary>`)
                      : ""}
                    <button type="button" class="zc2-icobtn" data-zone-action="edit"
                      data-zone-name="${this._esc(z.name || "")}" title="Edit room">✎</button>
                    <button type="button" class="zc2-icobtn red" data-zone-action="remove"
                      data-zone-name="${this._esc(z.name || "")}" title="Remove room">🗑</button>
                  </div>
                </div>`;
    return `<div class="zc2-wrap"><div class="card zone zc2 ${stInfo.cls}">${cardBody}</div>${this._devWarnHtml(z, zkey)}</div>`;
  }

  static OTA_ACTIVE = new Set(["starting", "downloading", "rebooting"]);

  /** Progress bar / failure box markup for one device's OTA attempt. */
  static _otaHtml(d) {
    const esc = (x) =>
      String(x == null ? "" : x)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    const st = d.ota_state || "";
    if (!st || st === "done") {
      return st === "done"
        ? '<div class="ota-done">Firmware updated successfully.</div>'
        : "";
    }
    if (st === "failed") {
      const err = d.ota_error || "update failed";
      return `<div class="ota-fail"><span>⚠</span><div>
        <strong>Update failed.</strong> ${esc(err)}
      </div></div>`;
    }
    const pct =
      typeof d.ota_progress === "number" ? Math.max(0, Math.min(100, d.ota_progress)) : null;
    const label =
      st === "rebooting"
        ? "Flashing finished — board is rebooting…"
        : pct == null
          ? "Starting update…"
          : `Downloading firmware — ${pct}%`;
    const indeterminate = pct == null && st !== "rebooting";
    return `<div class="ota-wrap">
      <div class="ota-label">${label}</div>
      <div class="ota-bar ${indeterminate ? "ind" : ""}"><i style="width:${pct == null ? 30 : pct}%"></i></div>
    </div>`;
  }

  static _verTuple(v) {
    // Beta-aware, matching the backend: each dot chunk →
    // [num, final, beta], so 2.0.0b4 < 2.0.0b5 < 2.0.0 < 2.0.1.
    // The old parser dropped the suffix — 2.0.0b5 == 2.0.0b4 and the
    // board card never showed "available".
    return String(v || "")
      .replace(/^[vV]+/, "")
      .split(".")
      .map((n) => {
        const m = String(n).match(/^(\d+)([A-Za-z]?)(\d*)/);
        if (!m) return [0, 1, 0];
        return m[2]
          ? [parseInt(m[1], 10), 0, parseInt(m[3] || "0", 10)]
          : [parseInt(m[1], 10), 1, 0];
      });
  }

  /** True when semver a > b (device should be offered an update). */
  static _verNewer(a, b) {
    const A = HomeClimatePanel._verTuple(a);
    const B = HomeClimatePanel._verTuple(b);
    const len = Math.max(A.length, B.length);
    for (let i = 0; i < len; i++) {
      const X = A[i] || [0, 1, 0];
      const Y = B[i] || [0, 1, 0];
      for (let k = 0; k < 3; k++) {
        if (X[k] !== Y[k]) return X[k] > Y[k];
      }
    }
    return false;
  }

  /** Hours of the day covered by tariff bands (wrap-aware, per-hour bins)
      — drives the "unbilled hours" hint on the Gas metering card. */
  static _bandHours(bands) {
    let covered = 0;
    for (let h = 0; h < 24; h++) {
      for (const b of bands || []) {
        const f = Number(b.from_hour), t0 = Number(b.to_hour);
        if (!Number.isFinite(f) || !Number.isFinite(t0)) continue;
        const t = t0 === 0 ? 24 : t0; // "22 → 0" means midnight (second audit)
        const inBand = f <= t
          ? (h >= Math.floor(f) && h < Math.ceil(t))
          : (h >= Math.floor(f) || h < Math.ceil(t));
        if (inBand) { covered++; break; }
      }
    }
    return covered;
  }

  _boardSettingsHtml() {
    const devs = (this._status?.devices || []).filter((d) => d.online);
    if (!devs.length) return "";
    const selId =
      this._bsSel && devs.some((d) => d.node_id === this._bsSel)
        ? this._bsSel
        : devs[0].node_id;
    const dev = devs.find((d) => d.node_id === selId);
    const cfg = dev.cfg || {};
    const draft = this._bsDraft && this._bsDraft.node === selId ? this._bsDraft.v : null;
    const val = (k, dflt = "") => {
      if (draft && draft[k] != null) return draft[k];
      return cfg[k] != null ? cfg[k] : dflt;
    };
    const inp = (id, label, key, type = "text", ph = "") => `
      <div class="row"><label>${label}</label>
      <input id="${id}" data-bs-field="${key}" type="${type}" value="${this._esc(val(key))}" placeholder="${ph}"></div>`;
    return `
      <div class="card wide">
        <h3>Board settings</h3>
        <div class="row"><label>Device</label>
          <select id="hcc-bs-device">${devs.map((d) =>
            `<option value="${this._esc(d.node_id)}" ${d.node_id === selId ? "selected" : ""}>${this._esc(d.name || d.node_id)}</option>`
          ).join("")}</select></div>
        ${inp("hcc-bs-name", "Name", "device_name")}
        <div class="row"><label>MQTT host</label><span style="flex:1;display:flex;gap:8px">
          <input id="hcc-bs-host" data-bs-field="mqtt_host" type="text" value="${this._esc(val("mqtt_host"))}" style="flex:2">
          <input id="hcc-bs-port" data-bs-field="mqtt_port" type="number" value="${this._esc(val("mqtt_port", "1883"))}" style="flex:1;max-width:90px"></span></div>
        ${inp("hcc-bs-user", "MQTT user", "mqtt_user")}
        ${inp("hcc-bs-pass", "MQTT password", "mqtt_pass", "password", "(unchanged)")}
        ${inp("hcc-bs-ota", "OTA password", "ota_password", "password", cfg.ota_password_set ? "(set — type to replace)" : "(none)")}

        <p class="sub">Secrets are write-only. Saving reboots the board.
          ${cfg.ota_password_set ? " · OTA password: set" : ""}${cfg.mqtt_user_set ? " · MQTT user: set" : ""}
          ${dev.cfg_ts ? ` · synced ${this._ago(dev.cfg_ts)}` : " · pre-1.2.0 firmware: save works, live sync of board-side edits needs v1.2.0+"}</p>
        <button type="button" class="a" data-action="save-board">Save to board</button>
      </div>`;
  }

  _heatAngelHtml(sys) {
    const o = sys?.options || {};
    const rooms = (sys?.zones || []).map((z) => String(z.name || ""));
    const excl = new Set(o.ai_room_exclusions || []);
    const active = (sys?.zones || []).reduce(
      (n, z) => n + ((z.guidance || []).length ? 1 : 0), 0);
    const ck = (key, label, checked, note) => `
      <div class="row" style="align-items:center;gap:10px">
        <label class="sw" style="flex:0 0 auto"><input type="checkbox" class="sopt-live" data-sopt="${key}" ${checked ? "checked" : ""}><i></i></label>
        <div><div><b>${this._esc(label)}</b></div><div class="sub" style="margin:0">${note}</div></div>
      </div>`;
    const gated = !o.auto_master
      ? `<div class="sub" style="color:#ffb74d;margin-top:6px">⚠ Auto-Optimize master is OFF — HeatAngel can guide, but no adjust-rooms action will write. Settings tab → Auto on.</div>`
      : "";
    return `
    <div class="card wide">
      <h3 style="display:flex;align-items:center;gap:8px">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor" aria-hidden="true"><path d="M12 21l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.18L12 21z"/></svg>
        HeatAngel
        ${active ? `<span class="badge heat" style="font-size:.72rem">${active} room${active > 1 ? "s" : ""} off-route</span>` : ""}
      </h3>
      <div class="sub" style="margin-bottom:12px">The keeper that watches every room's route against what the house itself has learned — and says why when a room leaves it. It acts only where you allow, and you can see every action it takes.</div>
      ${ck("ai_enabled", "HeatAngel is on", o.ai_enabled !== false,
           "Master switch — off silences the AI everywhere: no cards, no acting, no early-stop")}
      <div style="height:10px"></div>
      <div class="sub" style="margin:0 0 6px"><b>What HeatAngel may do</b></div>
      ${ck("route_guide", "Guide — diagnosis cards on the rooms", o.route_guide !== false,
           "Room cards show what left the route, the evidence, and the suggested fix")}
      ${ck("route_autoapply", "Adjust rooms — the fixes it marks safe", o.route_autoapply === true,
           "Bounded, logged writes: the early-stop push and the +5 %/day valve-limit raise. Needs Auto-Optimize on.")}
      ${ck("ai_boiler", "Speak about the boiler", o.ai_boiler === true,
           "Boiler-side diagnosis (e.g. the ceiling starving the house on cold days) shows on the rooms")}
      ${gated}
      ${(sys?.zones || []).filter((z) => (z.guidance || []).length).length
        ? `<div style="height:12px"></div>
      <div class="sub" style="margin:0 0 6px"><b>What is happening — the off-route rooms</b></div>
      ${(sys?.zones || []).filter((z) => (z.guidance || []).length).map((z) => `
        <div class="ha-offroute">
          <div class="ha-or-head"><b>${this._esc(z.name || "Room")}</b>
            <span class="sub" style="margin:0">${(z.current_temperature ?? "?")} °C → dial ${(z.target_temperature ?? "?")}</span></div>
          ${(z.guidance || []).map((g) => `
            <div class="ha-or-card">
              <div style="display:flex;align-items:center;gap:6px">
                <span style="color:${g.id === "coast" ? "#4fc3f7" : "#ffb74d"};flex:0 0 auto">◈</span>
                <b style="font-size:.82rem">${this._esc(g.title || g.id || "off-route")}</b>
                ${g.auto_ok ? (o.auto_master && o.route_autoapply
                  ? `<span class="badge" style="font-size:.62rem">auto-fix ${g.applied_auto ? "applied" : "allowed"}</span>`
                  : `<span class="badge" style="font-size:.62rem;color:#ffb74d;border-color:#ffb74d55">suggestion — auto is off</span>`)
                  : `<span class="badge" style="font-size:.62rem">needs your decision</span>`}
              </div>
              ${g.detail ? `<div class="sub" style="margin:3px 0 0 20px">${g.detail}</div>` : ""}
              ${g.evidence ? `<div class="sub" style="margin:2px 0 0 20px;color:#8b98a5">${Object.entries(g.evidence).map(([k, v]) => `${this._esc(k)}: ${this._esc(String(v))}`).join(" · ")}</div>` : ""}
            </div>`).join("")}
        </div>`).join("")}`
        : ""}
      <div style="height:10px"></div>
      <div class="sub" style="margin:0 0 6px"><b>Where HeatAngel works</b></div>
      ${rooms.length ? rooms.map((n) => `
        <div class="row" style="align-items:center;gap:10px">
          <label class="sw" style="flex:0 0 auto"><input type="checkbox" class="ai-room" data-ai-room="${this._esc(n)}" ${excl.has(n) ? "" : "checked"}><i></i></label>
          <div>${this._esc(n)}${excl.has(n) ? ` <span class="sub" style="margin:0">— excluded, plain control</span>` : ""}</div>
        </div>`).join("")
      : `<div class="sub" style="margin:0">No rooms configured yet</div>`}

      <div style="height:10px"></div>
      <div class="sub" style="margin:0 0 6px"><b>The log</b> — every decision, gate and action, newest first</div>
      <div class="ha-log" id="ha-log">
        ${(sys?.heatangel_log || []).length
          ? [...(sys.heatangel_log)].reverse().map((r) => {
              const d = new Date((r.ts || 0) * 1000);
              const hh = String(d.getHours()).padStart(2, "0") + ":" +
                         String(d.getMinutes()).padStart(2, "0") + ":" +
                         String(d.getSeconds()).padStart(2, "0");
              return `<div class="ha-lrow"><span class="ha-ts">${hh}</span><span class="ha-room">${this._esc(r.room || "")}</span><span>${this._esc(r.msg || "")}</span></div>`;
            }).join("")
          : `<div class="sub" style="margin:0">Nothing yet — HeatAngel logs its first decision when a room leaves its route.</div>`}
      </div>
    </div>`;
  }

  _settingsHtml(sys) {
    const bi = sys?.boiler_info || {};
    const o = sys?.options || {};
    const detected = bi.detected_make
      ? `<p class="sub">Detected from boiler MemberID ${this._esc(String(bi.member_id ?? "?"))}: <strong>${this._esc(bi.detected_make)}</strong></p>`
      : `<p class="sub">No MemberID received yet — select manually.</p>`;
    const num = (v) => (v == null ? "" : this._esc(v));
    const optList = (domains, selected, placeholder) => {
      const hass = this._hass?.states || {};
      const opts = Object.keys(hass)
        .filter((id) => domains.some((d) => id.startsWith(d + ".")))
        .sort()
        .map((id) =>
          `<option value="${this._esc(id)}" ${id === selected ? "selected" : ""}>${this._esc(hass[id]?.attributes?.friendly_name || id)}</option>`
        ).join("");
      return `<option value="" ${!selected ? "selected" : ""}>${placeholder}</option>${opts}`;
    };
    const selCls = 'data-row-ctl';
    const numCls = selCls;
    // Presence chips: draft survives re-renders until Save commits it.
    const occSel = Array.isArray(this._occDraft)
      ? this._occDraft
      : (o.occupancy_trackers || []);
    const hassStates = this._hass?.states || {};
    const fname = (id) => hassStates[id]?.attributes?.friendly_name || id;
    const presenceIds = Object.keys(hassStates)
      .filter((id) => /^(device_tracker|person|binary_sensor)\./.test(id))
      .sort();
    const avail = presenceIds.filter((id) => !occSel.includes(id));
    const chips = occSel.length
      ? occSel.map((id) =>
          `<span class="chip"><span>${this._esc(fname(id))}</span><button type="button" data-occ-remove="${this._esc(id)}" title="Remove">✕</button></span>`
        ).join("")
      : `<span class="sub" style="margin:0">No presence entities selected</span>`;
    const ck = (key, label, checked) => `
      <label class="sw"><input type="checkbox" class="sopt-live" data-sopt="${key}" ${checked ? "checked" : ""}><i></i><span>${label}</span></label>`;
    const saveBtn = (group) => `
      <button class="ghost" type="button" data-sopt-save="${group}"
        style="margin-top:8px;padding:6px 14px">Save</button>
      <span class="sopt-msg" data-sopt-msg="${group}" style="margin-left:8px;font-size:.85rem"></span>`;
    return `
      <div class="so-root">
      <div class="sys-strip">
        <span class="bname">The policy desk</span>
        <span class="badge cy">curve ${o.curve_coeff != null ? this._esc(String(o.curve_coeff)) : "—"}</span>
        <span class="badge ${o.autotune_curve ? "on" : ""}">learning ${o.autotune_curve ? "on" : "off"}</span>
        <span class="badge ${o.auto_master ? "on" : ""}">master ${o.auto_master ? "on" : "off"}</span>
        <span class="badge ${o.balance_autocap ? "on" : ""}">auto-balance ${o.balance_autocap ? "on" : "off"}</span>
        <span class="meta">outdoor: ${o.outdoor_sensor ? "HA entity" : "boiler"} · ${Array.isArray(o.gas_price_bands) && o.gas_price_bands.length ? `tariff bands (${o.gas_price_bands.length})` : `price ${o.gas_price_per_kwh != null ? this._esc(String(o.gas_price_per_kwh)) : "—"} ${this._cur().sym}/kWh`}</span>
      </div>

      <div class="floor-head" style="margin-top:14px">How hard the boiler works</div>
      <div class="band">
      <div class="card">
        <h3>Curve &amp; flow limits</h3>
        <p class="q">The outdoor temperature decides the water temperature — these are the guard rails.</p>
        <div class="flds">
          <span class="mini"><i>Coefficient</i><input type="number" id="so-curve" step="0.1" min="0.2" max="3" value="${num(o.curve_coeff)}" ${numCls}></span>
          <span class="mini"><i>Design out °C</i><input type="number" id="so-design-outdoor" step="1" min="-35" max="15" value="${num(o.design_outdoor ?? -10)}" ${numCls}></span>
          <span class="mini"><i>Min flow °C</i><input type="number" id="so-minflow" step="1" min="10" max="90" value="${num(o.min_flow_temp)}" ${numCls}></span>
          <span class="mini"><i>Max flow °C</i><input type="number" id="so-maxflow" step="1" min="20" max="95" value="${num(o.max_flow_temp)}" ${numCls}></span>
        </div>
        ${ck("autotune_curve", "Auto-tune the curve", o.autotune_curve)}
        <div class="row"><label class="sw"><input type="checkbox" class="sopt-live" data-sopt="learn_setbacks" ${o.learn_setbacks ? "checked" : ""}><i></i><span>Learn smart setbacks</span></label>
          <p class="sub">Deepens eco/away targets on its own while you are out.</p></div>
        <div class="act"><button type="button" class="ghost" data-action="debug-open" title="Live HCC event feed (control loop, TRV actions, valve moves)">Debug</button>
          <button type="button" class="apply" data-sopt-save="curve">Apply</button><span class="sopt-msg" data-sopt-msg="curve"></span></div>
      </div>
      <div class="card">
        <h3>Preset temperatures</h3>
        <p class="q">The absolute target a room gets while a preset is active.</p>
        <div class="flds">
          <span class="mini"><i>Comfort</i><input type="number" id="so-pre-comfort" step="0.5" min="5" max="35" value="${num(o.preset_temps?.comfort)}" ${numCls}></span>
          <span class="mini"><i>Eco</i><input type="number" id="so-pre-eco" step="0.5" min="5" max="35" value="${num(o.preset_temps?.eco)}" ${numCls}></span>
          <span class="mini"><i>Away</i><input type="number" id="so-pre-away" step="0.5" min="5" max="35" value="${num(o.preset_temps?.away)}" ${numCls}></span>
          <span class="mini"><i>Boost</i><input type="number" id="so-pre-boost" step="0.5" min="5" max="35" value="${num(o.preset_temps?.boost)}" ${numCls}></span>
        </div>
        <p class="sub">Smart setbacks may deepen away/eco per room.</p>
        <div class="act"><button type="button" class="apply" data-sopt-save="presets">Apply</button><span class="sopt-msg" data-sopt-msg="presets"></span></div>
      </div>
      <div class="card">
        <h3>Low-load behaviour</h3>
        <p class="q">What the boiler does when almost no heat is asked of it.</p>
        <div class="flds"><span class="mini w"><i>Min modulation %</i><input type="number" id="so-minmod" step="1" min="5" max="80" value="${num(o.boiler_min_modulation)}" ${numCls}></span></div>
        <div class="row"><label class="sw"><input type="checkbox" class="sopt-live" data-sopt="duty_cycle_enabled" ${o.duty_cycle_enabled ? "checked" : ""}><i></i><span>Duty cycling on low load</span></label>
          <p class="sub">Pulses the burner instead of squatting at minimum.</p></div>
        <div class="act"><button type="button" class="apply" data-sopt-save="load">Apply</button><span class="sopt-msg" data-sopt-msg="load"></span></div>
      </div>
      </div>

      <div class="floor-head">What the house knows</div>
      <div class="band">
      <div class="card">
        <h3>Outdoor &amp; wind</h3>
        <p class="q">Where the curve reads the weather from — and how wind bends it.</p>
        <div class="row"><span class="l">Outdoor source</span>
          <select id="so-outdoor" style="margin-left:auto" ${selCls}>${optList(["sensor", "weather"], o.outdoor_sensor, "— none (boiler only) —")}</select></div>
        ${ck("wind_compensation", "Wind compensation", o.wind_compensation)}
        <div class="row"><span class="l">Wind entity</span>
          <select id="so-wind-entity" style="margin-left:auto" ${selCls}>${optList(["weather"], o.wind_entity, "— none —")}</select></div>
        <div class="row"><span class="l">Forecast entity</span>
          <select id="so-forecast-entity" style="margin-left:auto" ${selCls}>${optList(["weather"], o.forecast_weather_entity, "— auto-discover —")}</select></div>
        <div class="flds"><span class="mini"><i>Wind trim cap °C</i><input type="number" id="so-wind-cap" step="0.5" min="1" max="6" value="${num(o.wind_max_delta)}" ${numCls}></span></div>
        <div class="act"><button type="button" class="apply" data-sopt-save="outdoor">Apply</button><span class="sopt-msg" data-sopt-msg="outdoor"></span></div>
      </div>
      <div class="card">
        <h3>Schedule</h3>
        <p class="q">One schedule drives every room that follows it.</p>
        <div class="row"><span class="l">Schedule entity</span>
          <select id="so-sched" style="margin-left:auto" ${selCls}>${optList(["schedule", "input_select", "sensor", "input_text"], o.schedule_entity, "— none —")}</select></div>
        <div class="row"><span class="l">When ON</span>
          <select id="so-sched-on" style="margin-left:auto" ${selCls}>${HomeClimatePanel.ZONE_PRESET_OPTS.map((p) => `<option value="${p}" ${p === o.schedule_on_preset ? "selected" : ""}>${p}</option>`).join("")}</select></div>
        <div class="row"><span class="l">When OFF</span>
          <select id="so-sched-off" style="margin-left:auto" ${selCls}>${HomeClimatePanel.ZONE_PRESET_OPTS.map((p) => `<option value="${p}" ${p === o.schedule_off_preset ? "selected" : ""}>${p}</option>`).join("")}</select></div>
        <div class="act"><button type="button" class="apply" data-sopt-save="schedule">Apply</button><span class="sopt-msg" data-sopt-msg="schedule"></span></div>
      </div>
      <div class="card">
        <h3>Occupancy (phones)</h3>
        <p class="q">Empty house → setback; someone home → comfort.</p>
        ${ck("occupancy_enabled", "Auto-setback on empty", o.occupancy_enabled)}
        <div class="row"><span class="l">Presence entities</span>
          <span style="display:flex;gap:8px;flex:1 1 160px;min-width:160px;margin-left:auto">
            <select id="so-occ-add" style="flex:1;min-width:0" ${selCls}><option value="">— choose entity —</option>${avail
              .map((id) => `<option value="${this._esc(id)}">${this._esc(fname(id))}</option>`)
              .join("")}</select>
            <button class="ghost" type="button" data-occ-add>Add</button>
          </span></div>
        <div class="chips">${chips}</div>
        <div class="row"><span class="l">Away preset</span>
          <select id="so-occ-away" style="margin-left:auto" ${selCls}>${HomeClimatePanel.ZONE_PRESET_OPTS.map((p) => `<option value="${p}" ${p === o.occupancy_away_preset ? "selected" : ""}>${p}</option>`).join("")}</select></div>
        <div class="row"><span class="l">Home preset</span>
          <select id="so-occ-home" style="margin-left:auto" ${selCls}>${HomeClimatePanel.ZONE_PRESET_OPTS.map((p) => `<option value="${p}" ${p === o.occupancy_home_preset ? "selected" : ""}>${p}</option>`).join("")}</select></div>
        <div class="act"><button type="button" class="apply" data-sopt-save="occupancy">Apply</button><span class="sopt-msg" data-sopt-msg="occupancy"></span></div>
      </div>
      </div>

      <div class="floor-head">What it may change by itself</div>
      <div class="band">
      <div class="card wide gate ${o.auto_master ? "" : "off"}">
        <h3>Auto-Optimize</h3>
        <p class="q">The master gate — off means everything below stays suggestion-only.</p>
        <div class="row"><div class="seg"><button type="button" class="${o.auto_master ? "a" : ""}" data-sopt-gate="auto_master" data-gate-val="true">Auto on</button><button type="button" class="${o.auto_master ? "" : "a"}" data-sopt-gate="auto_master" data-gate-val="false">Auto off</button></div>
          <span class="now">state <b>${o.auto_master ? "ON" : "OFF"}</b></span></div>
        <div class="subrow" title="When a room stays oversupplied (valve sliver-open, target reached), writes the suggested opening-degree cap to its TRV number entity. At most one adjustment per room per hour; never below 15%; skipped while the backend link is down, OpenTherm is invalid, or failsafe is active. History: HA log.">
          <label class="sw"><input type="checkbox" class="sopt-live" data-sopt="balance_autocap" ${o.balance_autocap ? "checked" : ""}><i></i><span>Auto-balance TRVs</span></label>
          <p class="sub">Caps a valve that silvers-open past its reached target — max one nudge per room per hour, never below 15%.</p></div>
        <div class="subrow" title="Trims the max flow setpoint 2 °C when the return water stays hot for a whole 90-tick window with condensing pull active (signature of an oversized hardware max). Cooldown 3 h between moves; never below min flow + 10. Each move shows in the HA log; reload restores the configured max so permanent changes stay manual.">
          <label class="sw"><input type="checkbox" class="sopt-live" data-sopt="auto_flowcap" ${o.auto_flowcap ? "checked" : ""}><i></i><span>Auto-cap max flow</span></label>
          <p class="sub">Trims max flow 2 °C during long condensing pulls — logged, reload restores.</p></div>
        <div class="subrow" title="The house speaks first: window open too long, a dying TRV battery, an offline temperature sensor — each delivered once as a Home Assistant notification, then quiet for six hours unless it persists.">
          <label class="sw"><input type="checkbox" class="sopt-live" data-sopt="notify_warnings" ${o.notify_warnings ? "checked" : ""}><i></i><span>Proactive warnings</span></label>
          <p class="sub">Window open too long, dying TRV battery, sensor offline — one HA notification each, quiet for six hours unless it persists.</p></div>
        <div class="act"><span class="meta">changes save as you flip them</span></div>
      </div>
      </div>

      <div class="floor-head">The machine &amp; its safety</div>
      <div class="band">
      <div class="card">
        <h3>Your boiler</h3>
        <p class="q">${bi.detected_make ? `Detected from boiler MemberID ${this._esc(String(bi.member_id ?? "?"))}: ${this._esc(bi.detected_make)}.` : "No MemberID received yet — select manually."}</p>
        <div class="row"><div class="bchip">${bi.detected_make ? this._esc(String(bi.detected_make).slice(0, 1)) : "?"}</div>
          <span class="l">${bi.detected_make ? this._esc(bi.detected_make) : "Unknown make"}</span>
          <span class="now">MemberID <b>${bi.member_id != null ? this._esc(String(bi.member_id)) : "—"}</b></span></div>
        <div class="row"><span class="l">Manufacturer</span>
          <select id="hcc-bi-make" data-role="bi-make" style="margin-left:auto" ${selCls}><option value="">— auto-detected —</option></select></div>
        <div class="row"><span class="l">Model</span>
          <select id="hcc-bi-model" style="margin-left:auto" ${selCls}><option value="">—</option></select></div>
        <div class="act"><span class="meta" id="hcc-bi-msg" style="margin-right:auto"></span>
          <button type="button" class="apply" data-action="save-boiler-info">Apply selection</button></div>
      </div>
      <div class="card">
        <h3>Gas metering</h3>
        <p class="q">Turns burner time into kWh — and kWh into money.</p>
        <div class="flds">
          <span class="mini"><i>Nameplate kW</i><input type="number" id="so-gas-rated" step="0.1" min="0" max="200" value="${num(o.rated_heat_input_kw)}" ${numCls}></span>
          <span class="mini"><i>Min kW</i><input type="number" id="so-gas-min" step="0.1" min="0" max="200" value="${num(o.min_heat_input_kw)}" ${numCls}></span>
          <span class="mini"><i>Duty factor</i><input type="number" id="so-gas-nomod" step="0.05" min="0.1" max="1" value="${num(o.nomod_duty_factor)}" ${numCls}></span>
          <span class="mini"><i>Calibration</i><input type="number" id="so-gas-calib" step="0.05" min="0.2" max="5" value="${num(o.gas_calibration)}" ${numCls}></span>
          <span class="mini"><i>Price /kWh</i><input type="number" id="so-gas-price" step="0.01" min="0" max="100" value="${num(o.gas_price_per_kwh)}" ${numCls}></span>
        </div>
        <div class="row"><span class="l">Tariff bands</span>
          <span class="meta" style="margin-left:auto">day/night pricing — overrides the flat price</span></div>
        <div class="flds" id="gas-bands">
          ${(o.gas_price_bands || []).map((b, i) => `
          <span class="mini"><i>Band ${i + 1} · from (h)</i><input type="number" class="gas-band" data-bi="${i}" data-bf="from_hour" step="0.5" min="0" max="23.5" value="${b.from_hour ?? 22}"></span>
          <span class="mini"><i>Band ${i + 1} · to (h)</i><input type="number" class="gas-band" data-bi="${i}" data-bf="to_hour" step="0.5" min="0" max="24" value="${b.to_hour ?? 6}"></span>
          <span class="mini"><i>Band ${i + 1} · ${this._cur().sym}/kWh</i><input type="number" class="gas-band" data-bi="${i}" data-bf="price" step="0.01" min="0" max="100" value="${b.price ?? ""}"></span>`).join("")}
        </div>
        <div class="row"><button type="button" class="ghost" data-action="band-add" style="padding:5px 12px">Add band</button>
          ${(o.gas_price_bands || []).length ? `<button type="button" class="ghost" data-action="band-clear" style="padding:5px 12px">Clear bands (flat price)</button>` : ""}</div>
        ${((b) => b ? `<p class="sub" style="color:#ffcc80">⚠ Bands cover ${24 - b} h of the day and no flat price is set — the other ${b} hour${b === 1 ? " is" : "s are"} not billed. Add another band or set a flat price.</p>` : "")(((o.gas_price_bands || []).length && !o.gas_price_per_kwh) ? (24 - HomeClimatePanel._bandHours(o.gas_price_bands)) : 0)}
        <div class="act"><button type="button" class="apply" data-sopt-save="gas">Apply</button><span class="sopt-msg" data-sopt-msg="gas"></span></div>
      </div>
      <div class="card">
        <h3>Connection-loss failsafe</h3>
        <p class="q">If WiFi/MQTT stays down past the grace period, the device keeps the house warm by itself.</p>
        <div class="row"><div class="seg"><button type="button" data-fs-gate="1">Armed</button><button type="button" class="a" data-fs-gate="0">Off</button></div>
          <span class="now">state <b>${this._esc(String(sys?.boiler?.failsafe || "OFF").toUpperCase())}</b></span></div>
        <input type="checkbox" id="hcc-fs-en" style="display:none">
        <div class="flds">
          <span class="mini"><i>Failsafe flow °C</i><input type="number" id="hcc-fs-flow" min="20" max="90" step="1" value="40"></span>
          <span class="mini"><i>Grace (min)</i><input type="number" id="hcc-fs-grace" min="1" max="120" step="1" value="10"></span>
        </div>
        <div class="act"><span class="meta" id="hcc-fs-msg" style="margin-right:auto;flex:0 0 auto;white-space:nowrap">saved on the device itself</span>
          <button type="button" class="apply" data-action="save-failsafe">Save to device</button></div>
      </div>
      </div>
      ${this._learnerCardHtml(sys)}
      </div>`;
  }

  /* Self-learning status: training time, per-room samples/error. */
  _learnerCardHtml(sys) {
    const ln = sys?.boiler?.learner;
    const fw = sys?.boiler?.datalogger || {};
    if (!ln && !fw.directory) {
      // Pre-1.17 data or logging disabled anywhere else — keep it quiet.
      return "";
    }
    const fmtWhen = (iso) => {
      if (!iso) return "not yet";
      try {
        return new Date(iso).toLocaleString();
      } catch (e) {
        return this._esc(String(iso));
      }
    };
    const room = (n) => {
      const nf = (v) => (typeof v === "number" ? new Intl.NumberFormat().format(v) : String(v ?? ""));
      const m = ln.room_detail?.[n];
      const sc = (ln.scores || {})[n];
      let extra =
        m ? ` · ${nf(m.n)} samples · RMSE ${m.rmse} °C`
          : "";
      if (sc && sc.n) {
        extra += ` · checks ${nf(sc.n)}: model ${sc.model_rmse} °C vs no-model ${sc.baseline_rmse} °C`;
      }
      return `<div class="sub" style="margin:2px 0">• ${this._esc(
        String(n)
      )}${extra}</div>`;
    };
    const roomsArr = ln.rooms || [];
    const stuck =
      !ln.trained_at && !ln.training && !roomsArr.length
        ? (ln.skip_reason ? String(ln.skip_reason) : null)
        : null;
    return `
      <div class="card wide" style="margin-bottom:12px">
        <button type="button" class="ghost" data-action="train-now"
          style="float:right;margin-top:2px;padding:4px 12px">Train now</button>
        <h3>Self-learning</h3>
        <div class="sub" style="margin:2px 0">
          Last training: ${fmtWhen(ln.trained_at)}
          ${ln.training ? " · <em>training now…</em>" : ""}
          ${ln.last_error ? ` · <span style="color:#ef5350">last error: ${this._esc(ln.last_error)}</span>` : ""}
          ${stuck ? ` · <span style="color:#ffb469">waiting: ${this._esc(stuck)}</span>` : ""}
          ${(ln.tick_count || 0) === 0 ? ' · learner not started (integration reload needed)' : ""}
        </div>
        <div class="sub" style="margin:2px 0">
          Logged telemetry: ${fw.rows_total ?? "?"} rows
          ${fw.last_row_ts ? " (latest " + fmtWhen(fw.last_row_ts) + ")" : ""}
        </div>
        <div class="sub" style="margin:2px 0">
          Rooms with model: ${roomsArr.length || 0}
        </div>
        ${roomsArr.slice(0, 12).map(room).join("")}
        ${!roomsArr.length && !ln.last_error && !ln.training ? `<div class="sub" style="margin:6px 0 0">First training starts automatically once there are ≥7 days of data, ≥2,000 heating samples per room and an outdoor range ≥8 °C.</div>` : ""}
      </div>`;
  }

  /* Diagnostics tab body (read-only engineering telemetry).
     Swapped in place by _applyStatus. */
  static OT_NAMES = {
    0: "Status", 3: "SConfig", 5: "ASF", 6: "RBPflags", 9: "TrOverride",
    10: "TSP", 13: "FHBsize", 15: "MaxCapMinMod", 16: "TrSet",
    18: "CHPressure", 19: "DHWFlow", 20: "DayTime", 21: "Date", 22: "Year",
    23: "TrSetCH2", 24: "Tr", 29: "Tstorage", 30: "Tcollector",
    31: "TflowCH2", 32: "Tdhw2", 33: "Texhaust", 48: "TdhwSetUB",
    49: "MaxTSetUB", 50: "HcratioUB", 56: "TdhwSet", 57: "MaxTSet",
    58: "Hcratio", 100: "RemOverride", 115: "OEMDiag", 116: "BurnerStarts",
    117: "CHPumpStarts", 118: "DHWPumpStarts", 119: "DHWBurnStarts",
    120: "BurnerHours", 121: "CHPumpHours", 122: "DHWPumpHours",
    123: "DHWBurnHours", 125: "OTVerSlave", 127: "SlaveVersion",
  };

  /** OpenTherm answered-ID map: every ID this boiler responds to, live. */
  _otMapHtml(ot) {
    // Keep OT_NAMES in sync with firmware/include/hcs_ot_ids.h.
    if (!ot || typeof ot !== "object" || !Object.keys(ot).length) return "";
    const tempIds = new Set([9, 16, 18, 19, 23, 24, 29, 30, 31, 32, 33, 56, 57, 58]);
    const rows = Object.keys(ot)
      .map((k) => parseInt(k, 10))
      .filter((n) => !isNaN(n))
      .sort((a, b) => a - b)
      .map((id) => {
        const nm = HomeClimatePanel.OT_NAMES[id] || `id${id}`;
        const v = ot[String(id)];
        const val = tempIds.has(id) && typeof v === "number" ? `${v.toFixed(1)} °C` : this._esc(v);
        return `<div class="diag-item"><span class="nm">ID ${id} · ${this._esc(nm)}</span><span>${val}</span></div>`;
      }).join("");
    return `
      <div class="card">
        <h3>OpenTherm IDs <span class="diag-summary">${Object.keys(ot).length} answered</span></h3>
        <div class="diag-list">${rows}</div>
        <p class="sub">Live answers to the registry sweep — IDs the boiler ignores stay absent.</p>
      </div>`;
  }

  _otConsoleHtml() {
    const linked = String(this._sysSel()?.linked_node || "").trim();
    const devs = (this._status?.devices || []).filter(
      (d) => d.online && (!linked || d.node_id === linked)
    );
    if (!devs.length) return "";
    this._otlogNodeId = devs[0].node_id;
    const lines = this._otlogLines;
    const body = lines == null
      ? "loading…"
      : (lines.length ? this._esc(lines.join("\n")) : "(no frames yet)");
    return `
      <details class="e-fold">
        <summary>OpenTherm console</summary>
        <div class="card wide" style="margin-top:8px">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px">
          <div class="zone-title" style="margin:0">OpenTherm console</div>
          <div style="margin-left:auto;display:flex;gap:6px;align-items:center">
            <button type="button" class="ghost" data-otlog="refresh" title="Refresh"
              style="padding:2px 10px;font-size:.78rem">⟳ Refresh</button>
            <button type="button" class="ghost" data-otlog="clear" title="Clear log"
              style="padding:2px 10px;font-size:.78rem">✕ Clear</button>
          </div>
        </div>
        <pre id="hcc-otlog-pre" style="max-height:260px;overflow:auto;font-size:.72rem;line-height:1.35;margin:8px 0 0;white-space:pre">${body}</pre>
        </div>
      </details>`;
  }

  _setupChecklistHtml(sys) {
    const items = sys.setup;
    if (!Array.isArray(items) || !items.length) return "";
    const icon = (lvl) => lvl === "ready" ? "✓" : lvl === "task" ? "⚠" : "ⓘ";
    const color = (lvl) => lvl === "ready" ? "#3ecf8e" : lvl === "task" ? "#ef5350" : "#ffcc80";
    const nReady = items.filter((i) => i.level === "ready").length;
    const rows = items.map((it) => `
      <div class="diag-item">
        <span style="color:${color(it.level)};font-weight:700">${icon(it.level)}</span>
        <span class="nm" title="${this._esc(it.title)} — ${this._esc(it.detail)}">${this._esc(it.title)}</span>
      </div>`).join("");
    return `
      <div class="card" id="hcc-setup-wrap">
        <h3>Setup &amp; suggestions
          <span class="diag-summary">${nReady} / ${items.length} ready</span></h3>
        <div class="diag-list">${rows}</div>
      </div>`;
  }

  async _fetchCurve() {
    if (!this._hass) return;
    const now = Date.now();
    if (this._curveData && now - (this._curveAt || 0) < 60000) return;
    try {
      this._curveData = await this._ws({
        type: "home_climate_control/get_curve",
      });
      this._curveAt = now;
      const w = this.shadowRoot.getElementById("hcc-curve-wrap");
      if (w && !this._focusBlocked(w)) w.innerHTML = this._curveChartHtml();
    } catch (e) {
      this._curveAt = 0;  // force a retry on the next poll
    }
  }

  async _fetchWellbeing() {
    if (!this._hass) return;
    const now = Date.now();
    if (this._wellbeingAt && now - this._wellbeingAt < 300000) return;
    this._wellbeingAt = now;
    try {
      this._wellbeingData = await this._ws({
        type: "home_climate_control/get_boiler_wellbeing",
      });
      if (this._tab === "system") this._render();
    } catch (err) {
      this._wellbeingData = { available: false };
    }
  }

  _wellbeingTick_() {
    if (this._tab === "system") this._fetchWellbeing();
  }

  _curveTick_() {
    if (this._tab === "system") this._fetchCurve();
  }

  _curveChartHtml() {
    const d = this._curveData;
    if (!d || !d.params || d.params.coeff == null)
      return '<p class="sub" style="margin:4px 0" id="hcc-curve-msg">Curve data unavailable — retrying automatically.</p>';
    const P = d.params;
    const x0 = Math.min(P.design, 25), x1 = 25;
    const y0 = P.min_flow, y1 = P.max_flow;
    // viewBox at the card's real render size: labels stay crisp instead
    // of being scaled down to unreadable
    // the mock's rendered proportions: 210/1000 at the card width ≈ 83px,
    // labels at the mock's scale
    const W = 397, H = 83, L = 40, R = 8, T = 12, B = 18;
    const X = (o) => L + (W - L - R) * ((Math.max(x0, Math.min(x1, o)) - x0) / (x1 - x0 || 1));
    const Y = (f) => H - B - (H - T - B) * ((Math.max(y0, Math.min(y1, f)) - y0) / (y1 - y0 || 1));
    const line = (d.line || []).map((p) => `${X(p.o).toFixed(1)},${Y(p.f).toFixed(1)}`).join(" ");
    const dots = (d.points || []).map((p) =>
      `<circle cx="${X(p.o).toFixed(1)}" cy="${Y(p.f).toFixed(1)}" r="1.4" fill="#67e1f7" fill-opacity=".8"/>`).join("");
    const pts = d.points || [];
    // a lone operating point has no curve to sit on — no floating dot
    const lastDot = pts.length >= 3
      ? (() => { const l = pts[pts.length - 1];
          return `<circle cx="${X(l.o).toFixed(1)}" cy="${Y(l.f).toFixed(1)}" r="3" fill="#fff"/>`; })()
      : "";
    return `
      <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block">
        <text x="${L + 6}" y="${T + 9}" fill="#8b98a5" font-size="6">max ${this._esc(y1)}°C</text>
        <text x="${L + 4}" y="${H - B - 4}" fill="#8b98a5" font-size="6">min ${this._esc(y0)}°C</text>
        <text x="${L}" y="${H - 4}" fill="#5a6570" font-size="5.5">${this._esc(x0)}°C out</text>
        <text x="${W - R - 46}" y="${H - 4}" fill="#5a6570" font-size="5.5">+25°C out</text>
        <line x1="${L}" x2="${W - R}" y1="${Y(0.5 * (y0 + y1)).toFixed(1)}" y2="${Y(0.5 * (y0 + y1)).toFixed(1)}" stroke="rgba(255,255,255,.14)" stroke-dasharray="3 3"/>
        <polyline points="${line}" fill="none" stroke="#ffb469" stroke-width="3.5" style="filter:drop-shadow(0 0 3px #ffb46955)"/>
        ${dots}
      </svg>
      ${(d.line || []).length ? "" : '<p class="sub" style="margin:4px 0" id="hcc-curve-msg">No operating points yet — the chart fills as the control loop runs.</p>'}`;
  }

  /** Read-only interpretation of what the curve auto-tuner has learned —
      advice, never control: the tuner itself still owns any change. */
  /** The learner's story: every coefficient move the tuner made, drawn
      as a curve over time with the log of what it changed and why. */
  _learnerStoryHtml(sys) {
    const at = sys.autotune;
    const hist = (at && at.history) || [];
    if (hist.length < 2) {
      return `<p class="sub" style="margin-top:6px">The story begins with the first adjustment — ${at?.adjustments ?? 0} so far.</p>`;
    }
    const pts = hist.map((h) => ({
      day: new Date((h.ts || 0) * 1000).toLocaleDateString([], { month: "short", day: "numeric" }),
      coeff: h.coeff,
    }));
    const chart = this._glowSeries(pts, "coeff", "#3ecf8e", {
      title: "Coefficient · every move the tuner made", unit: "", days: 100, h: 110,
    });
    const log = hist.slice(-12).reverse().map((h) => {
      const when = new Date((h.ts || 0) * 1000).toLocaleString([], {
        month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
      return `<div class="diag-item"><span class="nm">${this._esc(when)}</span>
        <span>${this._esc(h.action || "")}</span></div>`;
    }).join("");
    return `
      ${chart}
      <details class="e-fold" style="margin-top:8px">
        <summary>Every move — the log</summary>
        <div class="diag-list">${log}</div>
      </details>`;
  }

  _boilerWellbeingHtml() {
    const w = this._wellbeingData;
    if (!w || !w.available || w.minutes < 60) {
      return `<details class="e-fold">
        <summary>Boiler wellbeing — flame · cycles · condensing</summary>
        <p class="sub">${w && w.minutes != null
          ? `Only ${w.minutes} minutes of training rows so far — the wellbeing read appears once a couple of days have accumulated.`
          : "No training rows yet — the wellbeing read appears once the datalogger has a couple of days."}</p>
      </details>`;
    }
    const bands = ["0–10", "10–20", "20–30", "30–40", "40–50", "50–60", "60–70", "70–80", "80–90", "90–100"];
    const hist = w.mod_histogram || [];
    const chartRows = bands.map((b, i) => ({ day: b, minutes: hist[i] ?? 0 }));
    const chart = this._glowSeries(chartRows, "minutes", "#67e1f7", {
      title: "Modulation while burning · minutes per band", unit: "min", days: 10, h: 130,
    });
    const peakBand = hist.indexOf(Math.max(...hist));
    const cycling = (w.starts_per_day ?? 0) >= 8
      ? "on the short side — the cycle guard's patience absorbs most of it"
      : "in a healthy band";
    return `<details class="e-fold" open>
      <summary>Boiler wellbeing — flame · cycles · condensing</summary>
      <div class="bwb-card">
        <div class="gcap"><span>Last 14 days</span><b>${this._fmt(w.minutes)} minutes analysed</b></div>
        <div class="bwb-row">
          <div class="bwb-stat"><span class="bwb-k">Flame on</span>
            <span class="bwb-v bwb-cy">${this._fmt(w.flame_share_pct)}<i>%</i></span>
            <span class="bwb-s">of the time · ~${Math.round(w.minutes * w.flame_share_pct / 100)} min</span></div>
          <div class="bwb-stat"><span class="bwb-k">Burner starts</span>
            <span class="bwb-v">${this._fmt(w.starts_per_day)}<i>/day</i></span>
            <span class="bwb-s">median flame-on ${this._fmt(w.median_flame_on_min)} min · ${cycling}</span></div>
          <div class="bwb-stat"><span class="bwb-k">Condensing</span>
            <span class="bwb-v bwb-gr">${this._fmt(w.condensing_pct)}<i>%</i></span>
            <span class="bwb-s">return below 50 °C while burning</span></div>
        </div>
        ${chart}
        <p class="sub">The modulation peak sits at ${bands[peakBand] ?? "—"} % — ${peakBand >= 5 ? "mid-band: the boiler modulates instead of rail-to-rail." : "low-band: the boiler spends its burn time near minimum."} Every minute of training data feeds this read.</p>
      </div>
    </details>`;
  }

  _curveAdviceHtml(sys) {
    const at = sys.autotune;
    if (!at) {
      return '<p class="sub">Auto-tune data unavailable (demo or older backend).</p>';
    }
    const err = at.mean_error;
    let verdict;
    if (err == null) {
      verdict = "Still learning — the tuner is listening to the house before it says anything.";
    } else if (err > 0.3) {
      verdict = "The house runs <b>warm</b> on average — the tuner trims the curve down over time.";
    } else if (err < -0.3) {
      verdict = "The house runs <b>cold</b> on average — the tuner lifts the curve over time.";
    } else {
      verdict = "The curve sits within the comfort band — no change needed.";
    }
    return `<p class="sub">${verdict}</p>
      <p class="sub">Average house error: ${err == null ? "—" : `${err} °C`} ·
      ${at.adjustments} adjustment${at.adjustments === 1 ? "" : "s"} so far ·
      last: ${this._esc(at.last_action || "—")}</p>
      ${at.enabled ? "" : '<p class="sub">Auto-tune is <b>off</b> — the coefficient stays fixed at the value above.</p>'}`;
  }

  _settingsLiveHtml(sys) {
    const d = (this._status?.devices || []).find(
      (x) => x.node_id === (sys.linked_node || "demo"));
    const online = !!d?.online;
    return `
      ${this._setupChecklistHtml(sys)}
      ${this._boilerWellbeingHtml()}
      ${d && online ? this._capGapHtml(sys, d, online) : ""}
      <details class="e-fold">
        <summary>Advanced telemetry — OpenTherm console · ID map · rooms table · training data · probes</summary>
        <div class="diag-compact" style="margin-top:8px">
        ${this._otConsoleHtml()}
        ${this._otMapHtml(sys.ot)}
        ${(() => {
          const rooms = sys.zones || [];
          const t34 = new Map();
          for (const z of rooms) {
            if (z.solar_gain || z.co2_ppm != null || this._valveStateText(z) != null ||
                z.radiator_kw_est != null || (z.balance && z.balance.state !== "learning")) {
              t34.set(z.name, {
                solar: !!z.solar_gain,
                co2: z.co2_ppm != null ? `${z.co2_ppm} ppm${z.needs_ventilation ? " ⚠" : ""}` : "—",
                valve: this._valveStateText(z) ?? "—",
                radiator: z.radiator_kw_est != null ? `~${z.radiator_kw_est} kW` : "—",
                balance: z.balance ? (z.balance.state + (z.balance.suggested_cap_pct ? ` · cap ≈ ${z.balance.suggested_cap_pct}%` : "")) : "—",
              });
            }
          }
          const sb = new Map(Object.entries(sys.setbacks?.rooms || {}));
          const names = [];
          for (const n of sb.keys()) if (!t34.has(n)) names.push(n);
          for (const n of t34.keys()) if (!names.includes(n)) names.push(n);
          if (!names.length) return "";
          const head = ["Room", "Setback", "☀️/CO₂", "Valve", "Radiator", "Balance"];
          const th = head.map((h) => `<th style="text-align:left;padding:3px 10px 3px 0;color:var(--secondary-text-color,#999);font-size:.72rem;font-weight:600;text-transform:uppercase;letter-spacing:.04em;border-bottom:1px solid var(--divider-color,#333)">${this._esc(h)}</th>`).join("");
          const trs = names.map((n) => {
            const s = sb.get(n) || {};
            const sbTxt = (sys.setbacks ? (s.mature ? `${this._esc(s.learned_offset)}°C` : "learning…") : "—");
            const sInfo = s.cycles ? ` (${s.cycles} cyc${s.warm_rate ? ` · ${this._esc(s.warm_rate)}°C/h` : ""})` : "";
            const v = t34.get(n) || { co2: "—", valve: "—", radiator: "—", balance: "—" };
            const cell = (val) => `<td style="padding:3px 10px 3px 0;font-variant-numeric:tabular-nums">${val}</td>`;
            return `<tr>
              <td style="padding:3px 10px 3px 0;font-weight:600">${this._esc(n)}</td>
              <td style="padding:3px 10px 3px 0" title="${this._esc(sInfo)}">${sbTxt}</td>
              <td style="padding:3px 10px 3px 0">${v.solar ? "☀️ " : ""}${this._esc(v.co2 ?? "—")}</td>
              <td style="padding:3px 10px 3px 0">${this._esc(v.valve ?? "—")}</td>
              <td style="padding:3px 10px 3px 0">${this._esc(v.radiator ?? "—")}</td>
              <td style="padding:3px 10px 3px 0">${this._esc(v.balance ?? "—")}</td>
            </tr>`;
          }).join("");
          return `<div class="card">
            <h3>Rooms — setbacks &amp; optional sensors</h3>
            <table style="border-collapse:collapse;font-size:.82rem;width:100%">
              <thead><tr>${th}</tr></thead><tbody>${trs}</tbody>
            </table>
          </div>`;
        })()}
        ${sys.boiler?.datalogger ? `<div class="card"><h3>Training data</h3>
          <div class="metric">${sys.boiler.datalogger.rows_total ?? 0}<span class="unit">rows logged</span></div>
          <p class="sub">${sys.boiler.datalogger.last_row_ts ? `last: ${this._esc(sys.boiler.datalogger.last_row_ts)} · ` : ""}buffered: ${this._esc(sys.boiler.datalogger.rows_buffered ?? 0)}</p>
          <p class="sub" style="opacity:.75">Saved to <code>${this._esc(sys.boiler.datalogger.directory || "")}</code> as monthly JSONL — survives integration updates.</p>
        </div>` : ""}
        ${(sys.probes && sys.probes.length) ? `<div class="card"><h3>1-Wire probes</h3>
          ${sys.probes.map(p => `<p class="sub"><strong>${this._esc((p.addr || "").slice(-8) || "?")}</strong>: ${p.temp_c != null ? this._esc(p.temp_c) + "°C" : "—"} · ${this._esc(p.health || "?")} · ${this._esc(p.role || "none")}${p.name ? " · " + this._esc(p.name) : ""}</p>`).join("")}
        </div>` : ""}
        <div class="card"><h3>Entry</h3><div class="sub">${this._esc(sys.entry_id || "")}</div></div>
        </div>
      </details>`;
  }

  static _modelLabel(c) {
    if (!c) return "";
    if (c.model) return c.model;
    // Fallback: strip legacy "HCS x.y.z — " / "HCS x.y.z GW — " prefixes.
    return String(c.title || "").replace(/^HCS\s+[\d.]+\s+(GW\s+)?—\s+/, "");
  }

  _deviceHtml() {
    const sys = this._sysSel();
    const linked = String(sys?.linked_node || "").trim() || (sys?.demo ? "demo" : "");
    const entryId = String(sys?.entry_id || "");
    const devices = [...(this._status?.devices || [])];
    const linkedKnown = linked
      ? devices.find((d) => d.node_id === linked) || null
      : null;
    const candidates = devices
      .filter((d) => d.online && d.node_id !== linked)
      .sort((a, b) => String(a.name || a.node_id).localeCompare(String(b.name || b.node_id)));

    if (!linked) {
      return `
        <div class="card">
          <div class="zone-title" style="margin:0">Linked board</div>
          ${candidates.length
            ? `<div class="zones">${candidates.map((d) => `
                <div class="zone compact">
                  <div><div class="zone-title">${this._esc(d.name || d.node_id)} <span class="badge on">online</span></div>
                  <div class="zone-meta">${this._esc(d.node_id)} · ${this._esc(d.board || "?")} · v${this._esc(d.version || "?")} · ${this._esc(d.ip || "no IP")}</div></div>
                  <div class="controls"><button type="button" data-board-action="link" data-node="${this._esc(d.node_id)}" data-entry="${this._esc(entryId)}">Link</button></div>
                </div>`).join("")}</div>`
            : `<p class="sub">No online board discovered yet. Power one on and press “Scan now”.</p>`}
          <div class="row" style="margin-top:.6rem"><button type="button" class="ghost" data-fw-action="ping">Scan now</button></div>
        </div>`;
    }

    const d = linkedKnown;
    const online = !!d?.online;
    // control state helpers (the deck reads them straight from the device)
    const c = d?.ctl || {};
    const node = this._esc(linked);
    const on = (b) => (b === true ? "ON" : b === false ? "OFF" : "—");
    const num = (k, dflt = "") => {
      const v = c[k];
      return v == null ? dflt : v;
    };
    const dv = num;
    const catalog = [...(this._status?.firmware_catalog || [])]
      .filter((c) => !d || !d.board || c.board === d.board);
    const match = d ? (catalog.find((c) => c.board === d.board) || null) : null;
    const updateAvailable = !!(d && match && HomeClimatePanel._verNewer(match.version, d.version));
    const updatePill = d && match
      ? (updateAvailable
          ? `<span class="badge heat">v${this._esc(match.version)} available</span>`
          : '<span class="badge on">up to date</span>')
      : '<span class="badge">no image</span>';

    return `
      <div class="sys-strip">
        <div class="strip-row">
          <span class="bname">Home Climate System</span>
          <span class="badge on">linked</span>
          <span class="badge ${online ? "on" : "off"}">${online ? "online" : "offline"}</span>
          ${updatePill}
          <span class="sp"></span>
          <span class="sys-meta">v${this._esc(d?.version || "?")} · ${this._esc(d?.ip || "no IP")}</span>
        </div>
        <div class="strip-row actions">
          <span class="sp"></span>
          ${online && updateAvailable ? `
          <button type="button" class="upd" data-fw-action="flash" data-node="${this._esc(linked)}" data-catalog-id="${this._esc(match?.id || "")}" ${!this._busy[linked] ? "" : "disabled"}>Update</button>` : ""}
          <button type="button" class="ghost" data-fw-action="check-updates">Check updates</button>
          <button type="button" class="ghost" data-fw-action="reboot" data-node="${this._esc(linked)}" ${online && !this._busy[linked] ? "" : "disabled"}>Reboot</button>
          <button type="button" class="ghost" data-fw-action="open" data-node="${this._esc(linked)}" ${online && d?.ota_http ? "" : "disabled"}>OTA</button>
          <button type="button" class="ghost zc-red" data-board-action="unlink" data-entry="${this._esc(entryId)}">Unlink</button>
        </div>
      </div>

      ${d ? HomeClimatePanel._otaHtml(d) : ""}
      <div class="cols sys-cols">
        <div>
          <div class="floor-head">The controls</div>
          <div class="card deck sys-deck">
            <div class="tile col">
              <div class="tile-head"><span class="l">Central heating</span><span class="now">now <b>${on(c.ch_enable)}</b></span></div>
              <div class="seg">
                <button type="button" class="${c.ch_enable === false ? "" : "a"}" data-ctl-node="${node}" data-ctl-key="ch_enable" data-ctl-value="true">CH on</button>
                <button type="button" class="ghost" data-ctl-node="${node}" data-ctl-key="ch_enable" data-ctl-value="false">CH off</button>
              </div>
            </div>
            <div class="tile col">
              <div class="tile-head"><span class="l">DHW enable</span><span class="now">now <b>${on(c.dhw_enable)}</b></span></div>
              <div class="seg">
                <button type="button" class="${c.dhw_enable === false ? "" : "a"}" data-ctl-node="${node}" data-ctl-key="dhw_enable" data-ctl-value="true">DHW on</button>
                <button type="button" class="ghost" data-ctl-node="${node}" data-ctl-key="dhw_enable" data-ctl-value="false">DHW off</button>
              </div>
            </div>
            <div class="tile wide">
              <span class="l">DHW setpoint</span>
              <input type="range" min="30" max="60" step="1" style="max-width:340px" value="${dv("dhw_setpoint", 45)}"
                data-draft-node="${node}" data-draft-key="dhw_setpoint">
              <button type="button" class="a" data-ctl-node="${node}" data-ctl-key="dhw_setpoint" data-ctl-from-input="1">Apply</button>
              <button type="button" class="ghost" title="release to boiler/thermostat" data-ctl-node="${node}" data-ctl-key="dhw_setpoint" data-ctl-value="auto">Auto</button>
              <span class="now">now <b>${c.dhw_setpoint == null ? "auto" : c.dhw_setpoint + " °C"}</b></span>
            </div>
            <div class="tile wide">
              <span class="l">Flow setpoint</span>
              <input type="range" min="20" max="90" step="0.5" style="max-width:340px" value="${dv("flow_setpoint", 45)}"
                data-draft-node="${node}" data-draft-key="flow_setpoint">
              <button type="button" class="a" data-ctl-node="${node}" data-ctl-key="flow_setpoint" data-ctl-from-input="1">Apply</button>
              <span class="now">now <b>${c.flow_setpoint == null ? "—" : c.flow_setpoint + " °C"}</b></span>
            </div>
            <div class="tile wide">
              <span class="l">Max modulation</span>
              <input type="range" min="0" max="100" step="5" style="max-width:340px" value="${num("max_modulation", 100)}"
                data-ctl-node="${node}" data-ctl-key="max_modulation" data-range-live="1">
              <span class="now">now <b>${c.max_modulation != null ? c.max_modulation + "%" : "—"}</b></span>
            </div>
            <div class="tile col wide">
              <div class="tile-head"><span class="l">Weather comp</span><span class="now">target <b>${c.wc_target != null ? c.wc_target + " °C" : "—"}</b></span></div>
              <div>
                <button type="button" class="${c.wc_enable === false ? "" : "a"}" data-ctl-node="${node}" data-ctl-key="weather_comp" data-ctl-value="true">WC on</button>
                <button type="button" class="ghost" data-ctl-node="${node}" data-ctl-key="weather_comp" data-ctl-value="false">WC off</button>
              </div>
            </div>
            <div class="tile col wide curve-row">
              <span class="l">Curve °C</span>
              <div class="curve-fields">
                <span class="mini"><i>Ref</i><input type="number" step="1" title="Ref (zero demand)" value="${dv("wc_ref", "")}" data-draft-node="${node}" data-draft-key="wc_ref"></span>
                <span class="mini"><i>Design</i><input type="number" step="1" title="Design temp" value="${dv("wc_design", "")}" data-draft-node="${node}" data-draft-key="wc_design"></span>
                <span class="mini"><i>Max</i><input type="number" step="1" title="Flow max" value="${dv("wc_fmax", "")}" data-draft-node="${node}" data-draft-key="wc_fmax"></span>
                <span class="mini"><i>Min</i><input type="number" step="1" title="Flow min" value="${dv("wc_fmin", "")}" data-draft-node="${node}" data-draft-key="wc_fmin"></span>
                <button type="button" class="a" data-wc-apply="${node}">Apply curve</button>
              </div>
            </div>
          </div>
        </div>
        <div class="col-right">
          <div class="floor-head">What the machine reports</div>
          <div class="card gauge">
            <div class="gcap"><span>Heating curve · 24 h operating points</span><b>${this._curveData?.params ? `${this._esc(this._curveData.params.ref_setpoint)} °C SP · ` : ""}coeff ${this._fmt(sys.curve_coeff)}</b></div>
            <div id="hcc-curve-wrap">${this._curveChartHtml()}</div>
          </div>
          <div class="card gauge"><div class="gcap"><span>Curve coefficient</span></div>
          <div class="metric">${this._fmt(sys.curve_coeff)}</div>
          ${this._curveAdviceHtml(sys)}
          ${this._learnerStoryHtml(sys)}</div>
          <div class="card gauge"><div class="gcap"><span>Flow limits</span><b>${this._fmt(sys.min_flow)} / ${this._fmt(sys.max_flow)} °C</b></div>${(sys.tset_cap ?? sys.boiler?.tset_cap) != null ? `<p class="sub">Boiler maximum: ${this._fmt(sys.tset_cap ?? sys.boiler.tset_cap)} °C</p>` : ""}</div>
          ${sys.cycle_guard ? `<div class="card gauge"><div class="gcap"><span>Burner cycles</span><b>${sys.cycle_guard.starts_1h}/h</b></div><p class="sub">${this._esc(sys.cycle_guard.last_reason || sys.cycle_guard.state)} · patience ×${this._esc(sys.cycle_guard.multiplier)}</p></div>` : ""}
          ${sys.gas ? `<div class="card gauge"><div class="gcap"><span>Gas estimate</span><b>${this._esc(sys.gas.today_kwh)} kWh today</b></div><p class="sub">${this._esc(sys.gas.mode)} · ${this._esc(sys.gas.rated_power_kw)} kW nameplate${sys.gas.last_rate_kw != null ? ` · now ${this._esc(sys.gas.last_rate_kw)} kW` : ""}${sys.gas.today_cost != null ? ` · ~${this._esc(sys.gas.today_cost)} today` : ""}</p></div>` : ""}
        </div>
      </div>
`;

  }

  /* Device tab — boiler ceiling row: learned cap, boiler max, gap, fix. */

  _capGapHtml(sys, d, online) {
    const cap = sys?.tset_cap;
    const gap = sys?.boiler?.cap_gap || null;
    const otMax = sys?.ot?.["57"];
    if (cap == null && !gap && otMax == null) return "";
    const retestOk = online && d?.version &&
      !HomeClimatePanel._verNewer("1.5.33", d.version);
    const setOk = online && d?.version &&
      !HomeClimatePanel._verNewer("1.5.35", d.version);
    return `
      <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center">
        <label>Boiler ceiling</label>
        <span>learned cap <b>${cap == null ? "—" : `${cap} °C`}</b></span>
        <span>boiler max (ID 57) <b>${otMax == null ? "—" : `${otMax} °C`}</b></span>
        ${gap?.active
          ? `<span class="badge heat" title="The curve wants ${gap.want_c} °C but the learned ceiling holds flow at ${gap.cap_c} °C. Rooms stay cold until the ceiling is re-tested.">gap ${gap.gap_c} °C — starving</span>`
          : ""}
        <span style="margin-left:auto"></span>
        <input type="number" min="20" max="90" step="1" style="max-width:80px" title="New boiler maximum"
          value="${otMax ?? ""}" data-max-tset-input>
        <button type="button" class="ghost" data-fw-action="set-max-tset" data-node="${this._esc(sys?.linked_node || "")}"
          title="Write the boiler Max CH setpoint over OpenTherm (needs firmware 1.5.35+). The next sweep reads it back."
          ${setOk ? "" : "disabled"}>Set max</button>
        <button type="button" class="ghost" data-fw-action="retest-cap" data-node="${this._esc(sys?.linked_node || "")}"
          title="Forget the learned ceiling; the board re-tests the boiler unclamped (needs firmware 1.5.33+)"
          ${retestOk ? "" : "disabled"}>Re-test ceiling</button>
      </div>`;
  }

  async _onBoardAction(el) {
    const action = el.getAttribute("data-board-action");
    const nodeId = el.getAttribute("data-node");
    const entryId = el.getAttribute("data-entry") || undefined;
    if (!this._hass) return;
    if (action !== "link" && action !== "unlink") return;
    try {
      const msg = action === "link"
        ? { type: "home_climate_control/link_board", node_id: nodeId, ...(entryId ? { entry_id: entryId } : {}) }
        : { type: "home_climate_control/unlink_board", ...(entryId ? { entry_id: entryId } : {}) };
      await this._ws(msg);
      this._error = null;
      this._notice = action === "link"
        ? "Board linked. This installation now monitors and commands that board only."
        : "Board unlinked. Boiler control is inert until another board is linked.";
    } catch (err) {
      this._setError(err);
      this._notice = "";
    }
    await this._refresh();
    this._render();
  }

  _onFwAction(el) {
    const action = el.getAttribute("data-fw-action");
    if (action === "ping") return this._pingDevices();
    if (action === "check-updates") {
      this._ws({ type: "home_climate_control/check_updates" })
        .then(() => this._refresh());
      return;
    }
    const nodeId = el.getAttribute("data-node");
    if (!nodeId) return;
    if (action === "open") return this._openOtaPage(nodeId);
    if (action === "reboot") return this._rebootDevice(nodeId);
    if (action === "retest-cap") return this._retestCap();
    if (action === "set-max-tset") return this._setMaxTset(el);
    if (action === "flash") return this._flashDevice(nodeId);
    if (action === "forget") {
      if (!confirm(`Remove board ${nodeId} from the list?\n\nIts MQTT announcements are wiped, so a powered-off board stays gone. A still-running board reappears after 'Scan now' or an HA restart.`)) return;
      return this._forgetDevice(nodeId);
    }
  }

  async _forgetDevice(nodeId) {
    if (!this._hass) return;
    try {
      const res = await this._ws({
        type: "home_climate_control/forget_device",
        node_id: nodeId,
      });
      this._status = { ...(this._status || {}), devices: res.devices };
      this._flashNotice(`Board ${nodeId} removed.`);
    } catch (err) {
      this._setError(err);
    }
    setTimeout(() => this._refresh(), 500);
  }

  /** Transient notice: auto-clears after ms (default 4s).
      Targeted DOM update — never rebuilds the panel. */
  _flashNotice(msg, ms = 4000) {
    this._notice = msg;
    const n = this.shadowRoot.getElementById("hcc-notice");
    if (n) {
      n.hidden = false;
      n.textContent = msg;
    }
    clearTimeout(this._noticeTimer);
    this._noticeTimer = setTimeout(() => {
      this._notice = null;
      const m = this.shadowRoot.getElementById("hcc-notice");
      if (m) {
        m.hidden = true;
        m.textContent = "";
      }
    }, ms);
  }

  /** Persistent error banner, shown without rebuilding the panel. */
  _showError(msg) {
    this._error = msg || null;
    const e = this.shadowRoot.getElementById("hcc-error");
    if (e) {
      e.hidden = !msg;
      e.textContent = msg || "";
    }
  }

  async _pingDevices() {
    if (!this._hass) return;
    try {
      const res = await this._ws({
        type: "home_climate_control/ping_devices",
      });
      this._status = { ...(this._status || {}), devices: res.devices };
      this._flashNotice("Discovery ping sent.");
      setTimeout(() => this._refresh(), 3000);
    } catch (err) {
      this._setError(err);
    }
  }

  _selectedFirmware(nodeId, devices, catalog) {
    // the catalog <select> was retired — selection now comes from the
    // flash button's data-catalog-id, then the board's firmware match
    let value = "";
    const btn = this.shadowRoot.querySelector(
      `[data-fw-action="flash"][data-node="${nodeId}"][data-catalog-id]`
    );
    value = btn?.getAttribute("data-catalog-id") || "";
    if (!value) {
      const dev = devices.find((d) => d.node_id === nodeId);
      value = catalog.find((c) => c.board === dev?.board)?.id;
    }
    return value;
  }

  async _flashDevice(nodeId) {
    const devices = this._status?.devices || [];
    const catalog = this._status?.firmware_catalog || [];
    const dev = devices.find((d) => d.node_id === nodeId);
    try {
      let selection = this._selectedFirmware(nodeId, devices, catalog);

      // Fallback: always resolve something from the device's board
      if (!selection && dev?.board) {
        const match = catalog.find((c) => c.board === dev.board);
        if (match) selection = match.id;
      }
      if (!selection) {
        this._showError(
          "No firmware image matches this device's board" +
          (dev?.board ? ` ('${dev.board}')` : "") + "."
        );
        return;
      }
      const item = catalog.find((c) => c.id === selection);
      let url, label;
      if (selection === "__custom__") {
        url = prompt("Firmware .bin URL:");
        if (!url) return;
        label = url.split("/").pop();
      } else {
        url = item?.url;
        label = item?.title || selection;
      }

      this._busy[nodeId] = true;
      this._notice = null;
      this._showError(null);
      const res = await this._ws({
        type: "home_climate_control/flash_device",
        node_id: nodeId,
        ...(selection === "__custom__" ? { url } : { catalog_id: selection }),
      });
      if (res && res.ok === false) {
        // a refused flash (unknown device, no channel) must not read as
        // "command sent" — surface it and stop the busy state honestly.
        this._busy[nodeId] = false;
        this._showError(res.error || "the flash was refused");
        return;
      }
      this._flashNotice(
        `Update command sent to ${nodeId}. It will report back after rebooting into the new firmware.`,
        8000
      );
      setTimeout(() => this._refresh(), 90000);
    } catch (err) {
      this._setError(err);
    } finally {
      delete this._busy[nodeId];
      setTimeout(() => this._refresh(), 300);
    }
  }

  async _setMaxTset(el) {
    const wrap = el?.closest(".row");
    const input = wrap?.querySelector("[data-max-tset-input]");
    const v = input ? parseFloat(input.value) : NaN;
    if (!isFinite(v) || v < 20 || v > 90) {
      this._showError("Enter a boiler maximum between 20 and 90 °C.");
      return;
    }
    if (!confirm(`Set the boiler maximum CH temperature to ${v} °C? The boiler may clamp to its own internal limit; the next sweep reads back what stuck.`)) return;
    try {
      await this._ws({ type: "home_climate_control/set_max_tset", value: v });
      this._flashNotice(`Boiler maximum set to ${v} °C — watch the ID 57 row for what the boiler accepted.`);
    } catch (err) {
      this._setError(err);
    }
    await this._refresh();
  }

  async _retestCap() {
    if (!confirm("Re-test the boiler ceiling?\n\nThe board forgets the learned limit and probes the boiler unclamped. A genuine limit re-learns itself within seconds; a stale one clears and flow rises.")) return;
    try {
      await this._ws({ type: "home_climate_control/retest_tset_cap" });
      this._flashNotice("Ceiling re-test sent. Watch the flow setpoint — it should rise within minutes if the ceiling was stale.");
    } catch (err) {
      this._setError(err);
    }
    await this._refresh();
  }


  async _rebootDevice(nodeId) {
    if (!confirm(`Reboot ${nodeId}?`)) return;
    try {
      await this._ws({
        type: "home_climate_control/reboot_device",
        node_id: nodeId,
      });
      this._flashNotice(`Reboot command sent to ${nodeId}.`);
    } catch (err) {
      this._setError(err);
    }
  }

  _openOtaPage(nodeId) {
    const dev = (this._status?.devices || []).find((d) => d.node_id === nodeId);
    if (dev?.ota_http) window.open(dev.ota_http, "_blank", "noopener");
  }

  _ago(iso) {
    if (!iso) return "unknown";
    const ms = Date.now() - new Date(iso).getTime();
    if (Number.isNaN(ms)) return "unknown";
    const m = Math.floor(ms / 60000);
    if (m < 1) return "just now";
    if (m < 60) return `${m} min ago`;
    const h = Math.floor(m / 60);
    if (h < 24) return `${h} h ago`;
    return `${Math.floor(h / 24)} d ago`;
  }

  _placeholder(title, text, items = []) {
    return `
      <div class="card placeholder empty">
        <h2 style="margin-top:0">${this._esc(title)}</h2>
        <p>${this._esc(text)}</p>
        ${
          items.length
            ? `<ul>${items.map((i) => `<li>${this._esc(i)}</li>`).join("")}</ul>`
            : ""
        }
      </div>`;
  }

  _onZoneAction(el) {
    const action = el.getAttribute("data-zone-action");
    const id = el.getAttribute("data-entity");
    if (action === "add") {
      this._addingRoom = true;
      this._render();
      return;
    }
    if (action === "modal-close") {
      // Clicked the dimmed backdrop (a button press never bubbles here —
      // data-zone-action buttons are matched directly).
      this._addingRoom = false;
      this._editingZone = null;
      this._schedulingZone = null;
      this._render();
      return;
    }
    if (action === "schedule") {
      const name = el.getAttribute("data-zone-name");
      const z = (this._sysSel()?.zones || []).find(
        (zz) => zz.name === name);
      if (!z) return;
      this._schedulingZone = name;
      this._scheduleDraft = (z.schedule || []).map((s) => ({
        days: [...(s.days || [])], start: s.start, end: s.end, temp: s.temp,
      }));
      this._render();
      return;
    }
    if (action === "sched-cancel") {
      this._schedulingZone = null;
      this._scheduleDraft = [];
      this._render();
      return;
    }
    if (action === "sched-add") {
      this._collectScheduleDraft();
      this._scheduleDraft.push({ days: [0, 1, 2, 3, 4], start: "07:00", end: "22:00", temp: 21 });
      this._render();
      return;
    }
    if (action === "sched-del") {
      this._collectScheduleDraft();
      const i = parseInt(el.getAttribute("data-idx") || "-1", 10);
      if (i >= 0 && i < this._scheduleDraft.length) this._scheduleDraft.splice(i, 1);
      this._render();
      return;
    }
    if (action === "sched-day") {
      // In-place toggle: no re-render, so open <time>/<number> inputs and
      // their in-progress edits survive untouched.
      el.classList.toggle("a");
      return;
    }
    if (action === "sched-save") {
      this._saveSchedule();
      return;
    }
    if (action === "cancel-add") {
      this._addingRoom = false;
      this._render();
      return;
    }
    if (action === "create") {
      const root = this.shadowRoot;
      const name = root.getElementById("nr-name")?.value?.trim();
      const system = root.getElementById("nr-system")?.value || "radiator";
      const heat_control = system === "floor"
        ? "floor"
        : (root.getElementById("nr-control")?.value || "smart");
      const floor_fields = system === "floor" ? {
        floor_loop_entity: root.getElementById("nr-floor-loop")?.value?.trim(),
        floor_mixer_entity: root.getElementById("nr-floor-mixer")?.value?.trim(),
        floor_surface_sensor: root.getElementById("nr-floor-surface")?.value?.trim(),
        floor_flow_sensor: root.getElementById("nr-floor-flow")?.value?.trim(),
        floor_pump_entity: root.getElementById("nr-floor-pump")?.value?.trim() || undefined,
      } : {};
      const floor = parseInt(root.getElementById("nr-floor")?.value || "0", 10);
      const trv = (root.getElementById("nr-trv")?.value || "")
        .split(",").map((x) => x.trim()).filter(Boolean);
      const temp_sensor = root.getElementById("nr-sensor")?.value?.trim();
      const humidity_sensor = root.getElementById("nr-humidity")?.value?.trim();
      const window_sensors = (root.getElementById("nr-window")?.value || "")
        .split(",").map((x) => x.trim()).filter(Boolean);
      if (!name) { this._error = "Room name is required"; this._render(); return; }
      this._addingRoom = false;
      const lux = root.getElementById("nr-lux")?.value?.trim();
      const co2 = root.getElementById("nr-co2")?.value?.trim();
      const valve = root.getElementById("nr-valve")?.value?.trim();
      const radw = root.getElementById("nr-radkw")?.value;
      const nrSp = parseFloat(root.getElementById("nr-target")?.value);
      this._adminZone("add_zone", {
        name, heat_control, floor,
        setpoint: Number.isFinite(nrSp) ? nrSp : undefined,
        trv_climates: trv,
        temp_sensor: temp_sensor || undefined,
        humidity_sensor: humidity_sensor || undefined,
        window_sensors,
        lux_sensor: lux || undefined,
        co2_sensor: co2 || undefined,
        trv_position_entity: valve || undefined,
        radiator_w: (this._wOrNull(radw) ?? undefined),
        ...floor_fields,
      });
      return;
    }
    if (action === "edit") {
      this._editingZone = el.getAttribute("data-zone-name");
      this._render();
      return;
    }
    if (action === "goto-device") {
      // Route guidance: the boiler-ceiling fix lives on the Device tab
      // (Re-test boiler ceiling). Jump there instead of dead text.
      this._tab = "device";
      this._render();
      return;
    }
    if (action === "cancel-edit") {
      this._editingZone = null;
      this._render();
      return;
    }
    if (action === "exercise-valve") {
      const zoneName = el.getAttribute("data-zone-name");
      if (zoneName)
        this._adminZone("exercise_valve", { zone: zoneName });
      return;
    }
    if (action === "save-edit") {
      const zoneName = el.getAttribute("data-zone-name");
      if (!zoneName) return;
      const root = this.shadowRoot;
      const system = root.getElementById("er-system")?.value || "radiator";
      const heat_control = system === "floor"
        ? "floor"
        : (root.getElementById("er-control")?.value || "smart");
      const floor = parseInt(root.getElementById("er-floor")?.value || "0", 10);
      // Device fields are only sent when their input actually exists in the
      // rendered form. A half-rendered or stale form (cache race, older
      // panel version) must NOT be able to wipe configured devices just
      // because its inputs are missing — omit the field instead.
      const payload = { zone: zoneName, heat_control, floor };
      const trvEl = root.getElementById("er-trv");
      if (trvEl) {
        payload.trv_climates = (trvEl.value || "")
          .split(",").map((x) => x.trim()).filter(Boolean);
      }
      const tEl = root.getElementById("er-sensor");
      if (tEl) payload.temp_sensor = (tEl.value || "").trim() || null;
      const hEl = root.getElementById("er-humidity");
      if (hEl) payload.humidity_sensor = (hEl.value || "").trim() || null;
      const wEl = root.getElementById("er-window");
      if (wEl) {
        payload.window_sensors = (wEl.value || "")
          .split(",").map((x) => x.trim()).filter(Boolean);
      }
      const lEl = root.getElementById("er-lux");
      if (lEl) payload.lux_sensor = (lEl.value || "").trim() || null;
      const cEl = root.getElementById("er-co2");
      if (cEl) payload.co2_sensor = (cEl.value || "").trim() || null;
      const vEl = root.getElementById("er-valve");
      if (vEl) payload.trv_position_entity = (vEl.value || "").trim() || null;
      const rEl = root.getElementById("er-radkw");
      if (rEl) payload.radiator_w = this._wOrNull(rEl.value);
      const spEl = root.getElementById("er-target");
      if (spEl) {
        const spv = parseFloat(spEl.value);
        if (Number.isFinite(spv)) payload.setpoint = spv;
      }
      const fEl = root.getElementById("er-floor-loop");
      if (fEl) {
        // Edit form has floor fields when the system selector shows them;
        // send only what's actually in the DOM (same preservation rule).
        if (system === "floor" && fEl) {
          // Floor room: the_loop keys are sent so explicit clears stay possible.
          payload.heat_control = "floor";
          payload.floor_loop_entity = (fEl.value || "").trim() || null;
          const fm = root.getElementById("er-floor-mixer");
          if (fm) payload.floor_mixer_entity = (fm.value || "").trim() || null;
          const fs = root.getElementById("er-floor-surface");
          if (fs) payload.floor_surface_sensor = (fs.value || "").trim() || null;
          const ff = root.getElementById("er-floor-flow");
          if (ff) payload.floor_flow_sensor = (ff.value || "").trim() || null;
          const fp = root.getElementById("er-floor-pump");
          if (fp) payload.floor_pump_entity = (fp.value || "").trim() || null;
        }
        // Non-floor edits send NOTHING for these keys: nulls don't belong on
        // the wire for a radiator room, and omitting keys can never wipe the
        // stored ones.
      }
      this._editingZone = null;
      this._adminZone("rename_zone", payload);
      return;
    }
    if (action === "remove") {
      const zoneName = el.getAttribute("data-zone-name");
      if (!zoneName) return;
      if (!confirm(`Remove room "${zoneName}"?\n\nIts climate entity is deleted. Learned values are kept in case you re-add it later.`)) return;
      this._adminZone("remove_zone", { zone: zoneName });
      return;
    }
    if (!id) return;
    const card = el.closest(".zone");
    const input = card?.querySelector(".temp-input");
    let t = parseFloat(input?.value ?? el.getAttribute("data-temp") ?? "20");
    if (Number.isNaN(t)) t = 20;
    if (action === "dec") {
      t = Math.max(5, t - 0.5);
      if (input) input.value = t;
      this._setZone(id, { temperature: t });
      return;
    }
    if (action === "inc") {
      t = Math.min(30, t + 0.5);
      if (input) input.value = t;
      this._setZone(id, { temperature: t });
      return;
    }
    if (action === "calibrate") {
      const zoneName = el.getAttribute("data-zone-name");
      if (!zoneName) return;
      if (!confirm("Calibrate this room? The target will be raised ~2 °C for up to 90 minutes while the room's warm-up speed is measured. Keep windows/doors closed.")) return;
      this._calibrateZone("start", zoneName, id);
    }
  }

  async _adminZone(command, payload) {
    if (!this._hass) return;
    try {
      const res = await this._ws({
        type: `home_climate_control/${command}`,
        ...payload,
      });
      this._status = res.status || this._status;
      this._error = null;
    } catch (err) {
      this._setError(err);
    }
    this._render();
  }

  async _setOptions(patch) {
    if (!this._hass || !patch || !Object.keys(patch).length) return;
    try {
      const res = await this._ws({
        type: "home_climate_control/set_options",
        ...patch,
      });
      this._status = res.status || this._status;
      this._error = null;
      this._soptMsg = "Saved ✓";
      if (Object.keys(patch).some((k) => k.startsWith("occupancy"))) {
        this._occDraft = null; // committed — future renders bind to saved values
      }
    } catch (err) {
      this._setError(err);
      this._soptMsg = null;
    }
    this._render();
  }

  _soptNum(id) {
    const el = this.shadowRoot.getElementById(id);
    if (!el || el.value === "") return null;
    const v = parseFloat(el.value);
    return Number.isFinite(v) ? v : null;
  }

  _soptSel(id, allowEmpty) {
    const el = this.shadowRoot.getElementById(id);
    if (!el) return undefined;
    const v = (el.value || "").trim();
    if (!v) return allowEmpty ? "" : undefined;
    return v;
  }

  _onSoptSave(group) {
    const r = this.shadowRoot;
    let patch = {};
    switch (group) {
      case "curve": {
        const curve = this._soptNum("so-curve");
        const mn = this._soptNum("so-minflow");
        const mx = this._soptNum("so-maxflow");
        if (curve != null) patch.curve_coeff = curve;
        if (mn != null) patch.min_flow_temp = mn;
        if (mx != null) patch.max_flow_temp = mx;
        const do_ = this._soptNum("so-design-outdoor");
        if (do_ != null) patch.design_outdoor = do_;
        break;
      }
      case "outdoor": {
        const outdoor = this._soptSel("so-outdoor", true);
        if (outdoor !== undefined) patch.outdoor_sensor = outdoor;
        const wind = this._soptSel("so-wind-entity", true);
        if (wind !== undefined) patch.wind_entity = wind;
        const fcEnt = this._soptSel("so-forecast-entity", true);
        if (fcEnt !== undefined) patch.forecast_weather_entity = fcEnt;
        const cap = this._soptNum("so-wind-cap");
        if (cap != null) patch.wind_max_delta = cap;
        break;
      }
      case "load": {
        const mm = this._soptNum("so-minmod");
        if (mm != null) patch.boiler_min_modulation = mm;
        break;
      }
      case "schedule": {
        const sched = this._soptSel("so-sched", true);
        if (sched !== undefined) patch.schedule_entity = sched;
        const on = this._soptSel("so-sched-on", false);
        if (on !== undefined) patch.schedule_on_preset = on;
        const off = this._soptSel("so-sched-off", false);
        if (off !== undefined) patch.schedule_off_preset = off;
        break;
      }
      case "occupancy": {
        patch.occupancy_trackers = this._occDraftArray();
        const away = this._soptSel("so-occ-away", false);
        if (away !== undefined) patch.occupancy_away_preset = away;
        const home = this._soptSel("so-occ-home", false);
        if (home !== undefined) patch.occupancy_home_preset = home;
        break;
      }
      case "presets": {
        const pt = {};
        for (const k of ["comfort", "eco", "away", "boost"]) {
          const v = this._soptNum(`so-pre-${k}`);
          if (v != null) pt[k] = v;
        }
        if (Object.keys(pt).length) patch.preset_temps = pt;
        break;
      }
      case "gas": {
        const bandRows = [...this.shadowRoot.querySelectorAll(".gas-band")];
        if (bandRows.length) {
          const bands = {};
          for (const el of bandRows) {
            const i = el.dataset.bi;
            bands[i] = bands[i] || {};
            const v = parseFloat(el.value);
            if (Number.isFinite(v)) bands[i][el.dataset.bf] = v;
          }
          const list = Object.values(bands)
            .filter((b) => Number.isFinite(b.price));
          if (list.length) patch.gas_price_bands = list;
        } else {
          // zero band rows = the user cleared them — sending the empty
          // list pops the option server-side (audit H8: silently kept)
          patch.gas_price_bands = [];
        }
        const rated = this._soptNum("so-gas-rated");
        const minKw = this._soptNum("so-gas-min");
        const nomod = this._soptNum("so-gas-nomod");
        const calib = this._soptNum("so-gas-calib");
        const price = this._soptNum("so-gas-price");
        if (rated != null) patch.rated_heat_input_kw = rated;
        if (minKw != null) patch.min_heat_input_kw = minKw;
        if (nomod != null) patch.nomod_duty_factor = nomod;
        if (calib != null) patch.gas_calibration = calib;
        if (price != null) patch.gas_price_per_kwh = price;
        break;
      }
      default:
        return;
    }
    this._setOptions(patch);
  }

  _occDraftArray() {
    if (Array.isArray(this._occDraft)) return this._occDraft;
    return this._status?.systems?.[0]?.options?.occupancy_trackers || [];
  }

  _occAddTracker() {
    const sel = this.shadowRoot.getElementById("so-occ-add");
    const id = sel?.value;
    if (!id) return;
    const cur = this._occDraftArray();
    if (!cur.includes(id)) this._occDraft = [...cur, id];
    this._render();
  }

  _occRemoveTracker(id) {
    this._occDraft = this._occDraftArray().filter((x) => x !== id);
    this._render();
  }

  async _calibrateZone(action, zoneName, entityId) {
    if (!this._hass || !zoneName) return;
    try {
      const res = await this._ws({
        type: "home_climate_control/calibrate_zone",
        action,
        zone: zoneName,
        entity_id: entityId || "",
      });
      this._status = res.status || this._status;
      this._error = null;
    } catch (err) {
      this._setError(err);
    }
    this._render();
  }

  _fmt(v) {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    if (typeof v === "number") return (Math.round(v * 10) / 10).toString();
    return String(v);
  }

  /* Whole-number parser for the watt field: ignores separators/spaces
     ("1 800", "1800", "1.800" all = 1800 W). null when nothing usable. */
  _wOrNull(raw) {
    if (raw == null) return null;
    const digits = String(raw).replace(/[^0-9]/g, "");
    if (digits === "") return null;
    return parseInt(digits, 10);
  }

  /* Locale-tolerant decimal: accepts "1.336" and "1,336" (common EU
     keyboards). null when nothing usable — callers decide omit vs send. */

  _esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  /**
   * Boiler diagnostics banner: reads the HCS device's boiler_diag sensor
   * entity (plain English fault text). Hidden when healthy/unknown.
   */
  _boilerPillHtml(sys) {
    /* Header pill:
       red   = board MQTT offline / no telemetry (5 min)
       amber = board up but OT bus down, or boiler diagnostic text
       green = board MQTT up (OT optional)
       (hidden only before any state is known) */
    if (!this._hass?.states) return "";
    const b = this._status?.systems?.[0]?.boiler || {};
    const conn = b.boiler_connected;
    const ot = b.ot_valid;

    let text = "";
    const entry = Object.entries(this._hass.states).find(([id]) =>
      id.endsWith("_boiler_diagnostic")
    );
    if (entry) {
      const t = String(entry[1].state ?? "");
      // "no data" = board hasn't read ASF/OEM diag yet — not a fault
      if (t && t !== "unknown" && t !== "unavailable" && t !== "no faults" &&
          t !== "ok" && t !== "no data") text = t;
    }

    if (conn === false) {
      return `<span class="hdr-alert" title="No MQTT telemetry from the HCS board recently — check power, Wi‑Fi, MQTT broker, and node id">
        <ha-icon icon="mdi:lan-disconnect" style="--mdc-icon-size:16px;vertical-align:-3px"></ha-icon>
        <span class="hdr-alert-txt">Board offline</span>
      </span>`;
    }
    if (conn === true && ot === false) {
      return `<span class="hdr-alert" title="Board is online over MQTT, but OpenTherm Status is not answering — check OT wiring / boiler power">
        <ha-icon icon="mdi:fire-off" style="--mdc-icon-size:16px;vertical-align:-3px"></ha-icon>
        <span class="hdr-alert-txt">OT not linked</span>
      </span>`;
    }
    if (text) {
      return `<span class="hdr-alert" title="Boiler diagnostic: ${this._esc(text)}">
        <ha-icon icon="mdi:fire-alert" style="--mdc-icon-size:16px;vertical-align:-3px"></ha-icon>
        <span class="hdr-alert-txt">${this._esc(text)}</span>
      </span>`;
    }
    if (conn === true) {
      const tip = ot === true
        ? "Board MQTT up · OpenTherm linked"
        : "Board MQTT up (OT status unknown — flash firmware ≥1.4.5 for ot_valid)";
      return `<span class="hdr-ok" title="${this._esc(tip)}">
        <span class="dot"></span>Boiler connected
      </span>`;
    }
    return "";
  }
}

// A stale custom element definition (older cached module in a long-lived
// SPA session) makes the second define() throw "the name … has already been
// used with this registry" — and the user keeps running the OLD version
// without the new page. Guarded define: first-registered wins, and an
// already-registered element can never shadow or crash a module update.
if (!customElements.get("home-climate-panel")) {
  window.hccZcIconError = (img) => {
  if (!img || img.dataset.zcfbDone) return;
  img.dataset.zcfbDone = "1";
  const span = document.createElement("span");
  span.className = "zc-vec";
  span.innerHTML = HomeClimatePanel.ZAP_SVG;
  img.replaceWith(span);
};

customElements.define("home-climate-panel", HomeClimatePanel);
}
