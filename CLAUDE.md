# CLAUDE.md

Home Assistant custom integration scraping ARRIS Touchstone cable modems (CM820S), published at
https://github.com/Majklzbastlirny/ha-arris-modem (installable via HACS custom repository).
All integration code lives in `custom_components/arris_modem/`; there is no build step and no
external dependencies (stdlib `html.parser` only — keep it that way). `Sample data/`, `.claude/`
and `*.har` are gitignored; the HAR/CSV samples contain MAC addresses and the modem serial.

## Architecture

One `DataUpdateCoordinator` poll (default 60 s) drives everything; entities are thin views over
a single immutable `ArrisData` snapshot.

- `coordinator.py` — everything stateful. Fetches `status_cgi` + `event_cgi` in parallel each
  poll via HA's shared aiohttp session, plus `vers_cgi` every 6 h (cached; failure non-fatal).
  Takes `config_entry` explicitly and passes it to `DataUpdateCoordinator` (HA flags ContextVar
  auto-detection via `frame.report_usage`, breaks_in_ha_version 2026.8).
  Contains the tolerant HTML parser, all parsing helpers (`parse_uptime_seconds`,
  `_parse_versions`, `classify_event`, `clean_event_desc`), event dedup with startup priming,
  per-second rate computation, rolling 15-min event windows, channel-map change detection,
  reboot detection (uptime drop >120 s), and the shared `build_device_info()` (feeds model /
  SW / HW / serial from `vers_cgi` into the device registry).
- `sensor.py` — `ArrisEntityManager` adds fixed sensors at setup and creates per-channel
  sensors dynamically when new channel labels appear (never removes them; absent channels go
  `unknown`). Fixed set includes: summary/uptime, "Last boot" (timestamp from uptime, 5-min
  hysteresis to avoid jitter), "Firmware version", "Last event" (cleaned log text, 255-char
  cap), event counters (new / rolling 15 min / restored totals via `RestoreEntity`), channel
  counts, fetch/parse timing, DS/US min-max-avg aggregates, rate sums (return `None`, not 0,
  when rates unavailable), US capacity estimates.
- `binary_sensor.py` — Link degraded/critical with streak logic (condition must hold
  ~3 min = `WINDOW_DEGRADED_MINUTES`), plus Ranging issues and Channel map changed. Thresholds
  come from `entry.options` with defaults in `const.py`.
- `event.py` — one `EventEntity`; fires once per new log entry (types `T3`, `T4`,
  `ToD_NoResponse`, `RangingRetriesExhausted`, `other`) plus `ModemReboot` on uptime drop.
  Writes state after each trigger so multiple events in one poll all reach the Logbook.
- `diagnostics.py` — config-entry diagnostics; `_scrub()` masks MAC addresses and serial
  numbers. Keep it that way — dumps get attached to public GitHub issues.
- `config_flow.py` — setup (host/interval/timeout/rates) + options flow that also exposes all
  six alarm thresholds. Options changes trigger an automatic entry reload
  (`_async_update_listener` in `__init__.py`), so everything applies without an HA restart.
- `strings.json` / `translations/en.json` — keep both in sync (en.json is a copy).

## Invariants — do not break

- **Never lower the 30 s scan-interval floor in `coordinator.py`.** Polling these modems too
  often (e.g. every 5 s) doesn't just slow them — it **crashes them until power-cycled**; owner
  confirmed on two separate CM820S units (his 2022 scraper polled at 5 s and crashed the modem
  frequently, including an ISP-supplied replacement). Device-safety guard, not a tunable.
- **Never change existing `unique_id` formats or entity names.** Users (including the owner)
  have >1 month of recorded history keyed on them.
- **Event priming**: the first successful poll marks all existing log entries as seen and
  reports 0 new events (`_events_primed`). Without it, every HA restart floods T3/T4 counters
  and falsely trips Link degraded for ~15 min (confirmed in the owner's real history data).
  Don't "simplify" it away. Priming only completes when the log is non-empty, and re-runs
  after a detected reboot (dedup history cleared) because the free-running 1970 clock makes
  post-reboot timestamps repeat pre-reboot ones.
- **Event identity is (fingerprint, occurrence index within the poll)** — modem timestamps have
  1-minute resolution and descriptions repeat verbatim, so bare fingerprints collide for
  same-minute duplicates and would silently drop events. Keep the occurrence tagging in
  `_async_update_data`.
- **Entity `_handle_coordinator_update` overrides must check
  `coordinator.last_update_success`** before processing data — a refresh that fails after a
  success still notifies listeners once, with the previous poll's stale data in
  `coordinator.data`. Without the guard, logbook events re-fire, restore-totals double-count
  and alarm streaks advance on stale data (once per outage onset).
- **Monotonic time** (`time.monotonic()`) for rate deltas and rolling windows — the modem's
  clock is stuck in 1970 (ISP stopped answering ToD; it worked years ago) and wall clock can
  jump (NTP/DST).
- **Counter deltas < 0 are dropped** (FEC/octet counters reset on channel re-lock without a
  reboot — observed in real data). Don't turn them into rate spikes.
- The modem's HTML is malformed (unclosed `<tr>`); the parser's implicit-close logic in
  `_ArrisHTMLParser._close_implicit_table_tags` exists specifically for that. DS/US tables have
  an **empty first header cell** — the channel label is under key `""`.
- Minimum supported HA is **2024.11** (`hacs.json`): the options flow relies on the base class
  providing `config_entry` (manual assignment is an error since HA 2025.12).

## Testing without Home Assistant

Real Home Assistant is importable on the Windows Python. Two environments exist (both
 gitignored under `.claude/`): the user site-packages install (2026.2.3) and a full
**2026.12.2** tree extracted at `.claude/ha2026122/` (owner's production version; run tests
with `PYTHONPATH=.claude/ha2026122 python .claude/test_arris.py new|old`). Note: pip's
*install* phase hangs on this machine (slow I/O) — install HA versions by
`pip download` + manual `zipfile.extractall` instead. HA >= 2026.3 needs Python >= 3.14.2;
`pip download --ignore-requires-python` works around that for pure-cp314 wheels. `.claude/test_arris.py` (gitignored) runs the integration
against the **real** HA classes: `python .claude/test_arris.py new|old` feeds saved live samples
from `.claude/test_samples/` through `_async_update_data` (priming, dedup, reboot re-prime,
rates) and exercises the entity `_handle_coordinator_update` guards directly; `old` runs the
HEAD version extracted to `.claude/old_version/` for before/after comparison. When HA is not
importable, the older pattern also works: stub the `homeassistant.*` modules in `sys.modules`
(including `helpers.aiohttp_client`, `helpers.device_registry`, `config_entries`), `exec`
`coordinator.py` with `from .const import` rewritten to `from const import`, then feed saved
HTML through `_async_update_data` with a monkeypatched `_fetch_text`. Real page samples can be
fetched live from the modem at `http://192.168.100.1/cgi-bin/{status_cgi,event_cgi,vers_cgi}`
(owner's LAN; ~1 s response — and remember the crash warning: don't hammer it).
`python -m py_compile` every touched file at minimum; validate `strings.json`/`en.json` as JSON
after edits.

`Sample data/` (gitignored) holds a HAR and a month of exported HA history CSV — useful for
validating behavior changes against reality (that CSV is how the restart-flood bug was proven).

## Modem facts (CM820S, FW 9.1.103S5M)

- 8 downstream / 4 upstream channels; event log holds only ~20 entries (storms overflow
  silently, so event counters are a lower bound)
- Uptime format `43 d:  6 h: 22  m` (1-minute resolution); reboot detection = uptime drop
  >120 s between polls
- Fetch latency: median ~1 s, occasionally >5 s — default timeout is 10 s for a reason
- `vers_cgi` packs versions into one `<br>`-separated "System" blob:
  `HW_REV: … VENDOR: … BOOTR: … SW_REV: … MODEL: …`, parsed by `_RE_VERS_TOKENS`
- Event descriptions end in a constant `;CM-MAC=…;CMTS-MAC=…;CM-QOS=…;CM-VER=…;` tail —
  `clean_event_desc()` strips it for display

## Releasing

Bump `version` in `manifest.json` (currently 0.4.0) and push to `main`; HACS custom-repo users
update from the default branch. No LICENSE file has been added yet (owner's decision pending).
