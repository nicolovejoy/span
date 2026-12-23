"""Pure laundry grouping over the sub-panel's power. No I/O.

Two things are found: dryer runs, in 30-second samples, and heated washes, in
5-minute medians (bath_detector uses these to reject washer runs). A wash often
heats twice, so find_wash_events joins the phases into one event per wash.

The dryer has no circuit of its own: it is seen in |panel.feedthrough_power_w|,
the feed to the sub-panel it shares with the washer and small loads. Its
heating element is either off or on at 5-6 kW, and near the end of a load the
thermostat cycles it while the drum motor (~250 W) keeps turning.

Thresholds were checked against every 30-second sample from 2026-09-01 to
2026-12-21 (58 runs):

- Nothing else holds the sub-panel above 3 kW. Other loads reach ~1.8 kW, or
  throw single samples of 3-9 kW.
- The heater-off gap inside a load grows to 5.1 min, so a 3-minute join
  splits loads. The next longer gap between real heater-on stretches is 6.6 min.
- Total heater-on time falls in three groups: 0.5 min (the stray samples),
  2-8.5 min (short bursts, often an hour after a load) and 12.5 min or more
  (loads). The minimum sits between the first two, so short bursts are runs of
  their own. By energy, bursts are under 1 kWh and loads over 1 kWh.
"""

from bisect import bisect_left
from datetime import timedelta
from statistics import median

HEATER_W = 3000         # at or above this the heating element is on
JOIN_GAP_MIN = 6        # heater off for less than this is still the same run
MIN_HEATER_MIN = 1.5    # total heater-on time that makes a run
LOAD_MIN_KWH = 1.0      # a run at or above this is a load; below, a short top-up

BASELINE_MIN = 10       # baseline window on each side of a run
POST_SKIP_MIN = 5       # the drum cools the load down for ~5 min after the heat
DRUM_W = 250            # drum motor, seen whenever the heater cycles off
OTHER_LOAD_W = 400      # excess over idle + drum that means something else is on

SAMPLE_S = 30           # poll interval; how long the last sample stands for
MAX_HOLD_S = 60         # a sample never stands for longer, so outages add nothing

# A heated wash holds the sub-panel in this band, by 5-min median. 48 such
# washes in 2026, 43 of them followed by a dryer run within 4 h: precise but
# partial (only 29 of 105 dryer loads had one in the 4 h before).
WASH_MIN_W = 800
WASH_MAX_W = 1300
WASH_MIN_MINUTES = 15
WASH_BUCKET_MIN = 5

WASH_JOIN_GAP_MIN = 45  # heat phases up to this far apart are one wash
WASH_BASELINE_MIN = 30  # idle window on each side of a wash
# Join gap + shortest phase: with this much data on each side of a wash, no
# clipped or future phase can still join it.
WASH_SETTLE_MIN = WASH_JOIN_GAP_MIN + WASH_MIN_MINUTES


def find_dryer_runs(samples: list[dict]) -> list[dict]:
    """Finished dryer runs in `samples` ({"time", "power"}, in time order).

    A run is returned only if the samples cover both its baseline windows. One
    that is still going, or is clipped by the start of the samples, is left to
    a pass that sees it whole. So a run has the same start (its key in
    InfluxDB) and the same energy on every pass.
    """
    if not samples:
        return []
    first, last = samples[0]["time"], samples[-1]["time"]
    times = [s["time"] for s in samples]
    runs = []
    for lo, hi in _group(samples):
        if times[lo] - timedelta(minutes=BASELINE_MIN) < first:
            continue
        if times[hi] + timedelta(minutes=POST_SKIP_MIN + BASELINE_MIN) > last:
            continue
        held = _hold_seconds(times, lo, hi)
        heater_s = sum(h for s, h in zip(samples[lo:hi + 1], held) if s["power"] >= HEATER_W)
        if heater_s < MIN_HEATER_MIN * 60:
            continue
        runs.append(_describe(samples, times, lo, hi, held))
    return runs


def find_heated_washes(levels: list[dict]) -> list[dict]:
    """{"start", "end"} of each heated wash in `levels`: {"start", "power"}, one
    5-min median per bucket in time order. A missing bucket ends a group."""
    step = timedelta(minutes=WASH_BUCKET_MIN)
    groups = []
    for level in levels:
        if not WASH_MIN_W <= level["power"] <= WASH_MAX_W:
            continue
        if groups and level["start"] == groups[-1]["end"]:
            groups[-1]["end"] += step
        else:
            groups.append({"start": level["start"], "end": level["start"] + step})
    return [g for g in groups
            if g["end"] - g["start"] >= timedelta(minutes=WASH_MIN_MINUTES)]


def find_wash_events(levels: list[dict]) -> list[dict]:
    """One event per heated wash in `levels` (as for find_heated_washes), with
    the energy of the heating above idle.

    A wash too near either end of the levels is left to a pass that sees it
    whole, so it has the same start (its key in InfluxDB) on every pass.
    """
    washes = []
    for phase in find_heated_washes(levels):
        if washes and phase["start"] - washes[-1][-1]["end"] <= timedelta(minutes=WASH_JOIN_GAP_MIN):
            washes[-1].append(phase)
        else:
            washes.append([phase])
    if not washes:
        return []
    settle = timedelta(minutes=WASH_SETTLE_MIN)
    first = levels[0]["start"]
    last = levels[-1]["start"] + timedelta(minutes=WASH_BUCKET_MIN)
    return [_describe_wash(levels, phases) for phases in washes
            if phases[0]["start"] - settle >= first and phases[-1]["end"] + settle <= last]


def _describe_wash(levels, phases) -> dict:
    start, end = phases[0]["start"], phases[-1]["end"]
    idle = _wash_idle_level(levels, start, end)
    net = [max(0.0, level["power"] - idle) for level in levels
           if any(p["start"] <= level["start"] < p["end"] for p in phases)]
    return {
        "start": start,
        "end": end,
        "duration_min": round((end - start).total_seconds() / 60, 1),
        "mean_power_w": round(sum(net) / len(net), 1),
        "max_power_w": round(max(net), 1),
        "energy_kwh": round(sum(net) * WASH_BUCKET_MIN / 60 / 1000, 3),
        "heat_phases": len(phases),
    }


def _wash_idle_level(levels, start, end) -> float:
    """The lower of the medians on each side of the wash. The washer's motor
    runs after the heat, so the later side usually reads high."""
    width = timedelta(minutes=WASH_BASELINE_MIN)
    sides = []
    for lo, hi in ((start - width, start), (end, end + width)):
        powers = [level["power"] for level in levels
                  if lo <= level["start"] < hi and level["power"] < WASH_MIN_W]
        if powers:
            sides.append(median(powers))
    return min(sides, default=0.0)


def _group(samples) -> list[list[int]]:
    """[first, last] heater-on sample indices of each group."""
    groups = []
    for i, s in enumerate(samples):
        if s["power"] < HEATER_W:
            continue
        if groups and s["time"] - samples[groups[-1][1]]["time"] < timedelta(minutes=JOIN_GAP_MIN):
            groups[-1][1] = i
        else:
            groups.append([i, i])
    return groups


def _hold_seconds(times, lo, hi) -> list[float]:
    held = [min((b - a).total_seconds(), MAX_HOLD_S)
            for a, b in zip(times[lo:hi], times[lo + 1:hi + 1])]
    return held + [SAMPLE_S]


def _describe(samples, times, lo, hi, held) -> dict:
    idle = _idle_level(samples, times, lo, hi)
    other = _other_load(samples, lo, hi, idle)
    net = [max(0.0, s["power"] - idle - o) for s, o in zip(samples[lo:hi + 1], other)]
    energy_kwh = sum(w * h for w, h in zip(net, held)) / 3600 / 1000
    return {
        "start": times[lo],
        "end": times[hi],
        "duration_min": round((times[hi] - times[lo]).total_seconds() / 60, 1),
        "mean_power_w": round(sum(net) / len(net), 1),
        "max_power_w": round(max(net), 1),
        "energy_kwh": round(energy_kwh, 3),
    }


def _idle_level(samples, times, lo, hi) -> float:
    """Sub-panel level around the run: the mean of the medians on each side, or
    the lower one if they differ so much that a wash was heating on one side."""
    def level(start, stop):
        window = samples[bisect_left(times, start):bisect_left(times, stop)]
        powers = [s["power"] for s in window if s["power"] < HEATER_W]
        return [median(powers)] if powers else []

    width = timedelta(minutes=BASELINE_MIN)
    after = times[hi] + timedelta(minutes=POST_SKIP_MIN)
    sides = level(times[lo] - width, times[lo]) + level(after, after + width)
    if not sides:
        return 0.0
    if max(sides) - min(sides) > OTHER_LOAD_W:
        return min(sides)
    return sum(sides) / len(sides)


def _other_load(samples, lo, hi, idle) -> list[float]:
    """Watts of another load (a heated wash, ~1 kW) under each sample of the run.

    It shows only while the heater is off, as an excess over idle + drum.
    Heater-on samples take the lower of the excesses on either side of them.
    """
    def excess(i, drum=DRUM_W):
        over = samples[i]["power"] - idle - drum
        return over if over > OTHER_LOAD_W else 0.0

    n = hi - lo + 1
    before, after = [0.0] * n, [0.0] * n
    seen = excess(lo - 1, drum=0)       # the drum is not turning yet
    for k in range(n):
        if samples[lo + k]["power"] < HEATER_W:
            seen = excess(lo + k)
        before[k] = seen
    seen = excess(hi + 1)
    for k in reversed(range(n)):
        if samples[lo + k]["power"] < HEATER_W:
            seen = excess(lo + k)
        after[k] = seen
    return [min(b, a) for b, a in zip(before, after)]
