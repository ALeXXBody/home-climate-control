/**
 * DOM smoke test for the HCC sidebar panel (run with: node tests/panel_dom_test.mjs)
 *
 * Gates that must never regress:
 *   1. Firmware page renders exactly ONE devices section (no duplicates)
 *   2. Catalog renders as a dropdown + preview container
 *   3. Clicking Flash triggers the flash_device websocket call
 *      and shows a transient notice
 */
import { JSDOM } from "jsdom";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const src = readFileSync(join(here, "..", "custom_components", "home_climate_control", "www", "home-climate-panel.js"), "utf8");

const dom = new JSDOM("<!DOCTYPE html><html><body></body></html>", {
  url: "https://ha.local/",
  pretendToBeVisual: true,
  runScripts: "outside-only",
});
const { window } = dom;

// Minimal HA globals
window.hassConnection = Promise.resolve({});

const w = window;
w.eval(src);

// Instantiate the registered element
const el = w.document.createElement("home-climate-panel");
w.document.body.appendChild(el);

// v2-beta: room cards are slim by default. Most gates exercise the FULL
// card, so auto-expand every room before each render — except in gates
// that explicitly clear this.
const __origRender = el._render.bind(el);
el._render = (...a) => {
  const zs = el._status?.systems?.[0]?.zones || [];
  if (!(el._expandedZones instanceof Set)) el._expandedZones = new Set();
  for (const z of zs) el._expandedZones.add(z.entity_id || z.name);
  return __origRender(...a);
};

// Gate 0 (regression): the panel must MOUNT even where storage is
// blocked (sandboxed panel iframe → localStorage throws SecurityError).
// A constructor throw here left HA stuck on a loading spinner with
// fallback styling — the "app stuck on loading" incident.
{
  const src2 = readFileSync(join(here, "..", "custom_components", "home_climate_control", "www", "home-climate-panel.js"), "utf8");
  const dom2 = new JSDOM("<!DOCTYPE html><html><body></body></html>", {
    url: "https://ha.local/",
    pretendToBeVisual: true,
    runScripts: "outside-only",
  });
  const w2 = dom2.window;
  // storage present but BROKEN — throws like a sandboxed iframe does
  w2.eval(`
    Object.defineProperty(globalThis, "localStorage", {
      get() { throw new DOMException("denied", "SecurityError"); },
    });
  `);
  w2.hassConnection = Promise.resolve({});
  w2.eval(src2);
  const el2 = w2.document.createElement("home-climate-panel");
  w2.document.body.appendChild(el2);
  if (typeof el2._sysSel !== "function") {
    console.error("panel did not mount with storage blocked");
    process.exit(1);
  }
  el2._status = { systems: [{ entry_id: "a", zones: [] }, { entry_id: "b", zones: [] }] };
  el2._render();
  const chip = el2.shadowRoot?.querySelector(".hubchip");
  if (!chip || !chip.textContent.trim()) {
    console.error("hub chip did not render with storage blocked");
    process.exit(1);
  }
  el2._hubMenuOpen = true;
  el2._render();
  const menu = el2.shadowRoot?.querySelector(".hubmenu");
  if (!menu || menu.querySelectorAll('[data-action="hub"]').length < 2) {
    console.error("hub menu did not render with storage blocked");
    process.exit(1);
  }
  console.log("gate 0: panel mounts with storage blocked — passed");
}

const STATUS = {
  domain: "home_climate_control",
  version: "9.9.9",
  systems: [{ entry_id: "e1", linked_node: "hcs-test", update_info: { available: false, latest_tag: "v1.0.2" } }],
  devices: [
    {
      node_id: "hcs-test",
      name: "Test Board",
      board: "lolin_c3_mini",
      version: "1.0.2",
      online: true,
      ip: "1.2.3.4",
      ota_state: "downloading",
      ota_progress: 55,
      ota_error: "",
      cfg: {
        device_name: "Test Board",
        mqtt_host: "192.168.50.20",
        mqtt_port: 1883,
        mqtt_user: "home",
        mqtt_user_set: true,
        mqtt_prefix: "hcs",
        otgw_node: "hcs-device",
        ota_password_set: true,
      },
      ctl: {
        ch_enable: false,
        dhw_enable: true,
        dhw_setpoint: null,
        flow_setpoint: 45,
        max_modulation: 100,
        wc_enable: true,
        wc_ref: 18,
        wc_design: -10,
        wc_fmax: 65,
        wc_fmin: 25,
        wc_target: 38.5,
        fs_state: "OFF",
      },
    },
    {
      node_id: "hcs-offline",
      name: "Ghost Board",
      board: "d1_mini",
      version: "1.0.0",
      online: false,
      ip: "5.6.7.8",
    },
    {
      node_id: "hcs-current",
      name: "Current Board",
      board: "lolin_c3_mini",
      version: "1.1.0",
      online: true,
      ip: "9.9.9.9",
      ota_state: "failed",
      ota_progress: null,
      ota_error: "HTTP 404 (code -104)",
    },
  ],
  firmware_catalog: [
    {
      id: "hcs-1.1.0-lolin_c3_mini",
      title: "HCS 1.1.0 — LOLIN C3 mini",
      model: "LOLIN C3 mini v2.1",
      board: "lolin_c3_mini",
      version: "1.1.0",
      url: "https://example.com/fw-new.bin",
      description: "test desc",
      image: "/home_climate_control_static/boards/photos/lolin_c3_mini.png",
    },
    {
      id: "hcs-1.0.2-lolin_c3_mini",
      title: "HCS 1.0.2 — LOLIN C3 mini",
      model: "LOLIN C3 mini v2.1",
      board: "lolin_c3_mini",
      version: "1.0.2",
      url: "https://example.com/fw.bin",
      description: "test desc",
      image: "/home_climate_control_static/boards/photos/lolin_c3_mini.png",
    },
    {
      id: "hcs-1.0.2-d1_mini",
      title: "HCS 1.0.2 — ESP8266 D1 mini",
      board: "d1_mini",
      version: "1.0.2",
      url: "https://example.com/fw2.bin",
      description: "d1 desc",
      image: "/home_climate_control_static/boards/photos/d1_mini.png",
    },
  ],
};

let wsCalls = [];
el.hass = {
  callWS: async (msg) => {
    wsCalls.push(msg);
    if (msg.type === "home_climate_control/get_status") return STATUS;
    if (msg.type === "home_climate_control/ping_devices")
      return { devices: STATUS.devices };
    return { ok: true };
  },
  states: {},
  connection: { subscribeMessage: async () => () => {} },
};

await new Promise((r) => setTimeout(r, 50)); // let initial render+refresh settle

// switch to firmware tab
el.shadowRoot.querySelector('[data-tab="system"]').click();
await new Promise((r) => setTimeout(r, 20));

const html = el.shadowRoot.innerHTML;
const failures = [];
const check = (cond, msg) => (cond ? null : failures.push(msg));

// 1) System page: one explicit linked board, compact firmware controls
check(html.includes("System") && html.includes("linked"),
  "linked board card missing");
check(html.includes("Home Climate System"), "fixed board title missing");
check(!el.shadowRoot.getElementById("hcc-board-name"),
  "friendly-name editor must be gone");
check(!el.shadowRoot.getElementById("hcc-board-sel"),
  "firmware dropdown must be removed from the linked-board card");
check(!html.includes("Flash a new board") && !html.includes("fw-cat"),
  "flash-new-board section must be dropped");
check(!html.includes("hcs-offline") && !html.includes("Ghost Board"),
  "offline board rendered on Device page");
check(html.includes("hcs-test"), "linked board missing from Device page");
check(html.includes("Check updates"), "update check control missing");
check(!html.includes("Scan now"),
  "Scan now must only appear when no board is linked");
check(!html.includes("hcc-board-preview"),
  "catalog preview should be gone from the compact view");
check(!/This installation only monitors/.test(html) &&
  !/Board settings live below/.test(html) &&
  !/Flow setpoint:/.test(html),
  "Device card must not carry explanatory filler text");

// top action row: Unlink, Check updates, Reboot, OTA together
const topRow = el.shadowRoot.querySelector(".sys-strip");
const topText = topRow?.textContent || "";
for (const label of ["Unlink", "Check updates", "Reboot", "OTA"]) {
  check(topText.includes(label), `top action missing: ${label}`);
}
check(el.shadowRoot.querySelectorAll('[data-fw-action="reboot"]').length === 1,
  "Reboot duplicated outside the top row");
check(el.shadowRoot.querySelectorAll('[data-fw-action="open"]').length === 1,
  "OTA duplicated outside the top row");

// binding header and board controls share one card
check(!el.shadowRoot.getElementById("hcc-board-wrap"),
  "board controls still render in a separate card");
const mergedCard = el.shadowRoot.querySelector("#hcc-device-wrap .card");
check(!!mergedCard, "merged Device card missing");
check(!!mergedCard?.querySelector('[data-ctl-key="ch_enable"]'),
  "central-heating controls not inside the merged card");
check(!!mergedCard?.querySelector('[data-wc-apply="hcs-test"]'),
  "weather compensation not inside the merged card");
check(
  el.shadowRoot.getElementById("hcc-device-wrap")
    ?.getAttribute("style")?.includes("margin-bottom:14px"),
  "merged card needs a gap before the OpenTherm console"
);
const lastCard = [...el.shadowRoot.querySelectorAll(".card")].pop();
check(lastCard && !/margin-top/.test(lastCard.getAttribute("style") || ""),
  "OpenTherm console still adds extra top spacing");

// status pills sit together in the card header
const headText = topRow?.textContent || "";
check(headText.includes("linked") && headText.includes("online"),
  "binding pills missing from the card header");
check(headText.includes("v1.1.0 available"),
  "update pill is not next to the linked/online pills");

// Flash appears only when an update exists, and is labelled Flash
const flashNow = el.shadowRoot.querySelector('[data-fw-action="flash"]');
check(!!flashNow, "Flash must show when an update exists");
check(flashNow?.textContent.trim() === "Update", "flash label must be Update (green, in the board card)");

// live progress bar with percentage
check(!!el.shadowRoot.querySelector(".ota-bar:not(.ind)"),
  "determinate ota progress bar missing");
const barFill = el.shadowRoot.querySelector(".ota-bar i");
check(barFill && barFill.getAttribute("style").includes("width:55%"),
  "progress bar width does not reflect 55%");
check(html.includes("Downloading firmware — 55%"), "progress label missing");

// 5b) board settings card intentionally removed from Settings tab
el.shadowRoot.querySelector('[data-tab="settings"]').click();
await new Promise((r) => setTimeout(r, 20));
check(
  !el.shadowRoot.innerHTML.includes("Board settings"),
  "board settings card should be gone from Settings"
);
el.shadowRoot.querySelector('[data-tab="system"]').click();
await new Promise((r) => setTimeout(r, 20));

// 6) failure box carries the board's error reason
STATUS.devices[0].ota_state = "failed";
STATUS.devices[0].ota_error = "HTTP 404 (code -104)";
STATUS.devices[0].ota_progress = null;
await el._refresh();
await new Promise((r) => setTimeout(r, 10));
const failBox = el.shadowRoot.querySelector(".ota-fail");
check(!!failBox, "ota failure box missing");
check(
  failBox && failBox.textContent.includes("HTTP 404"),
  "failure reason not shown in ota box"
);
check(
  !/personal token/i.test(html),
  "GitHub token UI must be gone entirely"
);

// 2) no firmware picker, no flash-new-board controls
check(!el.shadowRoot.getElementById("hcc-board-sel"), "catalog dropdown missing");
check(!el.shadowRoot.getElementById("hcc-board-preview"), "preview should be gone from compact view");

// 3) click Flash -> ws call for the linked board's own image + notice
const flashBtn = el.shadowRoot.querySelector('[data-fw-action="flash"]');
check(!!flashBtn, "flash button missing");
check(flashBtn?.getAttribute("data-catalog-id") === "hcs-1.1.0-lolin_c3_mini",
  "flash button not bound to the linked board's firmware");
flashBtn.click();
await new Promise((r) => setTimeout(r, 30));

const flashCall = wsCalls.find((c) => c.type === "home_climate_control/flash_device");
check(!!flashCall, "flash_device ws not called");
check(flashCall?.node_id === "hcs-test", "wrong linked board sent");
check(flashCall?.catalog_id === "hcs-1.1.0-lolin_c3_mini", "wrong catalog id sent");
check(
  el._error === null || el._error === undefined,
  "handler error set: " + el._error
);
check(
  el.shadowRoot.querySelector(".notice")?.textContent.includes("Update command sent"),
  "flash notice not shown"
);
check(!el.shadowRoot.getElementById("hcc-cat-node"), "Flash a new board controls must be removed");

// 4) Flash disappears once the linked board is current
STATUS.devices[0].version = "1.1.0";
await el._refresh();
await new Promise((r) => setTimeout(r, 10));
check(!el.shadowRoot.querySelector('[data-fw-action="flash"]'),
  "Flash must be hidden when the board is up to date");
check(
  [...el.shadowRoot.querySelectorAll(".badge")].some(
    (b) => b.textContent.trim() === "up to date"
  ),
  "up-to-date pill missing"
);

// 5) unlinked state offers Scan now and no board actions
STATUS.systems[0].linked_node = "";
await el._refresh();
await new Promise((r) => setTimeout(r, 10));
const unlinkedHtml = el.shadowRoot.innerHTML;
check(unlinkedHtml.includes("Scan now"),
  "Scan now must be offered while no board is linked");
check(!el.shadowRoot.querySelector('[data-fw-action="flash"]'),
  "Flash must not render without a linked board");
check(!el.shadowRoot.querySelector('[data-fw-action="reboot"]'),
  "Reboot must not render without a linked board");
check(!!el.shadowRoot.querySelector('[data-board-action="link"]'),
  "Link action missing for discovered boards");
check(!/One installation commands exactly one board/.test(unlinkedHtml),
  "unlinked Device card must not carry explanatory filler text");
STATUS.systems[0].linked_node = "hcs-test";
await el._refresh();
await new Promise((r) => setTimeout(r, 10));

// 6) Board tab replicates the ESP control page
el._tab = "system";
el._render();
await new Promise((r) => setTimeout(r, 10));
let h = el.shadowRoot.innerHTML;
check(h.includes("Central heating"), "board CH row missing");
check(h.includes("Weather comp"), "board WC tile missing");
check(h.includes("38.5"), "board WC target not rendered from ctl");
const chOff = el.shadowRoot.querySelector(
  '[data-ctl-node="hcs-test"][data-ctl-key="ch_enable"][data-ctl-value="false"]'
);
check(!!chOff, "CH off button missing");
chOff.click();
await new Promise((r) => setTimeout(r, 20));
check(
  wsCalls.some(
    (c) =>
      c.type === "home_climate_control/device_control" &&
      c.node_id === "hcs-test" &&
      c.key === "ch_enable" &&
      c.value === false
  ),
  "device_control(ch_enable=false) ws not called"
);

// draft input respected by Apply
const dhwIn = el.shadowRoot.querySelector(
  '[data-draft-node="hcs-test"][data-draft-key="dhw_setpoint"]'
);
dhwIn.value = "52";
dhwIn.dispatchEvent(new w.Event("input", { bubbles: true }));
await new Promise((r) => setTimeout(r, 5));
el.shadowRoot
  .querySelector('[data-ctl-key="dhw_setpoint"][data-ctl-from-input]')
  .click();
await new Promise((r) => setTimeout(r, 20));
check(
  wsCalls.some(
    (c) => c.type === "home_climate_control/device_control" && c.key === "dhw_setpoint" && Number(c.value) === 52
  ),
  "DHW apply did not send drafted value"
);

// WC curve apply sends all four fields
for (const [k, v] of [
  ["wc_ref", "20"],
  ["wc_design", "-12"],
  ["wc_fmax", "70"],
  ["wc_fmin", "28"],
]) {
  const inp = el.shadowRoot.querySelector(`[data-draft-key="${k}"]`);
  inp.value = v;
  inp.dispatchEvent(new w.Event("input", { bubbles: true }));
}
el.shadowRoot.querySelector('[data-wc-apply="hcs-test"]').click();
await new Promise((r) => setTimeout(r, 20));
const wcCall = wsCalls.find(
  (c) => c.type === "home_climate_control/device_control" && c.key === "weather_comp_cfg"
);
check(!!wcCall, "WC apply ws not called");
check(
  wcCall?.curve?.wc_ref === 20 && wcCall?.curve?.wc_fmin === 28,
  "WC curve payload wrong: " + JSON.stringify(wcCall?.curve)
);

// offline devices are not shown on board tab
check(!h.includes("hcs-offline"), "offline board leaked onto board tab");

// footer: the running version IS shown now (the owner's 2026-12-09
// request — it had been retired before; HA's loader reports it)
const foot = el.shadowRoot.querySelector("footer");
check(!!foot, "footer missing");
check(/v\d+\.\d+/.test(foot.textContent),
  "footer must show the running version");
check(foot.textContent.includes("Home Climate Control"),
  "footer must carry the app name");


// ── Floor plan gates: retired — the fold was removed from the Rooms
// page (the room cards carry the same battery/status info). The zone
// setup below stays: the card gates (blocked-by, batteries) test the
// ROOM CARDS, which are very much alive. ──
el._status.systems[0].zones = [
  { name: "Office", floor: 0, current_temperature: 18.0, target_temperature: 20,
    effective_setpoint: 20, demand_level: 0.4, hvac_action: "heating",
    heat_control: "smart", window_open: false, blocked_by: "no_temperature",
    batteries: [
      { entity: "climate.office_trv", kind: "trv", name: "Office TRV", level: 76, low: false },
      { entity: "sensor.office_temp", kind: "temp", name: "Office sensor", level: 18, low: true },
    ] },
  { name: "Attic", floor: 1, current_temperature: 22.5, target_temperature: 20,
    effective_setpoint: 21, demand_level: 0, hvac_action: "idle",
    heat_control: "manual", window_open: true },
];
el._tab = "rooms";
el._render();
await new Promise((r) => setTimeout(r, 10));
{
// heating_blocked_by (2026-12-04): the card explains WHY a room is
// not calling for heat — in the F glasshouse card as a warning pill
const blockedCard = [...el.shadowRoot.querySelectorAll("#hcc-zones-wrap .zone")]
  .find((c) => c.textContent.includes("Office"));
check(blockedCard !== null
  && [...blockedCard.querySelectorAll(".zc2-fpill")].some((r) => r.textContent.includes("no temperature data")),
  "no_temperature must surface as a warning pill");
const atticCard2 = [...el.shadowRoot.querySelectorAll("#hcc-zones-wrap .zone")]
  .find((c) => c.textContent.includes("Attic"));
check(atticCard2 !== null
  && ![...atticCard2.querySelectorAll(".zc2-fpill")].some((r) => r.textContent.includes("no temperature data")),
  "rooms without a block reason must not carry the pill");
}
// (the floor-plan click-through highlight retired with the fold)

// ── Room cards carry the battery/temp facts (F glasshouse card, approved 2026-12-04) ──
const officeCard = [...el.shadowRoot.querySelectorAll("#hcc-zones-wrap .zone")]
  .find((c) => c.textContent.includes("Office"));
const pills = [...officeCard.querySelectorAll(".zc2-fpill")];
const pillTxt = (r) => r.textContent.trim().replace(/\s+/g, " ");
check(pills.some((r) => pillTxt(r) === "Valve batt 76%"),
  "the fact pills must show the valve battery");
// the hero carries the real temperature and the editable target
check(officeCard.querySelector(".zc2-big") !== null
  && officeCard.querySelector(".zc2-big").textContent.trim().startsWith("18"),
  "card must show the real room temperature");
const tgtIn = officeCard.querySelector(".temp-input");
check(tgtIn !== null && tgtIn.value === "20",
  "card must carry the editable target");
const lowPill = pills.find((r) => r.textContent.includes("Sensor batt"));
check(!!lowPill && lowPill.classList.contains("low"),
  "low battery must be marked on its pill");
// Rooms without battery data must show no battery pill at all.
const atticCard = [...el.shadowRoot.querySelectorAll("#hcc-zones-wrap .zone")]
  .find((c) => c.textContent.includes("Attic"));
check(atticCard && !atticCard.textContent.includes("batt"),
  "room without battery data must not render a battery pill");
// Card head: icon tile + name + glowing state label per the F design
check(officeCard.querySelector(".zc-ico") !== null, "room card missing the mode icon");
check(officeCard.querySelector(".zc-name") !== null, "room card missing the name element");
const stEl = officeCard.querySelector(".zc2-state");
check(stEl !== null && stEl.textContent.trim().length > 0,
  "room card missing the state label");
check(/no data/i.test(stEl.textContent),
  "blocked room must show the No data state label");
const icoHtml = officeCard.querySelector(".zc-ico").innerHTML;
check(icoHtml.includes("<img") || icoHtml.includes("<svg"),
  "smart rooms must carry the Z2M photo <img> (falls back to the vector)");
// footer: profile chips + Schedule/Calibrate + the head icons
const footRow = officeCard.querySelector(".zc2-foot");
check(footRow !== null && footRow.querySelector('[data-preset-chip="comfort"]') !== null
  && footRow.querySelector('[data-zone-action="schedule"]') !== null
  && footRow.querySelector('[data-zone-action="edit"]') !== null,
  "card footer must carry the profile chips, Schedule and the edit icon");

// ── v2-beta: slim-by-default room cards ──
{
  el._render = __origRender;   // true render: no auto-expand
  el._expandedZones = new Set();
  el._tab = "rooms";
  el._render();
  const slimCard = el.shadowRoot.querySelector(".card.zone.slim");
  check(el.shadowRoot.querySelectorAll(".card.zone.slim").length > 0,
    "room cards must render slim by default");
  check(slimCard && !slimCard.querySelector(".zc2-fpill"),
    "slim card must not carry the fact pills");
  check(slimCard && !slimCard.querySelector(".zc2-chartwrap svg path"),
    "slim card must not carry the chart");
  check(!!slimCard?.getAttribute("data-zone-expand"),
    "slim card must carry its expand key");
  const expandKey = slimCard.getAttribute("data-zone-expand");
  slimCard.querySelector(".zc2-idcol")
    .dispatchEvent(new w.Event("click", { bubbles: true }));
  check(el._expandedZones.has(expandKey), "clicking a slim card expands it");
  // restore the auto-expand wrapper for the remaining gates
  el._render = (...a) => {
    const zs = el._status?.systems?.[0]?.zones || [];
    for (const z of zs) el._expandedZones.add(z.entity_id || z.name);
    return __origRender(...a);
  };
  el._tab = "rooms";
  el._render();
}


// ── OpenTherm console gates (Device tab) ─────────────────────────────
// ── Gate: degree-day efficiency (2026-12-04) ────────────────────────────
// summary chip, daily chart and a table column — all weather-honest kWh/°D
{
  el._statsData = {
    available: true,
    summary: {
      today: { gas_kwh: 100, cost: 7.9, heat_degmin: 17280, day: "2026-12-03" },
      gas_kwh_7d: 700, gas_kwh_30d: 2800, cost_7d: 55, cost_30d: 221,
      heat_degmin_30d: 864000, burner_h_30d: 240,
      kwh_per_dd_30d: 9.5, price_per_kwh: 0.079, days: 12,
    },
    rows: [
      { day: "2026-11-30", gas_kwh: 110, cost: 8.7, heat_degmin: 17280,
        out_avg: 4.5, out_min: 1, out_max: 7, degdays: 11, kwh_per_dd: 10,
        burner_h: 8.5, ch_h: 8.7, flow_avg: 56, max_demand: 0.7 },
      { day: "2026-12-01", gas_kwh: 100, cost: 7.9, heat_degmin: 17280,
        out_avg: 5.5, out_min: 2, out_max: 8, degdays: 10, kwh_per_dd: 10,
        burner_h: 8, ch_h: 8.2, flow_avg: 55, max_demand: 0.6 },
      { day: "2026-12-02", gas_kwh: 100, cost: 7.9, heat_degmin: 17280,
        out_avg: 15.0, out_min: 13, out_max: 17, degdays: 0.5, kwh_per_dd: null,
        burner_h: 8, ch_h: 8.2, flow_avg: 55, max_demand: 0.6 },
      { day: "2026-12-03", gas_kwh: 90, cost: 7.1, heat_degmin: 17280,
        out_avg: 3.5, out_min: 0, out_max: 6, degdays: 12, kwh_per_dd: 7.5,
        burner_h: 7.5, ch_h: 7.9, flow_avg: 54, max_demand: 0.5 },
    ],
    trend: { slope: -4.1, intercept: 129, points: 2 },
  };
  el._tab = "stats";
  el._render();
  await new Promise((r) => setTimeout(r, 20));
  const statsWrap = el.shadowRoot.getElementById("hcc-stats-wrap");
  check(statsWrap.textContent.includes("kWh/°D"),
    "stats: efficiency chip (kWh/°D) missing from the summary");
  check(statsWrap.textContent.includes("9.5"),
    "stats: 30-day kWh/°D value missing");
  check(statsWrap.textContent.includes("Efficiency"),
    "stats: efficiency chart caption missing");
  check(statsWrap.textContent.includes("10") &&
        statsWrap.textContent.includes("—"),
    "stats: table must show kWh/°D with a dash for warm days");
  // regression: nothing about the scatter/charts broke
  check(statsWrap.querySelector("svg") !== null,
    "stats: charts missing after the degree-day addition");

  // meter comparison (2026-12-04): table + a clamped suggestion button
  el._meterData = {
    available: true, enough_data: true, pairs: 5, suggested: 0.8,
    current_calibration: 1.0,
    days: [
      { day: "2026-12-01", estimated: 100, metered: 80, ratio: 0.8 },
      { day: "2026-12-02", estimated: 110, metered: 88, ratio: 0.8 },
    ],
  };
  el._render();
  await new Promise((r) => setTimeout(r, 20));
  const meterCard = el.shadowRoot.getElementById("hcc-stats-wrap");
  check(meterCard.textContent.includes("Meter comparison"),
    "stats: meter comparison card missing");
  check(meterCard.textContent.includes("Metered/estimated"),
    "stats: meter comparison table header missing");
  const applyBtn = meterCard.querySelector('[data-action="meter-apply"]');
  check(!!applyBtn && applyBtn.getAttribute("data-value") === "0.8",
    "stats: Apply button must carry the suggested calibration");
  // insufficient data → suggestion UI suppressed
  el._meterData = { available: true, enough_data: false, pairs: 2,
    suggested: null, current_calibration: 1.0, days: [] };
  el._render();
  await new Promise((r) => setTimeout(r, 20));
  check(!el.shadowRoot.querySelector('[data-action="meter-apply"]'),
    "stats: no Apply button without enough paired days");
  el._tab = "system";
}

el._otlogNodeId = "hcs-test";
el._otlogLines = [
  "[  12.30] READ Status      0041 -> OK   R-ACK Status     0141 = 21.50",
];
el._tab = "system";
// The console body is built synchronously from the cached lines — assert the
// RENDER FUNCTION's output directly. DOM-timing flakes on cloud runners made
// this gate lie twice (10 ms and 80 ms settles both "failed" while the code
// was correct); a timing race has no business in a correctness gate.
const otlogHtml = el._otConsoleHtml();
check(otlogHtml.includes("21.50") && otlogHtml.includes("Status"),
  "otlog: cached frame lines not rendered");
check(!otlogHtml.includes("hcc-otlog-node") && !otlogHtml.includes("<select"),
  "otlog: board dropdown must be gone with a single linked board");
el._render();
await new Promise((r) => setTimeout(r, 80));
const pre = el.shadowRoot.getElementById("hcc-otlog-pre");
check(!!pre, "otlog: console <pre> missing");
check(!!el.shadowRoot.querySelector('[data-otlog="refresh"]'),
  "otlog: refresh button missing");
// poll-swap of board telemetry must NOT wipe the console
const before = el.shadowRoot.getElementById("hcc-otlog-pre");
el._applyStatus();
await new Promise((r) => setTimeout(r, 5));
check(el.shadowRoot.getElementById("hcc-otlog-pre") === before,
  "otlog: console node rebuilt by telemetry swap");

// ── Gate: opening the Edit form must PREFILL (never blank) saved devices ──
// Regression for the _saveAddRoomForm/_restoreAddRoomForm draft bug: the
// Edit click sets _editingZone BEFORE the form renders, so a naive capture
// reads the (formless) room list as an all-empty draft and _restoreAddRoomForm
// overwrites the correct prefill — user's TRV/temp/floor/humidity vanished
// from the edit page on every open, and a save then wiped them for real.
{
  const saved = el._status.systems[0].zones;
  el._status.systems[0].zones = [{
    name: "Office", entity_id: "climate.office", heat_control: "smart", floor: 1,
    trv: "climate.office_trv", trv_climates: ["climate.office_trv"],
    temp_sensor: "sensor.office_sensor_temperature",
    humidity_sensor: "sensor.office_sensor_humidity",
    window_sensors: [], lux_sensor: null, co2_sensor: null,
    trv_position_entity: null, radiator_kw: null,
    current_temperature: null, target_temperature: null, hvac_mode: "heat",
    hvac_action: "heating", preset_mode: "none", demand_level: 0,
    window_open: false, preheat: false, temp_source: "external",
  }];
  el._tab = "rooms";
  el._render();
  const eb = el.shadowRoot.querySelector('[data-zone-action="edit"]');
  if (eb) eb.dispatchEvent(new w.Event("click", { bubbles: true }));
  await new Promise((r) => setTimeout(r, 20));
  const gv = (id) => el.shadowRoot.getElementById(id)?.value || "";
  check(gv("er-trv") === "climate.office_trv",
    "edit form TRV not prefilled — draft bug blanked it (got: " + gv("er-trv") + ")");
  check(gv("er-sensor") === "sensor.office_sensor_temperature",
    "edit form temp prefill lost (got: " + gv("er-sensor") + ")");
  check(gv("er-humidity") === "sensor.office_sensor_humidity",
    "edit form humidity prefill lost (got: " + gv("er-humidity") + ")");
  check(gv("er-floor") === "1",
    "edit form floor prefill lost (got: " + gv("er-floor") + ")");
  // reference target (2026-12-04): prefilled with the room's target
  const erT = el.shadowRoot.getElementById("er-target");
  check(erT !== null && erT.value !== "" && Number.isFinite(parseFloat(erT.value)),
    "edit form reference target must exist and prefill a number");
  el._editingZone = null;
  el._status.systems[0].zones = saved;
  el._render();
  // manual card sub-line carries the reference target
  {
    const manualZone = el._status.systems[0].zones.find(
      (z) => z.heat_control === "manual");
    if (manualZone) {
      manualZone.target_temperature = manualZone.target_temperature ?? 20;
      el._tab = "rooms";
      el._render();
      await new Promise((r) => setTimeout(r, 10));
      const mCard = [...el.shadowRoot.querySelectorAll("#hcc-zones-wrap .zone")]
        .find((c) => c.textContent.includes(manualZone.name));
      check(mCard && mCard.querySelector(".zc2-tgtchip.muted") &&
            /\d/.test(mCard.querySelector(".zc2-tgtchip.muted .v")?.textContent || ""),
        "manual card must show its reference target");
    }
  }
}

// ── Gate: a stale _editingZone must not freeze the Rooms tab ──
// If the edited room is renamed/removed by another client or a reload, the
// edit form never renders but live updates stay suppressed forever. The poll
// now clears the dangling _editingZone and re-renders the room list.
{
  el._status.systems[0].zones = [
    { name: "Office", floor: 0, heat_control: "smart", current_temperature: 18,
      target_temperature: 20, effective_setpoint: 20, demand_level: 0.4,
      hvac_action: "heating", window_open: false, trv_climates: [],
      temp_sensor: null, humidity_sensor: null },
  ];
  el._tab = "rooms";
  el._editingZone = "Ghost";       // edited room vanished
  el._render();
  el._applyStatus();
  check(el._editingZone === null,
    "stale _editingZone not cleared (got: " + el._editingZone + ")");
  const wrap2 = el.shadowRoot.getElementById("hcc-zones-wrap");
  check(!!wrap2 && wrap2.innerHTML.includes("Office"),
    "rooms wrap not re-rendered after clearing stale edit zone");
}

// ── Gate: the curve advice view (2026-12-04, read-only) ────────────────
// The advice block lives in the Diagnostics tab's Curve coefficient card.
{
  const advice = () => {
    const w = el.shadowRoot.getElementById("hcc-device-wrap");
    return w ? w.textContent : "";
  };
  el._status.systems[0].autotune = {
    enabled: true, learned_coeff: 1.15, mean_error: 0.42,
    adjustments: 6, last_action: "lowered 0.02 (warm bias)",
  };
  el._tab = "system";
  el._render();
  await new Promise((r) => setTimeout(r, 20));
  let html = advice();
  check(html.includes("warm"), "curve advice: warm-bias verdict missing");
  check(html.includes("6 adjustment"), "curve advice: adjustment count missing");
  check(html.includes("lowered 0.02"), "curve advice: last action missing");
  // cold bias renders the cold verdict
  el._status.systems[0].autotune = {
    enabled: true, learned_coeff: 1.15, mean_error: -0.55,
    adjustments: 7, last_action: "raised 0.02 (cold bias)",
  };
  el._render();
  await new Promise((r) => setTimeout(r, 20));
  html = advice();
  check(html.includes("cold"), "curve advice: cold-bias verdict missing");
  check(html.includes("7 adjustment"), "curve advice: count refresh missing");
  // disabled tuner says the coefficient is fixed
  el._status.systems[0].autotune = {
    enabled: false, learned_coeff: 1.15, mean_error: 0.1,
    adjustments: 2, last_action: "listening",
  };
  el._render();
  await new Promise((r) => setTimeout(r, 20));
  check(advice().includes("stays fixed"),
    "curve advice: disabled-tuner note missing");
}

// ── Gate: secret Debug tab flow (Settings button → tab + log screen) ──
{
  check(!el.shadowRoot.querySelector('[data-tab="debug"]'),
    "Debug tab button should be hidden until enabled");
  el._tab = "settings";
  el._render();
  const dbgBtn2 = el.shadowRoot.querySelector('[data-action="debug-open"]');
  check(!!dbgBtn2, "Debug trigger button not rendered on Settings tab");
  if (dbgBtn2) {
    dbgBtn2.dispatchEvent(new w.Event("click", { bubbles: true }));
    await new Promise((r) => setTimeout(r, 30));
    check(el._showDebug === true, "debug-open did not enable _showDebug");
    check(el._tab === "debug", "debug-open did not switch to the Debug tab");
    const nav = el.shadowRoot.querySelector('[data-tab="debug"]');
    check(!!nav, "Debug tab button not visible after open");
    const pre = el.shadowRoot.getElementById("hcc-debug-pre");
    check(!!pre, "Debug log screen missing");
    el._debugData = [
      { t: "2026-09-24T12:00:00", k: "trv", m: "Office: TRV target → 21.0 °C (schedule)" },
    ];
    el._render();
    const pre2 = el.shadowRoot.getElementById("hcc-debug-pre");
    check(!!pre2 && pre2.innerHTML.includes("TRV target → 21.0"),
      "debug log does not render the TRV event text");
    // Close → tab hidden again.
    const close = el.shadowRoot.querySelector('[data-action="debug-close"]');
    if (close) {
      close.dispatchEvent(new w.Event("click", { bubbles: true }));
      await new Promise((r) => setTimeout(r, 20));
    }
  }
  check(el._showDebug === false, "debug-close did not hide the Debug tab");
}

// ── Gate: Debug tab shows the live per-room TRV table above the feed ──
//
{
  el._showDebug = true;
  el._tab = "debug";
  const savedZones = JSON.parse(JSON.stringify(el._status.systems[0].zones));
  el._status.systems[0].zones = [
    { name: "Office", heat_control: "valve", trv: "climate.office_trv",
      hvac_mode: "heat", current_temperature: 21.2, effective_setpoint: 21.5,
      demand_level: 0.4, valve_pct: 62.4, valve_state: "open", temp_source: "trv",
      window_open: false },
    { name: "LivingRoom", heat_control: "smart", trv: "climate.livingroom_trv",
      hvac_mode: "heat", current_temperature: 20.1, effective_setpoint: 21.0,
      demand_level: 0.55, valve_pct: 30.0, valve_state: "open", temp_source: "trv",
      window_open: true },
  ];
  el._render();
  await new Promise((r) => setTimeout(r, 10));
  const rootEl = el.shadowRoot.getElementById("hcc-debug-root");
  const tabTxt = rootEl ? rootEl.textContent : "";
  check(el.shadowRoot.querySelector("table.hcc-table") !== null,
    "Debug tab missing the live TRV state table");
  check(rootEl !== null, "Debug tab wrapper missing");
  check(tabTxt.includes("Rooms — live TRV state"),
    "TRV table heading missing on Debug tab");
  check(tabTxt.includes("Office") && tabTxt.includes("LivingRoom"),
    "TRV table does not list the rooms");
  check(tabTxt.includes("62%"), "TRV table missing live valve %");
  check(tabTxt.includes("cap 30%"), "smart-room valve limit must read as a cap, not a position");
  check(tabTxt.includes("TRV internal"), "TRV table missing temp source");
  check(tabTxt.includes("Debug feed"), "the rolling feed must stay on the tab too");
  el._status.systems[0].zones = savedZones;
  const close2 = el.shadowRoot.querySelector('[data-action="debug-close"]');
  if (close2) close2.dispatchEvent(new w.Event("click", { bubbles: true }));
  el._showDebug = false;
}

// ── Gate: edit-switch must not carry another room's draft into the form ──
// Draft capture keyed only by er/nr prefix used to stomp the second room's
// correct prefill with the first room's saved values (user report: "when I
// try to edit a room, everything is populated with office trv/sensor").
{
  const saved = el._status.systems[0].zones;
  el._status.systems[0].zones = [
    { name: "Office", heat_control: "smart", trv_climates: ["climate.office_trv"],
      temp_sensor: "sensor.office_sensor_temperature", floor: 0 },
    { name: "Living", heat_control: "smart", trv_climates: ["climate.living_trv"],
      temp_sensor: "sensor.living_sensor_temperature", floor: 0 },
  ];
  const states = el._hass?.states || {};
  el._hass = { states: { ...states,
    "climate.office_trv": { attributes: { friendly_name: "Office TRV" } },
    "climate.living_trv": { attributes: { friendly_name: "Living TRV" } },
    "sensor.office_sensor_temperature": { attributes: { friendly_name: "Office temp", device_class: "temperature" } },
    "sensor.living_sensor_temperature": { attributes: { friendly_name: "Living temp", device_class: "temperature" } },
  } };
  const openEdit = (room) => {
    el._tab = "rooms";
    el._render();
    const b = [...el.shadowRoot.querySelectorAll('[data-zone-action="edit"]')]
      .find(x => x.getAttribute("data-zone-name") === room);
    b.dispatchEvent(new w.Event("click", { bubbles: true }));
    return new Promise((r) => setTimeout(r, 20));
  };
  const gv = (id) => el.shadowRoot.getElementById(id)?.value || "";
  await openEdit("Office");
  check(gv("er-trv") === "climate.office_trv", "Office edit prefills its own TRV (got " + gv("er-trv") + ")");
  // Now switch to Living — the form must NOT inherit Office's values.
  await openEdit("Living");
  check(gv("er-trv") === "climate.living_trv",
    "Living edit polluted with another room's draft (got " + gv("er-trv") + ")");
  check(gv("er-sensor") === "sensor.living_sensor_temperature",
    "Living sensor field polluted (got " + gv("er-sensor") + ")");
  // Type a draft into Living, go back to Office: the draft must NOT follow.
  const typed = el.shadowRoot.getElementById("er-humidity");
  if (typed) typed.value = "sensor.living_humidity";
  await openEdit("Office");
  check(gv("er-humidity") === "", "draft leaked across rooms (got " + gv("er-humidity") + ")");
  check(gv("er-trv") === "climate.office_trv", "Office edit re-prefills its own TRV");
  el._editingZone = null;
  el._status.systems[0].zones = saved;
  el._hass = { states };
  el._render();
}

// ── Gate: "+ Add room" sits in the header (above the first floor) ──
//
{
  el._tab = "rooms";
  el._addingRoom = false;
  el._editingZone = null;
  el._render();
  const adds = [...el.shadowRoot.querySelectorAll('[data-zone-action="add"]')];
  check(adds.length === 1, "there must be exactly one Add room button (got " + adds.length + ")");
  const firstFloor = el.shadowRoot.querySelector(".floor-head");
  const firstFloorTop = firstFloor
    ? el.shadowRoot.querySelector("#hcc-zones-wrap").innerHTML.indexOf("floor-head")
    : -1;
  if (firstFloor) {
    const htmlTop = el.shadowRoot.querySelector("#hcc-zones-wrap").innerHTML;
    check(htmlTop.indexOf('data-zone-action="add"') !== -1
      && htmlTop.indexOf('data-zone-action="add"') < firstFloorTop,
      "Add room button is not above the first floor");
  }
}

// ── Gate: room add/edit renders as a popup over the list ──
//
{
  const saved_zones_for_modal = el._status.systems[0].zones;
  el._tab = "rooms";
  // Add → modal with nr-* form.
  const addBtn = el.shadowRoot.querySelector('[data-zone-action="add"]');
  addBtn.dispatchEvent(new w.Event("click", { bubbles: true }));
  await new Promise((r) => setTimeout(r, 20));
  check(el._addingRoom === true, "Add click did not open the add form");
  const back1 = el.shadowRoot.querySelector(".modal-back");
  check(!!back1, "add room form is not shown as a popup");
  check(!!el.shadowRoot.getElementById("nr-name"), "add popup misses the name field");
  check(!!el.shadowRoot.querySelector("#hcc-zones-wrap .zone") || !!el.shadowRoot.querySelector(".zones"),
    "room list should stay visible behind the popup");

  // Click on the dimmed backdrop closes it; a click inside the form must not.
  const inner = el.shadowRoot.getElementById("nr-name");
  inner.dispatchEvent(new w.Event("click", { bubbles: true }));
  await new Promise((r) => setTimeout(r, 10));
  check(el._addingRoom === true, "click inside the popup closed it (data lost)");
  back1.dispatchEvent(new w.Event("click", { bubbles: true }));
  await new Promise((r) => setTimeout(r, 10));
  check(el._addingRoom === false, "backdrop click did not close the popup");

  // Edit → modal with er-* prefill.
  el._status.systems[0].zones = [
    { name: "Office", heat_control: "smart", trv_climates: ["climate.office_trv"],
      temp_sensor: "sensor.office_temperature", floor: 0 },
  ];
  el._hass = { states: {
    "climate.office_trv": { attributes: { friendly_name: "Office TRV" } },
    "sensor.office_temperature": { attributes: { friendly_name: "Office temp", device_class: "temperature" } },
  } };
  el._render();
  const editBtn = el.shadowRoot.querySelector('[data-zone-action="edit"]');
  editBtn.dispatchEvent(new w.Event("click", { bubbles: true }));
  await new Promise((r) => setTimeout(r, 20));
  check(!!el.shadowRoot.querySelector(".modal-back"), "edit room form is not shown as a popup");
  check(el.shadowRoot.getElementById("er-trv")?.value === "climate.office_trv",
    "edit popup does not prefill the room's TRV");
  // Cancel button inside the popup closes it.
  const cancel = el.shadowRoot.querySelector('[data-zone-action="cancel-edit"]');
  if (cancel) cancel.dispatchEvent(new w.Event("click", { bubbles: true }));
  await new Promise((r) => setTimeout(r, 10));
  check(!el.shadowRoot.querySelector(".modal-back"), "cancel did not close the edit popup");
  el._status.systems[0].zones = saved_zones_for_modal;
}

// ── Gate: the footer shows the running version from HA's loader ──
{
  el._status = { ...(el._status || {}), version: "2.0.0b37", process_uptime_min: 42 };
  el._applyStatus();
  const ver = el.shadowRoot.getElementById("hcc-ver");
  const txt = (ver && ver.textContent || "");
  check(/v2\.0\.0b37/.test(txt), `the footer must show the running version; got "${txt.trim().slice(0, 60)}"`);
  check(/HA up 42 min/.test(txt), "the uptime stays in the footer line");
}

// ── Gate: the HeatAngel tab shows the off-route rooms' actual details ──
{
  el._tab = "heatangel";
  el._status = { ...(el._status || {}),
    systems: [{ ...(el._status?.systems?.[0] || {}),
      zones: [{ name: "Master Bedroom", current_temperature: 22.1,
        target_temperature: 20.0,
        guidance: [{ id: "travel", title: "The TRV's valve travel is restricted",
          detail: "The valve opens at most 40% and only closes to 60%.",
          evidence: { room: "Master Bedroom", opening_limit: 40 },
          auto_ok: true }] }] }] };
  el._render();
  const block = el.shadowRoot.querySelector(".ha-offroute");
  check(!!block, "the off-route rooms must render with their details");
  check(/Master Bedroom/.test(block?.textContent || "") &&
        /restricted/.test(block?.textContent || ""),
    "the room name and the card title must be visible");
  check(/opening_limit/.test(block?.textContent || ""),
    "the evidence values must be visible");
  el._tab = "rooms";
}

if (failures.length) {
  console.error("FAILURES:\n - " + failures.join("\n - "));
  process.exit(1);
}
// ── Gate: edit-room form keeps selected devices (prefill + safe save) ──
{
  const zone = {
    name: "Office", entity_id: "climate.office", heat_control: "smart", floor: 0,
    trv: "climate.office_trv",
    temp_sensor: "sensor.office_sensor_temperature",
    humidity_sensor: "sensor.office_sensor_humidity",
    window_sensors: [], lux_sensor: null, co2_sensor: null,
    trv_position_entity: null, radiator_kw: null,
  };
  const el2 = w.document.createElement("home-climate-panel");
  w.document.body.appendChild(el2);
  el2._hass = { states: {
    "climate.office_trv": { attributes: { friendly_name: "Office TRV" } },
    "sensor.office_sensor_temperature": { attributes: { device_class: "temperature" } },
    "sensor.office_sensor_humidity": { attributes: { device_class: "humidity" } },
  }};
  const html = el2._roomFormHtml(zone);
  const valueOf = (id) => (html.match(new RegExp(`id="${id}"[^>]*value="([^"]*)"`)) || [])[1];
  const ok =
    valueOf("er-trv") === "climate.office_trv" &&
    valueOf("er-sensor") === "sensor.office_sensor_temperature" &&
    valueOf("er-humidity") === "sensor.office_sensor_humidity";
  if (!ok) { console.error("EDIT PREFILL GATE FAILED:", valueOf("er-trv"), valueOf("er-sensor"), valueOf("er-humidity")); process.exit(1); }
  console.log("edit prefill gate: passed (TRV/temp/humidity remain selected)");
}

// ── Gate: double module load must not crash the custom element registry ──
{
  try {
    w.eval(src);
    const el2 = w.document.createElement("home-climate-panel");
    w.document.body.appendChild(el2);
    console.log("define-guard gate: passed (stale element registry-safe)");
  } catch (e) {
    console.error("define-guard GATE FAILED:", e.message);
    process.exit(1);
  }
}

// ── Gate: Self-learning card is visible on Settings with learner data ──
//
{
  el._tab = "settings";
  const sys0 = el._status.systems[0];
  sys0.boiler = sys0.boiler || {};
  const savedLearner = sys0.boiler?.learner;
  const savedDl = JSON.parse(JSON.stringify(sys0.boiler?.datalogger || {}));
  sys0.boiler.learner = {
    trained_at: null,
    rooms: [],
    room_detail: {},
    training: false,
    last_error: null,
  };
  sys0.boiler.datalogger = {
    enabled: true, rows_total: 56146,
    last_row_ts: "2026-10-03T18:48:23+00:00",
    directory: "/config/home_climate_training",
  };
  el._render();
  let cardTxt = "";
  for (const c2 of el.shadowRoot.querySelectorAll(".card")) {
    if (c2.querySelector("h3")?.textContent.includes("Self-learning")) {
      cardTxt = c2.textContent;
      break;
    }
  }
  check(!!cardTxt, "Self-learning card missing on Settings tab");
  check(cardTxt.includes("56,146") || cardTxt.includes("56146"),
    "Self-learning card does not show the logged row count");
  check(cardTxt.includes("not yet"), "Self-learning card missing trained_at 'not yet'");
  sys0.boiler.learner = {
    trained_at: "2026-10-02T10:00:00+00:00",
    rooms: ["Office", "Conservatory"],
    room_detail: { Office: { n: 2400, rmse: 0.21 }, Conservatory: { n: 3100, rmse: 0.18 } },
    training: false, last_error: null,
  };
  el._render();
  cardTxt = "";
  for (const c2 of el.shadowRoot.querySelectorAll(".card")) {
    if (c2.querySelector("h3")?.textContent.includes("Self-learning")) {
      cardTxt = c2.textContent;
      break;
    }
  }
  check(cardTxt.includes("Office") && cardTxt.includes("2,400"),
    "modeled room detail not shown in Self-learning card");
  check(cardTxt.includes("Modeled rooms") === false && cardTxt.includes("Rooms with model"),
    "copies should not carry process wording (old 'Modeled rooms' leaked)");
  check(cardTxt.includes("Self-learning") && !cardTxt.includes("this house only"),
    "card header must be plain 'Self-learning' (no opinion qualifiers)");
  check(cardTxt.includes("Rooms with model: 2"), "modeled room count missing");
  check(!!(function(){
    for (const c3 of el.shadowRoot.querySelectorAll(".card"))
      if (c3.querySelector("h3")?.textContent.includes("Self-learning"))
        return c3.querySelector('[data-action="train-now"]');
    return null;
  })(), "Train now button missing on Self-learning card");
  // Tab hint bar: plain one-liner under the nav for every main tab.
  const hint = el.shadowRoot.getElementById("hcc-tab-hint");
  check(!!hint, "tab hint bar missing");
  const hintChecks = {
    rooms: "Every room at a glance", stats: "What the house burns",
    system: "The board, firmware", settings: "The brain of the system",
  };
  for (const t of Object.keys(hintChecks)) {
    el._tab = t;
    el._render();
    const h2 = el.shadowRoot.getElementById("hcc-tab-hint");
    check(h2 && h2.textContent.includes(hintChecks[t]), "tab hint for " + t + " missing");
  }
  // System tab now carries its own hint line (merged Device + Diagnostics).
  el._tab = "system";
  el._render();
  check(el.shadowRoot.getElementById("hcc-tab-hint") !== null,
    "System tab must show its hint");
  el._tab = "settings";
  delete sys0.boiler.learner;
  if (savedLearner) sys0.boiler.learner = savedLearner;
  sys0.boiler.datalogger = savedDl;
  el._render();
}

// ── Gate: room creation offers Radiator vs Underfloor system choice ──
//
{
  const saved_zones_for_sys = JSON.parse(JSON.stringify(el._status.systems[0].zones));
  el._tab = "rooms";
  el._addingRoom = true;
  el._render();
  await new Promise((r) => setTimeout(r, 10));
  const sysSel = el.shadowRoot.getElementById("nr-system");
  check(!!sysSel, "Add-room popup missing the Heating system selector");
  if (sysSel) {
    check([...sysSel.options].map(o => o.value).join(",") === "radiator,floor",
      "system selector lacks radiator/floor options");
    check(!!el.shadowRoot.getElementById("nr-control"),
      "radiator mode missing heater-control select");
    check(el.shadowRoot.getElementById("nr-floor-block").style.display === "none",
      "floor fields visible by default");
    sysSel.value = "floor";
    sysSel.dispatchEvent(new w.Event("change", { bubbles: true }));
    await new Promise((r) => setTimeout(r, 10));
    check(el.shadowRoot.getElementById("nr-radiator-block").style.display === "none",
      "radiator block still visible in floor mode");
    check(!!el.shadowRoot.getElementById("nr-floor-loop"),
      "floor mode missing the loop entity field");
    check(!!el.shadowRoot.getElementById("nr-floor-pump"),
      "floor mode missing the pump interlock field");
  }
  el._addingRoom = false;
  el._status.systems[0].zones = saved_zones_for_sys;
  el._render();
}

// -- Gate: valve display helpers never render the number entity as a live --
// position. The TRV number is an opening *limit*; only valve-direct rooms
// (HCC-written every tick) may show its percentage as live.
{
  const smart = { heat_control: "smart", valve_pct: 59, valve_state: "closed" };
  const smartOpen = { heat_control: "smart", valve_pct: 100, valve_state: "open" };
  const vRoom = { heat_control: "valve", valve_pct: 62.4, valve_state: "open" };
  const vRoomClosed = { heat_control: "valve", valve_pct: 0, valve_state: "closed" };
  const manual = { heat_control: "manual", valve_pct: 59 };
  const noData = { heat_control: "smart", valve_pct: null, valve_state: null };
  check(el._valveStateText(smart) === "closed", "valve state helper must say closed");
  check(el._valveStateText(smartOpen) === "open", "valve state helper must say open");
  check(el._valveStateText(vRoom) === "open \u00b7 62%", "valve-direct rooms keep the live %");
  check(el._valveStateText(manual) === null, "manual rooms have no valve state");
  check(el._valveStateText(noData) === null, "rooms without TRV data have no valve state");
  check(el._valveCapText(smart) === "cap 59%", "smart-room limit must read as a cap");
  check(el._valveCapText(smartOpen) === "open", "uncapped smart room shows live state, not 100%");
  check(el._valveCapText(vRoom) === "62%", "valve-direct room shows the live opening");
  check(el._valveCapText(vRoomClosed) === "0%", "valve-direct room may show 0%");
  check(el._valveCapText(manual) === "\u2014", "manual room shows no valve");
  check(el._valveCapText(noData) === "\u2014", "missing data shows an em dash, never a bare %");
}

// -- Gate: per-room schedule (card chip + editor modal + save validation) --
{
  const zones = el._status.systems[0].zones;
  el._status.systems[0].zones = [
    { name: "Office", heat_control: "smart", trv: "climate.office_trv",
      hvac_mode: "heat", current_temperature: 21.2, target_temperature: 21.0,
      effective_setpoint: 21.0, demand_level: 0.2, schedule: [] },
  ];
  el._tab = "rooms";
  el._render();
  await new Promise((r) => setTimeout(r, 10));
  const btn = el.shadowRoot.querySelector('[data-zone-action="schedule"]');
  check(btn !== null, "room card missing the schedule button");
  // the schedule affordance lives in the temperature cluster (SET slot,
  // approved 2026-12-03); the rail stack must not duplicate it
  check(btn && btn.textContent.includes("Schedule"),
    "schedule button must be the cluster button in the SET slot");
  const zoneCard = btn.closest(".card.zone");
  // schedule sits in the card footer actions (F glasshouse card)
  check(zoneCard && btn.closest(".zc2-foot .acts") !== null,
    "the schedule button must sit in the card footer actions");
  check(zoneCard && !zoneCard.querySelector(".sched-chip"),
    "the old mode-row schedule chip must be gone");
  check(!zoneCard.querySelector(".zc-stack [data-zone-action=\"schedule\"]"),
    "the rail must not carry a second schedule button");
  // open the editor
  btn.dispatchEvent(new w.Event("click", { bubbles: true }));
  await new Promise((r) => setTimeout(r, 10));
  check(el.shadowRoot.textContent.includes("Schedule — Office"), "schedule modal title missing");
  check(el.shadowRoot.querySelector('[data-zone-action="sched-add"]') !== null, "schedule modal missing Add window");
  check(el.shadowRoot.querySelector('[data-zone-action="sched-save"]') !== null, "schedule modal missing Save");
  // add a window and try to save with the temp input emptied → error, modal stays
  el.shadowRoot.querySelector('[data-zone-action="sched-add"]')
    .dispatchEvent(new w.Event("click", { bubbles: true }));
  await new Promise((r) => setTimeout(r, 10));
  const tempIn = el.shadowRoot.querySelector('[id^="sched-temp-"]');
  check(tempIn !== null, "schedule window row missing the temp input");
  tempIn.value = "45";
  el.shadowRoot.querySelector('[data-zone-action="sched-save"]')
    .dispatchEvent(new w.Event("click", { bubbles: true }));
  await new Promise((r) => setTimeout(r, 10));
  check(el.shadowRoot.textContent.includes("between 5 and 30"),
    "out-of-range temp must be rejected client-side with a visible message");
  // cancel closes
  el.shadowRoot.querySelector('[data-zone-action="sched-cancel"]')
    .dispatchEvent(new w.Event("click", { bubbles: true }));
  await new Promise((r) => setTimeout(r, 10));
  check(el._schedulingZone === null, "cancel did not close the schedule editor");
  // card with an active window shows the scheduled temp on the chip
  el._status.systems[0].zones = [
    { name: "Office", heat_control: "smart", trv: "climate.office_trv",
      hvac_mode: "heat", current_temperature: 21.2, target_temperature: 20.0,
      effective_setpoint: 21.5, demand_level: 0.2,
      schedule: [{ days: [0], start: "07:00", end: "22:00", temp: 21.5 }] },
  ];
  el._render();
  await new Promise((r) => setTimeout(r, 10));
  const chip = el.shadowRoot.querySelector('[data-zone-action="schedule"]');
  check(chip && (chip.getAttribute("title") || "").includes("21.5"),
    "active schedule must surface the window temp in the chip tooltip");
  el._status.systems[0].zones = zones;
  el._render();
}

// ── Gate: the reconnecting card must heal itself when the link returns ──
//
// The live incident: the panel loaded during an HA restart window — the
// first get_status failed, the body rendered the "Reconnecting…" card and
// `_loading` was already consumed. When the link came back every refresh
// SUCCEEDED — `_applyStatus()` updated the header pill ("Boiler
// connected") but the rooms container #hcc-zones-wrap does not exist in
// the reconnecting DOM, so the rooms update was skipped silently. The
// body showed "Reconnecting…" forever while data flowed (the exact
// contradictory screenshot). A successful refresh must rebuild the body.
{
  el._tab = "rooms";
  el._status = null;
  el._error = null;
  el._connLostSince = null;
  el._loading = true;
  el._hass = { states: {} };
  const realWs = el._ws.bind(el);
  // first load during an HA blip: get_status fails with a conn-lost error
  el._ws = async (msg) => {
    if (msg && msg.type === "home_climate_control/get_status")
      throw { error: { code: 3, message: "Connection lost" } };
    return {};
  };
  await el._refresh();
  const reconn = [...el.shadowRoot.querySelectorAll(".onb-hero")]
    .find((n) => /Reconnecting/i.test(n.textContent || ""));
  check(!!reconn, "a failed first load must show the reconnecting card");
  // the link is back — the poll refreshes with real data, no user action
  const payload = {
    version: "2.0.0",
    systems: [{
      entry_id: "a",
      boiler: { boiler_connected: true },
      zones: [{ name: "Office", heat_control: "manual" }],
    }],
    devices: [],
  };
  el._ws = async (msg) => {
    if (msg && msg.type === "home_climate_control/get_status") return payload;
    return {};
  };
  await el._refresh();
  const zonesWrap = el.shadowRoot.getElementById("hcc-zones-wrap");
  check(!!zonesWrap && /Office/.test(zonesWrap.innerHTML || ""),
    "the rooms must render BY THEMSELVES once the link is back (live reconnect-stuck incident)");
  const stillStuck = [...el.shadowRoot.querySelectorAll(".onb-hero")]
    .some((n) => /Reconnecting/i.test(n.textContent || ""));
  check(!stillStuck, "the reconnecting card must be gone after recovery");
  el._ws = realWs;
  el._loading = false;
}

// ── Gate: when the app itself answers with a real error, the body must
// say so — never the "it returns by itself" promise ──
{
  const realWs2 = el._ws.bind(el);
  el._status = null;
  el._error = null;
  el._loading = true;
  el._ws = async () => { throw { error: { code: "unknown_command", message: "unknown command home_climate_control/get_status" } }; };
  await el._refresh();
  const honest = [...el.shadowRoot.querySelectorAll(".onb-hero")]
    .find((n) => /unknown command/i.test(n.textContent || ""));
  check(!!honest, "a real app error must be shown verbatim, not as 'Reconnecting…'");
  const fakePromise = [...el.shadowRoot.querySelectorAll(".onb-hero")]
    .filter((n) => /returns by itself/i.test(n.textContent || ""));
  check(fakePromise.length === 0, "a real app error must never promise 'it returns by itself'");
  el._ws = async (msg) => {
    if (msg && msg.type === "home_climate_control/get_status")
      return { version: "2.0.0", systems: [{ entry_id: "a", boiler: {}, zones: [] }], devices: [] };
    return {};
  };
  await el._refresh();
  check(!!el.shadowRoot.getElementById("hcc-zones-wrap"),
    "the body must rebuild on the next successful refresh even after a hard error");
  el._ws = realWs2;
  el._loading = false;
}


// ── Gate: the forecast hour labels must never jam on a phone-wide card ──
//
// The live screenshot: 12 hour stamps rendered back-to-back as
// "01:0003:0005:0007:0009:0011:00" — one label per 2 h was still far too
// dense for the narrow column. 24 hourly points must keep ≤ 7 labels.
{
  const hourly = [];
  for (let i = 0; i < 24; i++) {
    hourly.push({ t: 4 + Math.round(4 * Math.sin(i / 3)), dt: new Date(2026, 0, 1, i).toISOString() });
  }
  const html = el._forecastChartHtml({ hourly });
  const m = html.match(/<div class="fhours">([\s\S]*?)<\/div>/);
  const count = m ? (m[1].match(/<span>/g) || []).length : -1;
  check(count >= 2 && count <= 7,
    `24-hour forecast must keep 2–7 hour labels, got ${count}`);
}

if (failures.length) {
  console.error("FAILURES:\n - " + failures.join("\n - "));
  process.exit(1);
}
console.log("panel DOM gates: all passed");
process.exit(0);
