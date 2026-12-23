#!/usr/bin/env python3
"""Replay the year through the live bath detector, from an export on disk.

From pi/ (one line):
  uv run --python 3.11 --with influxdb-client --with tzdata python tools/bath_replay.py [EXPORT_DIR]

Calls the real bath_detector.normal_run every 10 min over the whole export, with
only its InfluxDB reads and writes replaced by in-memory ones, starting with no
stored baths. Then compares what it wrote with the baths stored in the export and
scores the cases Nico confirmed. Reads two files, writes nothing.

EXPORT_DIR holds timeline.jsonl and other.jsonl; the format is at the end of
docs/superpowers/notes/2026-12-21-bath-detector-accuracy.md. Its labels are the
settled ones, so this does not show what provisional live labels would do.
"""
import argparse
import json
import logging
import sys
from bisect import bisect_left, bisect_right
from collections import namedtuple
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import attribution           # noqa: E402
import bath_detector as bd   # noqa: E402

DEFAULT_EXPORT = Path.home() / ".cache/span/bath-replay-2026-12-21"
PASS_EVERY = timedelta(minutes=10)       # bath_detector --loop's default interval
STEP = timedelta(minutes=attribution.INTERVAL_MINUTES)
CHANGED_MIN = 5.0

Replay = namedtuple("Replay", "found rejected heating passes")
Comparison = namedtuple("Comparison", "matched added removed changed")


def parse(text: str) -> datetime:
    return datetime.fromisoformat(text)


def load(export: Path) -> tuple[list, list, list, list]:
    """(timeline, sub-panel levels, stored baths, outdoor temperatures), each in
    time order."""
    with open(export / "timeline.jsonl") as f:
        timeline = [json.loads(line) for line in f]
    for i in timeline:
        i["start"] = parse(i["start"])
    levels, baths, temps = [], [], []
    with open(export / "other.jsonl") as f:
        for row in map(json.loads, f):
            if row[0] == "sub":
                levels.append({"start": parse(row[1]), "power": row[2]})
            elif row[0] == "bath":
                baths.append({"start": parse(row[1]), "duration_min": row[2],
                              "energy_kwh": row[3], "hp_mean_power_w": row[4]})
            elif row[0] == "wx" and row[2] == "temp_f":
                temps.append({"time": parse(row[1]), "temp_f": row[3]})
    for rows in (timeline, levels, baths):
        rows.sort(key=lambda r: r["start"])
    temps.sort(key=lambda r: r["time"])
    return timeline, levels, baths, temps


def match_range(event: dict) -> tuple[datetime, datetime]:
    """[start, stop) in which a stored bath_event belongs to `event`'s run: the
    range bath_detector.event_already_stored queries (a test holds them equal)."""
    return (event["start"] - timedelta(minutes=attribution.BATH_MIN_MINUTES, seconds=-1),
            event["end"])


class Memory:
    """In-memory stand-ins for bath_detector's InfluxDB functions, as seen at
    `now`: a 5-min bucket is visible only once it has ended, a temperature
    reading only from its own time."""

    def __init__(self, timeline: list[dict], levels: list[dict], temps: list[dict] = ()):
        self.timeline, self.levels, self.temps = timeline, levels, temps
        self._temp_times = [r["time"] for r in temps]
        self._timeline_starts = [r["start"] for r in timeline]
        self._level_starts = [r["start"] for r in levels]
        self.written = []         # in time order
        self.now = None

    def _visible(self, rows, starts, lo, hi):
        return rows[bisect_left(starts, lo):
                    min(bisect_left(starts, hi), bisect_right(starts, self.now - STEP))]

    def query_timeline(self, _api, start, stop):
        return self._visible(self.timeline, self._timeline_starts, parse(start), parse(stop))

    def query_sub_panel_levels(self, _api, start, stop):
        # Every bucket that overlaps [start, stop), as in the real one.
        return self._visible(self.levels, self._level_starts,
                             start - STEP + timedelta.resolution, stop)

    def query_outdoor_temp(self, _api, at):
        i = bisect_right(self._temp_times, min(at, self.now)) - 1
        if i < 0 or self._temp_times[i] < at - timedelta(minutes=bd.TEMP_MAX_AGE_MINUTES):
            return None
        return self.temps[i]["temp_f"]

    def event_already_stored(self, _api, event):
        lo, hi = match_range(event)
        return any(lo <= e["start"] < hi for e in reversed(self.written))

    def write_bath_event(self, _api, event, status="completed"):
        self.written.append(event)


def replay(timeline: list[dict], levels: list[dict], temps: list[dict] = ()) -> Replay:
    """Run normal_run every PASS_EVERY from the first interval to the last."""
    memory = Memory(timeline, levels, temps)
    rejected, heating = {}, {}
    real_overlaps = bd.overlaps_heated_wash
    real_is_heating = bd.is_heating_run

    def observed_overlaps(api, event):
        """The real washer check, noting what it rejects."""
        hit = real_overlaps(api, event)
        if hit:
            rejected[event["start"]] = event
        return hit

    def observed_is_heating(api, event):
        """The real cold-weather check, noting what it rejects."""
        hit = real_is_heating(api, event)
        if hit:
            heating[event["start"]] = event
        return hit

    level = bd.logger.level
    bd.logger.setLevel(logging.WARNING)
    passes = 0
    try:
        with mock.patch.multiple(
                bd, query_timeline=memory.query_timeline,
                query_sub_panel_levels=memory.query_sub_panel_levels,
                event_already_stored=memory.event_already_stored,
                write_bath_event=memory.write_bath_event,
                query_outdoor_temp=memory.query_outdoor_temp,
                overlaps_heated_wash=observed_overlaps,
                is_heating_run=observed_is_heating):
            client = mock.Mock()
            now, last = timeline[0]["start"], timeline[-1]["start"] + STEP
            while now < last + PASS_EVERY:      # the last pass sees everything
                memory.now = now
                bd.normal_run(client, now=now)
                passes += 1
                now += PASS_EVERY
    finally:
        bd.logger.setLevel(level)
    return Replay(sorted(memory.written, key=lambda e: e["start"]),
                  [rejected[k] for k in sorted(rejected)],
                  [heating[k] for k in sorted(heating)], passes)


def compare(found: list[dict], stored: list[dict]) -> Comparison:
    """`matched` and `changed` are (found, [stored, ...]) pairs."""
    matched, added, seen = [], [], set()
    for run in found:
        lo = run["start"] - timedelta(minutes=attribution.BATH_MIN_MINUTES)
        hits = [s for s in stored if lo <= s["start"] < run["end"]]
        seen.update(s["start"] for s in hits)
        if hits:
            matched.append((run, hits))
        else:
            added.append(run)
    changed = [(run, hits) for run, hits in matched
               if any(s["start"] != run["start"]
                      or abs(s["duration_min"] - run["duration_min"]) >= CHANGED_MIN
                      for s in hits)]
    return Comparison(matched, added, [s for s in stored if s["start"] not in seen], changed)


def overnight(events: list[dict]) -> list[dict]:
    return [e for e in events if e["start"].astimezone(bd.LOCAL_TZ).hour < 6]


def _la(day, hour, minute):
    return datetime(2026, 12, day, hour, minute, tzinfo=bd.LOCAL_TZ)


# (name, first start, last start, baths wanted). A run lasts at most 120 min, so
# a non-bath's window opens 2 h before the reported time to catch any run over it.
CASES = [
    ("12-16 02:45 no bath (heating)", _la(16, 0, 45), _la(16, 3, 45), 0),
    ("12-17 03:00 no bath (heating)", _la(17, 1, 0), _la(17, 4, 0), 0),
    ("12-19 no bath all day", _la(19, 0, 0), _la(19, 23, 59), 0),
    ("12-21 11:40 no bath (washer)", _la(21, 9, 40), _la(21, 12, 40), 0),
    ("12-20 one bath starting 17:50-19:00", _la(20, 17, 50), _la(20, 19, 0), 1),
]


def score(found: list[dict]) -> list[tuple[str, bool, list[dict]]]:
    """(case, passed, the baths found in its window) for each known case."""
    out = []
    for name, lo, hi, wanted in CASES:
        hits = [e for e in found if lo <= e["start"] <= hi]
        out.append((name, len(hits) == wanted, hits))
    return out


def describe(e: dict) -> str:
    kwh = "   -   " if e["energy_kwh"] is None else f"{e['energy_kwh']:.2f}kWh"
    return (f"{e['start'].astimezone(bd.LOCAL_TZ):%a %m-%d %H:%M}  "
            f"{e['duration_min']:3.0f}min  {kwh}  {e['hp_mean_power_w']:.0f}W")


def section(title: str, events: list[dict]):
    print(f"\n{title}: {len(events)}")
    for e in events:
        print(f"  {describe(e)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("export", nargs="?", type=Path, default=DEFAULT_EXPORT)
    timeline, levels, stored, temps = load(parser.parse_args().export)
    result = replay(timeline, levels, temps)
    c = compare(result.found, stored)

    print("Bath replay, times Pacific")
    print(f"  {'intervals':<28}{len(timeline)}")
    print(f"  {'detector passes':<28}{result.passes}")
    print(f"  {'baths found':<28}{len(result.found)}")
    print(f"  {'stored baths in export':<28}{len(stored)}")
    print(f"  {'found with a stored match':<28}{len(c.matched)}")
    print(f"  {'stored with a found match':<28}{len(stored) - len(c.removed)}")
    print(f"  {'added':<28}{len(c.added)}")
    print(f"  {'removed':<28}{len(c.removed)}")
    print(f"  {'changed':<28}{len(c.changed)}")
    print(f"  {'washer rejections':<28}{len(result.rejected)}")
    print(f"  {'heating rejections':<28}{len(result.heating)}")
    print(f"  {'starting 00:00-06:00':<28}{len(overnight(result.found))} found, "
          f"{len(overnight(stored))} stored")

    print("\nKnown cases")
    for name, ok, hits in score(result.found):
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
        for e in hits:
            print(f"          found {describe(e)}")

    section("Starting 00:00-06:00, found", overnight(result.found))
    section("Washer rejections", result.rejected)
    section("Heating rejections", result.heating)
    section("Added (found, no stored match)", c.added)
    section("Removed (stored, no found match)", c.removed)
    print(f"\nChanged (stored -> found): {len(c.changed)}")
    for run, hits in c.changed:
        for s in hits:
            print(f"  {describe(s)}  ->  {describe(run)}")


if __name__ == "__main__":
    main()
