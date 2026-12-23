"""Tests for attribution.py — pure run-grouping + bath predicate over the
classified hvac_mode timeline (#14 sub-project 2).

    cd pi && python3 test_attribution.py

Nothing here touches the network or a real InfluxDB.
"""
import sys
import types
import unittest
from datetime import datetime, timezone, timedelta
from unittest import mock

if "influxdb_client" not in sys.modules:
    _ic = types.ModuleType("influxdb_client")
    _ic.InfluxDBClient = object
    # A lambda factory, not the MagicMock class itself: `Point("weather")` must
    # return a fresh, unrestricted mock. Assigning the class directly would make
    # the call `Point("weather")` bind "weather" to MagicMock's `spec` kwarg,
    # which then rejects the `.field(...)` chain weather_poller.py relies on
    # (a plain string has no `.field` attribute for the spec to allow).
    _ic.Point = lambda *a, **k: mock.MagicMock()
    sys.modules["influxdb_client"] = _ic
    _wa = types.ModuleType("influxdb_client.client.write_api")
    _wa.SYNCHRONOUS = "sync"
    sys.modules["influxdb_client.client.write_api"] = _wa

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
import attribution as at   # noqa: E402

UTC = timezone.utc

def utc(*args):
    return datetime(*args, tzinfo=UTC)

def iv(start, mode, hp_mean=3200.0, aux_mean=0.0):
    return {"start": start, "mode": mode, "hp_mean_w": hp_mean, "hp_max_w": hp_mean,
            "aux_mean_w": aux_mean, "aux_max_w": aux_mean,
            "energy_kwh": (hp_mean + aux_mean) * 5 / 60 / 1000, "n_samples": 10}

def series(start, n, mode, **kw):
    return [iv(start + timedelta(minutes=5 * i), mode, **kw) for i in range(n)]

def framed(run, before=1, after=4):
    """`run` with idle intervals around it, so bath_events sees it whole (it
    did not start before the timeline) and settled (20 min of timeline after)."""
    step = timedelta(minutes=5)
    lead = series(run[0]["start"] - before * step, before, "idle", hp_mean=0.0)
    tail = series(run[-1]["start"] + step, after, "idle", hp_mean=0.0)
    return lead + run + tail

class RunsTest(unittest.TestCase):
    def test_groups_contiguous_same_mode(self):
        ivs = (series(utc(2026, 1, 10, 3, 0), 2, "idle")
               + series(utc(2026, 1, 10, 3, 10), 6, "hot_water")
               + series(utc(2026, 1, 10, 3, 40), 2, "heat"))
        out = at.runs(ivs, "hot_water")
        self.assertEqual(len(out), 1)
        self.assertEqual(len(out[0]), 6)

    def test_gap_breaks_a_run(self):
        ivs = (series(utc(2026, 1, 10, 3, 0), 3, "hot_water")
               + series(utc(2026, 1, 10, 3, 30), 3, "hot_water"))
        self.assertEqual(len(at.runs(ivs, "hot_water")), 2)

    def test_empty(self):
        self.assertEqual(at.runs([], "hot_water"), [])

class BathEventsTest(unittest.TestCase):
    def test_long_hot_water_run_is_a_bath_with_detector_schema(self):
        ivs = series(utc(2026, 1, 10, 3, 0), 6, "hot_water", hp_mean=3200.0, aux_mean=100.0)
        events = at.bath_events(framed(ivs))
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["start"], utc(2026, 1, 10, 3, 0))
        self.assertEqual(ev["end"], utc(2026, 1, 10, 3, 30))
        self.assertEqual(ev["duration_min"], 30.0)
        self.assertEqual(ev["hp_mean_power_w"], 3200.0)
        self.assertEqual(ev["hp_max_power_w"], 3200.0)
        self.assertTrue(ev["aux_active"])
        self.assertEqual(ev["aux_mean_power_w"], 100.0)
        # energy: sum of interval energies; cost via rates
        self.assertAlmostEqual(ev["energy_kwh"], 6 * 3300 * 5 / 60 / 1000, places=6)
        self.assertGreater(ev["cost_dollars"], 0)

    def test_edge_fragments_do_not_drag_a_bath_under_the_power_floor(self):
        # 8 x 2500 W core framed by low-power edge fragments: whole-run mean is
        # 2120 W (under the 2400 W floor), core mean is 2500 W -> still a bath,
        # reported over the whole run
        run = (series(utc(2026, 3, 1, 4, 0), 1, "hot_water", hp_mean=600.0)
               + series(utc(2026, 3, 1, 4, 5), 8, "hot_water", hp_mean=2500.0)
               + series(utc(2026, 3, 1, 4, 45), 1, "hot_water", hp_mean=600.0))
        events = at.bath_events(framed(run))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["start"], utc(2026, 3, 1, 4, 0))
        self.assertEqual(events[0]["hp_mean_power_w"], 2500.0)
        self.assertEqual(events[0]["duration_min"], 40.0)

    def test_short_run_is_not_a_bath(self):
        ivs = series(utc(2026, 1, 10, 3, 0), 4, "hot_water")   # 20 min < 25
        self.assertEqual(at.bath_events(framed(ivs)), [])

    def test_weak_run_is_not_a_bath(self):
        ivs = series(utc(2026, 1, 10, 3, 0), 6, "hot_water", hp_mean=2000.0)
        self.assertEqual(at.bath_events(framed(ivs)), [])

    def test_aux_inactive_when_aux_near_zero(self):
        ivs = series(utc(2026, 1, 10, 3, 0), 6, "hot_water", aux_mean=0.0)
        self.assertFalse(at.bath_events(framed(ivs))[0]["aux_active"])

    def test_shower_shaped_run_clears_duration_and_power_but_not_energy(self):
        # 5 intervals = 25 min (meets BATH_MIN_MINUTES exactly). hp_mean=2448 W
        # clears BATH_MEAN_POWER_MIN_W (2400). Total energy = 5 * 2448 * 5/60/1000
        # = 1.02 kWh, under BATH_MIN_KWH (1.5). This is a "shower" per the Phase 0
        # findings: duration and power alone can't separate it from a real bath,
        # only the energy floor does.
        ivs = series(utc(2026, 1, 10, 3, 0), 5, "hot_water", hp_mean=2448.0)
        self.assertEqual(len(ivs) * 5, at.BATH_MIN_MINUTES)
        self.assertGreaterEqual(2448.0, at.BATH_MEAN_POWER_MIN_W)
        total_kwh = sum(i["energy_kwh"] for i in ivs)
        self.assertAlmostEqual(total_kwh, 1.02, places=6)
        self.assertLess(total_kwh, at.BATH_MIN_KWH)
        self.assertEqual(at.bath_events(framed(ivs)), [])

    def test_run_just_above_the_energy_floor_is_a_bath(self):
        # Same 25-min duration, but hp_mean=3700 W pushes total energy to
        # ~1.54 kWh, just above BATH_MIN_KWH -- confirms the floor doesn't
        # simply reject every run.
        ivs = series(utc(2026, 1, 10, 3, 0), 5, "hot_water", hp_mean=3700.0)
        total_kwh = sum(i["energy_kwh"] for i in ivs)
        self.assertGreater(total_kwh, at.BATH_MIN_KWH)
        events = at.bath_events(framed(ivs))
        self.assertEqual(len(events), 1)

class WholeAndSettledTest(unittest.TestCase):
    RUN_START = utc(2026, 1, 10, 3, 0)

    def run_of(self, n=6):
        return series(self.RUN_START, n, "hot_water")

    def test_run_touching_the_window_start_is_skipped(self):
        # it may have lost its real start to the lookback
        self.assertEqual(at.bath_events(framed(self.run_of(), before=0)), [])

    def test_run_still_going_is_skipped(self):
        self.assertEqual(at.bath_events(framed(self.run_of(), after=0)), [])

    def test_run_ended_15_min_before_the_timeline_end_is_not_settled(self):
        self.assertEqual(at.bath_events(framed(self.run_of(), after=3)), [])

    def test_run_ended_20_min_before_the_timeline_end_is_judged(self):
        self.assertEqual(len(at.bath_events(framed(self.run_of(), after=4))), 1)

    def test_successive_passes_give_one_identical_start(self):
        timeline = framed(self.run_of(), before=12, after=30)
        starts, judged = set(), 0
        for hi in range(1, len(timeline) + 1, 2):      # a pass every 10 min
            for ev in at.bath_events(timeline[max(0, hi - 24):hi]):
                starts.add(ev["start"])
                judged += 1
        self.assertEqual(starts, {self.RUN_START})
        self.assertGreater(judged, 1)

    def test_run_right_after_a_gap_counts_when_intervals_precede_the_gap(self):
        earlier = series(self.RUN_START - timedelta(hours=1), 2, "idle", hp_mean=0.0)
        events = at.bath_events(earlier + framed(self.run_of(), before=0))
        self.assertEqual([e["start"] for e in events], [self.RUN_START])


class OverlapsTest(unittest.TestCase):
    EVENT = {"start": utc(2026, 1, 10, 3, 0), "end": utc(2026, 1, 10, 3, 30)}

    def overlaps(self, start_min, end_min):
        t = self.EVENT["start"]
        return at.overlaps(self.EVENT, [{"start": t + timedelta(minutes=start_min),
                                         "end": t + timedelta(minutes=end_min)}])

    def test_partial_and_contained_spans_overlap(self):
        for span in ((-10, 5), (25, 40), (5, 20), (-5, 35)):
            self.assertTrue(self.overlaps(*span), span)

    def test_touching_spans_do_not(self):
        self.assertFalse(self.overlaps(-15, 0))
        self.assertFalse(self.overlaps(30, 45))

    def test_no_spans(self):
        self.assertFalse(at.overlaps(self.EVENT, []))


class ColdWeatherRuleTest(unittest.TestCase):
    def test_floor_follows_the_line_and_is_flat_above_60f(self):
        self.assertEqual(at.bath_peak_floor_w(38.0), 6600 - 53 * 38 - 900)     # 3686
        self.assertEqual(at.bath_peak_floor_w(60.0), 2520)
        self.assertEqual(at.bath_peak_floor_w(85.0), 2520)

    def test_peak_on_the_floor_is_a_bath_and_one_watt_under_is_heating(self):
        self.assertFalse(at.is_space_heating(3686.0, 38.0))
        self.assertTrue(at.is_space_heating(3685.0, 38.0))

    def test_no_temperature_is_never_heating(self):
        self.assertFalse(at.is_space_heating(100.0, None))

    def test_known_2026_runs_fall_on_the_right_side(self):
        # (peak 5-min W, outdoor F) from the 2026 research data, consistent with
        # section 10 of the notes
        self.assertTrue(at.is_space_heating(3257.0, 38.5))    # 12-16 02:45
        self.assertTrue(at.is_space_heating(2575.0, 38.8))    # 12-19 11:50
        self.assertTrue(at.is_space_heating(3438.0, 39.4))    # 12-19 13:35
        self.assertFalse(at.is_space_heating(4455.0, 32.8))   # 12-20 17:50
        self.assertFalse(at.is_space_heating(4432.0, 41.2))   # 12-12 21:15
        self.assertFalse(at.is_space_heating(3868.0, 38.0))   # 01-25 12:05, nearest kept

    def test_bath_event_carries_the_peak_5min_mean_of_the_whole_run(self):
        run = series(utc(2026, 1, 10, 3, 0), 6, "hot_water", hp_mean=3200.0)
        run[2] = iv(run[2]["start"], "hot_water", hp_mean=4100.0)
        events = at.bath_events(framed(run))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["hp_peak_5min_w"], 4100.0)


if __name__ == "__main__":
    unittest.main()
