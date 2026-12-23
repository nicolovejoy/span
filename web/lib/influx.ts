import { InfluxDB } from "@influxdata/influxdb-client";
import { withRetryOnce } from "./influxRetry";
import type { EventItem, EventKind, ModeInterval } from "./eventRuns";
import type { IntervalKey } from "./interval";
import { unmonitoredSeries, type GridPoint } from "./unmonitoredSeries";
import { fluxEvery } from "./interval";
import { categoryFromNameFlux, nameMatchesCategoriesFlux } from "./categories";
import { hvacModeRowsFromFieldSums, spliceChildRows, unmonitoredKwh } from "./energyWindow";
import type { ComparisonGrain } from "./energyWindow";
import {
  RAW_ENERGY_SOURCE,
  energySourceForSpan,
  needsRawFallback,
  planSegments,
  rollupOffsetMs,
  sourceForInterval,
  type EnergySource,
  type PowerSource,
  type Segment,
} from "./rollup";

const URL = process.env.INFLUX_URL!;
const TOKEN = process.env.INFLUX_TOKEN!;
const ORG = process.env.INFLUX_ORG ?? "home";
const BUCKET = process.env.INFLUX_BUCKET ?? "span";

// CF Access service-token headers — only present in production where the
// origin is gated. In local dev, INFLUX_URL points to the Pi directly via
// LAN or a local tunnel and these can be omitted.
const CF_ID = process.env.CF_ACCESS_CLIENT_ID;
const CF_SECRET = process.env.CF_ACCESS_CLIENT_SECRET;

function makeClient() {
  if (!URL || !TOKEN) {
    throw new Error("INFLUX_URL and INFLUX_TOKEN must be set");
  }
  return new InfluxDB({
    url: URL,
    token: TOKEN,
    // Pi takes a while on wide-range queries (~30d+). Default 10s isn't enough.
    timeout: 120_000,
    headers:
      CF_ID && CF_SECRET
        ? {
            "CF-Access-Client-Id": CF_ID,
            "CF-Access-Client-Secret": CF_SECRET,
          }
        : undefined,
  });
}

/** Run one Flux query and collect every row as a plain object. The whole
 *  fetch-and-collect is the retry unit: a reset mid-stream restarts from an
 *  empty array, and each attempt builds a fresh client (fresh connection). */
async function queryRows(flux: string): Promise<Record<string, unknown>[]> {
  return withRetryOnce(async () => {
    const out: Record<string, unknown>[] = [];
    const queryApi = makeClient().getQueryApi(ORG);
    for await (const row of queryApi.iterateRows(flux)) {
      out.push(row.tableMeta.toObject(row.values) as Record<string, unknown>);
    }
    return out;
  });
}

export type SeriesPoint = { time: string; series: string; watts: number };

/**
 * How rows are collapsed before they leave Influx.
 *
 *   category — one series per derived category (the default 5-line view)
 *   circuit  — one series per individual circuit *within* one category, i.e.
 *              the drill-down (#12). Membership comes from the same regex rules
 *              as `category` (see ./categories), pushed into the query so we
 *              never pull series we'd only discard.
 *
 * Both shapes come back as `series` on SeriesPoint / `category` on EnergyRow —
 * the caller knows which it asked for.
 */
export type Grouping =
  | { kind: "category" }
  | { kind: "circuit"; category: string };

const CATEGORY_GROUPING: Grouping = { kind: "category" };

/** Extra predicate narrowing the scan to one category's circuits. */
function groupingFilter(g: Grouping): string {
  return g.kind === "circuit"
    ? ` and ${nameMatchesCategoriesFlux([g.category])}`
    : "";
}

const fluxDate = (ms: number) => new Date(ms).toISOString();

/** ms → a Flux duration literal. Only used for whole-minute rollup buckets. */
const fluxDuration = (ms: number) => `${Math.round(ms / 1000)}s`;

const absValue = `|> map(fn: (r) => ({ r with _value: if r._value < 0.0 then -r._value else r._value }))`;

/**
 * Per-circuit watts → mean per display bucket → sum per output series. Shared by
 * the raw and rollup pipelines; both feed it one watt-valued row per
 * (circuit, time).
 *
 * Category grouping derives `category` from the name and sums the circuits into
 * it. Circuit grouping keeps `name` as the series key and only sums across
 * duplicate `circuit_id`s sharing one name — the same collapse the category
 * path does, one level down.
 *
 * createEmpty: false — emitting synthetic rows for empty buckets caused
 * lightweight-charts to throw "Value is null" in its line renderer (it assumes
 * contiguous numeric data and our synthetic-row pipeline must have been leaving
 * a column null). We backfill gaps client-side instead.
 */
function powerRollupTail(interval: IntervalKey, g: Grouping): string {
  const head = `
  |> aggregateWindow(every: ${fluxEvery(interval)}, fn: mean, createEmpty: false)`;
  if (g.kind === "circuit") {
    return `${head}
  |> group(columns: ["_time", "name"])
  |> sum()
  |> group(columns: ["name"])
  |> keep(columns: ["_time", "_value", "name"])`;
  }
  return `${head}
  |> ${categoryFromNameFlux()}
  |> group(columns: ["_time", "category"])
  |> sum()
  |> group(columns: ["category"])
  |> keep(columns: ["_time", "_value", "category"])`;
}

/** Raw 30s samples. Category is derived from name *after* aggregateWindow, so
 *  the regex runs on ~30×buckets rows instead of every raw point. (A drilled
 *  query still filters by name up front — there it narrows the scan.) */
function rawPowerFlux(seg: Segment, interval: IntervalKey, g: Grouping): string {
  return `
from(bucket: "${BUCKET}")
  |> range(start: ${fluxDate(seg.startMs)}, stop: ${fluxDate(seg.stopMs)})
  |> filter(fn: (r) => r._measurement == "circuit" and r._field == "power_w")
  |> filter(fn: (r) => exists r._value${groupingFilter(g)})
  ${absValue}${powerRollupTail(interval, g)}
`;
}

/** Whole-house grid power, mean per display bucket, over one segment of a
 *  power query. Always raw (`panel` has no rollup). Same range and
 *  aggregateWindow as that segment's circuit query. queryPower re-stamps both
 *  sides to min(t, seg.stopMs), so the two queries pair up whichever way Flux
 *  clips the window after the rollup path's timeShift. No abs(): grid import is
 *  positive, and the kWh row integrates it as is. No group(): `panel` carries no
 *  tags (v1 wrote it untagged, v2 maps it with `tags: {}`), so it is one table. */
function rawPanelPowerFlux(seg: Segment, interval: IntervalKey): string {
  return `
from(bucket: "${BUCKET}")
  |> range(start: ${fluxDate(seg.startMs)}, stop: ${fluxDate(seg.stopMs)})
  |> filter(fn: (r) => r._measurement == "panel" and r._field == "grid_power_w")
  |> filter(fn: (r) => exists r._value)
  |> aggregateWindow(every: ${fluxEvery(interval)}, fn: mean, createEmpty: false)
  |> keep(columns: ["_time", "_value"])
`;
}

/** Re-stamp every point of one segment to min(t, seg.stopMs). The segment's last
 *  display window can be stamped past the segment (the bucket's end, when the
 *  seam or the live edge is not on a display boundary) or at the segment edge,
 *  depending on how Flux clips a window after timeShift. Clamping both the
 *  circuit and the grid rows puts every pair on one timestamp by construction.
 *  Only a segment's final window can exceed stopMs, so this never merges two
 *  points of a series. */
function clampToSegment<T extends { time: string }>(rows: T[], seg: Segment): T[] {
  return rows.map((r) => {
    const t = Date.parse(r.time);
    return t > seg.stopMs ? { ...r, time: new Date(seg.stopMs).toISOString() } : r;
  });
}

/** Grid power per bucket across every segment. A panel problem must never fail
 *  the chart, so a failure resolves `ok: false` with no points: the Unmonitored
 *  band just isn't drawn, and the caller marks the result partial so nothing
 *  caches it as a complete answer. */
async function queryGridPower(
  segments: Segment[],
  interval: IntervalKey,
): Promise<{ points: GridPoint[]; ok: boolean }> {
  try {
    const parts = await Promise.all(
      segments.map(async (seg) =>
        clampToSegment(
          (await queryRows(rawPanelPowerFlux(seg, interval))).map((o) => ({
            time: String(o._time),
            watts: Number(o._value),
          })),
          seg,
        ),
      ),
    );
    return { points: parts.flat(), ok: true };
  } catch (e) {
    console.warn("queryGridPower failed; drawing without the Unmonitored band", e);
    return { points: [], ok: false };
  }
}

/**
 * Pre-aggregated means. The stored timestamp is the *stop* of the period a row
 * covers (Influx's aggregateWindow default), so we shift the query range
 * forward by one bucket to select the rows covering [start, stop), then
 * `timeShift` them back onto start-of-coverage time. timeShift also moves
 * _start/_stop, which is what re-clamps the final partial window to the
 * segment edge.
 */
function rollupPowerFlux(
  seg: Segment,
  interval: IntervalKey,
  src: PowerSource,
  g: Grouping,
): string {
  const off = rollupOffsetMs(src.bucketMs);
  const shift = off > 0 ? `\n  |> timeShift(duration: -${fluxDuration(off)})` : "";
  return `
from(bucket: "${BUCKET}")
  |> range(start: ${fluxDate(seg.startMs + off)}, stop: ${fluxDate(seg.stopMs + off)})
  |> filter(fn: (r) => r._measurement == "${src.measurement}" and r._field == "${src.field}")
  |> filter(fn: (r) => exists r._value${groupingFilter(g)})${shift}
  ${absValue}${powerRollupTail(interval, g)}
`;
}

async function runPowerFlux(flux: string): Promise<SeriesPoint[]> {
  const out: SeriesPoint[] = [];
  for (const o of await queryRows(flux)) {
    out.push({
      time: String(o._time),
      // `category` on the grouped-by-category pipeline, `name` on the drilled
      // one — only one of the two columns survives the final keep().
      series: String(o.category ?? o.name ?? "Other"),
      watts: Number(o._value) || 0,
    });
  }
  return out;
}

/**
 * Time of the newest point for a measurement/field, or null if none exists in
 * the lookback window. Used by /api/health to alarm on artifact age.
 */
export async function queryLastPointTime(
  measurement: string,
  field: string,
  lookback: string,
): Promise<string | null> {
  const flux = `
    from(bucket: "${BUCKET}")
      |> range(start: -${lookback})
      |> filter(fn: (r) => r._measurement == "${measurement}" and r._field == "${field}")
      |> group()
      |> last()
      |> keep(columns: ["_time"])`;
  const rows = await queryRows(flux);
  return (rows[0]?._time as string | undefined) ?? null;
}

/**
 * Mean power per bucket, grouped by derived category — or, when `grouping` is a
 * drill, by circuit within one category. One row per (time, series) — pivot
 * client-side. The category view also carries an `"Unmonitored"` series (see
 * lib/unmonitoredSeries); a drill never does, and `grid: false` opts out of it
 * (no panel query at all).
 *
 * `partial` is true when the Unmonitored series is missing because the panel
 * query failed: the category series are intact, but the result must not be
 * cached as a complete answer.
 *
 * Reads the coarsest rollup that can fill the requested interval, with a raw
 * tail for the not-yet-rolled-up trailing period (see planSegments). The `name`
 * tag survives into `circuit_5m`/`circuit_1h`, so source selection is identical
 * either way.
 */
export type PowerResult = { data: SeriesPoint[]; partial: boolean };

export async function queryPower(opts: {
  fromMs: number;
  toMs: number;
  interval: IntervalKey;
  grouping?: Grouping;
  /** Default true. False skips the panel (grid power) query and the Unmonitored
   *  series: the Overview strip, which only sums the categories, uses it so it
   *  does not scan a year of raw panel data on every page load. */
  grid?: boolean;
  /** Injectable for tests; defaults to wall clock. */
  nowMs?: number;
}): Promise<PowerResult> {
  const { fromMs, toMs, interval } = opts;
  const g = opts.grouping ?? CATEGORY_GROUPING;
  const nowMs = opts.nowMs ?? Date.now();
  const src = sourceForInterval(interval);
  const segments = planSegments({ fromMs, toMs, nowMs, bucketMs: src.bucketMs });

  const [parts, grid] = await Promise.all([
    Promise.all(
      segments.map(async (seg) => {
        if (seg.kind === "raw") {
          return clampToSegment(await runPowerFlux(rawPowerFlux(seg, interval, g)), seg);
        }
        const rows = await runPowerFlux(rollupPowerFlux(seg, interval, src, g));
        // Rollups don't exist until the Pi-side backfill runs — degrade to raw
        // rather than render an empty chart.
        if (needsRawFallback(rows.length)) {
          return clampToSegment(await runPowerFlux(rawPowerFlux(seg, interval, g)), seg);
        }
        return clampToSegment(rows, seg);
      }),
    ),
    // The category view only (a drill never carries Unmonitored), and only when
    // the caller wants it.
    g.kind === "category" && opts.grid !== false
      ? queryGridPower(segments, interval)
      : Promise.resolve({ points: [] as GridPoint[], ok: true }),
  ]);
  const series = parts.flat();

  // Every segment's points are clamped to min(t, seg.stopMs) (circuit and grid
  // alike), and only a segment's final window can exceed its stop, so a segment
  // never holds two points of one series at one timestamp. Across segments the
  // bulk's final window sits at the seam at most, and the tail's first window
  // ends strictly after it, so a plain concat is safe. Sort by instant, not by
  // ISO string — RFC3339 fractional seconds don't collate.
  const data = [...series, ...unmonitoredSeries(series, grid.points)].sort(
    (a, b) => Date.parse(a.time) - Date.parse(b.time),
  );
  return { data, partial: !grid.ok };
}

export type EnergyRow = {
  /** Category name, or — on a drill-down row — the circuit name. */
  category: string;
  /** Set on drill-down rows only: the category this circuit rolls up into.
   *  The table indents these under their parent's subtotal row (#12). */
  parent?: string;
  /** Energy in the snapped Pacific calendar period (day/week/month/year,
   *  picked from the viewed window length — see snapPeriod in
   *  web/lib/energyWindow.ts). The table no longer describes the viewed
   *  window itself. */
  kwh: number;
  /** Same category's kWh over the matching elapsed span of the prior calendar
   *  period. The Δ column compares kwh against this. */
  prevPeriodKwh?: number;
  /** Snapped period bounds (ms) — carried on each row so the table can label
   *  headers and prorate the base charge without a separate prop (see
   *  web/lib/energyWindow.ts snapPeriod). */
  periodFromMs?: number;
  periodToMs?: number;
  /** Calendar grain of the snapped period. */
  periodGrain?: ComparisonGrain;
  /** False while the period is still in progress (contains "now") — drives
   *  the kWh header's "· so far" suffix. */
  periodComplete?: boolean;
};

/**
 * Integrate each circuit separately to Wh, derive category, then sum by
 * category. Regex after integral() keeps it cheap. integral() requires
 * _start/_stop in the group key.
 * Defensive: skip null/non-finite samples in raw data (one bad point can
 * make integral() emit a huge spurious value), and drop any per-circuit
 * integrals that come out negative (shouldn't happen after abs(), but has
 * been seen on wide ranges — likely sparse-data interpolation artifact).
 */
function rawEnergyFlux(seg: Segment, g: Grouping): string {
  return `
from(bucket: "${BUCKET}")
  |> range(start: ${fluxDate(seg.startMs)}, stop: ${fluxDate(seg.stopMs)})
  |> filter(fn: (r) => r._measurement == "circuit" and r._field == "power_w")
  |> filter(fn: (r) => exists r._value${groupingFilter(g)})
  ${absValue}
  |> group(columns: ["name", "_start", "_stop"])
  |> integral(unit: 1h)
  |> filter(fn: (r) => r._value >= 0.0)${energyGroupTail(g)}
`;
}

/** Collapse per-circuit Wh into the output series and convert to kWh. The
 *  drilled variant stops one level short of the category roll-up. */
function energyGroupTail(g: Grouping): string {
  const collapse =
    g.kind === "circuit"
      ? `
  |> group(columns: ["name"])`
      : `
  |> ${categoryFromNameFlux()}
  |> group(columns: ["category"])`;
  const keep = g.kind === "circuit" ? `"name"` : `"category"`;
  return `${collapse}
  |> sum()
  |> map(fn: (r) => ({ r with _value: r._value / 1000.0 }))
  |> keep(columns: [${keep}, "_value"])`;
}

/**
 * Sum stored per-bucket Wh. No integral, no re-aggregation — exact, and the
 * whole point of the rollups. As in the power path the stored timestamp is the
 * stop of the covered period, so the range is shifted forward one bucket; no
 * timeShift is needed because a sum ignores time.
 */
function rollupEnergyFlux(seg: Segment, src: EnergySource, g: Grouping): string {
  const off = rollupOffsetMs(src.bucketMs);
  return `
from(bucket: "${BUCKET}")
  |> range(start: ${fluxDate(seg.startMs + off)}, stop: ${fluxDate(seg.stopMs + off)})
  |> filter(fn: (r) => r._measurement == "${src.measurement}" and r._field == "${src.field}")
  |> filter(fn: (r) => exists r._value${groupingFilter(g)})
  |> filter(fn: (r) => r._value >= 0.0)${energyGroupTail(g)}
`;
}

/**
 * Whole-house grid energy (kWh) over [fromMs, toMs), via integral(grid_power_w).
 * No rollup exists for `panel` (unlike `circuit`, since #9) — this mirrors
 * pi/daily_report.py's query_daily_panel_kwh, which already runs the same raw
 * integral over windows up to 98 days in production without a perf problem.
 * Feeds the "Unmonitored" breakdown row (#17); returns 0 if the window has
 * no panel data rather than failing the whole breakdown.
 */
async function queryPanelKwh(fromMs: number, toMs: number): Promise<number> {
  const flux = `
from(bucket: "${BUCKET}")
  |> range(start: ${fluxDate(fromMs)}, stop: ${fluxDate(toMs)})
  |> filter(fn: (r) => r._measurement == "panel" and r._field == "grid_power_w")
  |> filter(fn: (r) => exists r._value)
  |> group(columns: ["_start", "_stop"])
  |> integral(unit: 1h)
`;
  const rows = await queryRows(flux);
  return (Number(rows[0]?._value) || 0) / 1000.0;
}

/**
 * HVAC mode split (kWh per mode) over [fromMs, toMs), from the hvac_mode
 * timeline the Pi classifier writes (#14 sub-project 2). Returns nested
 * EnergyRows (parent: "HVAC"); empty for windows before the series starts
 * (2026-01-04) or if the classifier is down — the breakdown then simply
 * shows the plain HVAC row, nothing invented.
 */
async function queryHvacModeRows(fromMs: number, toMs: number): Promise<EnergyRow[]> {
  return hvacModeRowsFromFieldSums(await queryHvacModeFieldSums(fromMs, toMs));
}

/** Per-field kWh sums of hvac_mode over [fromMs, toMs): keys
 *  `energy_<mode>_kwh` for heat, cool, hot_water, idle, ambiguous. Missing
 *  fields are simply absent (callers default to 0). */
export async function queryHvacModeFieldSums(
  fromMs: number,
  toMs: number,
): Promise<Record<string, number>> {
  const fields = ["heat", "cool", "hot_water", "idle", "ambiguous"]
    .map((m) => `r._field == "energy_${m}_kwh"`)
    .join(" or ");
  const flux = `
from(bucket: "${BUCKET}")
  |> range(start: ${fluxDate(fromMs)}, stop: ${fluxDate(toMs)})
  |> filter(fn: (r) => r._measurement == "hvac_mode")
  |> filter(fn: (r) => ${fields})
  |> group(columns: ["_field"])
  |> sum()
`;
  const sums: Record<string, number> = {};
  for (const o of await queryRows(flux)) {
    sums[String(o._field)] = Number(o._value) || 0;
  }
  return sums;
}

/** One daily aggregate per Pacific day of [fromMs, toMs), stamped at the day's start. */
async function queryDaily(fromMs: number, toMs: number, filter: string, fn: "sum" | "mean") {
  const flux = `
import "timezone"
option location = timezone.location(name: "America/Los_Angeles")

from(bucket: "${BUCKET}")
  |> range(start: ${fluxDate(fromMs)}, stop: ${fluxDate(toMs)})
  |> filter(fn: (r) => ${filter})
  |> group(columns: ["_field"])
  |> aggregateWindow(every: 1d, fn: ${fn}, createEmpty: false, timeSrc: "_start")
`;
  return (await queryRows(flux)).map((o) => ({
    day: String(o._time),
    key: String(o._field),
    value: Number(o._value) || 0,
  }));
}

const HVAC_FIELD_FILTER = ["heat", "cool", "hot_water", "idle", "ambiguous"]
  .map((m) => `r._field == "energy_${m}_kwh"`)
  .join(" or ");

/** hvac_mode kWh by Pacific day and field (`key`). */
export const queryDailyHvacModeSums = (fromMs: number, toMs: number) =>
  queryDaily(fromMs, toMs, `r._measurement == "hvac_mode" and (${HVAC_FIELD_FILTER})`, "sum");

/** bath_event kWh by Pacific day. */
export const queryDailyBathKwh = (fromMs: number, toMs: number) =>
  queryDaily(fromMs, toMs, `r._measurement == "bath_event" and r._field == "energy_kwh"`, "sum");

/** Mean outdoor °F by Pacific day. */
export async function queryDailyTempF(fromMs: number, toMs: number): Promise<Map<string, number>> {
  const rows = await queryDaily(fromMs, toMs, `r._measurement == "weather" and r._field == "temp_f"`, "mean");
  return new Map(rows.map((r) => [r.day, r.value]));
}

async function runEnergyFlux(flux: string): Promise<EnergyRow[]> {
  const out: EnergyRow[] = [];
  for (const o of await queryRows(flux)) {
    out.push({
      // As in runPowerFlux: `category` when grouped by category, `name` when
      // drilled into one category's circuits.
      category: String(o.category ?? o.name ?? "Other"),
      kwh: Number(o._value) || 0,
    });
  }
  return out;
}

/**
 * Energy (kWh) per category across the range — one number per category.
 * Drives the breakdown table.
 *
 * Wide windows sum pre-computed `energy_wh_counter` from the rollups; the trailing
 * period the rollup task hasn't covered yet is integrated from raw, so a window
 * ending "now" reports today's energy in full rather than silently short.
 *
 * The category view (not a drill) also appends an "Unmonitored" row — the
 * panel's own grid total minus every named circuit, which is the Square D
 * overflow subpanel plus any metering slop (#17). Fetched concurrently with
 * the circuit segments so it costs no extra latency.
 */
export async function queryEnergyByCategory(opts: {
  fromMs: number;
  toMs: number;
  grouping?: Grouping;
  /** Injectable for tests; defaults to wall clock. */
  nowMs?: number;
}): Promise<EnergyRow[]> {
  const { fromMs, toMs } = opts;
  const g = opts.grouping ?? CATEGORY_GROUPING;
  const nowMs = opts.nowMs ?? Date.now();
  const src = energySourceForSpan(toMs - fromMs);
  const segments = planSegments({
    fromMs,
    toMs,
    nowMs,
    bucketMs: src.mode === "sum" ? src.bucketMs : RAW_ENERGY_SOURCE.bucketMs,
  });

  const [parts, panelKwh, modeRows] = await Promise.all([
    Promise.all(
      segments.map(async (seg) => {
        if (seg.kind === "raw") return runEnergyFlux(rawEnergyFlux(seg, g));
        const rows = await runEnergyFlux(rollupEnergyFlux(seg, src, g));
        if (needsRawFallback(rows.length)) return runEnergyFlux(rawEnergyFlux(seg, g));
        return rows;
      }),
    ),
    g.kind === "circuit" ? Promise.resolve(0) : queryPanelKwh(fromMs, toMs),
    g.kind === "circuit" ? Promise.resolve([]) : queryHvacModeRows(fromMs, toMs),
  ]);

  const merged = mergeEnergyRows(parts.flat());
  // Drilled rows carry their parent so the table can nest them without
  // re-deriving membership client-side.
  if (g.kind === "circuit") {
    return merged.map((r) => ({ ...r, parent: g.category }));
  }
  const circuitKwh = merged.reduce((sum, r) => sum + r.kwh, 0);
  return spliceChildRows(
    [...merged, { category: "Unmonitored", kwh: unmonitoredKwh(panelKwh, circuitKwh) }, ...modeRows],
    "HVAC",
  );
}

/** Segments partition the window, so per-series totals add. */
export function mergeEnergyRows(rows: EnergyRow[]): EnergyRow[] {
  const byCat = new Map<string, number>();
  for (const r of rows) byCat.set(r.category, (byCat.get(r.category) ?? 0) + r.kwh);
  return Array.from(byCat, ([category, kwh]) => ({ category, kwh })).sort(
    (a, b) => b.kwh - a.kwh,
  );
}

/**
 * Raw 5-min hvac_mode intervals over [fromMs, toMs) (#14 sub-project 2), one
 * row per interval with the mode's own energy field picked out. The caller
 * groups them into runs. Empty before the timeline starts (2026-01-04).
 */
export async function queryHvacModeIntervals(
  fromMs: number,
  toMs: number,
): Promise<ModeInterval[]> {
  const flux = `
from(bucket: "${BUCKET}")
  |> range(start: ${fluxDate(fromMs)}, stop: ${fluxDate(toMs)})
  |> filter(fn: (r) => r._measurement == "hvac_mode")
  |> filter(fn: (r) => r._field == "mode" or r._field =~ /^energy_.*_kwh$/ or r._field == "hp_mean_w" or r._field == "hp_max_w" or r._field == "aux_mean_w")
  |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
  |> sort(columns: ["_time"])
`;
  const out: ModeInterval[] = [];
  for (const o of await queryRows(flux)) {
    const mode = String(o.mode ?? "");
    out.push({
      startMs: Date.parse(String(o._time)),
      mode,
      kwh: Number(o[`energy_${mode}_kwh`]) || 0,
      hpMeanW: Number(o.hp_mean_w) || 0,
      hpMaxW: Number(o.hp_max_w) || 0,
      auxMeanW: Number(o.aux_mean_w) || 0,
    });
  }
  return out;
}

const EVENT_KIND: Record<string, EventKind> = {
  bath_event: "bath",
  charge_event: "charge",
  dryer_event: "dryer",
  wash_event: "wash",
};

/**
 * bath_event, charge_event, dryer_event and wash_event overlapping [fromMs, toMs). Point time is the
 * event start; duration_min gives the end. The range starts 24h early so an
 * event that began before the window but runs into it is included.
 */
export async function queryEvents(fromMs: number, toMs: number): Promise<EventItem[]> {
  const flux = `
from(bucket: "${BUCKET}")
  |> range(start: ${fluxDate(fromMs - 24 * 3600_000)}, stop: ${fluxDate(toMs)})
  |> filter(fn: (r) => r._measurement == "bath_event" or r._measurement == "charge_event" or r._measurement == "dryer_event" or r._measurement == "wash_event")
  |> pivot(rowKey: ["_time", "_measurement"], columnKey: ["_field"], valueColumn: "_value")
  |> sort(columns: ["_time"])
`;
  const out: EventItem[] = [];
  for (const o of await queryRows(flux)) {
    const startMs = Date.parse(String(o._time));
    const endMs = startMs + (Number(o.duration_min) || 0) * 60_000;
    if (endMs <= fromMs) continue;
    const kind = EVENT_KIND[String(o._measurement)];
    const bath = kind === "bath";
    out.push({
      kind,
      fromMs: startMs,
      toMs: endMs,
      kwh: Number(o.energy_kwh) || 0,
      costDollars: Number(o.cost_dollars) || 0,
      meanW: Number(bath ? o.hp_mean_power_w : o.mean_power_w) || 0,
      maxW: Number(bath ? o.hp_max_power_w : o.max_power_w) || 0,
      ...(bath ? { auxActive: Boolean(o.aux_active) } : {}),
    });
  }
  return out;
}
