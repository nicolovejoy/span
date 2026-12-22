"""Tests for bath_detector.py — re-based onto the hvac_mode timeline
(#14 sub-project 2). run_detection now delegates entirely to
hvac_classifier.query_timeline + attribution.bath_events; no raw circuit
querying or windowing lives here any more.

    cd pi && python3 test_bath_detector.py

Nothing here touches the network or a real InfluxDB.
"""
import contextlib
import io
import sys
import types
import unittest
from datetime import datetime, timezone, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

if "influxdb_client" not in sys.modules:
    _ic = types.ModuleType("influxdb_client")
    _ic.InfluxDBClient = object
    # A lambda factory, not the MagicMock class itself: `Point("bath_event")` must
    # return a fresh, unrestricted mock. Assigning the class directly would make
    # the call `Point("bath_event")` bind "bath_event" to MagicMock's `spec` kwarg,
    # which then rejects the `.field(...)` chain bath_detector.py relies on
    # (a plain string has no `.field` attribute for the spec to allow).
    _ic.Point = lambda *a, **k: mock.MagicMock()
    sys.modules["influxdb_client"] = _ic
    _wa = types.ModuleType("influxdb_client.client.write_api")
    _wa.SYNCHRONOUS = "sync"
    sys.modules["influxdb_client.client.write_api"] = _wa

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
import bath_detector as bd   # noqa: E402

UTC = timezone.utc


def utc(*args):
    return datetime(*args, tzinfo=UTC)


def intervals(start, n, mode, hp_mean=3200.0):
    return [{"start": start + timedelta(minutes=5 * i), "mode": mode,
             "hp_mean_w": hp_mean, "hp_max_w": hp_mean + 100.0,
             "aux_mean_w": 0.0, "aux_max_w": 0.0,
             "energy_kwh": hp_mean * 5 / 60 / 1000} for i in range(n)]


def framed(run):
    """`run` with the idle timeline around it that makes it whole and settled."""
    step = timedelta(minutes=5)
    return (intervals(run[0]["start"] - step, 1, "idle", 0.0) + run
            + intervals(run[-1]["start"] + step, 4, "idle", 0.0))


class FakeInflux:
    """Serves hvac_mode rows and stored bath_event starts by time range."""

    def __init__(self, baths, stored=(), first=utc(2026, 1, 10), days=1):
        """`baths` is (start, n_intervals) pairs on an otherwise idle timeline."""
        self.timeline = intervals(first, 288 * days, "idle", 0.0)
        for start, n in baths:
            for row in self.timeline:
                if start <= row["start"] < start + timedelta(minutes=5 * n):
                    row.update(intervals(row["start"], 1, "hot_water")[0])
        self.stored = list(stored)
        self.written = []

    def query_api(self):
        return self

    def write_api(self, write_options=None):
        return self

    def query(self, flux, org=None):
        lo, hi = (datetime.strptime(p.split(": ")[1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
                  for p in flux.split("range(")[1].split(")\n")[0].split(", "))
        if '"bath_event"' in flux:
            n = sum(lo <= t < hi for t in self.stored)
            records = [types.SimpleNamespace(get_value=lambda: n)] if n else []
        else:
            records = []
            for row in self.timeline:
                if lo <= row["start"] < hi:
                    values = dict(row, energy_hot_water_kwh=row["energy_kwh"])
                    records.append(types.SimpleNamespace(
                        get_time=lambda t=row["start"]: t, values=values))
        return [types.SimpleNamespace(records=records)]


def run_at(db, now):
    def record(write_api, event, status="completed"):
        db.written.append(event)
        db.stored.append(event["start"])
    with mock.patch.object(bd, "write_bath_event", side_effect=record):
        bd.normal_run(db, now=now)


class NormalRunTest(unittest.TestCase):
    START = utc(2026, 1, 10, 3, 0)

    def passes(self, db, first, last):
        now = first
        while now <= last:
            run_at(db, now)
            now += timedelta(minutes=10)

    def written_starts(self, db):
        return [e["start"] for e in db.written]

    def test_a_105_min_run_is_found_whole_and_written_once(self):
        db = FakeInflux([(self.START, 21)])
        self.passes(db, self.START, self.START + timedelta(hours=8))
        self.assertEqual(self.written_starts(db), [self.START])
        self.assertEqual(db.written[0]["duration_min"], 105.0)

    def test_two_baths_55_min_apart_are_both_written(self):
        second = self.START + timedelta(minutes=55)
        db = FakeInflux([(self.START, 6), (second, 6)])
        self.passes(db, self.START, self.START + timedelta(hours=8))
        self.assertEqual(self.written_starts(db), [self.START, second])

    def test_a_stored_clipped_start_inside_the_run_blocks_a_rewrite(self):
        for clipped in (5, 55):
            db = FakeInflux([(self.START, 12)], stored=[self.START + timedelta(minutes=clipped)])
            run_at(db, self.START + timedelta(minutes=90))
            self.assertEqual(db.written, [], f"clipped by {clipped} min")

    def test_a_stored_start_moved_earlier_by_reclassification_blocks_a_rewrite(self):
        db = FakeInflux([(self.START, 6)], stored=[self.START - timedelta(minutes=5)])
        run_at(db, self.START + timedelta(minutes=60))
        self.assertEqual(db.written, [])

    def test_a_stored_bath_that_ended_before_this_run_does_not_block_it(self):
        # 25-min bath, 5 idle minutes, then this run: the closest two can be
        db = FakeInflux([(self.START, 6)], stored=[self.START - timedelta(minutes=30)])
        run_at(db, self.START + timedelta(minutes=60))
        self.assertEqual(self.written_starts(db), [self.START])

    def test_a_pacific_now_reads_the_same_window_as_utc(self):
        db = FakeInflux([(self.START, 6)])
        now = (self.START + timedelta(minutes=60)).astimezone(ZoneInfo("America/Los_Angeles"))
        run_at(db, now)
        self.assertEqual(self.written_starts(db), [self.START])

    def test_now_defaults_to_the_current_time(self):
        with mock.patch.object(bd, "query_timeline", return_value=[]) as qt:
            bd.normal_run(mock.MagicMock())
        start, stop = (datetime.strptime(a, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
                       for a in qt.call_args[0][1:])
        self.assertLess(abs(datetime.now(UTC) - stop), timedelta(minutes=1))
        self.assertEqual(stop - start, timedelta(minutes=bd.LOOKBACK_MINUTES))


class BacktestTest(unittest.TestCase):
    NOW = utc(2026, 1, 15, 12, 0)

    def db(self, baths, stored=()):
        return FakeInflux(baths, stored, first=utc(2026, 1, 1), days=15)

    def backtest(self, db, days=14, write=False, now=NOW):
        out = io.StringIO()

        def record(write_api, event, status="completed"):
            db.written.append(event)
            db.stored.append(event["start"])
        with mock.patch.object(bd, "write_bath_event", side_effect=record), \
                contextlib.redirect_stdout(out):
            bd.backtest(db, days, write=write, now=now)
        return out.getvalue()

    def assert_found_once(self, edge):
        start = edge - timedelta(minutes=15)
        db = self.db([(start, 8)])
        out = self.backtest(db, write=True)
        self.assertEqual([(e["start"], e["duration_min"]) for e in db.written],
                         [(start, 40.0)])
        self.assertIn("Total events detected: 1", out)

    def test_a_bath_across_a_7_day_chunk_edge_is_found_once_and_whole(self):
        self.assert_found_once(self.NOW - timedelta(days=7))

    def test_a_bath_across_a_24_h_edge_is_found_once_and_whole(self):
        self.assert_found_once(self.NOW - timedelta(days=5))

    def test_without_write_nothing_is_written(self):
        db = self.db([(utc(2026, 1, 10, 3, 0), 6)])
        db.write_api = mock.Mock(side_effect=AssertionError("write_api opened"))
        out = self.backtest(db)
        self.assertIn("Total events detected: 1", out)
        self.assertEqual(db.written, [])

    def test_write_skips_a_stored_run(self):
        old, new = utc(2026, 1, 3, 3, 0), utc(2026, 1, 10, 3, 0)
        db = self.db([(old, 6), (new, 6)], stored=[old + timedelta(minutes=5)])
        out = self.backtest(db, write=True)
        self.assertEqual([e["start"] for e in db.written], [new])
        self.assertIn("Events written: 1", out)

    def test_times_are_printed_in_pacific(self):
        out = self.backtest(self.db([(utc(2026, 1, 10, 3, 0), 6)]))
        self.assertIn("2026-01-09 19:00 - 19:30", out)

    def test_a_pacific_now_reads_the_same_window_as_utc(self):
        # 25 h back from NOW; a window read 8 h early would miss this bath
        db = self.db([(utc(2026, 1, 15, 9, 0), 6)])
        out = self.backtest(db, days=1,
                            now=self.NOW.astimezone(ZoneInfo("America/Los_Angeles")))
        self.assertIn("Total events detected: 1", out)


class RunDetectionTest(unittest.TestCase):
    def test_detection_reads_the_timeline_not_raw_circuits(self):
        fake_intervals = [
            {"start": utc(2026, 1, 10, 3, 0) + timedelta(minutes=5 * i),
             "mode": "hot_water", "hp_mean_w": 3200.0, "hp_max_w": 3300.0,
             "aux_mean_w": 0.0, "aux_max_w": 0.0,
             "energy_kwh": 3200.0 * 5 / 60 / 1000}
            for i in range(6)
        ]
        with mock.patch.object(bd, "query_timeline", return_value=framed(fake_intervals)) as qt:
            events = bd.run_detection(mock.MagicMock(), utc(2026, 1, 10, 3, 0),
                                      utc(2026, 1, 10, 4, 30))
        qt.assert_called_once()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["duration_min"], 30.0)
        # schema keys write_bath_event consumes must all be present
        for key in ("start", "end", "duration_min", "hp_mean_power_w", "hp_max_power_w",
                    "aux_active", "aux_mean_power_w", "aux_max_power_w",
                    "energy_kwh", "cost_dollars"):
            self.assertIn(key, events[0])

    def test_non_hot_water_intervals_produce_no_event(self):
        # If run_detection still did its own power-threshold windowing (the old
        # raw-circuit path), high hp_mean_w alone would be enough to trigger a
        # detection regardless of mode. Going through attribution.bath_events
        # means only intervals actually labeled "hot_water" count -- a "heat"
        # run at the same power must NOT produce a bath event.
        fake_intervals = [
            {"start": utc(2026, 1, 10, 3, 0) + timedelta(minutes=5 * i),
             "mode": "heat", "hp_mean_w": 3200.0, "hp_max_w": 3300.0,
             "aux_mean_w": 0.0, "aux_max_w": 0.0,
             "energy_kwh": 3200.0 * 5 / 60 / 1000}
            for i in range(6)
        ]
        with mock.patch.object(bd, "query_timeline", return_value=framed(fake_intervals)):
            events = bd.run_detection(mock.MagicMock(), utc(2026, 1, 10, 3, 0),
                                      utc(2026, 1, 10, 4, 30))
        self.assertEqual(events, [])

    def test_old_raw_circuit_path_is_gone(self):
        self.assertFalse(hasattr(bd, "query_circuit_power"))
        self.assertFalse(hasattr(bd, "find_bath_events"))
        self.assertFalse(hasattr(bd, "analyze_window"))
        self.assertFalse(hasattr(bd, "is_bath_like"))
        for const in ("HP_CIRCUIT", "AUX_CIRCUIT", "WINDOW_MINUTES", "STEP_MINUTES",
                      "POWER_THRESHOLD", "DUTY_CYCLE_MIN", "MAX_TRANSITIONS",
                      "MEAN_POWER_MIN"):
            self.assertFalse(hasattr(bd, const), f"{const} should have been deleted")


if __name__ == "__main__":
    unittest.main()
