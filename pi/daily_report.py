#!/usr/bin/env python3
"""Daily energy report — queries InfluxDB, sends HTML email via Resend."""

import argparse
import base64
import calendar
import html as _html
import io
import json
import os
import re
import time
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker
from influxdb_client import InfluxDBClient

from rates import ENERGY_RATE, BASE_CHARGE_DAILY
import report_baseline as rb
import collector_health as ch
import attribution
import laundry
from ev_circuit import CHARGE_CIRCUIT
from email_kit import dash_url, html_to_text, wrap_email
from hvac_modes import COOL_MIN_TEMP_F

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

INFLUXDB_URL = os.getenv("INFLUXDB_URL", "http://localhost:8086")
INFLUXDB_TOKEN = os.getenv("INFLUXDB_TOKEN")
INFLUXDB_ORG = os.getenv("INFLUXDB_ORG", "home")
INFLUXDB_BUCKET = os.getenv("INFLUXDB_BUCKET", "span")
RESEND_API_KEY = os.getenv("RESEND_API_KEY")
REPORT_EMAIL = os.getenv("REPORT_EMAIL")
REPORT_FROM = os.getenv("REPORT_FROM", "SPAN Monitor <energy@span.pianohouseproject.org>")
REPORT_HOUR = int(os.getenv("REPORT_HOUR", "7"))
LOCAL_TZ_NAME = os.getenv("TZ", "America/Los_Angeles")
LOCAL_TZ = ZoneInfo(LOCAL_TZ_NAME)
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "https://span.pianohouseproject.org")
STATE_PATH = Path(os.getenv("REPORT_STATE_PATH", "/app/state/anomaly_state.json"))
# A full charge on the largest common EV pack (~100 kWh) plus AC charging
# losses; any single day's Car usage under this is normal EV behavior, not an
# anomaly, regardless of how irregular the historical baseline looks.
EV_FULL_CHARGE_KWH = float(os.getenv("EV_FULL_CHARGE_KWH", "120"))
# Daily "the heat pump cooled yesterday" alert off the hvac_mode timeline.
# Off by default: in cooling season it would fire every warm day. Flip it on
# for heating season, when any `cool` interval means the Stiebel ran cooling
# on its own setpoint while the thermostats sat on heat (2026-09-10).
HVAC_COOL_ALERT = os.getenv("HVAC_COOL_ALERT", "0").lower() in ("1", "true", "yes")
HVAC_COOL_ALERT_MIN_MINUTES = int(os.getenv("HVAC_COOL_ALERT_MIN_MINUTES", "15"))


def flux_ts(dt: datetime) -> str:
    """Format datetime as Flux-compatible UTC timestamp."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_day_utc_range(d: date) -> tuple[datetime, datetime]:
    """Convert a local date to UTC start/end datetimes."""
    start = datetime(d.year, d.month, d.day, tzinfo=LOCAL_TZ)
    end = start + timedelta(days=1)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def _esc(value) -> str:
    """HTML-escape a category/circuit name for interpolation into email HTML."""
    return _html.escape(str(value), quote=True)


def day_link(target_date: date, category: str | None = None, drill: bool = False) -> str:
    """Explorer link for the Pacific calendar day `target_date` (23-25h on DST
    days), optionally filtered to one category and drilled into it."""
    start = datetime(target_date.year, target_date.month, target_date.day, tzinfo=LOCAL_TZ)
    return dash_url(DASHBOARD_URL, start=start, end=start + timedelta(days=1),
                    show=(category,) if category else (),
                    drill=category if (drill and category) else None)


def week_link(week_start: date, category: str | None = None) -> str:
    """Explorer link for Monday 00:00 to next Monday 00:00 Pacific."""
    start = datetime(week_start.year, week_start.month, week_start.day, tzinfo=LOCAL_TZ)
    nxt = week_start + timedelta(days=7)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=LOCAL_TZ)
    return dash_url(DASHBOARD_URL, start=start, end=end,
                    show=(category,) if category else ())


# ---------- circuit source routing (issue #9) ----------
#
# The collector writes raw 30s `circuit`/`power_w`; InfluxDB tasks derive
# `circuit_5m` / `circuit_1h`, each bucket carrying `energy_wh` (integral of
# |power_w| over the bucket, in Wh), `energy_wh_counter` (delta of SPAN's own
# cumulative meter — authoritative for energy since #15: the 30s power integral
# undercounts burst/impulse loads (EV charger above all) that pulse faster than
# our poll cadence; the counter is also immune to missed polls, a smaller effect)
# and `power_w_mean`. Summing energy_wh_counter costs
# one row per bucket instead of 120 raw points per hour — that's the whole win.
#
# Every circuit query below goes through _run_segments(), which splits the
# requested window into (measurement, start, stop) segments: raw for anything
# older than the backfill reaches, the rollup for the stretch it covers, raw
# again for the fresh tail the rollup task hasn't written yet. Cuts land on the
# aggregation grid so no output window straddles a segment boundary, and with no
# rollups present at all the plan degrades to a single raw segment — i.e. exactly
# the queries this file ran before #9. Panel queries have no rollup and are
# untouched.

MEAS_RAW = "circuit"
MEAS_5M = "circuit_5m"
MEAS_1H = "circuit_1h"
ROLLUP_PERIOD = {MEAS_5M: timedelta(minutes=5), MEAS_1H: timedelta(hours=1)}
ROLLUP_EVERY = {MEAS_5M: "5m", MEAS_1H: "1h"}

# Kill switch — USE_ROLLUPS=0 forces the pre-#9 raw queries.
USE_ROLLUPS = os.getenv("USE_ROLLUPS", "1").lower() not in ("0", "false", "no")
# Which end of its bucket a rollup point is stamped at. Auto-detected per run;
# this only settles a tie (aggregateWindow's own default is the window stop).
ROLLUP_STAMP = os.getenv("ROLLUP_STAMP", "stop")

_EVERY_RE = re.compile(r"^(\d+)(m|h)$")
_SUM_TAIL = '  |> group(columns: ["_time"])\n  |> sum()\n'


def _parse_flux_ts(s: str) -> datetime:
    """Inverse of flux_ts()."""
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _shift_ts(s: str, delta: timedelta) -> str:
    return flux_ts(_parse_flux_ts(s) + delta)


def _flux_dur(delta: timedelta) -> str:
    return f"{int(delta.total_seconds())}s"


def _every_minutes(every: str | None) -> int | None:
    """Minutes in a sub-day `every` literal ("15m", "2h"). None for 1d/1mo."""
    m = _EVERY_RE.match(every) if every else None
    return int(m.group(1)) * (60 if m.group(2) == "h" else 1) if m else None


def _grid_floor(dt: datetime, every: str | None) -> datetime:
    """Largest aggregateWindow boundary <= dt. Sub-day windows are anchored to
    the Unix epoch (verified against Influx); 1d/1mo follow the local calendar,
    matching `option location`."""
    if every is None:
        return dt
    mins = _every_minutes(every)
    if mins:
        step = mins * 60
        return datetime.fromtimestamp(int(dt.timestamp()) // step * step, tz=timezone.utc)
    lt = dt.astimezone(LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    if every == "1mo":
        lt = lt.replace(day=1)
    return lt.astimezone(timezone.utc)


def _grid_ceil(dt: datetime, every: str | None) -> datetime:
    """Smallest aggregateWindow boundary >= dt."""
    floor = _grid_floor(dt, every)
    if every is None or floor == dt:
        return floor
    mins = _every_minutes(every)
    if mins:
        return floor + timedelta(minutes=mins)
    lt = floor.astimezone(LOCAL_TZ)
    if every == "1mo":
        y, m = add_months(lt.year, lt.month, 1)
        lt = lt.replace(year=y, month=m)
    else:
        lt = lt + timedelta(days=1)   # wall-clock, so DST days stay whole
    return lt.astimezone(timezone.utc)


def _rollup_src(every: str | None) -> str:
    """Coarsest rollup whose buckets tile `every` exactly."""
    mins = _every_minutes(every)
    if mins is not None and mins < 60:
        return MEAS_5M if mins % 5 == 0 else MEAS_RAW
    return MEAS_1H


_ROLLUP_SPAN: dict[str, tuple[datetime, datetime] | None] = {}
_ROLLUP_STAMP_AT: dict[str, str] = {MEAS_RAW: "stop"}   # raw ignores it


def rollup_span(query_api, src: str) -> tuple[datetime, datetime] | None:
    """(oldest, newest) timestamp in rollup measurement `src`, or None when it
    holds nothing yet (tasks/backfill not run). Probed once per process; it only
    touches one row per bucket, so it is cheap even unbounded."""
    if src in _ROLLUP_SPAN:
        return _ROLLUP_SPAN[src]
    flux = f'''
base = from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: 0)
  |> filter(fn: (r) => r._measurement == "{src}" and r._field == "energy_wh")
  |> keep(columns: ["_time"])
  |> group()

union(tables: [base |> min(column: "_time"), base |> max(column: "_time")])
'''
    span = None
    try:
        times = sorted(rec.get_time()
                       for table in query_api.query(flux, org=INFLUXDB_ORG)
                       for rec in table.records)
        if times:
            span = (times[0], times[-1])
    except Exception as e:   # an empty measurement is fine; a broken query is not
        logger.warning(f"rollup probe for {src} failed, staying on raw: {e}")
    _ROLLUP_SPAN[src] = span
    logger.info(f"rollup {src}: {'absent' if span is None else f'{span[0]} .. {span[1]}'}")
    return span


def _rollup_stamp(query_api, src: str) -> str:
    """"stop" or "start" — which end of its bucket a rollup point is stamped at.
    aggregateWindow stamps the stop by default, but a task written with
    timeSrc: "_start" does the opposite and guessing wrong shifts every window by
    a whole bucket. Detected once by matching rollup buckets against raw energy
    over a recent 6h window; falls back to ROLLUP_STAMP when the window is too
    quiet to tell the two apart."""
    if src in _ROLLUP_STAMP_AT:
        return _ROLLUP_STAMP_AT[src]
    stamp = ROLLUP_STAMP
    period, every = ROLLUP_PERIOD[src], ROLLUP_EVERY[src]
    span = rollup_span(query_api, src)
    if span is None:
        return stamp
    try:
        end = _grid_floor(span[1], "1h") - period      # one bucket of slack
        begin = max(end - timedelta(hours=6), _grid_ceil(span[0], "1h"))
        if begin < end:
            raw = dict(_summed_rows(query_api, MEAS_RAW, flux_ts(begin), flux_ts(end), every))
            # rollup buckets as stored, unshifted — stamps either end of [begin, end)
            probe = f'''from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {flux_ts(begin)}, stop: {flux_ts(end + period)})
  |> filter(fn: (r) => r._measurement == "{src}" and r._field == "energy_wh")
  |> filter(fn: (r) => exists r._value)
  |> map(fn: (r) => ({{r with _value: r._value / 1000.0}}))
''' + _SUM_TAIL
            roll = [(rec.get_time(), rec.get_value() or 0.0)
                    for table in query_api.query(probe, org=INFLUXDB_ORG)
                    for rec in table.records]
            energy = sum(raw.values())
            if raw and roll and energy > 0:
                err = {
                    # stop-stamped: point at t is the window ending at t
                    "stop": sum(abs(v - raw[t]) for t, v in roll if t in raw),
                    # start-stamped: point at t is the window ending at t + period
                    "start": sum(abs(v - raw[t + period]) for t, v in roll
                                 if t + period in raw),
                }
                best = min(err, key=err.get)
                if abs(err["stop"] - err["start"]) > 0.01 * energy:
                    stamp = best
                else:
                    logger.warning(f"{src} stamp detection ambiguous "
                                   f"({err}); assuming {stamp}")
    except Exception as e:
        logger.warning(f"{src} stamp detection failed, assuming {stamp}: {e}")
    _ROLLUP_STAMP_AT[src] = stamp
    logger.info(f"rollup {src} stamped at bucket {stamp}")
    return stamp


def _circuit_kwh_flux(src: str, start: str, stop: str, every: str | None,
                      name_filter: str | None = None, mode: str = "energy",
                      stamp: str = "stop") -> str:
    """Pipeline yielding circuit energy in kWh — one value per `every`-window, or
    one per series when `every` is None. Raw integrates 30s power exactly as
    before #9; a rollup just sums its precomputed energy_wh_counter — SPAN's own
    meter delta, which avoids the raw integral's under-count of pulse-fast burst
    loads like the EV charger (#15). `mode="mean"`
    reproduces the mean-power-times-window form the hourly query has always used.

    Rollup rows are re-stamped to their bucket midpoint (and the range shifted to
    match) so a bucket can never land in the neighbouring output window."""
    raw = src == MEAS_RAW
    field = "power_w" if raw else ("energy_wh_counter" if mode == "energy" else "power_w_mean")
    nf = f'  |> filter(fn: (r) => r.name =~ /(?i){name_filter}/)\n' if name_filter else ''
    # rollup buckets can be null where the source had no points; raw never is
    nn = '' if raw else '  |> filter(fn: (r) => exists r._value)\n'
    shift = ''
    if raw:
        rng_start, rng_stop = start, stop
    else:
        period = ROLLUP_PERIOD[src]
        mid = -period / 2 if stamp == "stop" else period / 2
        offset = period / 2 - mid          # timedelta(0) or one period
        rng_start, rng_stop = _shift_ts(start, offset), _shift_ts(stop, offset)
        if every:
            shift = f'  |> timeShift(duration: {_flux_dur(mid)})\n'

    if every is None:
        agg = '  |> integral(unit: 1h)\n' if raw else '  |> sum()\n'
    elif mode == "mean":
        agg = f'  |> aggregateWindow(every: {every}, fn: mean, createEmpty: false)\n'
    elif raw:
        agg = (f'  |> aggregateWindow(\n'
               f'       every: {every},\n'
               f'       fn: (column, tables=<-) => tables |> integral(unit: 1h, column: column),\n'
               f'       createEmpty: false)\n')
    else:
        agg = f'  |> aggregateWindow(every: {every}, fn: sum, createEmpty: false)\n'

    loc = (f'import "timezone"\noption location = timezone.location(name: "{LOCAL_TZ_NAME}")\n\n'
           if every in ("1d", "1mo") else '')
    return f'''{loc}from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {rng_start}, stop: {rng_stop})
  |> filter(fn: (r) => r._measurement == "{src}" and r._field == "{field}")
{nf}{nn}{shift}  |> map(fn: (r) => ({{r with _value: if r._value < 0.0 then -r._value else r._value}}))
{agg}  |> map(fn: (r) => ({{r with _value: r._value / 1000.0}}))
'''


def _circuit_records(query_api, src: str, start: str, stop: str, every: str | None,
                     name_filter: str | None = None, mode: str = "energy",
                     tail: str = "") -> list:
    """Run one segment's circuit query and return its Flux records."""
    flux = _circuit_kwh_flux(src, start, stop, every, name_filter, mode,
                             _rollup_stamp(query_api, src)) + tail
    return [rec for table in query_api.query(flux, org=INFLUXDB_ORG)
            for rec in table.records]


def _summed_rows(query_api, src: str, start: str, stop: str, every: str | None,
                 name_filter: str | None = None,
                 mode: str = "energy") -> list[tuple[datetime, float]]:
    """(utc_window_stop, kWh) summed across every circuit matching name_filter."""
    return [(rec.get_time(), rec.get_value() or 0.0)
            for rec in _circuit_records(query_api, src, start, stop, every,
                                        name_filter, mode, tail=_SUM_TAIL)]


def _circuit_segments(query_api, start: str, stop: str,
                      every: str | None) -> list[tuple[str, str, str]]:
    """(measurement, start, stop) segments tiling [start, stop) — see the note at
    the top of this section. Always at least one segment; a lone raw one whenever
    the rollup can't help."""
    src = _rollup_src(every)
    span = rollup_span(query_api, src) if USE_ROLLUPS and src != MEAS_RAW else None
    if span is None:
        return [(MEAS_RAW, start, stop)]
    start_dt, stop_dt = _parse_flux_ts(start), _parse_flux_ts(stop)
    # Snap the rollup segment inwards to whole aggregation windows: conservative
    # under either stamping convention, and it keeps every truncated edge window
    # (whose stamp is clamped to the range bound) on the raw side, where it
    # stamps exactly as it always has.
    lo = _grid_ceil(max(start_dt, span[0]), every)
    hi = _grid_floor(min(stop_dt, span[1]), every)
    if hi <= lo:
        return [(MEAS_RAW, start, stop)]
    segments = [(src, flux_ts(lo), flux_ts(hi))]
    if start_dt < lo:
        segments.insert(0, (MEAS_RAW, start, flux_ts(lo)))
    if hi < stop_dt:
        segments.append((MEAS_RAW, flux_ts(hi), stop))
    return segments


def _run_segments(query_api, start: str, stop: str, every: str | None, run) -> list:
    """Concatenate run(measurement, start, stop) over each segment. A rollup
    segment that comes back empty is re-run against raw: a slow report beats one
    full of zeros."""
    rows: list = []
    for src, seg_start, seg_stop in _circuit_segments(query_api, start, stop, every):
        part = run(src, seg_start, seg_stop)
        if not part and src != MEAS_RAW:
            logger.warning(f"{src} empty over {seg_start}..{seg_stop}; falling back to raw")
            part = run(MEAS_RAW, seg_start, seg_stop)
        rows.extend(part)
    return rows


# ---------- weekly report + anomaly check: energy_wh_counter query layer ----------
#
# Deliberately narrower than the #9 segment router above: the weekly briefing and
# the daily anomaly check both read circuit_1h.energy_wh_counter only, never raw
# and never circuit_5m (design doc "Data source"). Every window this code asks
# for ends at least a day in the past, well past circuit_1h's 5-65 min tail lag,
# so there is no fresh-tail case to handle and no raw fallback is needed.
# circuit_1h is stop-stamped (verified invariant, influx_tasks/README.md) — that
# is hard-coded below rather than detected at runtime.

COUNTER_FIELD = "energy_wh_counter"


def _counter_kwh_flux(start: str, stop: str, every: str,
                      name_filter: str | None = None) -> str:
    """circuit_1h.energy_wh_counter summed into `every`-windows, in kWh.
    Pacific-aligned for 1d/1mo grids. Re-centred from its stop stamp to the
    bucket midpoint (shift range forward one period, then timeShift back half a
    period) so a bucket can never land in the neighbouring output window —
    the same recentring _circuit_kwh_flux does for stamp="stop"."""
    period = ROLLUP_PERIOD[MEAS_1H]
    mid = -period / 2
    rng_start, rng_stop = _shift_ts(start, period), _shift_ts(stop, period)
    nf = f'  |> filter(fn: (r) => r.name =~ /(?i){name_filter}/)\n' if name_filter else ''
    loc = (f'import "timezone"\noption location = timezone.location(name: "{LOCAL_TZ_NAME}")\n\n'
           if every in ("1d", "1mo") else '')
    return f'''{loc}from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {rng_start}, stop: {rng_stop})
  |> filter(fn: (r) => r._measurement == "{MEAS_1H}" and r._field == "{COUNTER_FIELD}")
  |> filter(fn: (r) => exists r._value)
{nf}  |> timeShift(duration: {_flux_dur(mid)})
  |> aggregateWindow(every: {every}, fn: sum, createEmpty: false)
  |> map(fn: (r) => ({{r with _value: r._value / 1000.0}}))
'''


def query_daily_circuit_counter_kwh(query_api, start: str, stop: str) -> list[tuple[str, date, float]]:
    """(circuit_name, local_date, kwh) via circuit_1h.energy_wh_counter — one row
    per circuit per Pacific day covered by [start, stop). The single workhorse
    query for the weekly briefing and the anomaly check: everything else (week
    totals, month totals, category rollups) is derived from these rows in pure
    Python — see the grouping helpers below."""
    flux = _counter_kwh_flux(start, stop, "1d")
    out: list[tuple[str, date, float]] = []
    for table in query_api.query(flux, org=INFLUXDB_ORG):
        for rec in table.records:
            out.append((rec.values.get("name", "Unknown"), _local_day(rec.get_time()),
                       rec.get_value() or 0.0))
    return out


# ---------- Task 2: Pure date/grouping helpers ----------


def local_week_start(d: date) -> date:
    """Monday on or before `d` — report weeks run Monday-Sunday."""
    return d - timedelta(days=d.weekday())


def category_day_kwh(rows: list[tuple[str, date, float]],
                     bucket=None) -> dict[date, dict[str, float]]:
    """rows -> {local_date: {category: kwh}}, circuits rolled up via `bucket`
    (default display_bucket)."""
    bucket = bucket or display_bucket
    out: dict[date, dict[str, float]] = {}
    for name, day, kwh in rows:
        cat = bucket(name)
        day_map = out.setdefault(day, {})
        day_map[cat] = day_map.get(cat, 0.0) + kwh
    return out


def week_totals(day_cat: dict[date, dict[str, float]], week_start: date) -> dict[str, float]:
    """Sum category kWh over [week_start, week_start+7)."""
    week_end = week_start + timedelta(days=7)
    out: dict[str, float] = {}
    for day, cats in day_cat.items():
        if week_start <= day < week_end:
            for cat, kwh in cats.items():
                out[cat] = out.get(cat, 0.0) + kwh
    return out


def circuit_week_totals(rows: list[tuple[str, date, float]], week_start: date) -> dict[str, float]:
    """Per-circuit (not per-category) kWh over [week_start, week_start+7)."""
    week_end = week_start + timedelta(days=7)
    out: dict[str, float] = {}
    for name, day, kwh in rows:
        if week_start <= day < week_end:
            out[name] = out.get(name, 0.0) + kwh
    return out


def category_top_circuits(rows: list[tuple[str, date, float]], week_start: date,
                          category: str, n: int = 5,
                          bucket=None) -> list[tuple[str, float]]:
    """Top-n circuits by kWh within `category`, for the usage table's nested rows."""
    bucket = bucket or display_bucket
    totals = circuit_week_totals(rows, week_start)
    names = [name for name in totals if bucket(name) == category]
    return sorted(((name, totals[name]) for name in names), key=lambda x: -x[1])[:n]


def trailing_week_starts(target_week_start: date, n: int) -> list[date]:
    """The n Mondays strictly before target_week_start, oldest first."""
    return [target_week_start - timedelta(days=7 * i) for i in range(n, 0, -1)]


def trailing_month_starts(target_month_start: date, n: int) -> list[date]:
    """The n calendar-month starts strictly before target_month_start, oldest first."""
    starts = []
    for i in range(n, 0, -1):
        y, m = add_months(target_month_start.year, target_month_start.month, -i)
        starts.append(date(y, m, 1))
    return starts


def month_totals(day_cat: dict[date, dict[str, float]], month_start: date) -> dict[str, float]:
    """Sum category kWh over the calendar month starting at month_start."""
    month_end = _month_end_exclusive(month_start)
    out: dict[str, float] = {}
    for day, cats in day_cat.items():
        if month_start <= day < month_end:
            for cat, kwh in cats.items():
                out[cat] = out.get(cat, 0.0) + kwh
    return out


def circuit_month_totals(rows: list[tuple[str, date, float]], month_start: date) -> dict[str, float]:
    """Per-circuit (not per-category) kWh over the calendar month starting at month_start."""
    month_end = _month_end_exclusive(month_start)
    out: dict[str, float] = {}
    for name, day, kwh in rows:
        if month_start <= day < month_end:
            out[name] = out.get(name, 0.0) + kwh
    return out


def _sum_days(daily: dict[date, float], lo: date, hi_exclusive: date) -> float:
    return sum(v for d, v in daily.items() if lo <= d < hi_exclusive)


def unmonitored_kwh(panel_kwh: float, circuit_totals: dict[str, float]) -> float:
    """Panel total minus every known circuit — the energy the panel meters but no
    circuit sensor does (no washer/dryer/water-heater circuit; see #17). Floored
    at zero: circuit-level counter noise can occasionally exceed a noisy panel
    integral over a short window, and a negative "unmonitored" number is never
    meaningful. Period-agnostic — used for both week and month totals."""
    return max(0.0, panel_kwh - sum(circuit_totals.values()))


def _all_categories() -> list[str]:
    """Category display order: categories.json rules, then its default bucket."""
    rules, default = _load_bucket_rules()
    return [c for c, _ in rules] + [default]


# ---------- Task 3: Headline computation ----------


def _pct_delta(current: float, baseline: float) -> float | None:
    """Percentage change from baseline to current. Returns None if baseline <= 0."""
    return None if baseline <= 0 else (current - baseline) / baseline * 100.0


def data_days(panel_daily: dict[date, float], lo: date, hi_exclusive: date) -> list[date]:
    """Days in [lo, hi) that have collector data. query_daily_panel_kwh zero-fills
    days with no readings, and a house never draws exactly 0 kWh in a day, so
    "has data" is panel kWh > 0. Averaging over these days only keeps the months
    before collection started from diluting a long-run baseline."""
    n = (hi_exclusive - lo).days
    return [d for d in (lo + timedelta(days=i) for i in range(n)) if panel_daily.get(d, 0.0) > 0.0]


def avg_week_kwh(daily: dict[date, float], days: list[date]) -> float:
    """Average week (mean day x 7) of `daily` over `days`. 0.0 when `days` is empty."""
    return sum(daily.get(d, 0.0) for d in days) / len(days) * 7 if days else 0.0


def _pct_delta_honest(current: float, baseline: float) -> float | None:
    """_pct_delta, but None under a 1 kWh base: small denominators scream."""
    return None if baseline < 1.0 else _pct_delta(current, baseline)


def house_daily(panel_daily: dict[date, float], car_daily: dict[date, float]) -> dict[date, float]:
    """Per-day house energy: the panel total minus the car's own circuit. Keyed
    by `panel_daily`'s days and left unfloored, so a period's sum is floored once
    (as unmonitored_kwh does), not day by day."""
    return {d: kwh - car_daily.get(d, 0.0) for d, kwh in panel_daily.items()}


def car_stats(car_daily: dict[date, float], week_start: date) -> dict:
    """The briefing's car line: charger-circuit kWh for the target week, with its
    energy-only cost, change vs last week and the mean of the 12 weeks before the
    target week. Weeks are floored at zero; the % is None under a 1 kWh base."""
    def week(ws: date) -> float:
        return max(0.0, _sum_days(car_daily, ws, ws + timedelta(days=7)))

    kwh = week(week_start)
    last = week(week_start - timedelta(days=7))
    trailing = [week(ws) for ws in trailing_week_starts(week_start, 12)]
    return {
        "kwh": kwh,
        "cost": round(kwh * ENERGY_RATE, 2),
        "last_week_kwh": last,
        "delta_kwh": kwh - last,
        "delta_pct": _pct_delta_honest(kwh, last),
        "avg12_kwh": sum(trailing) / len(trailing),
    }


CAR_DATA_START = date(2026, 1, 3)   # first Pacific day with charger-circuit data


def car_period_stats(car_daily: dict[date, float], as_of: date) -> dict:
    """The briefing's car month/year line: charger-circuit kWh and energy-only
    cost for the calendar month to `as_of` (inclusive), the same days of the
    previous month, and the calendar year to `as_of`. Sums are floored at zero.
    A year starts at CAR_DATA_START when that falls in it. In the first six days
    of a month, closed_month is the whole previous month (and in January
    closed_year the whole previous year), since a Sunday `as_of` usually misses
    a period's last day; otherwise both are None."""
    def through(lo: date, hi: date) -> float:
        return max(0.0, _sum_days(car_daily, lo, hi + timedelta(days=1)))

    month_lo = date(as_of.year, as_of.month, 1)
    prev_y, prev_m = add_months(as_of.year, as_of.month, -1)
    prev_lo = date(prev_y, prev_m, 1)
    prev_hi = date(prev_y, prev_m, min(as_of.day, calendar.monthrange(prev_y, prev_m)[1]))
    jan1 = date(as_of.year, 1, 1)
    year_lo = max(jan1, CAR_DATA_START)

    closed_month = closed_year = None
    if as_of.day <= 6:
        hi = month_lo - timedelta(days=1)
        lo = hi.replace(day=1)
        kwh = through(lo, hi)
        closed_month = {"lo": lo, "hi": hi, "kwh": kwh, "cost": round(kwh * ENERGY_RATE, 2)}
        if as_of.month == 1:
            start = date(hi.year, 1, 1)
            lo = max(start, CAR_DATA_START)
            kwh = through(lo, hi)
            closed_year = {"lo": lo, "hi": hi, "kwh": kwh, "cost": round(kwh * ENERGY_RATE, 2),
                           "partial": lo != start}

    month_kwh = through(month_lo, as_of)
    year_kwh = through(year_lo, as_of)
    return {
        "month_lo": month_lo,
        "month_hi": as_of,
        "month_kwh": month_kwh,
        "month_cost": round(month_kwh * ENERGY_RATE, 2),
        "prev_lo": prev_lo,
        "prev_hi": prev_hi,
        "prev_kwh": through(prev_lo, prev_hi),
        "year_lo": year_lo,
        "year_hi": as_of,
        "year_kwh": year_kwh,
        "year_cost": round(year_kwh * ENERGY_RATE, 2),
        "year_partial": year_lo != jan1,
        "closed_month": closed_month,
        "closed_year": closed_year,
    }


def range_label(lo: date, hi: date) -> str:
    """Inclusive range lo..hi as "Nov 3–9, 2025" or "Oct 20–Nov 23, 2025"."""
    if lo == hi:
        return lo.strftime("%b %-d, %Y")
    left = lo.strftime("%b %-d") if lo.year == hi.year else lo.strftime("%b %-d, %Y")
    right = hi.strftime("%-d, %Y") if (lo.year, lo.month) == (hi.year, hi.month) else hi.strftime("%b %-d, %Y")
    return f"{left}–{right}"


YOY_CENTERED_MIN_DAYS = 28   # of the 35 in the five weeks centred on last year's week


def yoy_windows(panel_daily: dict[date, float], week_start: date) -> dict:
    """Last year's counterparts of the target week, each None until the data exists:
      "week"     = the Monday-Sunday week 52 weeks earlier (same weekdays), all 7 days present
      "centered" = the five weeks centred on that week, >= 28 of 35 days present
    Each also needs data on the day before it starts, so the first (partial) day
    of collection never counts as a full day. Values are (lo, hi_inclusive, days)."""
    ly = week_start - timedelta(days=364)

    def window(lo: date, hi_exclusive: date, min_days: int):
        days = data_days(panel_daily, lo, hi_exclusive)
        if len(days) < min_days or panel_daily.get(lo - timedelta(days=1), 0.0) <= 0.0:
            return None
        return (lo, hi_exclusive - timedelta(days=1), days)

    return {
        "week": window(ly, ly + timedelta(days=7), 7),
        "centered": window(ly - timedelta(days=14), ly + timedelta(days=21), YOY_CENTERED_MIN_DAYS),
    }


def headline_stats(week_kwh: float, last_week_kwh: float, trailing12_avg_kwh: float,
                   long_avg_week_kwh: float,
                   week_cat: dict[str, float], last_week_cat: dict[str, float]) -> dict:
    """Block 1's numbers. `long_avg_week_kwh` is the average WEEK over the
    trailing 52 weeks of data (until 2026-11-13 this compared the week against
    an average MONTH, so every delta read about -70%). Every figure here is
    HOUSE-ONLY: the caller passes the panel total minus the car's circuit, and the
    car is reported separately (car_stats). Largest mover excludes "Unmonitored"
    (a metering accounting row, not a category a reader can act on) and "Car" (it
    is not house energy, and charging timing would swamp every other mover)."""
    movers = {c: week_cat.get(c, 0.0) - last_week_cat.get(c, 0.0)
             for c in (set(week_cat) | set(last_week_cat)) - {"Unmonitored", "Car"}}
    top_mover = max(movers, key=lambda c: abs(movers[c])) if movers else None
    if top_mover is not None and movers[top_mover] == 0.0:
        top_mover = None   # a flat week — nothing actually moved, don't name one arbitrarily
    return {
        "kwh": week_kwh,
        "cost": cost_n_days(week_kwh, 7),
        "delta_vs_last_week_pct": _pct_delta(week_kwh, last_week_kwh),
        "delta_vs_12wk_pct": _pct_delta(week_kwh, trailing12_avg_kwh),
        "delta_vs_long_pct": _pct_delta(week_kwh, long_avg_week_kwh),
        "top_mover": top_mover,
        "top_mover_delta_kwh": movers.get(top_mover, 0.0) if top_mover else 0.0,
    }


# ---------- Task 4: WeeklyContext orchestration ----------


@dataclass
class WeeklyContext:
    """Everything the weekly-briefing renders need. `week_start` is the target
    week's Monday; `rows`/`panel_daily` span the full fetch window (98 days, or
    12 months back from the target week's month if that's earlier) so the
    12-week trend, 12-month trend, and HVAC's month-over-month (Task 7) can all
    be derived without a second Influx round trip. The headline (kwh, cost and
    every delta) and the yoy kWh are HOUSE-only (panel minus the car's circuit);
    the car is `car`. usage_rows run house categories, Unmonitored, then Car."""
    week_start: date
    rows: list[tuple[str, date, float]]
    panel_daily: dict[date, float]
    day_cat: dict[date, dict[str, float]]
    categories: list[str]
    headline: dict
    usage_rows: list[dict]
    week_by_day: list[tuple[date, dict[str, float]]]
    trend: list[tuple[date, dict[str, float]]]
    month_trend: list[tuple[date, dict[str, float]]]
    # kWh per hvac_mode for the target week and the prior week (Monday-Monday
    # Pacific). Empty when the hvac_mode query failed; zero-filled when it
    # simply returned no rows. render_hvac_split_block shows nothing for either.
    hvac_modes: dict[str, float] = field(default_factory=dict)
    hvac_modes_prev: dict[str, float] = field(default_factory=dict)
    # Mean outdoor temp (°F) for the target week and the prior week, from the
    # `weather` measurement. None when there is no weather data or the query failed.
    temp_f: float | None = None
    temp_f_prev: float | None = None
    # Weeks of data behind the long-run "avg week" baseline (<= 52); names the column.
    long_weeks: int = 0
    # Year-over-year comparisons for the headline; each None until last year's
    # data exists. {"week"|"centered": {"lo", "hi", "kwh"} | None}
    yoy: dict = field(default_factory=dict)
    # The car (CHARGE_CIRCUIT) on its own line: car_stats(). Empty = no car line.
    car: dict = field(default_factory=dict)
    # The car's month and year to date: car_period_stats(). Empty = no month/year line.
    car_periods: dict = field(default_factory=dict)
    # kWh of each dryer_event started in the target week. Empty = no dryer line.
    dryer_kwh: list[float] = field(default_factory=list)

    @property
    def date_str(self) -> str:
        week_end = self.week_start + timedelta(days=6)
        return f'{self.week_start.strftime("%b %-d")}–{week_end.strftime("%b %-d, %Y")}'


def build_weekly_context(query_api, week_start: date) -> WeeklyContext:
    """Window conventions:
      TARGET WEEK  = [week_start, week_start+7)              Monday-Sunday
      TARGET MONTH = the calendar month containing the target week's Sunday
                    (matches mom_comparison's anchor in the HVAC block)
      FETCH        = [min(week_start-98, target_month_start-12mo, week_start-379), week_start+7)
                    14 weeks back covers the 12-week trend (block 3) and the
                    2-month look-back for HVAC month-over-month (Task 7); 12
                    months back covers the 12-month trend (block 3b); 379 days
                    back covers last year's week and the five weeks centred on
                    it — whichever reaches furthest is the actual fetch start
    """
    week_end = week_start + timedelta(days=6)
    target_month_start = date(week_end.year, week_end.month, 1)
    trailing12_month_starts = trailing_month_starts(target_month_start, 12)

    # 379 days back = last year's week (364) + the two weeks before it (14) + the
    # day before that (1), which yoy_windows needs to rule out a partial first day.
    fetch_start_date = min(week_start - timedelta(days=98), trailing12_month_starts[0],
                           week_start - timedelta(days=379))
    fetch_start = flux_ts(local_day_utc_range(fetch_start_date)[0])
    fetch_stop = flux_ts(local_day_utc_range(week_start + timedelta(days=7))[0])

    rows = query_daily_circuit_counter_kwh(query_api, fetch_start, fetch_stop)
    panel_daily = dict(query_daily_panel_kwh(query_api, fetch_start, fetch_stop))
    day_cat = category_day_kwh(rows, bucket=weekly_bucket)
    categories = _all_categories()
    for name in stray_car_circuits(rows):
        logger.warning("weekly briefing: %r matches the Car pattern but is not CHARGE_CIRCUIT %r; counted as house",
                       name, CHARGE_CIRCUIT)
    car_daily: dict[date, float] = {}
    for name, day, kwh in rows:
        if name == CHARGE_CIRCUIT:
            car_daily[day] = car_daily.get(day, 0.0) + kwh
    house = house_daily(panel_daily, car_daily)

    last_week_start = week_start - timedelta(days=7)
    this_week_cat = week_totals(day_cat, week_start)
    last_week_cat = week_totals(day_cat, last_week_start)
    trailing12_starts = trailing_week_starts(week_start, 12)

    # Panel total (Unmonitored's basis) vs house (panel minus the car): the
    # headline and every delta in it are house; the car is its own line.
    week_panel_kwh = _sum_days(panel_daily, week_start, week_start + timedelta(days=7))
    week_house_kwh = max(0.0, _sum_days(house, week_start, week_start + timedelta(days=7)))
    last_week_house_kwh = max(0.0, _sum_days(house, last_week_start, week_start))
    trailing12_house = [max(0.0, _sum_days(house, ws, ws + timedelta(days=7)))
                        for ws in trailing12_starts]
    trailing12_avg_house = sum(trailing12_house) / len(trailing12_house) if trailing12_house else 0.0

    # Long-run baseline: the average week over the 52 weeks before the target
    # week, counting only days that have data.
    long_days = data_days(panel_daily, week_start - timedelta(days=364), week_start)
    long_weeks = round(len(long_days) / 7)
    yoy_win = yoy_windows(panel_daily, week_start)

    def cat_daily(cat: str) -> dict[date, float]:
        return {d: cats.get(cat, 0.0) for d, cats in day_cat.items()}

    # Per-day panel minus every known circuit, unfloored: a period's Unmonitored
    # is floored once, on the period's sum (as unmonitored_kwh does).
    unmon_daily = {d: kwh - sum(day_cat.get(d, {}).values()) for d, kwh in panel_daily.items()}

    def yoy_pct(current: float, daily: dict[date, float]) -> float | None:
        win = yoy_win["week"]
        if win is None:
            return None
        return _pct_delta_honest(current, max(0.0, sum(daily.get(d, 0.0) for d in win[2])))

    headline = headline_stats(week_house_kwh, last_week_house_kwh, trailing12_avg_house,
                              avg_week_kwh(house, long_days), this_week_cat, last_week_cat)

    yoy: dict = {}
    for key, win in yoy_win.items():
        if win is None:
            yoy[key] = None
            continue
        lo, hi, days = win
        kwh = (sum(house.get(d, 0.0) for d in days) if key == "week"
               else avg_week_kwh(house, days))
        yoy[key] = {"lo": lo, "hi": hi, "kwh": kwh}

    circuit_totals = circuit_week_totals(rows, week_start)
    def category_row(cat: str) -> dict:
        kwh = this_week_cat.get(cat, 0.0)
        wk12 = [week_totals(day_cat, ws).get(cat, 0.0) for ws in trailing12_starts]
        avg12 = sum(wk12) / len(wk12) if wk12 else 0.0
        daily = cat_daily(cat)
        return {
            "category": cat,
            "kwh": kwh,
            "cost": round(kwh * ENERGY_RATE, 2),
            "delta_week_pct": _pct_delta(kwh, last_week_cat.get(cat, 0.0)),
            "delta_12wk_pct": _pct_delta(kwh, avg12),
            "delta_long_pct": _pct_delta(kwh, avg_week_kwh(daily, long_days)),
            "delta_yoy_pct": yoy_pct(kwh, daily),
            "top_circuits": category_top_circuits(rows, week_start, cat, bucket=weekly_bucket),
        }

    # House categories, then Unmonitored, then the car last (it sits below zero
    # in the charts and is not part of the house total).
    usage_rows = [category_row(cat) for cat in categories if cat != "Car"]

    def unmon_week(ws: date) -> float:
        return unmonitored_kwh(_sum_days(panel_daily, ws, ws + timedelta(days=7)),
                               circuit_week_totals(rows, ws))

    def unmon_month(ms: date) -> float:
        return unmonitored_kwh(_sum_days(panel_daily, ms, _month_end_exclusive(ms)),
                               circuit_month_totals(rows, ms))

    unmon = unmonitored_kwh(week_panel_kwh, circuit_totals)
    unmon_wk12 = [unmon_week(ws) for ws in trailing12_starts]
    unmon_avg12 = sum(unmon_wk12) / len(unmon_wk12) if unmon_wk12 else 0.0
    usage_rows.append({
        "category": "Unmonitored",
        "kwh": unmon,
        "cost": round(unmon * ENERGY_RATE, 2),
        "delta_week_pct": _pct_delta(unmon, unmon_week(last_week_start)),
        "delta_12wk_pct": _pct_delta(unmon, unmon_avg12),
        "delta_long_pct": _pct_delta(unmon, max(0.0, avg_week_kwh(unmon_daily, long_days))),
        "delta_yoy_pct": yoy_pct(unmon, unmon_daily),
        "top_circuits": [],
    })
    usage_rows.append(category_row("Car"))

    # Every chart period carries "Unmonitored" next to the circuit categories, so
    # a stacked bar adds up to the panel total the headline reports.
    week_by_day = []
    for i in range(7):
        d = week_start + timedelta(days=i)
        cats = {c: day_cat.get(d, {}).get(c, 0.0) for c in categories}
        cats["Unmonitored"] = max(0.0, unmon_daily.get(d, 0.0))
        week_by_day.append((d, cats))
    trend = [(ws, {**week_totals(day_cat, ws), "Unmonitored": unmon_week(ws)})
             for ws in trailing12_starts + [week_start]]
    month_trend = [(ms, {**month_totals(day_cat, ms), "Unmonitored": unmon_month(ms)})
                   for ms in trailing12_month_starts + [target_month_start]]

    try:
        day_temps = query_daily_temps_f(query_api, *(
            flux_ts(local_day_utc_range(d)[0])
            for d in (last_week_start, week_start + timedelta(days=7))))
    except Exception as e:
        logger.warning(f"daily weather query failed, heat / hot-water split left as labelled: {e}")
        day_temps = {}

    hvac_modes: dict[str, float] = {}
    hvac_modes_prev: dict[str, float] = {}
    try:
        this_start, this_stop = (flux_ts(local_day_utc_range(d)[0])
                                 for d in (week_start, week_start + timedelta(days=7)))
        prev_start = flux_ts(local_day_utc_range(last_week_start)[0])
        hvac_modes = mode_kwh(query_hvac_mode_intervals(query_api, this_start, this_stop), day_temps)
        hvac_modes_prev = mode_kwh(query_hvac_mode_intervals(query_api, prev_start, this_start), day_temps)
    except Exception as e:
        logger.warning(f"hvac_mode query failed, omitting heat-pump split: {e}")
        hvac_modes, hvac_modes_prev = {}, {}

    temp_f = temp_f_prev = None
    try:
        t_prev, t_this, t_stop = (flux_ts(local_day_utc_range(d)[0])
                                  for d in (last_week_start, week_start, week_start + timedelta(days=7)))
        temp_f = query_mean_temp_f(query_api, t_this, t_stop)
        temp_f_prev = query_mean_temp_f(query_api, t_prev, t_this)
    except Exception as e:
        logger.warning(f"weather query failed, omitting outdoor temperature: {e}")
        temp_f = temp_f_prev = None

    try:
        dryer_kwh = query_dryer_kwh(query_api, *(
            flux_ts(local_day_utc_range(d)[0]) for d in (week_start, week_start + timedelta(days=7))))
    except Exception as e:
        logger.warning(f"dryer_event query failed, omitting the dryer line: {e}")
        dryer_kwh = []

    return WeeklyContext(
        week_start=week_start, rows=rows, panel_daily=panel_daily, day_cat=day_cat,
        categories=categories, headline=headline, usage_rows=usage_rows,
        week_by_day=week_by_day, trend=trend, month_trend=month_trend,
        hvac_modes=hvac_modes, hvac_modes_prev=hvac_modes_prev,
        long_weeks=long_weeks, yoy=yoy, temp_f=temp_f, temp_f_prev=temp_f_prev,
        car=car_stats(car_daily, week_start), car_periods=car_period_stats(car_daily, week_end),
        dryer_kwh=dryer_kwh,
    )


def query_mean_temp_f(query_api, start: str, stop: str) -> float | None:
    """Mean outdoor temperature (°F) over [start, stop) from the hourly `weather`
    measurement. None when the window has no weather points."""
    flux = f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "weather" and r._field == "temp_f")
  |> mean()
'''
    for table in query_api.query(flux, org=INFLUXDB_ORG):
        for record in table.records:
            v = record.get_value()
            return None if v is None else float(v)
    return None


HW_MIN_INTERVALS = 260   # of 288 five-minute hvac_mode intervals (276 on a 23-hour day)


def _hourly_temp_flux(start: str, stop: str) -> str:
    return f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "weather" and r._field == "temp_f")
  |> filter(fn: (r) => exists r._value)
  |> keep(columns: ["_time", "_value"])
'''


def query_hourly_temp_f(query_api, start: str, stop: str) -> list[tuple[datetime, float]]:
    """Raw hourly outdoor temperatures (UTC times) in [start, stop). None values skipped."""
    out = []
    for table in query_api.query(_hourly_temp_flux(start, stop), org=INFLUXDB_ORG):
        for rec in table.records:
            if rec.get_value() is not None:
                out.append((rec.get_time(), float(rec.get_value())))
    return out


def query_daily_temps_f(query_api, start: str, stop: str) -> dict[date, float]:
    """Pacific-day mean outdoor temperature; days with < 20 hourly readings omitted.
    Bucketing is done in Python (rb.daily_mean_temps) so DST days are exact and testable."""
    return rb.daily_mean_temps(query_hourly_temp_f(query_api, start, stop), LOCAL_TZ)


def _daily_hot_water_flux(start: str, stop: str, fn: str) -> str:
    """`fn` is "sum" or "count". hvac_mode is stamped at interval start; aggregateWindow
    stamps each Pacific day at its stop, which _local_day maps back to the day."""
    return f'''import "timezone"
option location = timezone.location(name: "{LOCAL_TZ_NAME}")

from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "hvac_mode" and r._field == "energy_hot_water_kwh")
  |> filter(fn: (r) => exists r._value)
  |> aggregateWindow(every: 1d, fn: {fn}, createEmpty: false)
'''


def query_daily_hot_water_kwh(query_api, start: str, stop: str) -> dict[date, float]:
    """Hot-water kWh per Pacific day from hvac_mode, only for days with at least
    HW_MIN_INTERVALS classified intervals (a classifier outage would understate it)."""
    def by_day(fn: str) -> dict[date, float]:
        out = {}
        for table in query_api.query(_daily_hot_water_flux(start, stop, fn), org=INFLUXDB_ORG):
            for rec in table.records:
                out[_local_day(rec.get_time())] = float(rec.get_value() or 0.0)
        return out
    sums, counts = by_day("sum"), by_day("count")
    return {d: v for d, v in sums.items() if counts.get(d, 0) >= HW_MIN_INTERVALS}


def _merge_keyed(rows) -> list[tuple]:
    """Sum values sharing a key, ascending by key. Segment cuts land on window
    boundaries so collisions shouldn't arise — but sum rather than silently drop
    a day if one ever does."""
    acc: dict = {}
    for k, v in rows:
        acc[k] = acc.get(k, 0.0) + v
    return sorted(acc.items())


def _local_day(t: datetime) -> date:
    # aggregateWindow stamps each window at its STOP, i.e. local midnight of the next day
    return (t.astimezone(LOCAL_TZ) - timedelta(seconds=1)).date()


def query_total_kwh(query_api, start: str, stop: str) -> float:
    """Total grid consumption in kWh for the given range."""
    flux = f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "panel" and r._field == "grid_power_w")
  |> integral(unit: 1h)
  |> map(fn: (r) => ({{r with _value: r._value / 1000.0}}))
'''
    for table in query_api.query(flux, org=INFLUXDB_ORG):
        for record in table.records:
            return round(record.get_value(), 2)
    return 0.0


_BUCKET_RULES: list[tuple[str, re.Pattern]] | None = None
_BUCKET_DEFAULT: str = "Else"

_FALLBACK_RULES = [
    ("Lights",     r"Light"),
    ("HVAC",       r"Heat pump|Auxiliary"),
    ("Car",        r"Tesla|Car Charger|\bEV\b"),
    ("Appliances", r"Kitchen|Oven|Dishwasher|Refrigerator|Fridge|Microwave|Range|Washer|Dryer|Laundry|Beverage|Freezer"),
]


def _load_bucket_rules() -> tuple[list[tuple[str, re.Pattern]], str]:
    """Load (compiled) bucket rules from categories.json, with a fallback."""
    global _BUCKET_RULES, _BUCKET_DEFAULT
    if _BUCKET_RULES is not None:
        return _BUCKET_RULES, _BUCKET_DEFAULT
    cats_path = Path(__file__).parent / "categories.json"
    try:
        cfg = json.loads(cats_path.read_text())
        _BUCKET_DEFAULT = cfg.get("default", "Else")
        _BUCKET_RULES = [
            (r["category"], re.compile(r["pattern"], re.IGNORECASE))
            for r in cfg.get("rules", [])
        ]
    except (OSError, json.JSONDecodeError, KeyError) as e:
        logger.warning(f"categories.json unavailable, using fallback buckets: {e}")
        _BUCKET_RULES = [(c, re.compile(p, re.IGNORECASE)) for c, p in _FALLBACK_RULES]
    return _BUCKET_RULES, _BUCKET_DEFAULT


def query_daily_panel_kwh(query_api, start: str, stop: str) -> list[tuple[date, float]]:
    """Daily grid kWh via per-local-day integral. One record per local calendar day."""
    flux = f'''
import "timezone"
option location = timezone.location(name: "{LOCAL_TZ_NAME}")

from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "panel" and r._field == "grid_power_w")
  |> aggregateWindow(
       every: 1d,
       fn: (column, tables=<-) => tables |> integral(unit: 1h, column: column),
       createEmpty: true)
  |> map(fn: (r) => ({{r with _value: (if exists r._value then r._value else 0.0) / 1000.0}}))
'''
    out: list[tuple[date, float]] = []
    for table in query_api.query(flux, org=INFLUXDB_ORG):
        for record in table.records:
            t = record.get_time().astimezone(LOCAL_TZ)
            # aggregateWindow stamps each window at its STOP, i.e. local midnight of the next day
            day = (t - timedelta(seconds=1)).date()
            out.append((day, record.get_value() or 0.0))
    return out


def add_months(year: int, month: int, delta: int) -> tuple[int, int]:
    """Add `delta` calendar months to (year, month). Handles negative deltas."""
    total = year * 12 + (month - 1) + delta
    return total // 12, total % 12 + 1


def _month_end_exclusive(month_start: date) -> date:
    """First day of the month after month_start."""
    y, m = add_months(month_start.year, month_start.month, 1)
    return date(y, m, 1)


# ---------- retained utilities from the old daily report (used by the
# category/headline grouping helpers above and by the render functions below;
# the rest of the old daily-report pipeline was retired in Task 5) ----------


def cost_n_days(kwh: float, days: int) -> float:
    """Total cost for `days` days at `kwh` energy (energy + N × base)."""
    return round(kwh * ENERGY_RATE + days * BASE_CHARGE_DAILY, 2)


def display_bucket(name: str) -> str:
    """Roll up raw circuit name into a coarse display bucket (categories.json)."""
    rules, default = _load_bucket_rules()
    for category, pat in rules:
        if pat.search(name):
            return category
    return default


def weekly_bucket(name: str) -> str:
    """display_bucket for the weekly briefing: "Car" is exactly the charger
    circuit (CHARGE_CIRCUIT), never the categories.json Car regex, so the
    briefing and charge_detector count the same energy. Another circuit the
    regex calls Car falls to the default bucket."""
    if name == CHARGE_CIRCUIT:
        return "Car"
    bucket = display_bucket(name)
    if bucket == "Car":
        return _load_bucket_rules()[1]
    return bucket


def stray_car_circuits(rows: list[tuple[str, date, float]]) -> list[str]:
    """Circuits the Car regex matches that are not the charger, i.e. the ones
    weekly_bucket moves out of Car. Sorted, unique."""
    return sorted({name for name, _day, _kwh in rows
                   if display_bucket(name) == "Car" and name != CHARGE_CIRCUIT})


def _abs_kwh_tick(v: float, _pos) -> str:
    """Tick label for a kWh axis that runs below zero (the car): magnitudes only."""
    return f"{abs(v):g}"


def _abs_cost_tick(v: float, _pos) -> str:
    """Tick label for the $ twin axis: magnitudes only."""
    return f"${abs(v):,.2f}"


def _add_cost_axis(ax, label: str) -> None:
    """Add a secondary $ y-axis mirroring `ax`'s primary kWh axis, using the
    flat SCL rate (energy-only, no base charge). Call after the primary
    axis's data/margins are final so the twin's limits line up. Only calls
    methods on `ax` — matplotlib-agnostic, so a plain mock works in tests."""
    lo, hi = ax.get_ylim()
    ax2 = ax.twinx()
    ax2.set_ylim(lo * ENERGY_RATE, hi * ENERGY_RATE)
    ax2.set_ylabel(label)
    ax2.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(_abs_cost_tick))
    ax2.grid(False)


def _fig_to_b64(fig) -> str:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _chart_img(b64: str, alt: str) -> str:
    return (f'<img src="data:image/png;base64,{b64}" alt="{alt}" '
            f'style="width:100%;max-width:560px;display:block;margin:8px 0;">')


def _delta_arrow(current: float, baseline: float) -> str:
    if baseline == 0 or current == 0:
        return ""
    pct = (current - baseline) / baseline * 100
    arrow, color = ("&uarr;", "#e74c3c") if pct > 0 else ("&darr;", "#27ae60")
    return (f' <span style="color:{color};font-size:12px;font-weight:500;">'
            f'{arrow}{abs(pct):.0f}% vs yesterday</span>')


def seconds_until_hour(hour: int) -> float:
    """Seconds until the next occurrence of `hour` in local time."""
    now = datetime.now()
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def send_email(html: str, subject: str):
    """Send report email via Resend API. DRY_RUN=1 logs instead of sending —
    used for read-only dry-runs against real data (#16 gap check) and is
    useful permanently for any manual on-demand run."""
    if os.getenv("DRY_RUN", "0").lower() not in ("0", "false", "no"):
        logger.info(f"DRY_RUN: would send '{subject}' ({len(html)} chars html)")
        return
    resp = httpx.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
        json={
            "from": REPORT_FROM,
            "to": [REPORT_EMAIL],
            "subject": subject,
            "html": html,
            "text": html_to_text(html),
        },
        timeout=30.0,
    )
    resp.raise_for_status()
    logger.info(f"Email sent to {REPORT_EMAIL}: {resp.json().get('id')}")


# ---------- Task 5: weekly briefing blocks 1-4, wiring ----------


CATEGORY_COLORS = {
    "Lights": "#f1c40f", "HVAC": "#e74c3c", "Car": "#3498db",
    "Appliances": "#9b59b6", "Else": "#16a085", "Unmonitored": "#95a5a6",
}


def long_avg_label(ctx: WeeklyContext) -> str:
    """Names the long-run baseline by the weeks of data actually behind it:
    "52-wk avg" with a full year, "44-wk avg" while history is still accruing."""
    return f"{ctx.long_weeks}-wk avg" if ctx.long_weeks else "long-run avg"


def render_yoy_line(ctx: WeeklyContext) -> str:
    """Headline's second line: this week against the same week last year and
    against the average week of the five weeks centred on it. Period named,
    absolute delta first. Empty until last year's data exists."""
    this = ctx.headline["kwh"]
    parts = []
    for key, name in (("week", "Same week last year"), ("centered", "Typical week around then")):
        w = (ctx.yoy or {}).get(key)
        if not w:
            continue
        pct = _delta_arrow_pct(_pct_delta_honest(this, w["kwh"]), "")
        parts.append(f'{name} ({range_label(w["lo"], w["hi"])}): {w["kwh"]:.1f} kWh, '
                     f'{this - w["kwh"]:+.1f} kWh{pct}.')
    if not parts:
        return ""
    return f'\n<p style="font-size:13px;color:#444;">{" ".join(parts)}</p>'


def render_car_line(ctx: WeeklyContext) -> str:
    """The car's own line under the house headline: kWh and $, change vs last
    week (kWh, then %), 12-week average. build_weekly_context always fills
    ctx.car (zeros when nothing charged), so "no car line" means no charging
    this week (kWh rounds to 0.0), whatever last week or the 12-week average
    held, not an empty dict."""
    c = ctx.car
    if not c or round(c["kwh"], 1) == 0:
        return ""
    if round(c["delta_kwh"], 1) == 0:   # flat: no sign, percent or arrow
        change = "&plusmn;0.0 kWh vs last week"
    else:
        change = f'{c["delta_kwh"]:+.1f} kWh vs last week{_delta_arrow_pct(c["delta_pct"], "")}'
    return (f'\n<p style="font-size:13px;color:#444;">Car (EV charging, not in the house figures): '
            f'<strong>{c["kwh"]:.1f} kWh</strong> (${c["cost"]:.2f}), {change} '
            f'&middot; 12-wk avg {c["avg12_kwh"]:.1f} kWh.</p>')


def _car_year_label(lo: date, partial: bool) -> str:
    return f'{lo.year} since {lo.strftime("%b %-d")}' if partial else f'{lo.year}'


def render_car_period_line(ctx: WeeklyContext) -> str:
    """The car's month and year to date, under the weekly car line, plus the
    finished month's (and year's) totals just after it ends. Stands alone: it
    shows on a week with no charging, when render_car_line is hidden. Hidden
    without data or when every kWh in it rounds to 0.0."""
    p = ctx.car_periods
    if not p:
        return ""
    closed_month, closed_year = p["closed_month"], p["closed_year"]
    figures = [p["month_kwh"], p["prev_kwh"], p["year_kwh"]]
    figures += [c["kwh"] for c in (closed_month, closed_year) if c]
    if all(round(kwh, 1) == 0 for kwh in figures):
        return ""
    month = range_label(p["month_lo"], p["month_hi"]).rsplit(",", 1)[0]
    prev = range_label(p["prev_lo"], p["prev_hi"]).rsplit(",", 1)[0]
    text = (f'Car in {p["month_lo"].strftime("%B")} ({month}): '
            f'<strong>{p["month_kwh"]:.1f} kWh</strong> (${p["month_cost"]:,.2f}); '
            f'{prev}: {p["prev_kwh"]:.1f} kWh. '
            f'{_car_year_label(p["year_lo"], p["year_partial"])}: '
            f'<strong>{p["year_kwh"]:,.0f} kWh</strong> (${p["year_cost"]:,.2f}).')
    if closed_month:
        text += (f' All of {closed_month["lo"].strftime("%B")}: '
                 f'<strong>{closed_month["kwh"]:.1f} kWh</strong> (${closed_month["cost"]:,.2f}).')
    if closed_year:
        text += (f' All of {_car_year_label(closed_year["lo"], closed_year["partial"])}: '
                 f'<strong>{closed_year["kwh"]:,.0f} kWh</strong> (${closed_year["cost"]:,.2f}).')
    return f'\n<p style="font-size:13px;color:#444;">{text}</p>'


def render_headline(ctx: WeeklyContext) -> str:
    h = ctx.headline
    week_delta = _delta_arrow_pct(h["delta_vs_last_week_pct"], " vs last week")
    avg_delta = _delta_arrow_pct(h["delta_vs_12wk_pct"], " vs 12-wk avg")
    long_delta = _delta_arrow_pct(h["delta_vs_long_pct"], f" vs {long_avg_label(ctx)}")
    mover = (f' The biggest mover was <strong>{_esc(h["top_mover"])}</strong> '
            f'({h["top_mover_delta_kwh"]:+.1f} kWh vs last week).'
            if h["top_mover"] else "")
    return f'''<h2>Weekly Energy Report &mdash; {ctx.date_str}</h2>
<p style="font-size:15px;">
<strong>House: {h["kwh"]:.1f} kWh</strong> (${h["cost"]:.2f}){week_delta}{avg_delta}{long_delta}.{mover}
</p>{render_yoy_line(ctx)}{render_car_line(ctx)}{render_car_period_line(ctx)}'''


def _delta_arrow_pct(pct: float | None, suffix: str) -> str:
    if pct is None:
        return ""
    arrow, color = ("&uarr;", "#e74c3c") if pct > 0 else ("&darr;", "#27ae60")
    return (f' <span style="color:{color};font-size:13px;font-weight:500;">'
           f'{arrow}{abs(pct):.0f}%{suffix}</span>')


CAR_LEGEND = "Car ↓"
# Reader-facing names; the data key stays "Unmonitored".
DISPLAY_NAMES = {"Unmonitored": "Washer/dryer/sub-panel"}


def display_name(cat):
    return DISPLAY_NAMES.get(cat, cat)


def stack_series(periods: list[dict[str, float]], categories: list[str]) -> list[tuple[str, list[float]]]:
    """Pure: the (name, values) series a stacked chart draws. House first, bottom
    to top — the circuit categories in display order ("Car" skipped), then
    "Unmonitored" — so the bar's height above zero is the house total. The car
    comes last with negated values, so it hangs below zero. A series that is
    zero in every period is left out: the legend lists exactly what is drawn,
    nothing else."""
    out = []
    for cat in [c for c in categories if c != "Car"] + ["Unmonitored"]:
        vals = [max(0.0, p.get(cat, 0.0)) for p in periods]
        if any(vals):
            out.append((cat, vals))
    car = [-max(0.0, p.get("Car", 0.0)) for p in periods]
    if any(car):
        out.append(("Car", car))
    return out


def _draw_stacked(ax, labels: list[str], periods: list[dict[str, float]],
                  categories: list[str], width: float) -> None:
    """Stacked bars + x labels + legend. House stacks upward from zero; the car
    hangs below it on the same axis, with a zero line between. The legend is one
    row above the plot area, so it can never cover a bar, and it reads left to
    right in the order the bars stack (house bottom to top, then the car)."""
    x = list(range(len(labels)))
    up = [0.0] * len(labels)
    down = [0.0] * len(labels)
    series = stack_series(periods, categories)
    for cat, vals in series:
        if cat == "Car":
            ax.bar(x, vals, bottom=down, width=width,
                   color=CATEGORY_COLORS.get(cat, "#888"), label=CAR_LEGEND)
            down = [b + v for b, v in zip(down, vals)]
        else:
            ax.bar(x, vals, bottom=up, width=width,
                   color=CATEGORY_COLORS.get(cat, "#888"), label=display_name(cat))
            up = [b + v for b, v in zip(up, vals)]
    if any(cat == "Car" for cat, _ in series):
        ax.axhline(0, color="#3f3f46", linewidth=1)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(_abs_kwh_tick))
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=8, rotation=45, ha="right")
    ax.grid(True, alpha=0.3, axis="y")
    ax.set_axisbelow(True)
    if series:
        ax.legend(loc="lower center", bbox_to_anchor=(0.5, 1.0), ncol=len(series),
                  fontsize=8, frameon=False, columnspacing=1.4, handlelength=1.2)


def render_week_by_day_chart(ctx: WeeklyContext) -> str:
    """Block 2 — 7 bars stacked by category."""
    if not ctx.week_by_day:
        return ""
    labels = [d.strftime("%a %-m/%-d") for d, _ in ctx.week_by_day]
    fig, ax = plt.subplots(figsize=(7, 3.4), dpi=120)
    _draw_stacked(ax, labels, [cats for _, cats in ctx.week_by_day], ctx.categories, 0.6)
    ax.set_ylabel("kWh")
    _add_cost_axis(ax, "$")
    fig.tight_layout()
    b64 = _fig_to_b64(fig)
    return f'<h3>This week by day</h3>\n{_chart_img(b64, "This week by day, by category")}'


def render_12wk_trend_chart(ctx: WeeklyContext) -> str:
    """Block 3 — stacked histogram of weekly totals by category, 13 weeks
    (12 trailing + the target week) so direction and composition read in one
    image."""
    if not ctx.trend:
        return ""
    labels = [ws.strftime("%-m/%-d") for ws, _ in ctx.trend]
    fig, ax = plt.subplots(figsize=(7, 3.2), dpi=120)
    _draw_stacked(ax, labels, [totals for _, totals in ctx.trend], ctx.categories, 0.7)
    ax.set_ylabel("kWh / week")
    _add_cost_axis(ax, "$ / week")
    fig.tight_layout()
    b64 = _fig_to_b64(fig)
    return f'<h3>12-week trend</h3>\n{_chart_img(b64, "12-week trend by category")}'


def render_12mo_trend_chart(ctx: WeeklyContext) -> str:
    """Block 3b — stacked histogram of monthly totals by category, 13 months
    (12 trailing + the calendar month containing the target week) so long-run
    direction and composition read in one image. Early months read as
    near-zero/zero until a full year of collector history accrues (collection
    started 2025-12-26). The rightmost bar is labeled "(MTD)" when the target
    week doesn't reach the end of its calendar month, so a partial month never
    reads as a real dip."""
    if not ctx.month_trend:
        return ""
    target_month_start, _ = ctx.month_trend[-1]
    target_month_end = _month_end_exclusive(target_month_start) - timedelta(days=1)
    is_partial = (ctx.week_start + timedelta(days=6)) < target_month_end
    labels = [ms.strftime("%b '%y") for ms, _ in ctx.month_trend]
    if is_partial:
        labels[-1] += " (MTD)"
    fig, ax = plt.subplots(figsize=(7, 3.2), dpi=120)
    _draw_stacked(ax, labels, [totals for _, totals in ctx.month_trend], ctx.categories, 0.7)
    ax.set_ylabel("kWh / month")
    _add_cost_axis(ax, "$ / month")
    fig.tight_layout()
    b64 = _fig_to_b64(fig)
    return f'<h3>12-month trend</h3>\n{_chart_img(b64, "12-month trend by category")}'


def render_usage_table(ctx: WeeklyContext) -> str:
    """Block 4 — one table replacing the old cost-breakdown + top-circuits
    sections. Per-category cost is energy-only (kWh * ENERGY_RATE); the base
    service charge isn't attributable to a category and only appears in the
    headline's whole-week cost."""
    def pct_cell(pct: float | None) -> str:
        if pct is None:
            return "&mdash;"
        arrow, color = ("&uarr;", "#e74c3c") if pct > 0 else ("&darr;", "#27ae60")
        return f'<span style="color:{color};">{arrow}{abs(pct):.0f}%</span>'

    yoy_week = (ctx.yoy or {}).get("week")
    ncols = 7 if yoy_week else 6
    rows_html = []
    for r in ctx.usage_rows:
        yoy_cell = f'<td>{pct_cell(r.get("delta_yoy_pct"))}</td>' if yoy_week else ""
        rows_html.append(
            f'<tr><td>{_esc("Car (EV charging)" if r["category"] == "Car" else display_name(r["category"]))}</td><td>{r["kwh"]:.1f}</td><td>${r["cost"]:.2f}</td>'
            f'<td>{pct_cell(r["delta_week_pct"])}</td><td>{pct_cell(r["delta_12wk_pct"])}</td>'
            f'<td>{pct_cell(r["delta_long_pct"])}</td>{yoy_cell}</tr>'
        )
        if r["top_circuits"]:
            nested = ", ".join(f'{_esc(name)} ({kwh:.1f} kWh)' for name, kwh in r["top_circuits"])
            rows_html.append(
                f'<tr><td colspan="{ncols}" style="padding:6px 12px;border-bottom:1px solid #eee;font-size:11px;color:#888;padding-left:24px;">'
                f'{nested}</td></tr>'
            )
    yoy_head = (f'<th>vs {range_label(yoy_week["lo"], yoy_week["hi"])}</th>' if yoy_week else "")
    return f'''<h3>Usage by category</h3>
<table>
<tr><th>Category</th><th>kWh</th><th>Cost</th><th>vs last wk</th><th>vs 12-wk avg</th><th>vs {long_avg_label(ctx)}</th>{yoy_head}</tr>
{"".join(rows_html)}
</table>'''


def query_dryer_kwh(query_api, start: str, stop: str) -> list[float]:
    """kWh of each dryer_event (laundry_detector) that started in [start, stop)."""
    flux = f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "dryer_event" and r._field == "energy_kwh")
'''
    return [rec.get_value() for table in query_api.query(flux, org=INFLUXDB_ORG)
            for rec in table.records]


def render_dryer_line(ctx: WeeklyContext) -> str:
    """The dryer's share of the Washer/dryer/sub-panel row above it. Short
    top-ups add their energy but are not counted as loads."""
    if not ctx.dryer_kwh:
        return ""
    loads = sum(k >= laundry.LOAD_MIN_KWH for k in ctx.dryer_kwh)
    kwh = sum(ctx.dryer_kwh)
    return (f'<p style="font-size:13px;color:#444;">Dryer: <strong>{loads} load{"" if loads == 1 else "s"}, '
            f'{kwh:.1f} kWh</strong> (${kwh * ENERGY_RATE:.2f}), part of '
            f'{display_name("Unmonitored")}.</p>')


def mom_comparison(day_cat: dict[date, dict[str, float]], as_of: date,
                   category: str) -> tuple[float, float]:
    """(this-month-to-date, same-cutoff last month) kWh for `category` — both
    covering day 1 through as_of.day of their respective months, so a
    16-days-in month compares fairly against a full 30-day one instead of
    against a partial vs. complete mismatch."""
    this_start = as_of.replace(day=1)

    def total(lo: date, hi: date) -> float:
        return sum(cats.get(category, 0.0) for d, cats in day_cat.items() if lo <= d <= hi)

    this_month = total(this_start, as_of)

    prev_y, prev_m = add_months(as_of.year, as_of.month, -1)
    prev_start = date(prev_y, prev_m, 1)
    prev_cutoff = min(as_of.day, calendar.monthrange(prev_y, prev_m)[1])
    prev_end = date(prev_y, prev_m, prev_cutoff)
    last_month = total(prev_start, prev_end)

    return this_month, last_month


def render_hvac_block(ctx: WeeklyContext) -> str:
    """Block 5 — HVAC by day (this week), week-over-week, month-over-month.
    Renders without a hot-water/space-conditioning split; gains a row when
    that detector work (out of scope here) lands."""
    hvac_by_day = [cats.get("HVAC", 0.0) for _, cats in ctx.week_by_day]
    if not any(hvac_by_day):
        return ""
    labels = [d.strftime("%a") for d, _ in ctx.week_by_day]
    fig, ax = plt.subplots(figsize=(7, 2.8), dpi=120)
    x = list(range(len(labels)))
    ax.bar(x, hvac_by_day, width=0.6, color=CATEGORY_COLORS["HVAC"])
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.set_ylabel("kWh")
    ax.grid(True, alpha=0.3, axis="y")
    ax.set_axisbelow(True)
    _add_cost_axis(ax, "$")
    fig.tight_layout()
    b64 = _fig_to_b64(fig)

    week_end = ctx.week_start + timedelta(days=6)
    this_week = sum(hvac_by_day)
    last_week = week_totals(ctx.day_cat, ctx.week_start - timedelta(days=7)).get("HVAC", 0.0)
    this_month, last_month = mom_comparison(ctx.day_cat, week_end, "HVAC")

    # Name both month-to-date periods: "vs last month" hid that it is the same
    # days 1..N of the prior month, not the whole month.
    prev_y, prev_m = add_months(week_end.year, week_end.month, -1)
    prev_cutoff = min(week_end.day, calendar.monthrange(prev_y, prev_m)[1])
    this_label = range_label(week_end.replace(day=1), week_end).rsplit(",", 1)[0]
    prev_label = range_label(date(prev_y, prev_m, 1), date(prev_y, prev_m, prev_cutoff)).rsplit(",", 1)[0]
    wow = _delta_arrow_pct(_pct_delta(this_week, last_week), " vs last week")
    mom = _delta_arrow_pct(_pct_delta(this_month, last_month), f" vs {prev_label}")
    return f'''<h3>HVAC</h3>
{_chart_img(b64, "HVAC by day this week")}
<p style="font-size:13px;color:#444;">
{this_week:.1f} kWh this week{wow} &middot; {this_month:.1f} kWh {this_label}{mom}
</p>{render_outdoor_line(ctx)}'''


def render_outdoor_line(ctx: WeeklyContext) -> str:
    """Outdoor temperature as context for the HVAC numbers. Deliberately states
    the weather and no "expected kWh": weekly heat energy vs heating degree days
    fits at only R² 0.62 on Jan–Nov 2026 data, so a weather-adjusted figure
    would mislead. Empty without weather data for the target week."""
    if ctx.temp_f is None:
        return ""
    prev = f", {ctx.temp_f_prev:.0f}&deg;F last week" if ctx.temp_f_prev is not None else ""
    return (f'\n<p style="font-size:13px;color:#444;">'
            f'Outdoors: {ctx.temp_f:.0f}&deg;F average this week{prev}.</p>')


HVAC_MODES = ("heat", "cool", "hot_water", "idle", "ambiguous")


def mode_kwh(intervals: list[dict], temps: dict[date, float] | None = None) -> dict[str, float]:
    """Pure: kWh per hvac_mode over `intervals`. Always returns every mode (0.0 when
    absent); unknown modes are ignored. On Pacific days whose mean in `temps` is heating
    weather, heat and hot water go to "heat_hot_water": the classifier can't tell them
    apart there. Days without a temperature keep the split."""
    out = {m: 0.0 for m in (*HVAC_MODES, "heat_hot_water")}
    for i in intervals:
        mode = i.get("mode")
        if mode not in HVAC_MODES:
            continue
        if (temps and mode in ("heat", "hot_water")
                and rb.heating_weather(temps.get(i["start"].astimezone(LOCAL_TZ).date()))):
            mode = "heat_hot_water"
        out[mode] += i.get("energy_kwh") or 0.0
    return out


def render_hvac_split_block(ctx: WeeklyContext) -> str:
    """Heat pump kWh by mode (heat / cool / hot water / other) this week vs last.
    Empty when there is no hvac_mode data for the week."""
    cur, prev = ctx.hvac_modes, ctx.hvac_modes_prev
    total = sum(cur.values())
    if total == 0:
        return ""
    rows = [("Heat", ("heat",)), ("Heat + hot water", ("heat_hot_water",)), ("Cool", ("cool",)),
            ("Hot water", ("hot_water",)), ("Other", ("idle", "ambiguous"))]
    merged = bool(cur.get("heat_hot_water") or prev.get("heat_hot_water"))

    def shown(keys) -> bool:
        if keys == ("heat_hot_water",):
            return merged
        if merged and keys in (("heat",), ("hot_water",)):   # no warm days to split
            return any(cur.get(k) or prev.get(k) for k in keys)
        return True
    body = []
    for label, keys in rows:
        if not shown(keys):
            continue
        this_kwh = sum(cur.get(k, 0.0) for k in keys)
        last_kwh = sum(prev.get(k, 0.0) for k in keys)
        body.append(f'<tr><td>{label}</td><td>{this_kwh:.1f}</td>'
                    f'<td>{this_kwh / total * 100:.0f}%</td><td>{last_kwh:.1f}</td></tr>')
    note = (f'\n<p style="font-size:13px;color:#666;">On days averaging '
            f'{rb.HEATING_WEATHER_MAX_F:.0f}&deg;F or below, heating and hot water can&rsquo;t be '
            f'told apart, so they are one number.</p>') if merged else ""
    return f'''<h3>Heat pump by mode</h3>
<table class="summary">
<tr><th>Mode</th><th>kWh this week</th><th>% of total</th><th>kWh last week</th></tr>
{"".join(body)}
</table>{note}'''


def render_explore_links(ctx: WeeklyContext) -> str:
    """Closing section: deep links into the explorer for this week."""
    def a(url: str, label: str) -> str:
        return f'<a href="{_html.escape(url, quote=True)}">{label}</a>'
    return (f'<h3>Explore in the dashboard</h3>\n'
            f'<p>{a(week_link(ctx.week_start), "This week, all categories")}</p>\n'
            f'<p>{a(week_link(ctx.week_start, "HVAC"), "This week, HVAC only")}</p>\n'
            f'<p>{a(dash_url(DASHBOARD_URL, range_="1y"), "12-month trend")}</p>')


WEEKLY_SECTIONS = [render_headline, render_week_by_day_chart, render_12wk_trend_chart,
                  render_12mo_trend_chart, render_usage_table, render_dryer_line, render_hvac_block,
                  render_hvac_split_block, render_explore_links]


def build_weekly_html(ctx: WeeklyContext) -> str:
    body = "\n\n".join(s for s in (section(ctx) for section in WEEKLY_SECTIONS) if s)
    return wrap_email(body)


def generate_weekly_report(client: InfluxDBClient, week_start: date):
    """Build and send the Monday briefing for the week starting `week_start`."""
    ctx = build_weekly_context(client.query_api(), week_start)
    send_email(build_weekly_html(ctx), f"Weekly Energy Report — {ctx.date_str}")


# ---------- Task 10: daily anomaly check — wiring report_baseline into I/O ----------


def _day_coverage_flux(target_date: date) -> str:
    """circuit_1h is stop-stamped — a bucket at time T covers [T-1h, T) — so the
    query range must be shifted forward by one bucket period (same shift
    _counter_kwh_flux applies) for the 24 stamps counted here to actually cover
    [local midnight, local midnight+1d) for `target_date`.

    `distinct(column: "_time") |> count()` errors in real Influx ("count:
    unsupported aggregate column type time") -- map each distinct time to a
    plain int 1 and sum those instead (#16 Task 3b). `distinct(column:
    "_time")` also drops the `_time` column itself (the distinct values land
    in `_value`, time-typed), so the map must restore `_time` explicitly
    (`_time: r._value`) -- verified against real data: `{r with _value: 1}`
    (which relies on `_time` still being present) silently produced zero
    output rows for this measurement/field, even though the same pattern
    happened to work for status.sh's circuit/power_w query. Restoring `_time`
    explicitly is correct and non-empty in both cases."""
    period = ROLLUP_PERIOD[MEAS_1H]
    start, stop = local_day_utc_range(target_date)
    rng_start, rng_stop = _shift_ts(flux_ts(start), period), _shift_ts(flux_ts(stop), period)
    return f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {rng_start}, stop: {rng_stop})
  |> filter(fn: (r) => r._measurement == "{MEAS_1H}" and r._field == "{COUNTER_FIELD}")
  |> filter(fn: (r) => exists r._value)
  |> group()
  |> distinct(column: "_time")
  |> map(fn: (r) => ({{_time: r._value, _value: 1}}))
  |> group()
  |> sum()
'''


def query_day_coverage(query_api, target_date: date) -> float:
    """Fraction of the 24 expected circuit_1h hours present for `target_date`
    (Pacific), across any circuit. Gates all anomaly alerting for the day —
    see report_baseline.day_coverage_ok."""
    for table in query_api.query(_day_coverage_flux(target_date), org=INFLUXDB_ORG):
        for rec in table.records:
            return min(1.0, (rec.get_value() or 0) / 24.0)
    return 0.0


@dataclass
class CategoryVerdict:
    category: str
    action: str                              # "skip" | "clear" | "judge"
    value: float = 0.0
    baseline: "rb.Baseline | None" = None
    result: "rb.AnomalyResult | None" = None  # floor already applied
    hvac: "rb.HvacJudgement | None" = None


def evaluate_day(target_date: date, day_cat: dict[date, dict[str, float]],
                 hot_water_daily: dict[date, float], temps: dict[date, float],
                 rate: float = ENERGY_RATE) -> list[CategoryVerdict]:
    """Pure: one verdict per category, in _all_categories() order. "skip" = too few
    baseline samples (state untouched); "clear" = Car under the full-charge cap;
    "judge" = result is final (statistical test AND $1.50 floor)."""
    sample_dates = rb.trailing_same_weekday_dates(target_date, 8)
    hvac_daily = {d: cats["HVAC"] for d, cats in day_cat.items() if "HVAC" in cats}
    out = []
    for category in _all_categories():
        samples = [day_cat[d][category] for d in sample_dates
                   if d in day_cat and category in day_cat[d]]
        if not rb.category_coverage_ok(len(samples)):
            out.append(CategoryVerdict(category, "skip"))
            continue
        value = day_cat.get(target_date, {}).get(category, 0.0)
        if category == "Car" and value <= EV_FULL_CHARGE_KWH:
            # EV charging is legitimately irregular day-to-day (the weekly
            # report excludes it from comparisons for the same reason) -- up
            # to a full charge's worth is normal any day, not an anomaly.
            out.append(CategoryVerdict(category, "clear", value))
            continue
        if category == "HVAC":
            j = rb.judge_hvac(target_date, hvac_daily, hot_water_daily, temps, rate)
            if j is not None:
                # baseline.median = the effective expected value, so value - median = combined;
                # mad=0/n=0 are placeholders and must not be read.
                out.append(CategoryVerdict(category, "judge", value,
                                           rb.Baseline(median=value - j.combined_kwh, mad=0.0, n=0),
                                           j.result, j))
                continue
        baseline = rb.compute_baseline(samples)
        result = rb.with_floor(rb.evaluate(value, baseline), value - baseline.median, rate)
        out.append(CategoryVerdict(category, "judge", value, baseline, result))
    return out


def _hvac_copy(target_date: date, value: float, age: str, hvac: "rb.HvacJudgement") -> str:
    """The HVAC block's comparison paragraphs: the headline excess, then one line per
    part saying what it was compared against and whether it counted."""
    c = hvac.combined_kwh
    usd = abs(c) * ENERGY_RATE
    more = "more" if c > 0 else "less"
    wd = target_date.strftime("%A")
    out = [f"<p>{age}HVAC used {value:.1f} kWh, {abs(c):.1f} kWh {more} than expected (${usd:.2f}).</p>"]
    for p in (hvac.space, hvac.hot_water, hvac.total):
        if p is None:
            continue
        label = "All HVAC" if p.name == "total" else "Heating and cooling (all HVAC except hot water)"
        verdict = "unusual" if p.result.is_anomalous else "within the normal range, not counted"
        if p.name == "hot_water":
            out.append(f"<p>Hot water: {p.value:.1f} kWh vs a normal {p.baseline.median:.1f} kWh "
                       f"for a {wd} &mdash; {verdict}.</p>")
        elif p.basis == "weather":
            out.append(f"<p>{label}: {p.value:.1f} kWh vs an "
                       f"average {p.baseline.median:.1f} kWh on {p.baseline.n} days at similar "
                       f"temperature (within {rb.SIMILAR_TEMP_F:.0f}&deg;F of {hvac.temp_f:.0f}&deg;F, "
                       f"last {rb.SIMILAR_LOOKBACK_DAYS} days) &mdash; {verdict}.</p>")
        else:
            out.append(f"<p>{label}: {p.value:.1f} kWh vs a "
                       f"normal {p.baseline.median:.1f} kWh for a {wd} (too few days at similar "
                       f"temperature to compare) &mdash; {verdict}.</p>")
    return "\n".join(out)


def render_anomaly_email(target_date: date,
                         alerts: list[tuple[str, float, "rb.Baseline", "rb.AnomalyResult"]],
                         top_circuits: dict[str, list[tuple[str, float]]],
                         mode_split: dict[str, float] | None = None,
                         episode_since: dict[str, date] | None = None,
                         hvac: "rb.HvacJudgement | None" = None) -> tuple[str, str]:
    """(subject, html). Subject carries the whole message — most days it's
    actionable without opening (spec: 'The anomaly email' > Content).
    `episode_since` maps category -> episode start; a missing category (or one
    starting on target_date) reads as new, otherwise "Day N since Mon D".
    `hvac`, when given, replaces the HVAC block's generic comparison with the
    split-and-compare copy (what the day was compared against, and the $ excess)."""
    episode_since = episode_since or {}
    wd = target_date.strftime("%A")

    def episode_days(cat: str) -> int:
        since = episode_since.get(cat)
        return (target_date - since).days + 1 if since else 1

    if len(alerts) == 1:
        cat, value, baseline, result = alerts[0]
        if cat == "HVAC" and hvac is not None:
            c = hvac.combined_kwh
            above = "above" if c > 0 else "below"
            subject = f"⚡ HVAC {abs(c):.1f} kWh {above} expected (${abs(c) * ENERGY_RATE:.2f})"
        elif result.pct is None:
            # Baseline median is 0 (e.g. a circuit that's normally idle on this
            # weekday) — a percentage vs. zero is undefined, so fall back to an
            # absolute comparison instead of rendering "inf%".
            subject = (f"⚡ {cat} {value:.1f} kWh vs a normal {baseline.median:.1f} kWh "
                      f"for a {target_date.strftime('%A')}")
        else:
            direction = "above" if value > baseline.median else "below"
            subject = (f"⚡ {cat} {result.pct:.0f}% {direction} normal for a "
                      f"{target_date.strftime('%A')}")
        if episode_days(cat) > 1:
            subject += f" · day {episode_days(cat)}"
    else:
        subject = f"⚡ Unusual usage: {', '.join(c for c, *_ in alerts)}"

    blocks = []
    for cat, value, baseline, result in alerts:
        circuits = ", ".join(f"{_esc(n)} ({k:.1f} kWh)" for n, k in top_circuits.get(cat, [])[:3])
        link = _html.escape(day_link(target_date, cat, drill=True), quote=True)
        split_line = ""
        if cat == "HVAC" and mode_split and any(mode_split.values()):
            if hvac is not None and hvac.total is not None:
                both = mode_split.get("heat", 0.0) + mode_split.get("hot_water", 0.0)
                split_line = (f'<p>Heat + hot water {both:.1f} kWh that day (in heating weather '
                              f'the two can&rsquo;t be told apart).</p>\n')
            else:
                split_line = (f'<p>Heat {mode_split.get("heat", 0.0):.1f} &middot; '
                              f'Cool {mode_split.get("cool", 0.0):.1f} &middot; '
                              f'Hot water {mode_split.get("hot_water", 0.0):.1f} kWh that day.</p>\n')
        n = episode_days(cat)
        age = ("<strong>NEW today</strong> &middot; " if n <= 1 else
               f"Day {n} since {episode_since[cat].strftime('%b %-d')} &middot; ")
        if cat == "HVAC" and hvac is not None:
            lead = _hvac_copy(target_date, value, age, hvac)
        else:
            lead = (f'<p>{age}{value:.1f} kWh vs a normal {baseline.median:.1f} kWh for a\n'
                    f'{wd} (${value * ENERGY_RATE:.2f}).</p>')
        blocks.append(f'''<h3>{_esc(cat)}</h3>
{lead}
{split_line}<p style="font-size:13px;color:#666;">Driven by: {circuits or "no single circuit stands out"}</p>
<p><a href="{link}">Open {_esc(cat)} on {target_date.strftime("%A")} in the dashboard</a></p>''')

    html = wrap_email(f'''<h2>Unusual usage &mdash; {target_date.strftime("%A, %B %-d")}</h2>
{"".join(blocks)}''')
    return subject, html


def generate_anomaly_check(client: InfluxDBClient, target_date: date):
    """Runs daily for `target_date` (the previous local day, at 07:00). Sends
    nothing on a normal day."""
    query_api = client.query_api()
    coverage = query_day_coverage(query_api, target_date)
    if not rb.day_coverage_ok(coverage):
        logger.warning(f"{target_date}: coverage {coverage:.0%} < 90%, suppressing all alerts")
        return

    fetch_start = flux_ts(local_day_utc_range(target_date - timedelta(days=rb.SIMILAR_LOOKBACK_DAYS))[0])
    fetch_stop = flux_ts(local_day_utc_range(target_date + timedelta(days=1))[0])
    rows = query_daily_circuit_counter_kwh(query_api, fetch_start, fetch_stop)
    day_cat = category_day_kwh(rows)
    try:
        hot_water_daily = query_daily_hot_water_kwh(query_api, fetch_start, fetch_stop)
    except Exception as e:
        logger.warning(f"{target_date}: hot-water query failed, HVAC judged as a whole: {e}")
        hot_water_daily = {}
    try:
        temps = query_daily_temps_f(query_api, fetch_start, fetch_stop)
    except Exception as e:
        logger.warning(f"{target_date}: weather query failed, HVAC space on weekday baseline: {e}")
        temps = {}

    alerts = []
    episode_since: dict[str, date] = {}
    hvac_judgement = None
    for v in evaluate_day(target_date, day_cat, hot_water_daily, temps):
        if v.action == "skip":
            logger.info(f"{v.category}: too few baseline samples, skipping")
            continue
        if v.action == "clear":
            rb.clear_state(STATE_PATH, v.category)
            continue
        state = rb.load_state(STATE_PATH, v.category)
        if v.result.is_anomalous:
            if rb.should_alert(v.result, state):
                alerts.append((v.category, v.value, v.baseline, v.result))
                if v.hvac is not None:
                    hvac_judgement = v.hvac
                rb.save_state(STATE_PATH, v.category, target_date, v.result.z)
                since = rb.load_state(STATE_PATH, v.category).since
                if since is not None:
                    episode_since[v.category] = since
        else:
            rb.clear_state(STATE_PATH, v.category)

    if not alerts:
        return

    day_rows = [r for r in rows if r[1] == target_date]
    top_circuits = {cat: category_top_circuits(day_rows, target_date, cat, n=3)
                    for cat, *_ in alerts}
    mode_split = None
    if any(cat == "HVAC" for cat, *_ in alerts):
        try:
            day_start, day_stop = local_day_utc_range(target_date)
            mode_split = mode_kwh(query_hvac_mode_intervals(
                query_api, flux_ts(day_start), flux_ts(day_stop)))
        except Exception as e:
            logger.warning(f"{target_date}: hvac_mode query failed, omitting mode split: {e}")
    subject, html = render_anomaly_email(target_date, alerts, top_circuits, mode_split,
                                         episode_since, hvac=hvac_judgement)
    send_email(html, subject)


# ---------- Task 3: daily data-gap check (#16) ----------
#
# Independent of the anomaly check above: this measures the collector's own
# polling coverage (did it poll every 30s?) rather than energy values. Reads
# raw `circuit`/`power_w` timestamps directly -- never the rollups, which
# smooth over exactly the gaps this is trying to catch -- plus the
# `collector_poll` measurement (#16 Task 2) for a per-error-type breakdown.
# `collector_poll` may have no rows at all before that deploy; every query
# here degrades gracefully to "no data" rather than raising.


def _poll_timestamps_flux(start: str, stop: str) -> str:
    return f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "{MEAS_RAW}" and r._field == "power_w")
  |> group()
  |> distinct(column: "_time")
'''


def query_poll_timestamps(query_api, start: str, stop: str) -> list[datetime]:
    """One timestamp per collector iteration in [start, stop), deduped across
    circuits -- circuit-agnostic so a single circuit's own dropout doesn't
    read as a collector-wide gap. `distinct(column: "_time")` moves the
    distinct timestamps into `_value` (and drops the `_time` column itself),
    so the values -- not get_time() -- carry the timestamps here."""
    out: list[datetime] = []
    for table in query_api.query(_poll_timestamps_flux(start, stop), org=INFLUXDB_ORG):
        for rec in table.records:
            out.append(rec.get_value())
    return out


def _poll_failures_flux(start: str, stop: str) -> str:
    return f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "collector_poll" and r._field == "points")
  |> filter(fn: (r) => r.result != "ok")
  |> group(columns: ["error"])
  |> count()
'''


def query_poll_failures(query_api, start: str, stop: str) -> dict[str, int]:
    """{error_tag: count} for [start, stop). Empty when collector_poll has no
    data yet (pre-#16 deploy) or the day had zero non-ok polls."""
    out: dict[str, int] = {}
    for table in query_api.query(_poll_failures_flux(start, stop), org=INFLUXDB_ORG):
        for rec in table.records:
            error = rec.values.get("error", "unknown")
            out[error] = out.get(error, 0) + int(rec.get_value() or 0)
    return out


def _fmt_duration(seconds: int) -> str:
    """10200 -> '2h50m', 60 -> '1m' -- used in both the alert subject and the
    always-on log line."""
    total_min = round(seconds / 60)
    h, m = divmod(total_min, 60)
    return f"{h}h{m}m" if h else f"{m}m"


def render_gap_email(target_date: date, stats: ch.GapStats,
                     breakdown: dict[str, int]) -> tuple[str, str]:
    """(subject, html) for a daily poll-coverage gap alert. Subject carries
    the whole message; the "longest gap" clause is omitted for a
    scattered-loss day with no single gap >= 5 min (longest_gap_s < 300)."""
    missed = stats.expected - stats.present
    pct = (missed / stats.expected * 100.0) if stats.expected else 0.0
    subject = f"⚠️ Collector missed {missed} polls yesterday ({pct:.1f}%)"

    gap_line = ""
    if stats.longest_gap_s >= 300 and stats.longest_gap_start is not None:
        gap_start_local = stats.longest_gap_start.astimezone(LOCAL_TZ).strftime("%H:%M")
        subject += f" — longest gap {_fmt_duration(stats.longest_gap_s)} from {gap_start_local}"
        gap_line = (f'<p>Longest gap: {_fmt_duration(stats.longest_gap_s)}, '
                   f'starting {gap_start_local} Pacific.</p>')

    if breakdown:
        breakdown_line = ", ".join(
            f"{err}: {n}" for err, n in sorted(breakdown.items(), key=lambda kv: -kv[1]))
    else:
        breakdown_line = "no collector_poll data for this day (pre-#16 deploy?)"

    html = wrap_email(f'''<h2>Collector gap &mdash; {target_date.strftime("%A, %B %-d")}</h2>
<p>{stats.present} of {stats.expected} expected polls present ({stats.coverage:.1%} coverage).</p>
{gap_line}
<p>Breakdown: {breakdown_line}</p>''')
    return subject, html


def generate_gap_check(client: InfluxDBClient, target_date: date):
    """Runs daily for `target_date` (the previous local day). Sends nothing
    unless ch.gap_alert_needed() says the coverage or longest-gap threshold
    was crossed."""
    query_api = client.query_api()
    start, stop = local_day_utc_range(target_date)
    timestamps = query_poll_timestamps(query_api, flux_ts(start), flux_ts(stop))
    stats = ch.gap_stats(timestamps, start, stop)
    logger.info(f"{target_date}: coverage {stats.coverage:.1%}, "
               f"longest gap {_fmt_duration(stats.longest_gap_s)}")
    if not ch.gap_alert_needed(stats):
        return
    breakdown = query_poll_failures(query_api, flux_ts(start), flux_ts(stop))
    subject, html = render_gap_email(target_date, stats, breakdown)
    send_email(html, subject)


# ---------- daily heat-pump cooling alert ----------

@dataclass
class CoolStats:
    minutes: int
    runs: int
    kwh: float
    first_start: datetime | None


def _hvac_mode_flux(start: str, stop: str) -> str:
    return f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "hvac_mode")
  |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
  |> sort(columns: ["_time"])
'''


def query_hvac_mode_intervals(query_api, start: str, stop: str) -> list[dict]:
    """One dict per 5-min hvac_mode interval: start, mode, energy_kwh (the
    single nonzero energy_<mode>_kwh field). Same shape hvac_classifier and
    attribution.runs consume."""
    out = []
    for table in query_api.query(_hvac_mode_flux(start, stop), org=INFLUXDB_ORG):
        for rec in table.records:
            v = rec.values
            out.append({
                "start": rec.get_time(),
                "mode": v.get("mode"),
                "energy_kwh": sum(
                    v.get(k) or 0.0 for k in v if k.startswith("energy_") and k.endswith("_kwh")),
            })
    out.sort(key=lambda i: i["start"])
    return out


def cool_stats(intervals: list[dict]) -> CoolStats:
    """Pure: total cool minutes, number of contiguous cool runs (a timeline
    gap breaks a run, per attribution.runs), energy, and first run start."""
    cool_runs = attribution.runs(intervals, "cool")
    n_intervals = sum(len(r) for r in cool_runs)
    return CoolStats(
        minutes=n_intervals * attribution.INTERVAL_MINUTES,
        runs=len(cool_runs),
        kwh=sum(i.get("energy_kwh") or 0.0 for r in cool_runs for i in r),
        first_start=cool_runs[0][0]["start"] if cool_runs else None,
    )


def cool_alert_needed(stats: CoolStats) -> bool:
    return stats.minutes >= HVAC_COOL_ALERT_MIN_MINUTES


def render_cool_email(target_date: date, stats: CoolStats) -> tuple[str, str]:
    """(subject, html). Subject carries the whole message, like the gap alert."""
    runs_word = "run" if stats.runs == 1 else "runs"
    first_local = stats.first_start.astimezone(LOCAL_TZ).strftime("%H:%M") if stats.first_start else "?"
    subject = (f"❄️ Heat pump cooled {_fmt_duration(stats.minutes * 60)} yesterday "
               f"({stats.runs} {runs_word}, first {first_local})")
    html = wrap_email(f'''<h2>Heat pump cooling &mdash; {target_date.strftime("%A, %B %-d")}</h2>
<p>{_fmt_duration(stats.minutes * 60)} of <code>cool</code>-labeled intervals across
{stats.runs} {runs_word}, first starting {first_local} Pacific, {stats.kwh:.1f} kWh.</p>
<p>The classifier labels a non-hot-water heat-pump run <code>cool</code> whenever the outdoor
temperature is at or above {COOL_MIN_TEMP_F:.0f}&deg;F &mdash; it has no
thermostat signal. If the thermostats are on heat, the Stiebel ran cooling on its own comfort
setpoint. Set <code>HVAC_COOL_ALERT=0</code> in <code>pi/.env</code> for cooling season.</p>
<p><a href="{_html.escape(day_link(target_date, "HVAC"), quote=True)}">Open HVAC on {target_date.strftime("%A")} in the dashboard</a></p>''')
    return subject, html


def generate_cool_check(client: InfluxDBClient, target_date: date):
    """Runs daily for `target_date` (the previous local day). Sends nothing
    unless HVAC_COOL_ALERT is on and cool time crossed the threshold."""
    query_api = client.query_api()
    start, stop = local_day_utc_range(target_date)
    intervals = query_hvac_mode_intervals(query_api, flux_ts(start), flux_ts(stop))
    stats = cool_stats(intervals)
    logger.info(f"{target_date}: cool {_fmt_duration(stats.minutes * 60)} in {stats.runs} runs "
               f"({len(intervals)} hvac_mode intervals)")
    if not cool_alert_needed(stats):
        return
    subject, html = render_cool_email(target_date, stats)
    send_email(html, subject)


def main():
    parser = argparse.ArgumentParser(description="Weekly energy report + daily anomaly check")
    parser.add_argument("--loop", action="store_true",
                       help="Run forever: anomaly check daily, weekly briefing Mondays, "
                            "both at REPORT_HOUR local")
    parser.add_argument("--date", type=str,
                       help="Send the weekly briefing for the week containing this date "
                            "(YYYY-MM-DD) — on-demand test send")
    parser.add_argument("--anomaly-date", type=str,
                       help="Run the anomaly check for this date (YYYY-MM-DD) — on-demand test")
    parser.add_argument("--gap-date", type=str,
                       help="Run the collector data-gap check for this date (YYYY-MM-DD) — "
                            "on-demand test")
    parser.add_argument("--cool-date", type=str,
                       help="Run the heat-pump cooling check for this date (YYYY-MM-DD) — "
                            "on-demand test (ignores HVAC_COOL_ALERT)")
    args = parser.parse_args()

    for var, name in [(INFLUXDB_TOKEN, "INFLUXDB_TOKEN"), (RESEND_API_KEY, "RESEND_API_KEY"),
                      (REPORT_EMAIL, "REPORT_EMAIL")]:
        if not var:
            logger.error(f"{name} not set")
            return

    client = InfluxDBClient(url=INFLUXDB_URL, token=INFLUXDB_TOKEN, org=INFLUXDB_ORG)

    if args.date:
        target = datetime.strptime(args.date, "%Y-%m-%d").date()
        logger.info(f"Generating weekly briefing for the week containing {args.date}")
        generate_weekly_report(client, local_week_start(target))
    elif args.anomaly_date:
        target = datetime.strptime(args.anomaly_date, "%Y-%m-%d").date()
        logger.info(f"Running anomaly check for {args.anomaly_date}")
        generate_anomaly_check(client, target)
    elif args.gap_date:
        target = datetime.strptime(args.gap_date, "%Y-%m-%d").date()
        logger.info(f"Running data-gap check for {args.gap_date}")
        generate_gap_check(client, target)
    elif args.cool_date:
        target = datetime.strptime(args.cool_date, "%Y-%m-%d").date()
        logger.info(f"Running cooling check for {args.cool_date}")
        generate_cool_check(client, target)
    elif args.loop:
        logger.info(f"Loop mode: anomaly check daily, weekly briefing Mondays, at {REPORT_HOUR}:00")
        while True:
            wait = seconds_until_hour(REPORT_HOUR)
            logger.info(f"Next run in {wait / 3600:.1f} hours")
            time.sleep(wait)
            yesterday = (datetime.now() - timedelta(days=1)).date()
            try:
                generate_anomaly_check(client, yesterday)
            except Exception as e:
                logger.error(f"Anomaly check failed: {e}")
            try:
                generate_gap_check(client, yesterday)
            except Exception as e:
                logger.error(f"Gap check failed: {e}")
            if HVAC_COOL_ALERT:
                try:
                    generate_cool_check(client, yesterday)
                except Exception as e:
                    logger.error(f"Cooling check failed: {e}")
            if datetime.now().weekday() == 0:   # Monday: yesterday closed last week
                try:
                    generate_weekly_report(client, local_week_start(yesterday))
                except Exception as e:
                    logger.error(f"Weekly report failed: {e}")
    else:
        generate_anomaly_check(client, datetime.now().date() - timedelta(days=1))

    client.close()


if __name__ == "__main__":
    main()
