"""Tests for laundry.py, the pure dryer-run finder.

The shapes are taken from real 30-second sub-panel samples: the heating element
switches fully on (~5.7 kW) or off, and the drum motor (~250 W) keeps turning
while it is off.
"""

import unittest
from datetime import datetime, timedelta, timezone

import laundry

T0 = datetime(2026, 9, 14, 19, 0, tzinfo=timezone.utc)
STEP = timedelta(seconds=30)

IDLE = 50
DRUM = IDLE + 250
HEAT = 5750
WASH = 1000     # a heated wash on the same sub-panel


def samples(spec):
    """spec: list of (minutes, power_w) segments, sampled every 30 s."""
    out = []
    t = T0
    for minutes, power in spec:
        for _ in range(round(minutes * 2)):
            out.append({"time": t, "power": float(power)})
            t += STEP
    return out


LOAD = [(12, HEAT), (1.5, DRUM), (3, HEAT), (2.5, DRUM), (2, HEAT), (4.5, DRUM), (2, HEAT)]
LOAD_HEAT_MIN = 19
LOAD_KWH = (LOAD_HEAT_MIN * (HEAT - IDLE) + 8.5 * (DRUM - IDLE)) / 60 / 1000


def runs(spec):
    return laundry.find_dryer_runs(samples(spec))


class GroupingTest(unittest.TestCase):
    def test_a_cycling_load_is_one_run(self):
        found = runs([(20, IDLE)] + LOAD + [(5, DRUM), (20, IDLE)])
        self.assertEqual(len(found), 1)
        r = found[0]
        self.assertEqual(r["start"], T0 + timedelta(minutes=20))
        self.assertEqual(r["end"], T0 + timedelta(minutes=47))
        self.assertAlmostEqual(r["duration_min"], 27.0, delta=0.1)

    def test_heater_off_longer_than_the_join_gap_splits(self):
        gap = laundry.JOIN_GAP_MIN
        found = runs([(20, IDLE), (12, HEAT), (gap + 1, DRUM), (12, HEAT), (20, IDLE)])
        self.assertEqual(len(found), 2)

    def test_late_short_burst_is_its_own_run(self):
        found = runs([(20, IDLE)] + LOAD + [(60, IDLE), (4, HEAT), (5, DRUM), (20, IDLE)])
        self.assertEqual(len(found), 2)
        self.assertAlmostEqual(found[1]["duration_min"], 3.5, delta=0.1)
        self.assertAlmostEqual(found[1]["energy_kwh"], 0.38, delta=0.01)

    def test_isolated_spikes_are_not_a_run_even_when_close_together(self):
        # Another load on the sub-panel throws single ~3.1 kW samples minutes apart.
        self.assertEqual(
            runs([(20, IDLE), (0.5, 3100), (5, IDLE), (0.5, 3100), (20, IDLE)]), [])

    def test_heated_wash_alone_is_not_a_run(self):
        self.assertEqual(runs([(20, IDLE), (25, WASH), (20, IDLE)]), [])

    def test_no_samples(self):
        self.assertEqual(laundry.find_dryer_runs([]), [])

    def test_long_feed_outage_does_not_join_two_runs(self):
        a = samples([(20, IDLE), (12, HEAT)])
        b = [{**s, "time": s["time"] + timedelta(hours=2)}
             for s in samples([(12, HEAT), (20, IDLE)])]
        found = laundry.find_dryer_runs(a + b)
        self.assertEqual(len(found), 2)
        for r in found:
            self.assertLess(r["energy_kwh"], 1.2)   # the hole is not billed


class CompletenessTest(unittest.TestCase):
    """A run is returned only when nothing outside the samples can change it,
    so every pass that returns it returns the same start and energy."""

    def test_open_run_is_not_emitted(self):
        self.assertEqual(runs([(20, IDLE)] + LOAD), [])

    def test_run_waits_for_its_whole_baseline_window(self):
        early = laundry.POST_SKIP_MIN + laundry.BASELINE_MIN - 2
        self.assertEqual(runs([(20, IDLE)] + LOAD + [(early, IDLE)]), [])
        self.assertEqual(len(runs([(20, IDLE)] + LOAD + [(early + 3, IDLE)])), 1)

    def test_run_clipped_by_the_start_of_the_samples_is_not_emitted(self):
        # The loop's lookback slides across old runs. A clipped one would have
        # a new start time, i.e. a duplicate event.
        whole = samples([(20, IDLE)] + LOAD + [(30, IDLE)])
        full = laundry.find_dryer_runs(whole)
        self.assertEqual(len(full), 1)
        for cut in range(len(whole)):
            self.assertIn(laundry.find_dryer_runs(whole[cut:]), ([], full))


class EnergyTest(unittest.TestCase):
    def test_energy_is_above_the_surrounding_baseline(self):
        for idle in (30, 250):
            spec = [(m, p - IDLE + idle) for m, p in LOAD]
            r = runs([(20, idle)] + spec + [(30, idle)])[0]
            self.assertAlmostEqual(r["energy_kwh"], LOAD_KWH, delta=0.01)

    def test_drum_cooldown_after_the_run_is_not_baseline(self):
        r = runs([(20, IDLE)] + LOAD + [(5, DRUM), (20, IDLE)])[0]
        self.assertAlmostEqual(r["energy_kwh"], LOAD_KWH, delta=0.01)

    def test_wash_heating_before_the_run_is_not_a_baseline(self):
        r = runs([(20, WASH)] + LOAD + [(30, IDLE)])[0]
        self.assertAlmostEqual(r["energy_kwh"], LOAD_KWH, delta=0.05)

    def test_wash_heating_after_the_run_is_not_a_baseline(self):
        r = runs([(20, IDLE)] + LOAD + [(3, IDLE), (30, WASH)])[0]
        self.assertAlmostEqual(r["energy_kwh"], LOAD_KWH, delta=0.05)

    def test_wash_heating_inside_the_run_is_not_dryer_energy(self):
        # Starts in the first heater-off gap and ends in the last one.
        spec = [(20, IDLE), LOAD[0]]
        spec += [(m, p + WASH) for m, p in LOAD[1:6]] + [LOAD[6], (30, IDLE)]
        r = runs(spec)[0]
        self.assertAlmostEqual(r["energy_kwh"], LOAD_KWH, delta=0.05)

    def test_wash_heating_throughout_is_not_dryer_energy(self):
        spec = [(20, WASH)] + [(m, p + WASH - IDLE) for m, p in LOAD] + [(30, WASH)]
        self.assertAlmostEqual(runs(spec)[0]["energy_kwh"], LOAD_KWH, delta=0.05)

    def test_powers_are_the_dryers_own(self):
        r = runs([(20, 250)] + [(10, HEAT)] + [(30, 250)])[0]
        self.assertAlmostEqual(r["mean_power_w"], HEAT - 250, delta=1)
        self.assertAlmostEqual(r["max_power_w"], HEAT - 250, delta=1)


def levels(*powers, gap_after=None):
    """5-min buckets from T0; `gap_after` skips one bucket after that index."""
    return [{"start": T0 + timedelta(minutes=5 * (i + (gap_after is not None and i > gap_after))),
             "power": float(p)} for i, p in enumerate(powers)]


def washes(*powers, **kw):
    return laundry.find_heated_washes(levels(*powers, **kw))


class HeatedWashTest(unittest.TestCase):
    def test_15_min_in_the_band_is_a_wash_ending_after_its_last_bucket(self):
        self.assertEqual(washes(50, 1000, 1000, 1000, 50),
                         [{"start": T0 + timedelta(minutes=5), "end": T0 + timedelta(minutes=20)}])

    def test_10_min_is_not(self):
        self.assertEqual(washes(50, 1000, 1000, 50), [])

    def test_the_band_edges_are_inside_it(self):
        self.assertEqual(len(washes(800, 1300, 800)), 1)

    def test_just_outside_the_band_is_not(self):
        self.assertEqual(washes(799, 799, 799), [])
        self.assertEqual(washes(1301, 1301, 1301), [])

    def test_a_missing_bucket_breaks_the_group(self):
        self.assertEqual(washes(1000, 1000, 1000, 1000, gap_after=1), [])

    def test_two_washes(self):
        self.assertEqual(len(washes(1000, 1000, 1000, 300, 1000, 1000, 1000)), 2)

    def test_no_data(self):
        self.assertEqual(laundry.find_heated_washes([]), [])


IDLE12 = [150] * 12     # 60 min of idle, the settle margin


def wash_events(*powers):
    return laundry.find_wash_events(levels(*powers))


class WashEventTest(unittest.TestCase):
    def test_two_heat_phases_are_one_wash(self):
        found = wash_events(*IDLE12, 1000, 1000, 1000, *[150] * 5, 1100, 1100, 1100, *IDLE12)
        self.assertEqual(found, [{
            "start": T0 + timedelta(minutes=60), "end": T0 + timedelta(minutes=115),
            "duration_min": 55.0, "mean_power_w": 900.0, "max_power_w": 950.0,
            "energy_kwh": 0.45, "heat_phases": 2,
        }])

    def test_a_45_min_gap_joins_and_a_50_min_gap_does_not(self):
        phase = [1000] * 3
        self.assertEqual(len(wash_events(*IDLE12, *phase, *[150] * 9, *phase, *IDLE12)), 1)
        self.assertEqual(len(wash_events(*IDLE12, *phase, *[150] * 10, *phase, *IDLE12)), 2)

    def test_single_phase(self):
        (e,) = wash_events(*IDLE12, 950, 950, 950, *IDLE12)
        self.assertEqual((e["heat_phases"], e["duration_min"], e["energy_kwh"]), (1, 15.0, 0.2))

    def test_not_returned_until_60_min_of_levels_follow_it(self):
        self.assertEqual(wash_events(*IDLE12, 1000, 1000, 1000, *[150] * 11), [])
        self.assertEqual(len(wash_events(*IDLE12, 1000, 1000, 1000, *[150] * 12)), 1)

    def test_not_returned_without_60_min_of_levels_before_it(self):
        self.assertEqual(wash_events(*[150] * 11, 1000, 1000, 1000, *IDLE12), [])

    def test_idle_is_the_lower_side(self):
        (e,) = wash_events(*IDLE12, 1000, 1000, 1000, *[400] * 12)
        self.assertEqual(e["mean_power_w"], 850.0)

    def test_no_idle_bucket_on_either_side_means_idle_zero(self):
        (e,) = wash_events(*[5000] * 12, 1000, 1000, 1000, *[5000] * 12)
        self.assertEqual((e["mean_power_w"], e["energy_kwh"]), (1000.0, 0.25))

    def test_no_data(self):
        self.assertEqual(laundry.find_wash_events([]), [])


if __name__ == "__main__":
    unittest.main()
