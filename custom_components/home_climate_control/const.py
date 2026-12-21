"""Constants for Home Climate Control."""

DOMAIN = "home_climate_control"
MANUFACTURER = "Home Climate Control"
NAME = "Home Climate Control"
# Fallback only — the live value is resolved from HA's integration
# loader (the manifest HA itself loaded) during setup and pushed into
# websocket_api. A hardcoded copy here reported "b0" forever while the
# Marketplace-installed code was newer (the live-app incident).

# Fallback only — setup resolves the real version from HA's loader.
INTEGRATION_VERSION = "0.0.0"

# Sidebar app (custom panel)
PANEL_URL_PATH = "home-climate"
PANEL_TITLE = "Home Climate"
PANEL_ICON = "mdi:home-thermometer"
PANEL_WEBCOMPONENT = "home-climate-panel"
PANEL_STATIC_URL = f"/{DOMAIN}_static"
PANEL_JS = "home-climate-panel.js"

# --- Boiler limits -----------------------------------------------------------
DEFAULT_MIN_FLOW_TEMP = 25.0
DEFAULT_MAX_FLOW_TEMP = 75.0
MIN_FLOW_TEMP_LIMIT = 10.0
MAX_FLOW_TEMP_LIMIT = 90.0

# --- Heating curve -----------------------------------------------------------
# Precision-curve style: flow = room_setpoint + coeff * (setpoint - outdoor)
# scaled against design outdoor temperature.
DEFAULT_CURVE_COEFF = 1.2
CURVE_COEFF_MIN = 0.1
CURVE_COEFF_MAX = 3.0
DESIGN_OUTDOOR_TEMP = -10.0  # design condition for the building (radiators)

# Underfloor systems run lower flows and react slower.
UNDERFLOOR_MAX_FLOW_DEFAULT = 50.0

# The board firmware that accepts the TSet retest clear (the two
# places that name it must not drift — re-audit 2026-12-21).
RETEST_MIN_VERSION = "1.5.33"
UNDERFLOOR_SAMPLE_TIME_SCALE = 3.0

# --- PID ---------------------------------------------------------------------
PID_KP = 12.0  # °C flow per °C room error, scaled by curve coeff at runtime
PID_KI = 0.15
PID_KD = 0.0
PID_INTEGRAL_CLAMP = 15.0  # max °C contribution from I term
PID_SAMPLE_SECONDS = 60.0

# --- Low-load duty cycling ---------------------------------------------------
# When required modulation < boiler min modulation we cycle instead of letting
# the boiler short-cycle on its own thermostat logic.
DEFAULT_BOILER_MIN_MODULATION = 20.0  # percent, user-tunable
DUTY_CYCLE_MIN_ON_SECONDS = 600.0
DUTY_CYCLE_MIN_OFF_SECONDS = 600.0

# --- Zones -------------------------------------------------------------------
PRESET_NONE = "none"
PRESET_AWAY = "away"
PRESET_ECO = "eco"
PRESET_COMFORT = "comfort"
PRESET_BOOST = "boost"
ZONE_PRESETS = [PRESET_NONE, PRESET_AWAY, PRESET_ECO, PRESET_COMFORT, PRESET_BOOST]

# Preset temperatures (ABSOLUTE °C — an active preset sets the room target
# to this value directly, it is not relative to the room's own target).
# Stored under options key CONF_PRESET_TEMPS; DEFAULT_PRESET_TEMPS apply for
# keys the user has not overridden.
CONF_PRESET_TEMPS = "preset_temps"

# Panel curve chart: operating points kept in RAM (24 h @ 5-min sampling).
CURVE_RING_POINTS = 288

# Optionally let HCC write the TRV max-opening cap (number entity)
# when a room stays oversupplied (2 h verdict). Off by default.
CONF_BALANCE_AUTOCAP = "balance_autocap"
# Route monitor (per-room trajectory watch): guidance cards when a room
# leaves its expected route, and the auto-apply feature flag for the
# fixes the monitor marks safe to automate (bounded, reversible). The
# feature flag is additionally gated by the auto_master master gate,
# exactly like balance_autocap.
CONF_ROUTE_GUIDE = "route_guide"
CONF_ROUTE_AUTOAPPLY = "route_autoapply"
# HeatAngel (the AI layer) authority model: the master switch, the
# boiler capability, and the per-room exclusions. Rooms/boiler actions
# are capability-gated; nothing writes unless the user turned it on
# AND (for writers) the auto_master master gate is on.
CONF_AI_ENABLED = "ai_enabled"
CONF_AI_BOILER = "ai_boiler"
CONF_AI_ROOM_EXCLUSIONS = "ai_room_exclusions"
BALANCE_AUTOCAP_MIN_PCT = 15   # never cap a valve below this
BALANCE_AUTOCAP_INTERVAL_S = 3600  # at most one adjustment per hour
BALANCE_CAP_RELEASE_BELOW_PCT = 96  # a number entity below this holds an active cap
BALANCE_CAP_RELEASE_BELOW_SHARE = 0.5  # mostly below target across the window
CAP_GAP_WARN_C = 5.0  # wire want exceeds learned ceiling by this (°C)…
CAP_GAP_WARN_TICKS = 30  # …for this many consecutive CH ticks (~30 min) → alarm
CAP_GAP_CLEAR_C = 2.0  # hysteresis: gap below this resets and dismisses
CONF_GAS_METER_SENSOR = "gas_meter_sensor"

# Master gate for automatic actuation ("Auto-Optimize"): when OFF, every
# auto-writer feature (e.g. balance auto-cap) stays suggestion-only and the
# Settings-page analysis still shows what it *would* change. Learning-only
# features (setback learning, curve autotune input) are analysis and stay
# available regardless. Default OFF — nothing is written automatically
# until the user opted into both the master gate and the feature.
CONF_AUTO_OPTIMIZE = "auto_master"
# Guardrail: skip automatic writes when the system is not healthy —
# the backend link is down, OpenTherm lost, or the HCS failsafe entity
# reports HOLD/ON. What is "healthy" lives here so tests can drive it.
FAILSAFE_BLOCK_STATES = ("ON", "HOLD")

# Auto-flow-cap (condensing trim): reduce the central max flow setpoint
# when the boiler's return water is persistently hot despite condensing
# pull-down — the physical signature of "system max temp is too high for
# the building". Write behind auto_master + per-feature flag; RAM-only
# (a reload restores the configured max; HA log shows every move).
CONF_AUTO_FLOWCAP = "auto_flowcap"
FLOWCAP_WINDOW_SAMPLES = 90       # 90 ticks ≈ 90 min of burner data
FLOWCAP_SHARE = 0.85              # ≥85% of window must be hot + low deficit
FLOWCAP_STEP_C = 2.0              # trim size per approved move
FLOWCAP_FLOOR_MARGIN_C = 10.0     # never trim below min_flow + this
FLOWCAP_INTERVAL_S = 3 * 3600     # cooldown between moves
DEFAULT_PRESET_TEMPS = {
    PRESET_COMFORT: 21.0,
    PRESET_ECO: 19.0,
    PRESET_AWAY: 16.0,
    PRESET_BOOST: 23.0,
}

DEFAULT_MIN_ROOM_TEMP = 5.0
DEFAULT_MAX_ROOM_TEMP = 30.0
DEFAULT_TARGET_STEP = 0.5
DEFAULT_ZONE_SETPOINT = 20.0

# --- Window detection --------------------------------------------------------
WINDOW_OPEN_PAUSE_MINUTES = 30

# --- Outdoor temperature staleness ------------------------------------------
OUTDOOR_STALE_AFTER_SECONDS = 1800
# Curve fallback when NO outdoor source is available (dead boiler + no HA
# sensor): a mild estimate instead of design-outdoor (-10 °C → full load).
NO_OUTDOOR_FALLBACK_C = 0.0
# UK heating-degree-day base (matches the meter-side billing convention).
DEGREE_DAY_BASE_C = 15.5

# --- Control loop ------------------------------------------------------------
CONTROL_LOOP_SECONDS = 60

# --- Backend selection -------------------------------------------------------
CONF_BACKEND = "backend"
DEMO_TRV_MODELS = ["TRVZB", "TS0601_thermostat"]
BACKEND_HCS = "hcs"
BACKEND_DEMO = "demo"
BACKENDS = [BACKEND_DEMO, BACKEND_HCS]

# --- MQTT (Home Climate System device) ---------------------------------------
CONF_NODE_ID = "node_id"
DEMO_UNIQUE_ID = "hcc_demo"
DEMO_DEFAULT_OUTDOOR = 5.0
DEMO_DEFAULT_ROOMS = (
    ("Living Room", 18.5, 21.0),
    ("Bedroom", 17.0, 19.0),
)
CONF_OUTDOOR_SENSOR = "outdoor_sensor"
CONF_WEATHER_ENTITY = "forecast_weather_entity"
CONF_WIND_ENABLED = "wind_compensation"
CONF_WIND_ENTITY = "wind_entity"
CONF_WIND_MAX_DELTA = "wind_max_delta"
DEFAULT_WIND_MAX_DELTA = 3.0
CONF_SCHEDULE_ENTITY = "schedule_entity"
CONF_SCHEDULE_ON_PRESET = "schedule_on_preset"
CONF_SCHEDULE_OFF_PRESET = "schedule_off_preset"
CONF_OCCUPANCY_ENABLED = "occupancy_enabled"
CONF_OCCUPANCY_TRACKERS = "occupancy_trackers"
CONF_OCCUPANCY_AWAY_PRESET = "occupancy_away_preset"
CONF_OCCUPANCY_HOME_PRESET = "occupancy_home_preset"

# Rooms (stored under options key "zones" for backward compatibility).
# A room is: one TRV climate + optional external temperature sensor.
# If no external sensor is set, the TRV's current_temperature is used.
# The HCS ESP module is the boiler gateway only — never a room member.
CONF_ZONES = "zones"  # options key (legacy name; UI says "Rooms")
CONF_ZONE_NAME = "name"
CONF_ZONE_TEMP_SENSOR = "temp_sensor"  # optional external wall sensor
CONF_ZONE_HUMIDITY_SENSOR = "humidity_sensor"  # optional RH % (sensor.*)
CONF_ZONE_WINDOW_SENSORS = "window_sensors"
CONF_ZONE_TRV_CLIMATES = "trv_climates"  # one or more climate entities (TRV)
CONF_ZONE_FLOOR = "floor"  # int: 0 = ground floor, 1 = first floor, ...
CONF_ZONE_HEAT_CONTROL = "heat_control"  # smart | valve | manual
HEAT_CONTROL_SMART = "smart"    # addressable TRV: HCC commands it
HEAT_CONTROL_VALVE = "valve"    # direct valve actuator: HCC drives the opening degree
HEAT_CONTROL_FLOOR = "floor"    # underfloor heating: loop entity + optional mixer
HEAT_CONTROL_MANUAL = "manual"  # hand-turned valve: HCC observes only

# Valve-direct drive tuning (per-room writes to a number.* valve entity)
VALVE_MIN_PCT = 15.0            # smallest useful opening (motor + valve dead band)
VALVE_HYST_PCT = 3.0            # re-write only when the target moves ≥ this
VALVE_WRITE_INTERVAL_S = 600.0  # ≥ this between writes on the same motor

# TRVZB motor-calibration health (valve-direct). Fine closing steps make
# the valve motor lose its step count — the position "closed" then isn't
# physically shut (rooms pinned above target for days, gas burning).
# Three defences: a minimum step size, the open-kick (briefly command
# more open, then the target — the motor re-engages), and a drift counter
# that pulls the full-travel recalibration sweep in early.
VALVE_KICK_MAX_DELTA_PCT = 15.0   # closing steps ≤ this get the open-kick
VALVE_KICK_OPEN_PCT = 10.0        # the kick: how far past the last pos
VALVE_KICK_DWELL_S = 4.0          # how long the kick holds before closing
VALVE_DRIFT_RECAL_PCT = 400.0     # cumulative fine closing → recalibrate

# TRVZB setpoint drive (valve-direct). The two degree entities are the
# valve's travel ENDPOINTS (official Sonoff doc: closing 100 = "fully
# closed when it is closed"), never a live position — so the drive maps
# the commanded position onto a setpoint OFFSET from the TRV's local
# temperature and lets the TRV's own loop position the valve. The
# endpoints stay at the factory 100/100 (the travel guard maintains
# them); HCC never writes the degrees per-cycle.
TRV_DRIVE_MIN_OFFSET = -2.0       # val 0 → below its sensor → the loop SHUTS
TRV_DRIVE_MAX_OFFSET = 4.0        # val 100 → above its sensor → opens wide

# The remote-temperature drive (TRVZB): with the room temperature fed
# into the TRV's external input, its own loop controls against the ROOM
# — the setpoint is the room's target, with a light positive pull at
# high demand (never the warm local sensor, which cannot invert it).
TRV_EXT_PULL_MAX = 1.0            # val 100 → dial + 1 °C at most
VALVE_PIN_INTERVAL_S = 1800.0   # how often to re-assert the TRV pin (mode/SP)
VALVE_OPEN_DEMAND = 0.03        # demand fraction that justifies opening
VALVE_CLOSE_DEMAND = 0.01       # demand fraction below which the valve shuts
CONF_ZONE_IS_UNDERFLOOR = "underfloor"

# Per-room optional extras
CONF_ZONE_LUX_SENSOR = "lux_sensor"          # solar gain (sensor.*)
CONF_ZONE_CO2_SENSOR = "co2_sensor"           # air quality (sensor.*)
CONF_ZONE_RADIATOR_KW = "radiator_kw"         # nominal kW @ ΔT50
CONF_ZONE_TRV_POSITION = "trv_position_entity"  # valve 0-100 (sensor./number.*)
CONF_ZONE_FLOOR_LOOP = "floor_loop_entity"      # loop/actuator (switch.*/number.*)
CONF_ZONE_FLOOR_MIXER = "floor_mixer_entity"    # mixing valve (number. 0-100)
CONF_ZONE_FLOOR_SURF = "floor_surface_sensor"   # slab/surface temp sensor
CONF_ZONE_FLOOR_FLOW = "floor_flow_sensor"      # loop flow temp sensor
CONF_ZONE_FLOOR_PUMP = "floor_pump_entity"      # pump/group (switch./number.)
CONF_ZONE_FLOOR_SURF_MAX = "floor_surface_max"

# Telemetry subjects on the native hcs/<node> bus (informational only):
# (docs/api/MQTT.md "OpenTherm Numeric Values" + status flags).
# Command subjects under <prefix>/set/<node-id>/<command> (MQTTstuff.ino setcmds).

