#!/usr/bin/env python3
"""Detect dryer runs and heated washes from the sub-panel feed (rules in laundry.py)."""

import argparse
import os
import time
import logging
from datetime import datetime, timezone, timedelta

from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS

import laundry
from rates import cost_for_kwh

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

INFLUXDB_URL = os.getenv("INFLUXDB_URL", "http://localhost:8086")
INFLUXDB_TOKEN = os.getenv("INFLUXDB_TOKEN")
INFLUXDB_ORG = os.getenv("INFLUXDB_ORG", "home")
INFLUXDB_BUCKET = os.getenv("INFLUXDB_BUCKET", "span")

# Each pass re-reads this much history, so an outage of the detector shorter
# than this repairs itself.
LOOKBACK_MINUTES = 720
# Backfill reads raw 30s samples in chunks of this many days, each widened by a
# margin so that a run near a chunk edge is seen whole.
BACKFILL_CHUNK_DAYS = 7
CHUNK_MARGIN_MINUTES = 180


def query_sub_panel_power(query_api, start: str, stop: str = "now()") -> list[dict]:
    """Query power samples for the feed to the sub-panel."""
    flux = f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "panel")
  |> filter(fn: (r) => r._field == "feedthrough_power_w")
  |> sort(columns: ["_time"])
'''
    results = []
    for table in query_api.query(flux, org=INFLUXDB_ORG):
        for record in table.records:
            results.append({"time": record.get_time(), "power": abs(record.get_value())})
    return results


def query_sub_panel_levels(query_api, start: str, stop: str = "now()") -> list[dict]:
    """5-min medians of the feed to the sub-panel, stamped with the bucket start.

    The range is cut to whole buckets: a partial one could hide a heat phase
    and so change a wash's start, its key.
    """
    every = f"{laundry.WASH_BUCKET_MIN}m"
    flux = f'''
import "date"
import "math"
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: date.truncate(t: {start}, unit: {every}), stop: date.truncate(t: {stop}, unit: {every}))
  |> filter(fn: (r) => r._measurement == "panel")
  |> filter(fn: (r) => r._field == "feedthrough_power_w")
  |> map(fn: (r) => ({{r with _value: math.abs(x: float(v: r._value))}}))
  |> aggregateWindow(every: {every}, fn: median, createEmpty: false, timeSrc: "_start")
'''
    return [{"start": record.get_time(), "power": record.get_value()}
            for table in query_api.query(flux, org=INFLUXDB_ORG)
            for record in table.records]


def find_runs(query_api, start: str, stop: str = "now()") -> list[dict]:
    """Finished dryer runs in the window, with their cost."""
    runs = laundry.find_dryer_runs(query_sub_panel_power(query_api, start, stop))
    for r in runs:
        r["cost_dollars"] = round(cost_for_kwh(r["energy_kwh"], r["start"]), 2)
    return runs


def find_washes(query_api, start: str, stop: str = "now()") -> list[dict]:
    """Finished heated washes in the window, with their cost."""
    washes = laundry.find_wash_events(query_sub_panel_levels(query_api, start, stop))
    for w in washes:
        w["cost_dollars"] = round(cost_for_kwh(w["energy_kwh"], w["start"]), 2)
    return washes


def event_already_exists(query_api, event_start: datetime,
                         measurement: str = "dryer_event") -> bool:
    """Check if a `measurement` point with this exact start already exists."""
    t_lo = event_start.strftime("%Y-%m-%dT%H:%M:%SZ")
    t_hi = (event_start + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    flux = f'''
from(bucket: "{INFLUXDB_BUCKET}")
  |> range(start: {t_lo}, stop: {t_hi})
  |> filter(fn: (r) => r._measurement == "{measurement}")
  |> filter(fn: (r) => r._field == "duration_min")
  |> count()
'''
    for table in query_api.query(flux, org=INFLUXDB_ORG):
        for record in table.records:
            if record.get_value() > 0:
                return True
    return False


def write_dryer_event(write_api, event: dict):
    """Write a dryer_event point to InfluxDB."""
    point = (
        Point("dryer_event")
        .field("duration_min", event["duration_min"])
        .field("mean_power_w", event["mean_power_w"])
        .field("max_power_w", event["max_power_w"])
        .field("energy_kwh", event["energy_kwh"])
        .field("cost_dollars", event["cost_dollars"])
        .time(event["start"])
    )
    write_api.write(bucket=INFLUXDB_BUCKET, org=INFLUXDB_ORG, record=point)


def write_wash_event(write_api, event: dict):
    """Write a wash_event point to InfluxDB."""
    point = (
        Point("wash_event")
        .field("duration_min", event["duration_min"])
        .field("mean_power_w", event["mean_power_w"])
        .field("max_power_w", event["max_power_w"])
        .field("energy_kwh", event["energy_kwh"])
        .field("cost_dollars", event["cost_dollars"])
        .field("heat_phases", event["heat_phases"])
        .time(event["start"])
    )
    write_api.write(bucket=INFLUXDB_BUCKET, org=INFLUXDB_ORG, record=point)


def normal_run(client: InfluxDBClient):
    """Check recent data, write new dryer and wash events."""
    query_api = client.query_api()
    write_api = client.write_api(write_options=SYNCHRONOUS)

    runs = find_runs(query_api, f"-{LOOKBACK_MINUTES}m")
    if not runs:
        logger.info("No dryer runs detected")
    for r in runs:
        if event_already_exists(query_api, r["start"]):
            logger.debug(f"Run at {r['start']} already recorded, skipping")
            continue
        write_dryer_event(write_api, r)
        logger.info(
            f"Wrote dryer_event: {r['start'].strftime('%H:%M')}-{r['end'].strftime('%H:%M')} "
            f"({r['duration_min']:.0f}min, {r['mean_power_w']:.0f}W, "
            f"{r['energy_kwh']:.1f}kWh, ${r['cost_dollars']:.2f})"
        )

    washes = find_washes(query_api, f"-{LOOKBACK_MINUTES}m")
    if not washes:
        logger.info("No heated washes detected")
    for w in washes:
        if event_already_exists(query_api, w["start"], "wash_event"):
            logger.debug(f"Wash at {w['start']} already recorded, skipping")
            continue
        write_wash_event(write_api, w)
        logger.info(
            f"Wrote wash_event: {w['start'].strftime('%H:%M')}-{w['end'].strftime('%H:%M')} "
            f"({w['duration_min']:.0f}min, {w['heat_phases']} phases, "
            f"{w['energy_kwh']:.2f}kWh, ${w['cost_dollars']:.2f})"
        )


def backtest(client: InfluxDBClient, days: int, write: bool = False):
    """Scan historical data chunk by chunk, optionally writing events."""
    query_api = client.query_api()
    write_api = client.write_api(write_options=SYNCHRONOUS) if write else None
    now = datetime.now(timezone.utc)
    margin = timedelta(minutes=CHUNK_MARGIN_MINUTES)
    total = written = total_washes = washes_written = 0

    t = now - timedelta(days=days)
    while t < now:
        t_next = min(t + timedelta(days=BACKFILL_CHUNK_DAYS), now)
        window = (
            (t - margin).strftime("%Y-%m-%dT%H:%M:%SZ"),
            min(t_next + margin, now).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        for r in find_runs(query_api, *window):
            if not t <= r["start"] < t_next:
                continue    # belongs to the neighbouring chunk
            total += 1
            print(
                f"  {r['start'].strftime('%Y-%m-%d %H:%M')} - {r['end'].strftime('%H:%M')}  "
                f"{r['duration_min']:.0f}min  {r['mean_power_w']:.0f}W  "
                f"{r['energy_kwh']:.1f}kWh  ${r['cost_dollars']:.2f}"
            )
            if write_api:
                if event_already_exists(query_api, r["start"]):
                    print("    ^ already exists, skipping")
                else:
                    write_dryer_event(write_api, r)
                    written += 1
                    print("    ^ written")
        for w in find_washes(query_api, *window):
            if not t <= w["start"] < t_next:
                continue    # belongs to the neighbouring chunk
            total_washes += 1
            print(
                f"  wash {w['start'].strftime('%Y-%m-%d %H:%M')} - {w['end'].strftime('%H:%M')}  "
                f"{w['duration_min']:.0f}min  {w['heat_phases']} phases  "
                f"{w['energy_kwh']:.2f}kWh  ${w['cost_dollars']:.2f}"
            )
            if write_api:
                if event_already_exists(query_api, w["start"], "wash_event"):
                    print("    ^ already exists, skipping")
                else:
                    write_wash_event(write_api, w)
                    washes_written += 1
                    print("    ^ written")
        t = t_next

    print(f"\nTotal runs detected: {total}")
    if write:
        print(f"Runs written: {written}")
    print(f"Total washes detected: {total_washes}")
    if write:
        print(f"Washes written: {washes_written}")


def main():
    parser = argparse.ArgumentParser(description="Detect dryer runs and heated washes")
    parser.add_argument("--backtest", action="store_true", help="Scan historical data (no writes)")
    parser.add_argument("--backfill", action="store_true", help="Scan historical data and write events")
    parser.add_argument("--days", type=int, default=7, help="Days to scan")
    parser.add_argument("--loop", action="store_true", help="Run continuously")
    parser.add_argument("--interval", type=int, default=600, help="Seconds between checks")
    args = parser.parse_args()

    if not INFLUXDB_TOKEN:
        logger.error("INFLUXDB_TOKEN not set")
        return

    client = InfluxDBClient(url=INFLUXDB_URL, token=INFLUXDB_TOKEN, org=INFLUXDB_ORG)

    if args.backtest or args.backfill:
        mode = "Backfill" if args.backfill else "Backtest"
        logger.info(f"{mode}: scanning last {args.days} days")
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
