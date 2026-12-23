"""Tests for laundry_detector: what is queried, written, and skipped."""

import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from unittest import mock

import laundry
import laundry_detector as ld
from rates import cost_for_kwh

HERE = Path(__file__).parent
STEP = timedelta(seconds=30)


class FakeInflux:
    """Serves sub-panel samples (or their 5-min medians) by time range, and
    remembers written events by (measurement, time)."""

    def __init__(self, now, segments):
        self.now, self.events, self.queries = now, {}, []
        total = sum(m for m, _ in segments)
        t = now - timedelta(minutes=total)
        self.samples = []
        for minutes, power in segments:
            for _ in range(round(minutes * 2)):
                self.samples.append((t, power))
                t += STEP

    def query_api(self):
        return self

    def write_api(self, write_options=None):
        return self

    def close(self):
        pass

    def _time(self, text):
        truncated = re.fullmatch(r"date\.truncate\(t: (.+), unit: 5m\)", text)
        if truncated:
            return self._bucket(self._time(truncated[1]))
        if text == "now()":
            return self.now
        if text.startswith("-"):
            return self.now - timedelta(minutes=int(text[1:-1]))
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

    @staticmethod
    def _bucket(t):
        return datetime.fromtimestamp(t.timestamp() // 300 * 300, timezone.utc)

    def query(self, flux, org=None):
        self.queries.append(flux)
        lo, hi = map(self._time, re.search(r"range\(start: (.+), stop: (.+)\)\n", flux).groups())
        stored = re.search(r'_measurement == "(\w+_event)"', flux)
        if stored:
            n = sum(name == stored[1] and lo <= t < hi for name, t in self.events)
            rows = [(None, n)] if n else []
        elif "aggregateWindow" in flux:
            buckets = {}
            for t, p in self.samples:
                if lo <= t < hi:    # Flux clips the first bucket to the range
                    buckets.setdefault(max(lo, self._bucket(t)), []).append(abs(p))
            rows = [(t, median(ps)) for t, ps in buckets.items()]
        else:
            rows = [(t, p) for t, p in self.samples if lo <= t < hi]
        return [SimpleNamespace(records=[
            SimpleNamespace(get_time=lambda t=t: t, get_value=lambda v=v: v) for t, v in rows])]

    def write(self, bucket, org, record):
        key = (record._name, record._time)
        assert key not in self.events, "event written twice"
        self.events[key] = record


NOW = datetime.now(timezone.utc).replace(microsecond=0)
LOAD = [(12, 5750), (2, 300), (4, 5750)]


class NormalRunTest(unittest.TestCase):
    def test_writes_a_finished_run_once_with_charge_event_fields(self):
        db = FakeInflux(NOW, [(60, 50)] + LOAD + [(30, 50)])
        ld.normal_run(db)
        ld.normal_run(db)
        self.assertEqual(len(db.events), 1)
        (_, start), point = next(iter(db.events.items()))
        self.assertEqual(start, NOW - timedelta(minutes=48))
        self.assertEqual(point._name, "dryer_event")
        self.assertEqual(point._tags, {})
        self.assertEqual(set(point._fields), {
            "duration_min", "mean_power_w", "max_power_w", "energy_kwh", "cost_dollars"})
        self.assertTrue(all(isinstance(v, float) for v in point._fields.values()))
        self.assertEqual(point._fields["cost_dollars"], 0.19)   # 1.53 kWh x $0.1241

    def test_leaves_a_run_in_progress_alone(self):
        db = FakeInflux(NOW, [(60, 50)] + LOAD)
        ld.normal_run(db)
        self.assertEqual(db.events, {})

    def test_negative_feedthrough_is_read_as_a_load(self):
        db = FakeInflux(NOW, [(60, -50)] + [(m, -p) for m, p in LOAD] + [(30, -50)])
        ld.normal_run(db)
        self.assertEqual(len(db.events), 1)

    def test_a_run_sliding_out_of_the_lookback_is_not_rewritten(self):
        db = FakeInflux(NOW, [(60, 50)] + LOAD + [(ld.LOOKBACK_MINUTES + 30, 50)])
        end = NOW
        for back in range(ld.LOOKBACK_MINUTES + 10, -1, -5):
            db.now = end - timedelta(minutes=back)
            ld.normal_run(db)
        self.assertEqual(len(db.events), 1)

    def test_reads_the_sub_panel_feed(self):
        db = FakeInflux(NOW, [(60, 50)])
        ld.normal_run(db)
        self.assertIn('"panel"', db.queries[0])
        self.assertIn('"feedthrough_power_w"', db.queries[0])


# On a 5-minute boundary, so the phases fill whole buckets.
WASH_NOW = datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc)
WASH = [(90, 150), (15, 1000), (25, 150), (15, 1100), (90, 150)]
WASH_START = WASH_NOW - timedelta(minutes=145)


class WashTest(unittest.TestCase):
    def test_a_finished_wash_is_written_once(self):
        db = FakeInflux(WASH_NOW, WASH)
        ld.normal_run(db)
        ld.normal_run(db)
        self.assertEqual(list(db.events), [("wash_event", WASH_START)])
        (point,) = db.events.values()
        self.assertEqual(point._tags, {})
        self.assertEqual(point._fields, {
            "duration_min": 55.0, "mean_power_w": 900.0, "max_power_w": 950.0,
            "energy_kwh": 0.45, "cost_dollars": round(cost_for_kwh(0.45, WASH_START), 2),
            "heat_phases": 2,
        })

    def test_a_wash_whose_last_phase_ended_30_min_ago_is_not_written(self):
        db = FakeInflux(WASH_NOW, [(90, 150), (15, 1000), (30, 150)])
        ld.normal_run(db)
        self.assertEqual(db.events, {})

    def test_a_wash_is_written_when_no_dryer_ran(self):
        db = FakeInflux(WASH_NOW, WASH)
        ld.normal_run(db)
        self.assertEqual([name for name, _ in db.events], ["wash_event"])

    def test_dryer_and_wash_with_the_same_start_are_both_written(self):
        db = FakeInflux(WASH_NOW, WASH)
        db.events[("dryer_event", WASH_START)] = None
        ld.normal_run(db)
        self.assertIn(("wash_event", WASH_START), db.events)

    def test_a_dryer_run_after_a_wash_is_written_too(self):
        db = FakeInflux(WASH_NOW, WASH + LOAD + [(30, 150)])
        ld.normal_run(db)
        self.assertEqual(sorted(name for name, _ in db.events), ["dryer_event", "wash_event"])

    def test_only_whole_buckets_are_read(self):
        # A partial bucket could hide a phase and change a wash's start.
        now = WASH_NOW + timedelta(minutes=2, seconds=30)
        db = FakeInflux(now, [(ld.LOOKBACK_MINUTES + 30, 150)])
        levels = ld.query_sub_panel_levels(db, f"-{ld.LOOKBACK_MINUTES}m")
        self.assertEqual(levels[0]["start"], WASH_NOW - timedelta(minutes=ld.LOOKBACK_MINUTES))
        self.assertEqual(levels[-1]["start"], WASH_NOW - timedelta(minutes=5))

    def test_negative_feedthrough_is_read_as_a_load(self):
        db = FakeInflux(WASH_NOW, [(m, -p) for m, p in WASH])
        ld.normal_run(db)
        self.assertEqual(len(db.events), 1)

    def test_a_wash_sliding_out_of_the_lookback_is_not_rewritten(self):
        db = FakeInflux(WASH_NOW, WASH + [(ld.LOOKBACK_MINUTES + 30, 150)])
        for back in range(ld.LOOKBACK_MINUTES + 60, -1, -5):
            db.now = WASH_NOW - timedelta(minutes=back)
            ld.normal_run(db)
        self.assertEqual(len(db.events), 1)


class WashBackfillTest(unittest.TestCase):
    def setUp(self):
        # The wash lies across the edge between the two 7-day chunks.
        after = ld.BACKFILL_CHUNK_DAYS * 1440 - 35
        self.db = FakeInflux(WASH_NOW, [(1440, 150)] + WASH[1:4] + [(after, 150)])
        clock = mock.patch.object(ld, "datetime", wraps=datetime)
        clock.start().now.return_value = WASH_NOW
        self.addCleanup(clock.stop)

    def run_backtest(self, write):
        with mock.patch("builtins.print") as printed:
            ld.backtest(self.db, days=2 * ld.BACKFILL_CHUNK_DAYS, write=write)
        return "\n".join(str(c.args[0]) for c in printed.call_args_list)

    def test_backfill_writes_a_wash_on_a_chunk_boundary_once(self):
        out = self.run_backtest(write=True)
        self.assertEqual([name for name, _ in self.db.events], ["wash_event"])
        self.assertIn("  wash ", out)
        self.assertIn("Total runs detected: 0", out)
        self.assertIn("Total washes detected: 1", out)
        self.assertIn("Washes written: 1", out)
        self.assertIn("Washes written: 0", self.run_backtest(write=True))

    def test_backtest_writes_nothing(self):
        out = self.run_backtest(write=False)
        self.assertEqual(self.db.events, {})
        self.assertNotIn("Washes written", out)


class BacktestTest(unittest.TestCase):
    def setUp(self):
        # A run lying across the edge between two query chunks.
        after = ld.BACKFILL_CHUNK_DAYS * 1440 - 9
        self.db = FakeInflux(NOW, [(1440, 50)] + LOAD + [(after, 50)])
        self.days = ld.BACKFILL_CHUNK_DAYS + 1
        clock = mock.patch.object(ld, "datetime", wraps=datetime)
        clock.start().now.return_value = NOW
        self.addCleanup(clock.stop)

    def run_backtest(self, days, write):
        with mock.patch("builtins.print"):
            ld.backtest(self.db, days, write=write)

    def test_backtest_writes_nothing(self):
        self.run_backtest(self.days, write=False)
        self.assertEqual(self.db.events, {})

    def test_backfill_is_idempotent(self):
        for days in (self.days, self.days, self.days - 0.5):
            self.run_backtest(days, write=True)
        self.assertEqual(len(self.db.events), 1)

    def test_run_across_a_chunk_edge_is_whole_and_counted_once(self):
        # With whole chunks back from `now`, an edge falls inside the run.
        self.run_backtest(2 * ld.BACKFILL_CHUNK_DAYS, write=True)
        (point,) = self.db.events.values()
        self.assertEqual(point._fields["duration_min"], 17.5)


class WindowTest(unittest.TestCase):
    def test_margins_cover_a_long_load_and_its_baselines(self):
        need = 120 + laundry.BASELINE_MIN + laundry.POST_SKIP_MIN + laundry.BASELINE_MIN
        self.assertGreaterEqual(ld.LOOKBACK_MINUTES, need)
        self.assertGreaterEqual(ld.CHUNK_MARGIN_MINUTES, need)


class PackagingTest(unittest.TestCase):
    def test_image_and_compose_ship_the_detector(self):
        # The Dockerfile copies files one by one; a missing one crash-loops.
        dockerfile = (HERE / "Dockerfile").read_text()
        self.assertIn("COPY laundry.py .", dockerfile)
        self.assertIn("COPY laundry_detector.py .", dockerfile)
        self.assertIn('"laundry_detector.py", "--loop"', (HERE / "docker-compose.yml").read_text())


if __name__ == "__main__":
    unittest.main()
