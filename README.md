# Arris DOCSIS Modem — Home Assistant integration

Local-polling Home Assistant integration for older **ARRIS Touchstone cable modems** (developed and tested on a **CM820S**, EuroDOCSIS 3.0). It scrapes the modem's built-in status pages — no credentials needed, works even while the modem's own clock is broken (a CM820 classic):

- `/cgi-bin/status_cgi` — RF parameters (per-channel power/SNR/FEC counters), uptime, CM status
- `/cgi-bin/event_cgi` — DOCSIS event log (T3/T4 timeouts, ToD failures, …)
- `/cgi-bin/vers_cgi` — model, firmware, hardware revision, serial (refreshed every 6 h)

The HTML these modems produce is genuinely malformed (unclosed `<tr>` tags), so the integration ships its own tolerant parser — no BeautifulSoup or other dependencies.

> Predecessor: [Arris_CM820S-Webscraper](https://github.com/Majklzbastlirny/Arris_CM820S-Webscraper) (2022) — a standalone scraper. This is a full rewrite as a native HA integration with config flow, DataUpdateCoordinator, per-channel entities and link-health logic.

## Features

**Per-channel sensors** (8 downstream + 4 upstream on a CM820S, auto-discovered):
- Downstream: Power (dBmV), SNR (dB), Frequency, Octets / Correcteds / Uncorrectables counters **and per-second rates** computed from counter deltas (counter resets handled)
- Upstream: Power (dBmV), Frequency, per-channel capacity estimate (symbol rate × modulation)

**Link-health summary sensors**: DS SNR min/avg, DS power min/max, US power max/avg, DS uncorrectables/correcteds/octets rate sums.

**Event log handling**:
- `event.…_docsis_event` — fires once per new modem log entry (each shows in the Logbook), typed `T3` / `T4` / `ToD_NoResponse` / `RangingRetriesExhausted` / `other`, plus `ModemReboot` when an uptime drop is detected
- "Last event" sensor with the log message as plain text
- New/rolling-15-min/total counters per event type (totals survive HA restarts)
- Startup is *primed*: entries already in the log when HA starts are not counted as new (no false alarms after a restart). Priming re-runs after a detected modem reboot — the clock free-runs from a 1970 epoch, so post-reboot timestamps can repeat pre-reboot ones. Events sharing a 1-minute timestamp are deduplicated per occurrence, so same-minute duplicates each count exactly once

**Binary sensors**:
- **Link degraded** / **Link critical** — sustained-condition alarms combining SNR, upstream TX power, uncorrectables rate and T3/T4 activity. All six thresholds are **configurable in the options dialog** and apply without an HA restart.
- Ranging issues, Channel map changed

**Diagnostics**: uptime, last boot timestamp, firmware version sensor, CM status, fetch/parse timing sensors, and full **Download diagnostics** support (MAC addresses and serial number scrubbed automatically — safe to attach to GitHub issues).

## Installation

### HACS (custom repository)
1. HACS → Integrations → ⋮ → *Custom repositories*
2. Add this repository URL, category **Integration**
3. Install *Arris DOCSIS Modem*, restart HA

### Manual
Copy `custom_components/arris_modem/` into your HA `config/custom_components/` and restart.

## Configuration

*Settings → Devices & Services → Add Integration → "Arris DOCSIS Modem"*

| Option | Default | Notes |
|---|---|---|
| Host | `192.168.100.1` | Standard DOCSIS modem IP; works behind a router in bridge mode |
| Scan interval | 60 s | **Do not poll aggressively — it crashes the modem** (see quirks). Intervals below 30 s are rejected in the configuration dialog (and clamped as a backstop). |
| HTTP timeout | 10 s | These modems occasionally take >5 s to respond |
| Compute rates | on | Per-second FEC/octet rates from counter deltas |

Alarm thresholds (options dialog, defaults in parentheses): DS SNR degraded (<33 dB) / critical (<30 dB), US TX power degraded (>51 dBmV) / critical (>54 dBmV), uncorrectables rate degraded (>1/s) / critical (>10/s). Changes reload the integration automatically.

## Quirks of these modems (handled)

- ⚠️ **Polling too often crashes the modem.** On FW 9.1.103S5M, scraping the status pages too frequently (e.g. every 5 s) doesn't just slow the modem down — it **will** crash it, requiring a power-cycle to recover. Confirmed on two separate CM820S units. The 60 s default has run for a month without issue, and the integration refuses intervals below 30 s.
- **Broken clock**: ToD sync fails (most likely the ISP stopped answering ToD requests — it used to work years ago), so the modem's clock and event timestamps live in 1970. Event de-duplication doesn't rely on real time; the "Last boot" sensor derives boot time from uptime instead.
- **Malformed HTML**: unclosed table rows in the upstream table.
- **Event log holds only ~20 entries**: during an event storm (>20 events per poll) the overflow is lost — counters are a lower bound.
- **FEC counters reset** occasionally without a reboot (channel re-lock); negative deltas are dropped rather than producing rate spikes.

## Compatibility

Tested on: **CM820S**, firmware 9.1.103S5M. Other Touchstone models (CM820A/B, CM8200, TM822, …) that serve the same `status_cgi`/`event_cgi`/`vers_cgi` pages should work — if yours doesn't, open an issue and attach the integration's diagnostics download plus the raw HTML of the three pages.
