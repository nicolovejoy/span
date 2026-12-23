#!/usr/bin/env python3
"""Detect bath events from heat pump power signature in InfluxDB."""

import argparse
import os
import time
import logging
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS

import attribution
import laundry
from hvac_classifier import query_timeline

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

INFLUXDB_URL = os.getenv("INFLUXDB_URL", "http://localhost:8086")
INFLUXDB_TOKEN = os.getenv("INFLUXDB_TOKEN")
INFLUXDB_ORG = os.getenv("INFLUXDB_ORG", "home")
INFLUXDB_BUCKET = os.getenv("INFLUXDB_BUCKET", "span")

# Runs reach 105 min in 2026 data (the classifier caps them at 120), and a run
# is judged only with an interval before it and attribution.SETTLE_MINUTES of
# timeline after it, all inside this window.
LOOKBACK_MINUTES = 360
BACKFILL_CHUNK_DAYS = 7
# Sub-panel history read on each side of a candidate bath: enough to see a
# WASH_MIN_MINUTES wash that only just overlaps it.
WASH_MARGIN_MINUTES = 15
# How old an outdoor temperature may be and still judge a run that starts then.
TEMP_MAX_AGE_MINUTES = 180
LOCAL_TZ = ZoneInfo("America/Los_Angeles")


def event_already_stored(query_api, event: dict) -> bool:
    """Check if a stored bath_event belongs to the same run as `event`.

    Its timestamp need not equal this run's start: older events have clipped
    starts inside the run, and re-classification can move a run's first interval,
    usually by 5 min. (After heating of over 2 h it can move further and leave a
    second event; that is the classifier's 3 h window, and did not happen in a
    simulated 2026.) So look from just under BATH_MIN_MINUTES before
    the start up to the end. No other whole bath can start in that range: it
    would last at least that long, and runs do not touch. A legacy clipped
    start late in an earlier run could fall in the range and block a new run;
    rare and accepted.
    """
    lookback = timedelta(minutes=attribution.BATH_MIN_MINUTES, seconds=-1)
    t_lo = (event["start"] - lookback).strftime("%Y-%m-%dT%H:%M:%SZ")
    t_hi = event["end"].strftime("%Y-%m-%dT%H:%M:%SZ")   # Flux stop is exclusive
    flux = f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {t_lo}, stop: {t_hi})
  |> filter(fn: (r) => r._measurement == "bath_event")
  |> filter(fn: (r) => r._field == "duration_min")
  |> count()
'''
    tables = query_api.query(flux, org=INFLUXDB_ORG)
    for table in tables:
        for record in table.records:
            if record.get_value() > 0:
                return True
    return False


def query_sub_panel_levels(query_api, start: datetime, stop: datetime) -> list[dict]:
    """5-min medians of |panel.feedthrough_power_w|, stamped with the bucket
    start. The range is widened to whole buckets, so none is partial."""
    bucket = laundry.WASH_BUCKET_MIN * 60
    lo = datetime.fromtimestamp(start.timestamp() // bucket * bucket, timezone.utc)
    hi = datetime.fromtimestamp(-(-stop.timestamp() // bucket) * bucket, timezone.utc)
    flux = f'''
import "math"
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {lo.strftime("%Y-%m-%dT%H:%M:%SZ")}, stop: {hi.strftime("%Y-%m-%dT%H:%M:%SZ")})
  |> filter(fn: (r) => r._measurement == "panel")
  |> filter(fn: (r) => r._field == "feedthrough_power_w")
  |> map(fn: (r) => ({{r with _value: math.abs(x: float(v: r._value))}}))
  |> aggregateWindow(every: {laundry.WASH_BUCKET_MIN}m, fn: median, createEmpty: false, timeSrc: "_start")
'''
    return [{"start": record.get_time(), "power": record.get_value()}
            for table in query_api.query(flux, org=INFLUXDB_ORG)
            for record in table.records]


def overlaps_heated_wash(query_api, event: dict) -> bool:
    """Whether a heated wash ran during `event`: then it is the washing machine
    drawing hot water, not a bath. No sub-panel data means no wash."""
    margin = timedelta(minutes=WASH_MARGIN_MINUTES)
    levels = query_sub_panel_levels(query_api, event["start"] - margin,
                                    event["end"] + margin)
    return attribution.overlaps(event, laundry.find_heated_washes(levels))


def query_outdoor_temp(query_api, at: datetime) -> float | None:
    """The last outdoor temp_f in the TEMP_MAX_AGE_MINUTES up to and including
    `at`, or None."""
    lo = at - timedelta(minutes=TEMP_MAX_AGE_MINUTES)
    hi = at + timedelta(seconds=1)   # Flux stop is exclusive
    flux = f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {lo.strftime("%Y-%m-%dT%H:%M:%SZ")}, stop: {hi.strftime("%Y-%m-%dT%H:%M:%SZ")})
  |> filter(fn: (r) => r._measurement == "weather")
  |> filter(fn: (r) => r._field == "temp_f")
  |> last()
'''
    for table in query_api.query(flux, org=INFLUXDB_ORG):
        for record in table.records:
            return record.get_value()
    return None


def is_heating_run(query_api, event: dict) -> bool:
    """Whether `event` peaked too low for hot water at the outdoor temperature
    when it started: then it is space heating, not a bath. No temperature means
    the run is kept."""
    # Both log lines below (rule skipped for missing weather, run rejected as
    # heating) repeat on each pass while the run is in the lookback, by design.
    temp = query_outdoor_temp(query_api, event["start"])
    start = event["start"].astimezone(LOCAL_TZ).strftime('%Y-%m-%d %H:%M')
    if temp is None:
        logger.info(f"No outdoor temperature for {start}, cold-weather rule skipped")
        return False
    if not attribution.is_space_heating(event["hp_peak_5min_w"], temp):
        return False
    logger.info(f"Not a bath, heating: {start}-"
                f"{event['end'].astimezone(LOCAL_TZ).strftime('%H:%M')}, "
                f"peak {event['hp_peak_5min_w']:.0f} W at {temp:.0f}F")
    return True


def write_bath_event(write_api, event: dict, status: str = "completed"):
    """Write a bath_event point to InfluxDB."""
    point = (
        Point("bath_event")
        .field("duration_min", event["duration_min"])
        .field("hp_mean_power_w", event["hp_mean_power_w"])
        .field("hp_max_power_w", event["hp_max_power_w"])
        .field("aux_active", event["aux_active"])
        .field("aux_mean_power_w", event["aux_mean_power_w"])
        .field("aux_max_power_w", event["aux_max_power_w"])
        .field("energy_kwh", event["energy_kwh"])
        .field("cost_dollars", event["cost_dollars"])
        .field("status", status)
        .time(event["start"])
    )
    write_api.write(bucket=INFLUXDB_BUCKET, org=INFLUXDB_ORG, record=point)


def run_detection(query_api, start: datetime, stop: datetime) -> list[dict]:
    """Detect baths in [start, stop) of the hvac_mode timeline (written by
    hvac_classifier). The timeline is read in chunks and judged as one list, so
    a run across a chunk edge is found once and whole. Runs that overlap a
    heated wash, or that are cold-weather heating, are dropped. `start` and
    `stop` must be in UTC."""
    intervals = []
    t = start
    while t < stop:
        t_next = min(t + timedelta(days=BACKFILL_CHUNK_DAYS), stop)
        intervals += query_timeline(query_api,
                                    t.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    t_next.strftime("%Y-%m-%dT%H:%M:%SZ"))
        t = t_next
    logger.info(f"Queried {len(intervals)} timeline intervals")
    baths = []
    for ev in attribution.bath_events(intervals):
        if overlaps_heated_wash(query_api, ev):
            # Logged again on each pass while the run is in the lookback.
            logger.info(f"Not a bath, heated wash during "
                        f"{ev['start'].astimezone(LOCAL_TZ).strftime('%Y-%m-%d %H:%M')}-"
                        f"{ev['end'].astimezone(LOCAL_TZ).strftime('%H:%M')}")
            continue
        if is_heating_run(query_api, ev):
            continue
        baths.append(ev)
    return baths


def backtest(client: InfluxDBClient, days: int, write: bool = False,
             now: datetime | None = None):
    """Scan the `days` before `now`, print detections (Pacific time), optionally
    write to InfluxDB. `now` defaults to the current time.

    Writing only adds: a stored event is never updated or removed, so this is not
    a rebuild. With the cold-weather rule it no longer re-adds the 12-16 and
    12-19 (2026) false baths deleted by hand, per the offline replay."""
    query_api = client.query_api()
    write_api = client.write_api(write_options=SYNCHRONOUS) if write else None
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    total_events = 0
    written = 0

    for ev in run_detection(query_api, now - timedelta(days=days), now):
        total_events += 1
        aux_str = "aux ON" if ev["aux_active"] else "aux off"
        print(
            f"  {ev['start'].astimezone(LOCAL_TZ).strftime('%Y-%m-%d %H:%M')} - "
            f"{ev['end'].astimezone(LOCAL_TZ).strftime('%H:%M')}  "
            f"{ev['duration_min']:.0f}min  "
            f"HP avg {ev['hp_mean_power_w']:.0f}W max {ev['hp_max_power_w']:.0f}W  "
            f"{aux_str}  {ev['energy_kwh']:.1f}kWh ${ev['cost_dollars']:.2f}"
        )
        if write_api:
            if event_already_stored(query_api, ev):
                print("    ^ already exists, skipping")
            else:
                write_bath_event(write_api, ev)
                written += 1
                print("    ^ written")

    print(f"\nTotal events detected: {total_events}")
    if write:
        print(f"Events written: {written}")


def normal_run(client: InfluxDBClient, now: datetime | None = None):
    """Check the LOOKBACK_MINUTES before `now`, write new events to InfluxDB.
    `now` defaults to the current time; a replay passes its own."""
    query_api = client.query_api()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    events = run_detection(query_api, now - timedelta(minutes=LOOKBACK_MINUTES), now)
    if not events:
        logger.info("No bath events detected")
        return

    write_api = client.write_api(write_options=SYNCHRONOUS)
    for ev in events:
        start = ev["start"].astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
        if event_already_stored(query_api, ev):
            # A judged run stays inside the lookback for ~30 passes.
            logger.debug(f"Event at {start} already recorded, skipping")
            continue
        write_bath_event(write_api, ev)
        logger.info(
            f"Wrote bath_event: {start}-{ev['end'].astimezone(LOCAL_TZ).strftime('%H:%M')} "
            f"({ev['duration_min']:.0f}min, HP avg {ev['hp_mean_power_w']:.0f}W, "
            f"{ev['energy_kwh']:.1f}kWh, ${ev['cost_dollars']:.2f})"
        )


def main():
    parser = argparse.ArgumentParser(description="Detect bath events from heat pump data")
    parser.add_argument("--backtest", action="store_true", help="Scan historical data (no writes)")
    parser.add_argument("--backfill", action="store_true", help="Scan historical data and add missing events "
                             "(never updates or removes; can restore deleted false baths)")
    parser.add_argument("--days", type=int, default=7, help="Days to scan in backtest/backfill mode")
    parser.add_argument("--loop", action="store_true", help="Run continuously with interval")
    parser.add_argument("--interval", type=int, default=600, help="Seconds between checks in loop mode")
    args = parser.parse_args()

    if not INFLUXDB_TOKEN:
        logger.error("INFLUXDB_TOKEN not set")
        return

    client = InfluxDBClient(url=INFLUXDB_URL, token=INFLUXDB_TOKEN, org=INFLUXDB_ORG)

    if args.backtest or args.backfill:
        mode = "Backfill" if args.backfill else "Backtest"
        logger.info(f"{mode} mode: scanning last {args.days} days")
        backtest(client, args.days, write=args.backfill)
    elif args.loop:
        logger.info(f"Loop mode: checking every {args.interval}s")
        while True:
            try:
                normal_run(client)
            except Exception as e:
                logger.error(f"Detection error: {e}")
            time.sleep(args.interval)
    else:
        normal_run(client)

    client.close()


if __name__ == "__main__":
    main()
