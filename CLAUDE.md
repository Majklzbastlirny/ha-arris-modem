# CLAUDE.md

Home Assistant custom integration scraping ARRIS Touchstone cable modems (CM820S). All integration code lives in `custom_components/arris_modem/`; there is no build step and no external dependencies (stdlib `html.parser` only — keep it that way).

## Architecture

- `coordinator.py` — everything stateful: a `DataUpdateCoordinator` that fetches `status_cgi` + `event_cgi` in parallel each poll (plus `vers_cgi` every 6 h, cached), parses them with a custom tolerant HTML parser, and produces one immutable `ArrisData` snapshot. All parsing helpers and the shared `build_device_info()` live here.
- `sensor.py` — an `ArrisEntityManager` adds fixed sensors at setup and creates per-channel sensors dynamically when new channel labels appear (never removes them; absent channels go `unknown`).
- `binary_sensor.py` — Link degraded/critical with streak logic (condition must hold ~3 min). Thresholds come from `entry.options` with defaults in `const.py`.
- `event.py` — one `EventEntity` fired per new log entry + `ModemReboot` on uptime drop.
- `diagnostics.py` — scrubs MACs and serial numbers; keep it that way, dumps get attached to GitHub issues.

## Invariants — do not break

- **Never lower the 30 s scan-interval floor in `coordinator.py`.** Polling these modems too often (e.g. every 5 s) crashes them until power-cycled — owner confirmed on two separate CM820S units. This is a device-safety guard, not a tunable.
- **Never change existing `unique_id` formats or entity names.** Users (including the owner) have >1 month of recorded history keyed on them.
- **Event priming**: the first successful poll marks all existing log entries as seen and reports 0 new events (`_events_primed`). Without it, every HA restart floods T3/T4 counters and falsely trips Link degraded (confirmed with real history data). Don't "simplify" it away.
- **Monotonic time** (`time.monotonic()`) for rate deltas and rolling windows — the modem's own clock is broken (stuck in 1970, ToD never syncs) and wall clock can jump.
- **Counter deltas < 0 are dropped** (FEC counters reset on channel re-lock without a reboot — observed in real data).
- The modem's HTML is malformed (unclosed `<tr>`); the custom parser's implicit-close logic in `_ArrisHTMLParser._close_implicit_table_tags` exists specifically for that. DS/US tables have an **empty first header cell** — the channel label is under key `""`.

## Testing without Home Assistant

There is no HA installed here. Pattern used so far: stub the `homeassistant.*` modules in `sys.modules`, `exec` `coordinator.py` with `from .const import` rewritten to `from const import`, then feed saved HTML through `_async_update_data` with a monkeypatched `_fetch_text`. Real page samples can be fetched live from the modem at `http://192.168.100.1/cgi-bin/{status_cgi,event_cgi,vers_cgi}` (owner's LAN; ~1 s response). `python -m py_compile` every touched file at minimum.

`Sample data/` (gitignored) holds a HAR and a month of exported HA history CSV — useful for validating behavior changes against reality.

## Modem facts (CM820S, FW 9.1.103S5M)

- 8 downstream / 4 upstream channels; event log holds only ~20 entries (storms overflow silently)
- Uptime format `43 d:  6 h: 22  m` (1-minute resolution); reboot detection = uptime drop >120 s between polls
- Fetch latency: median ~1 s, occasionally >5 s — default timeout is 10 s for a reason
- `vers_cgi` packs versions into one `<br>`-separated "System" blob: `HW_REV: … VENDOR: … BOOTR: … SW_REV: … MODEL: …`
