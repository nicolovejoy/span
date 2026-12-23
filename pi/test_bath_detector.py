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
    """Serves hvac_mode rows, stored bath_event starts, 5-min sub-panel
    levels and outdoor temperatures by time range."""

    def __init__(self, baths, stored=(), first=utc(2026, 1, 10), days=1,
                 levels=None, temps=None):
        """`baths` is (start, n_intervals) pairs on an otherwise idle timeline.
        `levels` maps a bucket start to its sub-panel watts, `temps` a time to
        its outdoor temp_f."""
        self.levels = levels or {}
        self.level_queries = []
        self.temps = temps or {}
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
        if '"feedthrough_power_w"' in flux:
            self.level_queries.append((lo, hi, flux))
            records = [types.SimpleNamespace(get_time=lambda t=t: t,
                                             get_value=lambda w=w: w)
                       for t, w in sorted(self.levels.items()) if lo <= t < hi]
        elif '"weather"' in flux:
            assert '"temp_f"' in flux and "last()" in flux, flux
            records = [types.SimpleNamespace(get_value=lambda v=v: v)
                       for t, v in sorted(self.temps.items()) if lo <= t < hi][-1:]
        elif '"bath_event"' in flux:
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

    def test_a_bath_across_a_chunk_edge_is_found_once_and_whole(self):
        self.assert_found_once(self.NOW - timedelta(days=bd.BACKFILL_CHUNK_DAYS))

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
        # 3 h back from NOW; a window read 8 h early would miss this bath
        db = self.db([(utc(2026, 1, 15, 9, 0), 6)])
        out = self.backtest(db, days=1,
                            now=self.NOW.astimezone(ZoneInfo("America/Los_Angeles")))
        self.assertIn("Total events detected: 1", out)


def wash(start, n, watts=1000.0):
    return {start + timedelta(minutes=5 * i): watts for i in range(n)}


class WasherCheckTest(unittest.TestCase):
    START = utc(2026, 1, 10, 3, 0)        # 19:00 Pacific, a 30 min bath
    AFTER = utc(2026, 1, 10, 4, 0)

    def db(self, levels):
        return FakeInflux([(self.START, 6)], levels=levels)

    def detect(self, db):
        return bd.run_detection(db, utc(2026, 1, 10), utc(2026, 1, 10, 6, 0))

    def before(self, minutes):
        return self.START - timedelta(minutes=minutes)

    def test_a_wash_that_starts_before_the_run_and_overlaps_it_rejects_it(self):
        self.assertEqual(self.detect(self.db(wash(self.before(10), 3))), [])

    def test_a_wash_that_ends_as_the_run_starts_does_not(self):
        self.assertEqual(len(self.detect(self.db(wash(self.before(15), 3)))), 1)

    def test_a_wash_that_starts_as_the_run_ends_does_not(self):
        end = self.START + timedelta(minutes=30)
        self.assertEqual(len(self.detect(self.db(wash(end, 3)))), 1)

    def test_no_sub_panel_data_keeps_the_bath(self):
        self.assertEqual(len(self.detect(self.db({}))), 1)

    def test_the_query_covers_the_run_widened_by_15_min(self):
        db = self.db({})
        self.detect(db)
        [(lo, hi, flux)] = db.level_queries
        self.assertEqual((lo, hi), (self.before(15), self.START + timedelta(minutes=45)))
        self.assertLess(flux.index("math.abs"), flux.index("aggregateWindow"))
        for part in ('import "math"', "every: 5m", "fn: median",
                     "createEmpty: false", 'timeSrc: "_start"'):
            self.assertIn(part, flux)

    def test_the_query_range_is_widened_to_whole_buckets(self):
        db = self.db({})
        bd.query_sub_panel_levels(db, utc(2026, 1, 10, 3, 2, 30), utc(2026, 1, 10, 3, 31))
        [(lo, hi, _)] = db.level_queries
        self.assertEqual((lo, hi), (utc(2026, 1, 10, 3, 0), utc(2026, 1, 10, 3, 35)))

    def test_no_candidates_no_query(self):
        db = FakeInflux([])
        self.detect(db)
        self.assertEqual(db.level_queries, [])

    def test_normal_run_writes_nothing_for_a_wash_and_logs_it_in_pacific(self):
        db = self.db(wash(self.before(5), 4))
        with self.assertLogs(bd.logger, "INFO") as logs:
            run_at(db, self.AFTER)
        self.assertEqual(db.written, [])
        self.assertRegex("\n".join(logs.output), r"INFO:.*wash.*2026-01-09 19:00-19:30")

    def test_backtest_applies_the_check_too(self):
        db = self.db(wash(self.before(5), 4))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bd.backtest(db, 1, now=self.AFTER)
        self.assertIn("Total events detected: 0", out.getvalue())


class ColdRuleTest(unittest.TestCase):
    START = utc(2026, 1, 10, 3, 0)        # 19:00 Pacific, a 30 min run
    AFTER = utc(2026, 1, 10, 4, 0)

    def db(self, temps, hp_mean=3200.0, levels=None):
        """`temps` maps minutes relative to the run's start to temp_f."""
        db = FakeInflux([], levels=levels, temps={
            self.START + timedelta(minutes=m): v for m, v in temps.items()})
        db.timeline = framed(intervals(self.START, 6, "hot_water", hp_mean))
        return db

    def written(self, db):
        run_at(db, self.AFTER)
        return db.written

    def test_low_peak_run_on_a_cold_day_is_not_written(self):
        db = self.db({-60: 38.0})
        with self.assertLogs(bd.logger, "INFO") as logs:
            self.assertEqual(self.written(db), [])
        self.assertIn("INFO:bath_detector:Not a bath, heating: "
                      "2026-01-09 19:00-19:30, peak 3200 W at 38F", logs.output)

    def test_same_run_on_a_warm_day_is_written(self):
        self.assertEqual(len(self.written(self.db({-60: 62.0}))), 1)

    def test_high_peak_run_on_a_cold_day_is_written(self):
        self.assertEqual(len(self.written(self.db({-60: 38.0}, hp_mean=4300.0))), 1)

    def test_no_weather_keeps_the_bath_and_logs_it(self):
        with self.assertLogs(bd.logger, "INFO") as logs:
            self.assertEqual(len(self.written(self.db({}))), 1)
        self.assertIn("INFO:bath_detector:No outdoor temperature for "
                      "2026-01-09 19:00, cold-weather rule skipped", logs.output)

    def test_temperature_older_than_3_hours_is_ignored(self):
        self.assertEqual(len(self.written(self.db({-181: 38.0}))), 1)

    def test_temperature_exactly_3_hours_old_is_used(self):
        self.assertEqual(self.written(self.db({-180: 38.0})), [])

    def test_temperature_at_the_run_start_is_used(self):
        self.assertEqual(self.written(self.db({0: 38.0})), [])

    def test_temperature_after_the_run_start_is_ignored(self):
        self.assertEqual(len(self.written(self.db({5: 38.0}))), 1)

    def test_latest_of_several_readings_is_used(self):
        self.assertEqual(self.written(self.db({-120: 62.0, -30: 38.0})), [])

    def test_rejected_run_is_not_written_on_later_passes(self):
        db = self.db({-60: 38.0})
        with self.assertLogs(bd.logger, "DEBUG") as logs:
            for i in range(5):
                run_at(db, self.AFTER + timedelta(minutes=10 * i))
        self.assertEqual(db.written, [])
        rejections = [r for r in logs.records if "heating" in r.getMessage()]
        self.assertEqual([r.levelname for r in rejections], ["INFO"] * 5)

    def test_backtest_applies_the_rule(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bd.backtest(self.db({-60: 38.0}), 1, now=self.AFTER)
        self.assertIn("Total events detected: 0", out.getvalue())
        self.assertNotIn("HP avg", out.getvalue())

    def test_washer_rejection_does_not_read_the_temperature(self):
        levels = wash(self.START - timedelta(minutes=5), 4)
        with mock.patch.object(bd, "query_outdoor_temp") as temp:
            self.assertEqual(self.written(self.db({}, levels=levels)), [])
        temp.assert_not_called()


class LogTimeTest(unittest.TestCase):
    def test_written_and_already_recorded_lines_are_in_pacific(self):
        db = FakeInflux([(utc(2026, 1, 10, 3, 0), 6)])
        for expected in ("Wrote bath_event", "already recorded"):
            with self.assertLogs(bd.logger, "DEBUG") as logs:
                run_at(db, utc(2026, 1, 10, 4, 0))
            line = next(m for m in logs.output if expected in m)
            self.assertIn("2026-01-09 19:00", line)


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
