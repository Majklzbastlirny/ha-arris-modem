from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import Deque, Dict, List, Optional, Set, Tuple, Union

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, STATUS_PATH, EVENT_PATH, VERS_PATH, VERS_REFRESH_SECONDS

_LOGGER = logging.getLogger(__name__)
MAX_SEEN_EVENTS = 2048

# Event identity for dedup: (fingerprint, occurrence index within one poll).
# The modem's timestamps have 1-minute resolution and descriptions repeat
# verbatim, so several log rows can share one fingerprint.
EventIdentity = Tuple[Tuple[str, str, str, str], int]


class _HTMLNode:
    """Small DOM node with the subset of HTML traversal behavior we need."""

    def __init__(self, tag: str, parent: Optional["_HTMLNode"] = None) -> None:
        self.tag = tag
        self.parent = parent
        self.children: List[Union["_HTMLNode", str]] = []

    @property
    def _root(self) -> "_HTMLNode":
        node = self
        while node.parent is not None:
            node = node.parent
        return node

    def find_all(self, tags: Union[str, List[str], Tuple[str, ...], Set[str]]) -> List["_HTMLNode"]:
        wanted = {tags} if isinstance(tags, str) else set(tags)
        found: List[_HTMLNode] = []

        def visit(node: _HTMLNode) -> None:
            for child in node.children:
                if not isinstance(child, _HTMLNode):
                    continue
                if child.tag in wanted:
                    found.append(child)
                visit(child)

        visit(self)
        return found

    def find_next(self, tag: str) -> Optional["_HTMLNode"]:
        nodes: List[_HTMLNode] = []

        def visit(node: _HTMLNode) -> None:
            nodes.append(node)
            for child in node.children:
                if isinstance(child, _HTMLNode):
                    visit(child)

        visit(self._root)
        try:
            start = nodes.index(self) + 1
        except ValueError:
            start = 0

        for node in nodes[start:]:
            if node.tag == tag:
                return node
        return None

    def get_text(self, separator: str = "", strip: bool = False) -> str:
        parts: List[str] = []

        def collect(node: _HTMLNode) -> None:
            for child in node.children:
                if isinstance(child, _HTMLNode):
                    collect(child)
                else:
                    parts.append(child)

        collect(self)
        if strip:
            return separator.join(part.strip() for part in parts if part.strip())
        return separator.join(parts)


class _ArrisHTMLParser(HTMLParser):
    _VOID_TAGS = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _HTMLNode("[document]")
        self._stack: List[_HTMLNode] = [self.root]

    def handle_starttag(self, tag: str, attrs) -> None:  # type: ignore[no-untyped-def]
        tag = tag.lower()
        self._close_implicit_table_tags(tag)
        if tag == "br":
            self._stack[-1].children.append(" ")
            return
        node = _HTMLNode(tag, self._stack[-1])
        self._stack[-1].children.append(node)
        if tag not in self._VOID_TAGS:
            self._stack.append(node)

    def _close_implicit_table_tags(self, next_tag: str) -> None:
        if next_tag == "tr":
            while len(self._stack) > 1 and self._stack[-1].tag in {"td", "th"}:
                self._stack.pop()
            if len(self._stack) > 1 and self._stack[-1].tag == "tr":
                self._stack.pop()
        elif next_tag in {"td", "th"}:
            while len(self._stack) > 1 and self._stack[-1].tag in {"td", "th"}:
                self._stack.pop()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == tag:
                del self._stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            self._stack[-1].children.append(data)


def _parse_html(html: str) -> _HTMLNode:
    parser = _ArrisHTMLParser()
    parser.feed(html or "")
    parser.close()
    return parser.root


# ----------------------------
# Parsing helpers
# ----------------------------

def _norm(s: str) -> str:
    return " ".join((s or "").split()).strip()


def _parse_table(table) -> Tuple[List[str], List[List[str]]]:
    trs = table.find_all("tr")
    if not trs:
        return [], []
    header_cells = trs[0].find_all(["th", "td"])
    headers = [_norm(c.get_text(" ", strip=True)) for c in header_cells]

    rows: List[List[str]] = []
    for tr in trs[1:]:
        cells = tr.find_all(["th", "td"])
        if not cells:
            continue
        row = [_norm(c.get_text(" ", strip=True)) for c in cells]
        if row:
            rows.append(row)
    return headers, rows


def _find_table_after_heading(soup: _HTMLNode, heading_text: str):
    ht = heading_text.lower()
    for h in soup.find_all(["h4", "h3", "h2"]):
        if ht in (h.get_text(" ", strip=True).lower()):
            return h.find_next("table")
    return None


def _kv_table(soup: _HTMLNode) -> Dict[str, str]:
    wanted = {"system uptime", "cm status", "time and date", "computers detected"}
    for tbl in soup.find_all("table"):
        kv: Dict[str, str] = {}
        hit = False
        for tr in tbl.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) != 2:
                continue
            k = _norm(tds[0].get_text(" ", strip=True)).rstrip(":")
            v = _norm(tds[1].get_text(" ", strip=True))
            if k.lower() in wanted:
                hit = True
            if k:
                kv[k] = v
        if hit and kv:
            return kv
    return {}


def _row_to_dict(headers: List[str], row: List[str]) -> Dict[str, str]:
    d: Dict[str, str] = {}
    for i, h in enumerate(headers):
        d[h] = row[i] if i < len(row) else ""
    if len(row) > len(headers):
        for j in range(len(headers), len(row)):
            d[f"extra_{j-len(headers)+1}"] = row[j]
    return d


def _parse_float_prefix(s: str) -> Optional[float]:
    if not s:
        return None
    m = re.match(r"^([+-]?\d+(?:\.\d+)?)", s.strip())
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def _channel_label(row: Dict[str, str]) -> str:
    # ARRIS má první header prázdný -> klíč je "" nebo " "
    return row.get("", "") or row.get(" ", "") or ""


def parse_uptime_seconds(text: str) -> Optional[int]:
    """Parse '43 d:  6 h: 22  m' style uptime to seconds."""
    if not text:
        return None
    t = " ".join(text.replace("\xa0", " ").split())
    m = re.search(r"(?:(\d+)\s*d:)?\s*(\d+)\s*h:\s*(\d+)\s*m", t, re.IGNORECASE)
    if not m:
        return None
    days = int(m.group(1) or 0)
    hours = int(m.group(2) or 0)
    mins = int(m.group(3) or 0)
    return days * 86400 + hours * 3600 + mins * 60


_RE_VERS_TOKENS = re.compile(r"(HW_REV|VENDOR|BOOTR|SW_REV|MODEL):\s*(.*?)(?=\s+(?:HW_REV|VENDOR|BOOTR|SW_REV|MODEL):|$)")


def _parse_versions(soup: _HTMLNode) -> Dict[str, str]:
    """
    Parse vers_cgi. The 'System' cell is one <br>-separated blob:
      'ARRIS EuroDOCSIS 3.0 ... HW_REV: 1 VENDOR: ... BOOTR: 1.2.1.52 SW_REV: 9.1.103S5M MODEL: CM820S'
    plus a separate 'Serial Number' row.
    """
    kv: Dict[str, str] = {}
    for tbl in soup.find_all("table"):
        for tr in tbl.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) != 2:
                continue
            k = _norm(tds[0].get_text(" ", strip=True)).rstrip(":")
            v = _norm(tds[1].get_text(" ", strip=True))
            if k and v:
                # first occurrence wins (CM section precedes MTA section)
                kv.setdefault(k, v)

    out: Dict[str, str] = {}
    blob = kv.get("System", "")
    if blob:
        first_token = re.search(r"\b(?:HW_REV|VENDOR|BOOTR|SW_REV|MODEL):", blob)
        if first_token:
            desc = blob[: first_token.start()].strip()
            if desc:
                out["system"] = desc
        for key, val in _RE_VERS_TOKENS.findall(blob):
            out[key.lower()] = val.strip()
    serial = kv.get("Serial Number")
    if serial:
        out["serial"] = serial
    return out


def build_device_info(entry: ConfigEntry, coordinator: "ArrisCoordinator") -> DeviceInfo:
    vers = (coordinator.data.versions if coordinator.data else {}) or {}
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=f"ARRIS Cable Modem ({entry.title})",
        manufacturer="ARRIS",
        model=vers.get("model") or "Touchstone",
        sw_version=vers.get("sw_rev"),
        hw_version=vers.get("hw_rev"),
        serial_number=vers.get("serial"),
    )


def _fingerprint_event(d: Dict[str, str]) -> Tuple[str, str, str, str]:
    return (
        d.get("Date Time", ""),
        d.get("Event ID", ""),
        d.get("Event Level", ""),
        d.get("Description", ""),
    )


# ----------------------------
# Valid-row filters (fix ghost rows)
# ----------------------------

def _is_valid_ds_row(r: Dict[str, str]) -> bool:
    lbl = _channel_label(r)
    if not lbl or not lbl.lower().startswith("downstream"):
        return False
    dcid = _parse_float_prefix(r.get("DCID", ""))
    freq = (r.get("Freq", "") or "").lower()
    pwr = _parse_float_prefix(r.get("Power", ""))
    snr = _parse_float_prefix(r.get("SNR", ""))
    return (dcid is not None) and ("mhz" in freq) and (pwr is not None) and (snr is not None)


def _is_valid_us_row(r: Dict[str, str]) -> bool:
    lbl = _channel_label(r)
    if not lbl or not lbl.lower().startswith("upstream"):
        return False
    ucid = _parse_float_prefix(r.get("UCID", ""))
    freq = (r.get("Freq", "") or "").lower()
    pwr = _parse_float_prefix(r.get("Power", ""))
    return (ucid is not None) and ("mhz" in freq) and (pwr is not None)


# ----------------------------
# Event classifiers
# ----------------------------

_RE_T3 = re.compile(r"\bT3\b", re.IGNORECASE)
_RE_T4 = re.compile(r"\bT4\b", re.IGNORECASE)
_RE_TOD = re.compile(r"\bToD\b", re.IGNORECASE)
_RE_RANGING_RETRIES = re.compile(r"Ranging Request Retries exhausted", re.IGNORECASE)


def clean_event_desc(desc: str) -> str:
    """Strip the constant ';CM-MAC=..;CMTS-MAC=..;CM-QOS=..;CM-VER=..;' tail."""
    if not desc:
        return ""
    return desc.split(";CM-MAC", 1)[0].strip().rstrip(";")


def classify_event(desc: str) -> Optional[str]:
    if not desc:
        return None
    if _RE_T4.search(desc):
        return "T4"
    if _RE_T3.search(desc):
        return "T3"
    if _RE_TOD.search(desc) and "No Response" in desc:
        return "ToD_NoResponse"
    if _RE_RANGING_RETRIES.search(desc):
        return "RangingRetriesExhausted"
    return None


# ----------------------------
# Data model
# ----------------------------

@dataclass
class ArrisData:
    ts: datetime
    summary: Dict[str, str]
    downstream: List[Dict[str, str]]
    upstream: List[Dict[str, str]]
    events: List[Dict[str, str]]
    new_events_count: int
    new_events: List[Dict[str, str]]
    last_event: Optional[Dict[str, str]]

    # Rates (per channel_label)
    ds_rates: Dict[str, Dict[str, float]]
    us_rates: Dict[str, Dict[str, float]]

    # New events: breakdown in this refresh
    new_events_breakdown: Dict[str, int]

    # Rolling counts (last 15 minutes)
    rolling_events_15m: Dict[str, int]

    # Channel-map info
    ds_channel_count: int
    us_channel_count: int
    channel_map_changed: bool

    # Uptime / reboot detection
    uptime_seconds: Optional[int]
    modem_rebooted: bool

    # HW/FW info from vers_cgi (refreshed every VERS_REFRESH_SECONDS)
    versions: Dict[str, str]

    # Timing diagnostics
    fetch_ms_status: Optional[float]
    fetch_ms_event: Optional[float]
    parse_ms: Optional[float]


# ----------------------------
# Coordinator
# ----------------------------

class ArrisCoordinator(DataUpdateCoordinator[ArrisData]):
    """
    - Fetches status/event HTML pages
    - Parses DS/US tables + summary + events
    - Computes per-second rates for DS counters
    - Computes rolling event counts for key DOCSIS errors
    - Detects channel map changes (count/freq/mod changes)
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        host: str,
        scan_interval_s: int,
        timeout_s: float,
        enable_rates: bool,
    ) -> None:
        self._base = f"http://{host}"
        self._timeout = aiohttp.ClientTimeout(total=timeout_s)
        self._session = async_get_clientsession(hass)
        self._enable_rates = enable_rates

        self._seen_events: Set[EventIdentity] = set()
        self._seen_event_order: Deque[EventIdentity] = deque()
        # Events already in the log at startup are historical, not new.
        # Without this, every HA restart floods the "new events" counters
        # and can falsely trip the Link degraded/critical binary sensors.
        self._events_primed = False

        # last counters snapshot for rates (monotonic clock: immune to NTP/DST jumps)
        self._last_mono: Optional[float] = None
        self._last_ds: Dict[str, Dict[str, float]] = {}
        self._last_us: Dict[str, Dict[str, float]] = {}

        # rolling event breakdown history: deque of (monotonic_ts, breakdown)
        self._ev_hist: Deque[Tuple[float, Dict[str, int]]] = deque()

        # channel-map fingerprint (DS/US)
        self._last_ds_map: Optional[Tuple[Tuple[str, str, str], ...]] = None
        self._last_us_map: Optional[Tuple[Tuple[str, str, str], ...]] = None

        # reboot detection
        self._last_uptime_s: Optional[int] = None

        # HW/FW versions cache
        self._versions: Dict[str, str] = {}
        self._versions_mono: Optional[float] = None

        super().__init__(
            hass,
            logger=_LOGGER,
            name="arris_modem",
            # Pass the entry explicitly: relying on the ContextVar auto-detection
            # is flagged by HA (frame.report_usage, breaks_in_ha_version 2026.8).
            config_entry=config_entry,
            # Hard floor: polling these modems too aggressively (e.g. every 5 s)
            # reliably crashes them until power-cycled (confirmed on two CM820S units).
            update_interval=timedelta(seconds=max(30, int(scan_interval_s))),
        )

    def _mark_event_seen(self, fp: EventIdentity) -> bool:
        if fp in self._seen_events:
            return False

        self._seen_events.add(fp)
        self._seen_event_order.append(fp)
        while len(self._seen_event_order) > MAX_SEEN_EVENTS:
            old = self._seen_event_order.popleft()
            self._seen_events.discard(old)
        return True

    async def _fetch_text(self, url: str) -> Tuple[str, float]:
        t0 = time.monotonic()
        async with self._session.get(url, timeout=self._timeout) as resp:
            resp.raise_for_status()
            txt = await resp.text(errors="ignore")
        ms = (time.monotonic() - t0) * 1000.0
        return txt, ms

    def _compute_rates(
        self,
        mono: float,
        rows: List[Dict[str, str]],
        last_store: Dict[str, Dict[str, float]],
        cols: List[str],
    ) -> Dict[str, Dict[str, float]]:
        """
        Computes per-second delta for selected numeric columns.
        - missing channel: ignored
        - counter reset/wrap: delta<0 ignored for this interval
        - dt too small: ignore
        """
        if not self._enable_rates or not cols:
            last_store.clear()
            return {}

        if self._last_mono is None:
            # seed store only
            current_labels: Set[str] = set()
            for r in rows:
                lbl = _channel_label(r)
                if not lbl:
                    continue
                current_labels.add(lbl)
                last_store[lbl] = {}
                for c in cols:
                    v = _parse_float_prefix(r.get(c, ""))
                    if v is not None:
                        last_store[lbl][c] = v
            for stale_label in set(last_store) - current_labels:
                last_store.pop(stale_label, None)
            return {}

        dt_s = mono - self._last_mono
        if dt_s <= 0.1:
            return {}

        rates: Dict[str, Dict[str, float]] = {}

        current_labels = set()
        for r in rows:
            lbl = _channel_label(r)
            if not lbl:
                continue
            current_labels.add(lbl)

            prev = last_store.get(lbl, {})
            curr: Dict[str, float] = {}
            out: Dict[str, float] = {}

            for c in cols:
                v = _parse_float_prefix(r.get(c, ""))
                if v is None:
                    continue
                curr[c] = v

                if c in prev:
                    d = v - prev[c]
                    if d >= 0:
                        out[f"{c}_per_s"] = d / dt_s

            last_store[lbl] = curr
            if out:
                rates[lbl] = out

        for stale_label in set(last_store) - current_labels:
            last_store.pop(stale_label, None)

        return rates

    def _build_channel_map(self, rows: List[Dict[str, str]], kind: str) -> Tuple[Tuple[str, str, str], ...]:
        """
        Stable channel-map signature for change detection.
        Only uses valid rows to avoid parser artefacts.
        """
        sig: List[Tuple[str, str, str]] = []
        for r in rows:
            if kind == "ds" and not _is_valid_ds_row(r):
                continue
            if kind == "us" and not _is_valid_us_row(r):
                continue

            lbl = _channel_label(r)
            freq = r.get("Freq", "")
            mod = r.get("Modulation", "") if kind == "ds" else (r.get("Channel Type", "") or r.get("Modulation", ""))
            sig.append((lbl, freq, mod))
        return tuple(sig)

    def _rolling_counts(self, mono: float, window_minutes: int) -> Dict[str, int]:
        cutoff = mono - window_minutes * 60.0
        while self._ev_hist and self._ev_hist[0][0] < cutoff:
            self._ev_hist.popleft()

        out: Dict[str, int] = {}
        for _, d in self._ev_hist:
            for k, v in d.items():
                out[k] = out.get(k, 0) + int(v)
        return out

    async def _async_update_data(self) -> ArrisData:
        now = datetime.now()
        mono = time.monotonic()

        # If there was a long gap (e.g. sustained fetch failures), re-seed rates baseline
        if self._last_mono is not None and (mono - self._last_mono) > 600:
            self._last_mono = None

        fetch_ms_status: Optional[float] = None
        fetch_ms_event: Optional[float] = None
        parse_ms: Optional[float] = None

        try:
            (status_html, fetch_ms_status), (event_html, fetch_ms_event) = await asyncio.gather(
                self._fetch_text(self._base + STATUS_PATH),
                self._fetch_text(self._base + EVENT_PATH),
            )
        except Exception as e:
            raise UpdateFailed(f"Fetch failed: {e}") from e

        p0 = time.monotonic()

        # --- Parse status ---
        soup_s = _parse_html(status_html)
        ds_tbl = _find_table_after_heading(soup_s, "Downstream")
        us_tbl = _find_table_after_heading(soup_s, "Upstream")

        downstream: List[Dict[str, str]] = []
        upstream: List[Dict[str, str]] = []

        if ds_tbl:
            h, rows = _parse_table(ds_tbl)
            for r in rows:
                downstream.append(_row_to_dict(h, r))
        if us_tbl:
            h, rows = _parse_table(us_tbl)
            for r in rows:
                upstream.append(_row_to_dict(h, r))

        downstream = [row for row in downstream if _is_valid_ds_row(row)]
        upstream = [row for row in upstream if _is_valid_us_row(row)]

        summary = _kv_table(soup_s)

        # --- Uptime / reboot detection ---
        uptime_s = parse_uptime_seconds(summary.get("System Uptime", ""))
        modem_rebooted = (
            uptime_s is not None
            and self._last_uptime_s is not None
            # uptime has 1-minute resolution; require a clear drop
            and uptime_s < self._last_uptime_s - 120
        )
        if uptime_s is not None:
            self._last_uptime_s = uptime_s

        if modem_rebooted:
            # The modem clock free-runs from a 1970 epoch, so after a reboot
            # event timestamps (and thus fingerprints) can repeat. Drop the
            # dedup history and re-prime: post-reboot events must not be lost
            # to collisions with pre-reboot fingerprints, and a log that
            # survived the reboot must not be re-counted as new either.
            self._seen_events.clear()
            self._seen_event_order.clear()
            self._events_primed = False

        # --- HW/FW versions (cheap page, but nearly static -> refresh every 6 h) ---
        if self._versions_mono is None or (mono - self._versions_mono) > VERS_REFRESH_SECONDS:
            try:
                vers_html, _ = await self._fetch_text(self._base + VERS_PATH)
                parsed = _parse_versions(_parse_html(vers_html))
                if parsed:
                    self._versions = parsed
                self._versions_mono = mono
            except Exception as e:  # non-fatal: keep cached values
                _LOGGER.debug("vers_cgi fetch failed: %s", e)

        # --- Rates (DS only) ---
        ds_rates = self._compute_rates(
            mono,
            downstream,
            self._last_ds,
            cols=["Correcteds", "Uncorrectables", "Octets"],
        )
        us_rates = self._compute_rates(
            mono,
            upstream,
            self._last_us,
            cols=[],
        )

        # --- Parse events ---
        soup_e = _parse_html(event_html)
        events_tbl = None
        for tbl in soup_e.find_all("table"):
            h, _ = _parse_table(tbl)
            hl = [x.lower() for x in h]
            if "date time" in hl and any("event id" in x for x in hl) and any("description" in x for x in hl):
                events_tbl = tbl
                break

        events: List[Dict[str, str]] = []
        new_count = 0
        new_events: List[Dict[str, str]] = []
        last_event = None
        new_breakdown: Dict[str, int] = {}

        if events_tbl:
            was_primed = self._events_primed
            h, rows = _parse_table(events_tbl)
            # Occurrence counter per fingerprint within this poll (see
            # EventIdentity): duplicates sharing a 1-minute timestamp must
            # each be counted exactly once.
            occurrences: Dict[Tuple[str, str, str, str], int] = {}
            for r in rows:
                d = _row_to_dict(h, r)
                events.append(d)

                fp = _fingerprint_event(d)
                occ = occurrences.get(fp, 0)
                occurrences[fp] = occ + 1
                if self._mark_event_seen((fp, occ)) and was_primed:
                    new_count += 1
                    new_events.append(d)

                    et = classify_event(d.get("Description", ""))
                    if et:
                        new_breakdown[et] = new_breakdown.get(et, 0) + 1

            if events:
                last_event = events[-1]
                # Only prime once there is something to prime: an empty log
                # (e.g. right after a modem reboot) must not complete priming,
                # or the next poll would flood every entry as "new".
                self._events_primed = True

        # store breakdown for rolling window
        self._ev_hist.append((mono, new_breakdown))
        rolling_15m = self._rolling_counts(mono, window_minutes=15)

        # --- Channel map change detection (robust) ---
        ds_map = self._build_channel_map(downstream, "ds")
        us_map = self._build_channel_map(upstream, "us")

        channel_map_changed = False
        if self._last_ds_map is not None and ds_map != self._last_ds_map:
            channel_map_changed = True
        if self._last_us_map is not None and us_map != self._last_us_map:
            channel_map_changed = True

        self._last_ds_map = ds_map
        self._last_us_map = us_map

        # --- Channel counts (unique valid labels) ---
        ds_labels = {_channel_label(r) for r in downstream if _is_valid_ds_row(r)}
        us_labels = {_channel_label(r) for r in upstream if _is_valid_us_row(r)}

        parse_ms = (time.monotonic() - p0) * 1000.0

        # advance time reference for next rate calculation
        self._last_mono = mono

        return ArrisData(
            ts=now,
            summary=summary,
            downstream=downstream,
            upstream=upstream,
            events=events,
            new_events_count=new_count,
            new_events=new_events,
            last_event=last_event,
            ds_rates=ds_rates,
            us_rates=us_rates,
            new_events_breakdown=new_breakdown,
            rolling_events_15m=rolling_15m,
            ds_channel_count=len(ds_labels),
            us_channel_count=len(us_labels),
            channel_map_changed=channel_map_changed,
            uptime_seconds=uptime_s,
            modem_rebooted=modem_rebooted,
            versions=self._versions,
            fetch_ms_status=fetch_ms_status,
            fetch_ms_event=fetch_ms_event,
            parse_ms=parse_ms,
        )
