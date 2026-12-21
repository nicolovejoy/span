"""Tests for laundry_detector: what is queried, written, and skipped."""

import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import laundry
import laundry_detector as ld

HERE = Path(__file__).parent
STEP = timedelta(seconds=30)


class FakeInflux:
    """Serves sub-panel samples by time range and remembers written events."""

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
        if text == "now()":
            return self.now
        if text.startswith("-"):
            return self.now - timedelta(minutes=int(text[1:-1]))
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

    def query(self, flux, org=None):
        self.queries.append(flux)
        lo, hi = (self._time(p.split(": ")[1]) for p in
                  flux.split("range(")[1].split(")\n")[0].split(", "))
        if '"dryer_event"' in flux:
            n = sum(lo <= t < hi for t in self.events)
            rows = [(None, n)] if n else []
        else:
            rows = [(t, p) for t, p in self.samples if lo <= t < hi]
        return [SimpleNamespace(records=[
            SimpleNamespace(get_time=lambda t=t: t, get_value=lambda v=v: v) for t, v in rows])]

    def write(self, bucket, org, record):
        assert record._time not in self.events, "event written twice"
        self.events[record._time] = record


NOW = datetime.now(timezone.utc).replace(microsecond=0)
LOAD = [(12, 5750), (2, 300), (4, 5750)]


class NormalRunTest(unittest.TestCase):
    def test_writes_a_finished_run_once_with_charge_event_fields(self):
        db = FakeInflux(NOW, [(60, 50)] + LOAD + [(30, 50)])
        ld.normal_run(db)
        ld.normal_run(db)
        self.assertEqual(len(db.events), 1)
        start, point = next(iter(db.events.items()))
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
