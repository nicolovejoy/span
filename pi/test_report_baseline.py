"""
    cd pi && python3 test_report_baseline.py
"""
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import report_baseline as rb

PT = ZoneInfo("America/Los_Angeles")
UTC = timezone.utc


class MedianMadTest(unittest.TestCase):
    def test_median_odd_and_even(self):
        self.assertEqual(rb.median([1, 3, 2]), 2)
        self.assertEqual(rb.median([1, 2, 3, 4]), 2.5)

    def test_mad_is_normal_consistent(self):
        # symmetric spread around 10: MAD * 1.4826 approximates stdev for a
        # normal-ish sample
        samples = [8, 9, 10, 11, 12]
        self.assertAlmostEqual(rb.mad(samples), 1.4826, places=3)

    def test_compute_baseline_reports_sample_count(self):
        b = rb.compute_baseline([1.0, 2.0, 3.0])
        self.assertEqual(b.n, 3)
        self.assertEqual(b.median, 2.0)


class EvaluateTest(unittest.TestCase):
    def test_fires_only_when_both_z_and_floor_exceeded(self):
        # 8 samples all near 10, one outlier value of 20 to evaluate
        baseline = rb.compute_baseline([9, 10, 10, 11, 10, 9, 10, 11])
        result = rb.evaluate(20.0, baseline)
        self.assertTrue(result.is_anomalous)
        self.assertGreater(abs(result.z), 3)

    def test_floor_suppresses_a_small_wobble_on_a_tiny_category(self):
        # Lights-scale baseline: median 0.3, near-zero MAD — without the floor
        # a 0.3 kWh wobble would fire on z alone
        baseline = rb.compute_baseline([0.28, 0.30, 0.29, 0.31, 0.30, 0.29, 0.30, 0.31])
        result = rb.evaluate(0.6, baseline)   # +0.3 kWh swing, well under the 1.0 kWh floor
        self.assertFalse(result.is_anomalous)

    def test_floor_scales_with_a_large_category(self):
        # Car-scale baseline: median 40 kWh — 20% floor (8 kWh) dominates the 1.0 kWh minimum
        baseline = rb.compute_baseline([38, 40, 39, 41, 40, 39, 40, 42])
        just_under = rb.evaluate(47.5, baseline)   # 7.5 kWh over — under the 8 kWh floor
        self.assertFalse(just_under.is_anomalous)

    def test_degenerate_mad_zero_falls_back_to_percentage_floor(self):
        baseline = rb.compute_baseline([5.0] * 8)   # mad == 0
        self.assertEqual(baseline.mad, 0.0)
        small = rb.evaluate(6.0, baseline)          # 20% over — under the 50% fallback floor
        self.assertFalse(small.is_anomalous)
        self.assertIsNone(small.z)
        big = rb.evaluate(8.0, baseline)             # 60% over — trips the 50% fallback floor
        self.assertTrue(big.is_anomalous)

    def test_zero_median_baseline_gives_pct_none_not_inf(self):
        # A category that's genuinely idle on this weekday (e.g. an EV charger
        # with several zero-usage trailing weekdays) has median == 0. A nonzero,
        # anomalous value must not produce pct == inf (garbage in the email
        # subject) — it's undefined, so it should be None.
        baseline = rb.compute_baseline([0.0] * 8)
        self.assertEqual(baseline.median, 0.0)
        result = rb.evaluate(6.0, baseline)
        self.assertIsNone(result.pct)
        self.assertTrue(result.is_anomalous)   # 6.0 > max(0.5*0, 1.0) floor
        self.assertIsNone(result.z)            # mad == 0 -> percentage-fallback branch


class WeekdayBucketingTest(unittest.TestCase):
    def test_trailing_same_weekday_dates_is_oldest_first(self):
        # 2026-08-18 is a Tuesday; the target itself is excluded, so the three
        # Tuesdays immediately before it are 2026-07-28, 08-04, 08-11
        got = rb.trailing_same_weekday_dates(date(2026, 8, 18), n=3)
        self.assertEqual(got, [date(2026, 7, 28), date(2026, 8, 4), date(2026, 8, 11)])

    def test_trailing_same_weekday_survives_a_dst_boundary(self):
        # 2026-03-10 is a Tuesday, one day after the 2026-03-08 spring-forward —
        # trailing_same_weekday_dates is pure calendar-week arithmetic (timedelta
        # weeks), which is DST-agnostic by construction; this test locks that in.
        got = rb.trailing_same_weekday_dates(date(2026, 3, 10), n=8)
        self.assertEqual(len(got), 8)
        self.assertTrue(all(d.weekday() == 1 for d in got))  # all Tuesdays
        self.assertEqual(got[-1], date(2026, 3, 3))


class CoverageTest(unittest.TestCase):
    def test_day_coverage_threshold(self):
        self.assertTrue(rb.day_coverage_ok(0.90))
        self.assertFalse(rb.day_coverage_ok(0.89))

    def test_category_coverage_threshold(self):
        self.assertTrue(rb.category_coverage_ok(6))
        self.assertFalse(rb.category_coverage_ok(5))


class SuppressionStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_is_no_prior_alert(self):
        state = rb.load_state(self.path, "HVAC")
        self.assertIsNone(state.last_alert_date)

    def test_corrupt_json_is_no_prior_alert(self):
        self.path.write_text("{not valid json")
        state = rb.load_state(self.path, "HVAC")
        self.assertIsNone(state.last_alert_date)

    def test_save_then_load_round_trips(self):
        rb.save_state(self.path, "HVAC", date(2026, 8, 18), 4.2)
        state = rb.load_state(self.path, "HVAC")
        self.assertEqual(state.last_alert_date, date(2026, 8, 18))
        self.assertAlmostEqual(state.last_z, 4.2)

    def test_save_preserves_other_categories(self):
        rb.save_state(self.path, "HVAC", date(2026, 8, 18), 4.2)
        rb.save_state(self.path, "Lights", date(2026, 8, 19), 3.5)
        data = json.loads(self.path.read_text())
        self.assertIn("HVAC", data)
        self.assertIn("Lights", data)

    def test_clear_removes_the_category_only(self):
        rb.save_state(self.path, "HVAC", date(2026, 8, 18), 4.2)
        rb.save_state(self.path, "Lights", date(2026, 8, 19), 3.5)
        rb.clear_state(self.path, "HVAC")
        self.assertIsNone(rb.load_state(self.path, "HVAC").last_alert_date)
        self.assertIsNotNone(rb.load_state(self.path, "Lights").last_alert_date)

    def test_save_state_keeps_episode_start(self):
        rb.save_state(self.path, "HVAC", date(2026, 11, 1), 4.2)
        rb.save_state(self.path, "HVAC", date(2026, 11, 3), 5.6)
        state = rb.load_state(self.path, "HVAC")
        self.assertEqual(state.since, date(2026, 11, 1))
        self.assertEqual(state.last_alert_date, date(2026, 11, 3))
        self.assertAlmostEqual(state.last_z, 5.6)

    def test_clear_state_then_save_starts_new_episode(self):
        rb.save_state(self.path, "HVAC", date(2026, 11, 1), 4.2)
        rb.clear_state(self.path, "HVAC")
        rb.save_state(self.path, "HVAC", date(2026, 11, 5), 4.0)
        self.assertEqual(rb.load_state(self.path, "HVAC").since, date(2026, 11, 5))

    def test_load_state_legacy_entry_without_since(self):
        self.path.write_text(json.dumps({"HVAC": {"date": "2026-11-02", "z": 4.1}}))
        state = rb.load_state(self.path, "HVAC")
        self.assertEqual(state.since, date(2026, 11, 2))
        self.assertEqual(state.last_alert_date, date(2026, 11, 2))

    def test_save_state_on_legacy_entry_keeps_fallback_since(self):
        self.path.write_text(json.dumps({"HVAC": {"date": "2026-11-02", "z": 4.1}}))
        rb.save_state(self.path, "HVAC", date(2026, 11, 4), 6.0)
        self.assertEqual(rb.load_state(self.path, "HVAC").since, date(2026, 11, 2))

    def test_state_with_no_entry_has_no_since(self):
        self.assertIsNone(rb.load_state(self.path, "HVAC").since)

    def test_a_six_day_heat_wave_produces_one_alert_not_six(self):
        """The failure this whole design exists to avoid (spec, 'Guard: repeat
        suppression'). A flat, non-worsening anomaly stays suppressed for the
        whole episode — only worsening or a return to normal lifts it, so
        elapsed time alone never re-triggers."""
        baseline = rb.compute_baseline([10, 11, 10, 9, 10, 11, 10, 9])  # HVAC-ish
        hot_value = 40.0   # anomalous every day of the heat wave, same severity
        alerts_sent = 0
        day = date(2026, 7, 20)   # Monday
        for i in range(6):
            today = day + timedelta(days=i)
            result = rb.evaluate(hot_value, baseline)
            state = rb.load_state(self.path, "HVAC")
            if rb.should_alert(result, state):
                alerts_sent += 1
                rb.save_state(self.path, "HVAC", today, result.z)
        self.assertEqual(alerts_sent, 1)

    def test_state_clears_once_back_to_normal(self):
        rb.save_state(self.path, "HVAC", date(2026, 8, 18), 4.5)
        baseline = rb.compute_baseline([10, 11, 10, 9, 10, 11, 10, 9])
        normal_result = rb.evaluate(10.0, baseline)
        self.assertFalse(normal_result.is_anomalous)
        # caller's responsibility per should_alert's docstring: clear on normal
        rb.clear_state(self.path, "HVAC")
        state = rb.load_state(self.path, "HVAC")
        self.assertIsNone(state.last_alert_date)
        # a fresh anomaly right after clearing should alert immediately, not be
        # suppressed by the just-cleared episode
        result = rb.evaluate(40.0, baseline)
        self.assertTrue(rb.should_alert(result, state))

    def test_worsening_deviation_breaks_the_suppression_window(self):
        rb.save_state(self.path, "HVAC", date(2026, 8, 18), 4.0)
        state = rb.load_state(self.path, "HVAC")
        result = rb.AnomalyResult(is_anomalous=True, z=5.5, pct=80.0)   # +37.5% over 4.0
        self.assertTrue(rb.should_alert(result, state))   # still anomalous, but materially worse

    def test_mild_worsening_stays_suppressed(self):
        rb.save_state(self.path, "HVAC", date(2026, 8, 18), 4.0)
        state = rb.load_state(self.path, "HVAC")
        result = rb.AnomalyResult(is_anomalous=True, z=4.5, pct=70.0)   # only +12.5%
        self.assertFalse(rb.should_alert(result, state))


class CoverageGapTest(unittest.TestCase):
    def test_a_coverage_gap_produces_zero_alerts(self):
        """spec, 'Guard: coverage check' — a collector outage must not be
        reported as an anomaly in every category."""
        self.assertFalse(rb.day_coverage_ok(0.40))  # caller suppresses the whole day


class MaterialityFloorTest(unittest.TestCase):
    RATE = 0.1241

    def test_floor_at_rounded_cents(self):
        self.assertTrue(rb.material(12.1, self.RATE))    # $1.5016 -> $1.50
        self.assertTrue(rb.material(12.05, self.RATE))   # $1.4954 -> $1.50
        self.assertFalse(rb.material(12.0, self.RATE))   # $1.4892 -> $1.49

    def test_floor_is_sign_agnostic(self):
        self.assertTrue(rb.material(-13.0, self.RATE))
        self.assertFalse(rb.material(-5.0, self.RATE))

    def test_zero_excess_is_not_material(self):
        self.assertFalse(rb.material(0.0, self.RATE))

    def test_custom_floor_and_rate(self):
        self.assertTrue(rb.material(1.5, 1.0, floor_usd=1.50))
        self.assertFalse(rb.material(1.4, 1.0, floor_usd=1.50))

    def test_with_floor_keeps_z_and_pct(self):
        b = rb.compute_baseline([9, 10, 11, 10, 9, 11, 10, 9])
        r = rb.evaluate(16.0, b)                 # anomalous, +6 kWh
        self.assertTrue(r.is_anomalous)
        f = rb.with_floor(r, 6.0, self.RATE)
        self.assertFalse(f.is_anomalous)         # $0.74 < $1.50
        self.assertEqual((f.z, f.pct), (r.z, r.pct))

    def test_with_floor_never_creates_an_anomaly(self):
        b = rb.compute_baseline([9, 10, 11, 10, 9, 11, 10, 9])
        r = rb.evaluate(11.0, b)                 # normal
        self.assertFalse(rb.with_floor(r, 50.0, self.RATE).is_anomalous)

    def test_below_normal_day_over_floor_stays_anomalous(self):
        b = rb.compute_baseline([19, 20, 21, 20, 19, 21, 20, 19])
        r = rb.evaluate(7.0, b)                  # -13 kWh, z -8.77
        self.assertTrue(rb.with_floor(r, 7.0 - b.median, self.RATE).is_anomalous)


class DailyMeanTempsTest(unittest.TestCase):
    def test_pacific_day_boundaries(self):
        # 2026-08-18 PDT runs 07:00Z .. 07:00Z next day
        pts = [(datetime(2026, 8, 18, 7, tzinfo=UTC) + timedelta(hours=h), 60.0 + h % 2)
               for h in range(24)]
        pts.append((datetime(2026, 8, 18, 6, 59, tzinfo=UTC), 99.0))   # 23:59 on 8-17
        out = rb.daily_mean_temps(pts, PT)
        self.assertAlmostEqual(out[date(2026, 8, 18)], 60.5)
        self.assertNotIn(date(2026, 8, 17), out)                       # 1 reading < 20

    def test_drops_days_with_too_few_readings(self):
        pts = [(datetime(2026, 8, 18, 7, tzinfo=UTC) + timedelta(hours=h), 50.0)
               for h in range(19)]
        self.assertEqual(rb.daily_mean_temps(pts, PT), {})
        self.assertEqual(rb.daily_mean_temps(pts, PT, min_hours=19), {date(2026, 8, 18): 50.0})

    def test_dst_fall_back_day_has_25_hours(self):
        # 2026-11-01 starts 07:00Z (PDT) and ends 08:00Z on 11-02 (PST)
        start = datetime(2026, 11, 1, 7, tzinfo=UTC)
        pts = [(start + timedelta(hours=h), 40.0) for h in range(25)]
        pts.append((datetime(2026, 11, 2, 8, tzinfo=UTC), 99.0))
        out = rb.daily_mean_temps(pts, PT, min_hours=1)
        self.assertEqual(out[date(2026, 11, 1)], 40.0)
        self.assertEqual(out[date(2026, 11, 2)], 99.0)

    def test_empty(self):
        self.assertEqual(rb.daily_mean_temps([], PT), {})


class SimilarTempDaysTest(unittest.TestCase):
    T = date(2026, 11, 19)

    def test_band_is_inclusive_and_oldest_first(self):
        d1, d2, d3 = self.T - timedelta(days=10), self.T - timedelta(days=5), self.T - timedelta(days=2)
        temps = {self.T: 50.0, d1: 53.0, d2: 47.0, d3: 53.01}
        self.assertEqual(rb.similar_temp_days(self.T, temps, {d1, d2, d3}), [d1, d2])

    def test_lookback_window_edges(self):
        d60, d61 = self.T - timedelta(days=60), self.T - timedelta(days=61)
        temps = {self.T: 50.0, d60: 50.0, d61: 50.0}
        self.assertEqual(rb.similar_temp_days(self.T, temps, {d60, d61}), [d60])

    def test_excludes_target_future_and_ineligible(self):
        prev, fut, inel = self.T - timedelta(days=1), self.T + timedelta(days=1), self.T - timedelta(days=3)
        temps = {self.T: 50.0, prev: 50.0, fut: 50.0, inel: 50.0}
        self.assertEqual(rb.similar_temp_days(self.T, temps, {self.T, prev, fut}), [prev])

    def test_target_without_temperature(self):
        prev = self.T - timedelta(days=1)
        self.assertEqual(rb.similar_temp_days(self.T, {prev: 50.0}, {prev}), [])


class WeatherMatchedBaselineTest(unittest.TestCase):
    def test_mean_center_mad_spread(self):
        b = rb.weather_matched_baseline([10.0, 12.0, 20.0])
        self.assertAlmostEqual(b.median, 14.0)          # the mean, held in .median
        self.assertAlmostEqual(b.mad, 2.9652)           # 1.4826 * median(|x - 12|)
        self.assertEqual(b.n, 3)

    def test_too_few_days(self):
        self.assertIsNone(rb.weather_matched_baseline([10.0, 12.0]))
        self.assertIsNone(rb.weather_matched_baseline([]))


RATE = 0.1241
WK = [9, 10, 11, 10, 9, 11, 10, 9]      # median 10, mad 1.4826
HW = [4, 5, 4, 5, 4, 5, 4, 5]           # median 4.5, mad 0.7413


def part(name, value, samples, basis="weekday"):
    return rb.judge_part(name, value, rb.compute_baseline(samples), basis)


class CombineHvacTest(unittest.TestCase):
    def test_two_sub_floor_excesses_add_up_to_an_alert(self):
        j = rb.combine_hvac(part("space", 16.0, WK), part("hot_water", 11.5, HW), RATE)
        self.assertAlmostEqual(j.combined_kwh, 13.0)          # 6 + 7, each under $1.50
        self.assertTrue(j.result.is_anomalous)                # $1.61
        self.assertAlmostEqual(j.result.z, 9.4429, places=3)  # hot water has the larger |z|
        self.assertAlmostEqual(j.expected_kwh, 14.5)
        self.assertAlmostEqual(j.result.pct, 13.0 / 14.5 * 100)

    def test_only_anomalous_parts_count(self):
        # space +1 is normal and contributes nothing: 7 kWh, $0.87, no alert
        j = rb.combine_hvac(part("space", 11.0, WK), part("hot_water", 11.5, HW), RATE)
        self.assertAlmostEqual(j.combined_kwh, 7.0)
        self.assertFalse(j.result.is_anomalous)

    def test_a_noisy_normal_part_cannot_push_the_sum_over_the_floor(self):
        wide = [5, 15, 5, 15, 5, 15, 5, 15]   # median 10, mad 7.413: +15 is z 2.02, normal
        j = rb.combine_hvac(part("space", 25.0, wide), part("hot_water", 11.5, HW), RATE)
        self.assertFalse(j.space.result.is_anomalous)
        self.assertAlmostEqual(j.combined_kwh, 7.0)           # not 22
        self.assertFalse(j.result.is_anomalous)

    def test_single_part_over_the_floor(self):
        j = rb.combine_hvac(part("space", 23.0, WK), part("hot_water", 4.5, HW), RATE)
        self.assertAlmostEqual(j.combined_kwh, 13.0)
        self.assertTrue(j.result.is_anomalous)

    def test_neither_part_anomalous(self):
        j = rb.combine_hvac(part("space", 12.9, WK), part("hot_water", 5.9, HW), RATE)
        self.assertEqual(j.combined_kwh, 0.0)
        self.assertFalse(j.result.is_anomalous)
        self.assertIsNone(j.result.z)

    def test_opposite_signs_net_out(self):
        # space +14 (anomalous), hot water -3 (anomalous): +11 kWh, $1.37, no alert
        j = rb.combine_hvac(part("space", 24.0, WK), part("hot_water", 1.5, HW), RATE)
        self.assertAlmostEqual(j.combined_kwh, 11.0)
        self.assertFalse(j.result.is_anomalous)

    def test_below_normal_alert(self):
        low = [19, 20, 21, 20, 19, 21, 20, 19]
        j = rb.combine_hvac(part("space", 7.0, low), None, RATE)
        self.assertAlmostEqual(j.combined_kwh, -13.0)
        self.assertTrue(j.result.is_anomalous)
        self.assertLess(j.result.z, 0)

    def test_no_parts(self):
        j = rb.combine_hvac(None, None, RATE)
        self.assertFalse(j.result.is_anomalous)
        self.assertIsNone(j.result.pct)


def hvac_fixture(target, similar=((3, 10.0), (5, 11.0), (10, 10.0), (20, 12.0), (30, 11.0)),
                 target_space=16.8, target_hw=11.5, temp=66.0):
    """61 days ending at `target`. Default day: 60F, space 3.0 kWh. Hot water alternates
    4/5 by week, so the 8 same-weekday samples are HW-like (median 4.5). `similar` lists
    (days_before_target, space_kwh) at `temp`, the target's temperature too: 66F is warm
    (hot water judged separately), 43F is heating weather (total HVAC judged)."""
    hvac, hw, temps = {}, {}, {}
    for k in range(60, 0, -1):
        d = target - timedelta(days=k)
        hw[d] = 4.0 if (k // 7) % 2 == 0 else 5.0
        hvac[d] = hw[d] + 3.0
        temps[d] = 60.0
    for k, space in similar:
        d = target - timedelta(days=k)
        hvac[d] = hw[d] + space
        temps[d] = temp
    hw[target], hvac[target], temps[target] = target_hw, target_hw + target_space, temp
    return hvac, hw, temps


class JudgeHvacTest(unittest.TestCase):
    T = date(2026, 11, 19)   # Thursday; the fixture's similar days are not Thursdays

    def test_weather_basis_and_combined_alert(self):
        hvac, hw, temps = hvac_fixture(self.T)
        j = rb.judge_hvac(self.T, hvac, hw, temps, RATE)
        self.assertEqual(j.space.basis, "weather")
        self.assertEqual(j.space.baseline.n, 5)
        self.assertAlmostEqual(j.space.baseline.median, 10.8)
        self.assertAlmostEqual(j.space.excess_kwh, 6.0)
        self.assertEqual(j.hot_water.basis, "weekday")
        self.assertAlmostEqual(j.hot_water.baseline.median, 4.5)
        self.assertAlmostEqual(j.combined_kwh, 13.0)
        self.assertTrue(j.result.is_anomalous)
        self.assertEqual(j.temp_f, 66.0)
        self.assertIsNone(j.total)

    def test_fewer_than_three_similar_days_falls_back_to_weekday(self):
        hvac, hw, temps = hvac_fixture(self.T, similar=((3, 10.0), (5, 11.0)))
        j = rb.judge_hvac(self.T, hvac, hw, temps, RATE)
        self.assertEqual(j.space.basis, "weekday")
        self.assertEqual(j.space.baseline.n, 8)
        self.assertAlmostEqual(j.space.baseline.median, 3.0)

    def test_similar_day_without_hot_water_is_not_eligible(self):
        hvac, hw, temps = hvac_fixture(self.T)
        for k in (3, 5, 10):
            del hw[self.T - timedelta(days=k)]
        j = rb.judge_hvac(self.T, hvac, hw, temps, RATE)
        self.assertEqual(j.space.basis, "weekday")

    def test_target_without_temperature_uses_weekday(self):
        hvac, hw, temps = hvac_fixture(self.T)
        del temps[self.T]
        j = rb.judge_hvac(self.T, hvac, hw, temps, RATE)
        self.assertEqual(j.space.basis, "weekday")
        self.assertIsNone(j.temp_f)

    def test_too_few_weekday_hot_water_samples_returns_none(self):
        # Space is judged but hot water cannot be: its usage would go unjudged, so the caller
        # judges whole HVAC instead.
        hvac, hw, temps = hvac_fixture(self.T)
        for w in (1, 2, 3):
            del hw[self.T - timedelta(weeks=w)]      # 5 of 8
        self.assertIsNone(rb.judge_hvac(self.T, hvac, hw, temps, RATE))

    def test_space_unjudgeable_with_hot_water_judged_returns_none(self):
        # No similar-temperature days and too few weekday space samples, but hot water has all
        # 8: judging hot water alone would leave space usage unjudged.
        hvac, hw, temps = hvac_fixture(self.T, similar=())
        for w in (1, 2, 3):
            del hvac[self.T - timedelta(weeks=w)]    # space samples 5 of 8; hw still 8
        self.assertIsNone(rb.judge_hvac(self.T, hvac, hw, temps, RATE))

    def test_no_hot_water_on_target_returns_none(self):
        hvac, hw, temps = hvac_fixture(self.T)
        del hw[self.T]
        self.assertIsNone(rb.judge_hvac(self.T, hvac, hw, temps, RATE))

    def test_hvac_missing_on_target_reads_as_zero(self):
        hvac, hw, temps = hvac_fixture(self.T)
        del hvac[self.T]
        j = rb.judge_hvac(self.T, hvac, hw, temps, RATE)
        self.assertAlmostEqual(j.space.value, -11.5)


class JudgeHvacHeatingWeatherTest(unittest.TestCase):
    """At or below 58F the hot-water label cannot be trusted, so total HVAC is judged."""
    T = date(2026, 11, 19)

    def judge(self, edit=None, **kw):
        hvac, hw, temps = hvac_fixture(self.T, **{"temp": 43.0, **kw})
        if edit:
            edit(hvac, hw, temps)
        return rb.judge_hvac(self.T, hvac, hw, temps, RATE)

    def test_total_is_judged_against_similar_days(self):
        j = self.judge()
        self.assertIsNone(j.space)
        self.assertIsNone(j.hot_water)
        self.assertEqual((j.total.name, j.total.basis, j.total.baseline.n), ("total", "weather", 5))
        self.assertAlmostEqual(j.total.value, 28.3)
        self.assertAlmostEqual(j.combined_kwh, 28.3 - j.total.baseline.median)
        self.assertTrue(j.result.is_anomalous)

    def test_mislabelled_heating_does_not_alert(self):
        # Same total as a similar day, but nearly all of it labelled hot water.
        total = self.judge().total.baseline.median
        j = self.judge(target_hw=total - 0.5, target_space=0.5)
        self.assertEqual(j.combined_kwh, 0.0)
        self.assertFalse(j.result.is_anomalous)

    def test_threshold_matches_the_classifier(self):
        import hvac_modes
        self.assertEqual(rb.HEATING_WEATHER_MAX_F, hvac_modes.HEAT_MAX_TEMP_F)

    def test_threshold_is_inclusive(self):
        self.assertIsNotNone(self.judge(temp=58.0, similar=((3, 10.0),)).total)
        self.assertIsNone(self.judge(temp=58.1, similar=((3, 10.0),)).total)

    def test_target_without_hot_water_is_still_judged(self):
        def drop(hvac, hw, temps):
            del hw[self.T]
        self.assertEqual(self.judge(drop).total.basis, "weather")

    def test_too_few_similar_days_falls_back_to_weekday_total(self):
        j = self.judge(similar=((3, 10.0), (5, 11.0)))
        self.assertEqual((j.total.basis, j.total.baseline.n), ("weekday", 8))
        self.assertAlmostEqual(j.total.baseline.median, 7.5)

    def test_unjudgeable_returns_none(self):
        def drop(hvac, hw, temps):
            for w in (1, 2, 3):
                del hvac[self.T - timedelta(weeks=w)]
        self.assertIsNone(self.judge(drop, similar=()))

    def test_floor_still_applies(self):
        j = self.judge(target_hw=5.0, target_space=18.0)   # +7.6 kWh or so, under $1.50
        self.assertTrue(j.total.result.is_anomalous)
        self.assertFalse(j.result.is_anomalous)


if __name__ == "__main__":
    unittest.main(verbosity=2)
