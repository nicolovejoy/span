"""Tests for tools/bath_replay.py, on small synthetic data (never the export)."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "tools"))
import bath_detector as bd   # noqa: E402
import bath_replay as br     # noqa: E402

UTC = timezone.utc
LA = ZoneInfo("America/Los_Angeles")
T0 = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)


def at(minutes):
    return T0 + timedelta(minutes=minutes)


def la(*args):
    return datetime(*args, tzinfo=LA)


def timeline(*spans):
    """Contiguous intervals from T0: (count, mode) pairs."""
    out = []
    for n, mode in spans:
        for _ in range(n):
            w = 3200.0 if mode == "hot_water" else 0.0
            out.append({"start": at(5 * len(out)), "mode": mode,
                        "hp_mean_w": w, "hp_max_w": w,
                        "aux_mean_w": 0.0, "aux_max_w": 0.0,
                        "energy_kwh": w / 12000})
    return out


def levels(n, wash=()):
    return [{"start": at(5 * i), "power": 900.0 if i in wash else 40.0}
            for i in range(n)]


def temps(*readings):
    """(minute from T0, temp_f) pairs."""
    return [{"time": at(m), "temp_f": f} for m, f in readings]


def found(start, minutes=30):
    return {"start": start, "end": start + timedelta(minutes=minutes),
            "duration_min": float(minutes), "energy_kwh": 2.0, "hp_mean_power_w": 3000.0}


def stored(start, minutes=30.0):
    return {"start": start, "duration_min": minutes, "energy_kwh": None,
            "hp_mean_power_w": 3000.0}


# --- the in-memory Influx ---

def test_interval_is_visible_only_once_it_has_ended():
    mem = br.Memory(timeline((4, "idle")), [])
    mem.now = at(9)
    rows = mem.query_timeline(None, "2026-03-01T00:00:00Z", "2026-03-01T01:00:00Z")
    assert [r["start"] for r in rows] == [at(0)]
    mem.now = at(10)
    rows = mem.query_timeline(None, "2026-03-01T00:00:00Z", "2026-03-01T01:00:00Z")
    assert [r["start"] for r in rows] == [at(0), at(5)]


def test_timeline_range_includes_start_and_excludes_stop():
    mem = br.Memory(timeline((6, "idle")), [])
    mem.now = at(600)
    rows = mem.query_timeline(None, "2026-03-01T00:05:00Z", "2026-03-01T00:15:00Z")
    assert [r["start"] for r in rows] == [at(5), at(10)]


def test_sub_panel_range_is_widened_to_whole_buckets_and_hides_the_future():
    mem = br.Memory([], levels(10))
    mem.now = at(600)
    assert [r["start"] for r in mem.query_sub_panel_levels(None, at(7), at(16))] == [
        at(5), at(10), at(15)]
    mem.now = at(17)
    assert [r["start"] for r in mem.query_sub_panel_levels(None, at(7), at(16))] == [
        at(5), at(10)]


def test_stored_check_uses_the_same_range_as_the_real_one():
    ev = found(at(100), 40)
    api = mock.MagicMock()
    api.query.return_value = []
    bd.event_already_stored(api, ev)
    flux = api.query.call_args[0][0]
    lo = br.parse(flux.split("start: ")[1].split(",")[0])
    hi = br.parse(flux.split("stop: ")[1].split(")")[0])
    second = timedelta(seconds=1)
    for t, expected in ((lo - second, False), (lo, True), (hi - second, True), (hi, False)):
        mem = br.Memory([], [])
        mem.write_bath_event(None, found(t))
        assert mem.event_already_stored(None, ev) is expected, t


def test_temperature_is_the_latest_at_or_before_and_within_3_hours():
    mem = br.Memory([], [], temps((0, 40.0), (60, 38.0), (120, 36.0)))
    mem.now = at(600)
    assert mem.query_outdoor_temp(None, at(60)) == 38.0      # at the time itself
    assert mem.query_outdoor_temp(None, at(119)) == 38.0
    assert mem.query_outdoor_temp(None, at(300)) == 36.0     # exactly 3 h old
    assert mem.query_outdoor_temp(None, at(301)) is None
    assert mem.query_outdoor_temp(None, at(-1)) is None


def test_temperature_from_the_future_is_hidden():
    mem = br.Memory([], [], temps((60, 38.0)))
    mem.now = at(59)
    assert mem.query_outdoor_temp(None, at(90)) is None
    mem.now = at(60)
    assert mem.query_outdoor_temp(None, at(90)) == 38.0


def test_load_takes_only_temp_f_from_the_weather_rows_in_time_order(tmp_path):
    (tmp_path / "timeline.jsonl").write_text("")
    rows = [["wx", "2026-01-04T09:00:00+00:00", "temp_f", 41.0],
            ["wx", "2026-01-04T08:00:00+00:00", "cloud_cover", 100.0],
            ["wx", "2026-01-04T08:00:00+00:00", "temp_f", 42.0]]
    (tmp_path / "other.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    loaded = br.load(tmp_path)[3]
    assert [(r["time"], r["temp_f"]) for r in loaded] == [
        (br.parse("2026-01-04T08:00:00+00:00"), 42.0),
        (br.parse("2026-01-04T09:00:00+00:00"), 41.0)]


# --- the replay ---

def test_replay_writes_a_whole_run_once_through_normal_run():
    out = br.replay(timeline((6, "idle"), (8, "hot_water"), (80, "idle")), levels(94))
    assert [(e["start"], e["duration_min"]) for e in out.found] == [(at(30), 40.0)]
    assert out.rejected == []


def test_replay_waits_until_the_run_is_settled():
    # Settled means 20 min of timeline after the run: 4 intervals, not 3.
    assert br.replay(timeline((6, "idle"), (8, "hot_water"), (3, "idle")), []).found == []
    assert len(br.replay(timeline((6, "idle"), (8, "hot_water"), (4, "idle")), []).found) == 1


def test_replay_reports_a_washer_rejection_once():
    out = br.replay(timeline((6, "idle"), (8, "hot_water"), (80, "idle")),
                    levels(94, wash=(7, 8, 9, 10)))
    assert out.found == []
    assert [e["start"] for e in out.rejected] == [at(30)]


def test_replay_reports_a_heating_rejection_once():
    # The run peaks at 3200 W, under the 3686 W floor at 38F.
    out = br.replay(timeline((6, "idle"), (8, "hot_water"), (80, "idle")), levels(94),
                    temps((0, 38.0)))
    assert out.found == []
    assert [e["start"] for e in out.heating] == [at(30)]
    assert out.rejected == []


def test_replay_without_temperatures_keeps_the_bath():
    out = br.replay(timeline((6, "idle"), (8, "hot_water"), (80, "idle")), levels(94), [])
    assert [e["start"] for e in out.found] == [at(30)]
    assert out.heating == []


def test_replay_restores_the_detector():
    def detector():
        return (bd.query_timeline, bd.query_sub_panel_levels, bd.event_already_stored,
                bd.write_bath_event, bd.overlaps_heated_wash, bd.query_outdoor_temp,
                bd.is_heating_run, bd.logger.level)
    before = detector()
    br.replay(timeline((4, "idle")), [])
    assert before == detector()


# --- comparison with the stored baths ---

def test_match_range_is_25_min_before_the_start_up_to_the_end():
    run = found(at(100), 40)
    for minute, hit in ((74, False), (75, True), (139, True), (140, False)):
        c = br.compare([run], [stored(at(minute))])
        assert (len(c.matched), len(c.added), len(c.removed)) == (
            (1, 0, 0) if hit else (0, 1, 1)), minute


def test_several_stored_events_can_match_one_run():
    a, b = stored(at(105)), stored(at(125))
    c = br.compare([found(at(100), 60)], [a, b])
    assert c.matched[0][1] == [a, b]
    assert c.removed == []


def test_changed_is_another_start_or_five_minutes_of_duration():
    def changed(s):
        return len(br.compare([found(at(100), 40)], [s]).changed)
    assert changed(stored(at(100), 40.0)) == 0
    assert changed(stored(at(100), 36.0)) == 0
    assert changed(stored(at(100), 35.0)) == 1
    assert changed(stored(at(100), 45.0)) == 1
    assert changed(stored(at(100) + timedelta(seconds=30), 40.0)) == 1


def test_overnight_is_midnight_to_six_pacific():
    inside = [found(la(2026, 1, 5, 0, 0)), found(la(2026, 7, 5, 5, 55))]
    outside = [found(la(2026, 1, 5, 6, 0)), found(la(2026, 1, 5, 23, 55))]
    assert br.overnight(inside + outside) == inside


# --- the known cases ---

def results(*events):
    return {name: ok for name, ok, _ in br.score(list(events))}


def test_with_no_baths_only_the_real_bath_case_fails():
    assert list(results().values()) == [True, True, True, True, False]


def test_a_bath_at_a_known_non_bath_fails_that_case_only():
    good = found(la(2026, 12, 20, 18, 40))
    for i, start in enumerate([la(2026, 12, 16, 2, 45), la(2026, 12, 17, 2, 45),
                               la(2026, 12, 19, 13, 35), la(2026, 12, 21, 11, 30)]):
        expected = [True] * 5
        expected[i] = False
        assert list(results(good, found(start)).values()) == expected, start


def test_evening_baths_near_the_known_cases_do_not_fail_them():
    good = found(la(2026, 12, 20, 18, 40))
    assert all(results(good, found(la(2026, 12, 16, 19, 0)), found(la(2026, 12, 18, 23, 0)),
                       found(la(2026, 12, 21, 19, 0))).values())


def test_12_20_needs_exactly_one_bath_in_its_window():
    def ok(*events):
        return list(results(*events).values())[-1]
    assert ok(found(la(2026, 12, 20, 17, 50)))
    assert ok(found(la(2026, 12, 20, 19, 0)))
    assert not ok(found(la(2026, 12, 20, 17, 45)))
    assert not ok(found(la(2026, 12, 20, 19, 5)))
    assert not ok(found(la(2026, 12, 20, 17, 50), 40), found(la(2026, 12, 20, 18, 40)))
