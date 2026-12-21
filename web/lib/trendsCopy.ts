// Reader-facing strings for /trends (shared convention: copy lives here, not
// inline in components).

import type { LayerKey } from "./trendLayers";
import type { TrendGrain, TrendPeriod } from "./trends";

const TZ = "America/Los_Angeles";
const monthYear = new Intl.DateTimeFormat("en-US", { timeZone: TZ, month: "short", year: "numeric" });
const monthDay = new Intl.DateTimeFormat("en-US", { timeZone: TZ, month: "short", day: "numeric" });
const dayOnly = new Intl.DateTimeFormat("en-US", { timeZone: TZ, day: "numeric" });
const yearOnly = new Intl.DateTimeFormat("en-US", { timeZone: TZ, year: "numeric" });
const monthOnly = new Intl.DateTimeFormat("en-US", { timeZone: TZ, month: "short" });

export const LAYER_LABELS: Record<LayerKey, string> = {
  hvacUnsplit: "HVAC (not split)",
  heat: "Heating",
  heatHotWater: "Heating + hot water",
  cool: "Cooling",
  hotWater: "Hot water",
  hvacOther: "HVAC controls, standby + unclassified",
  car: "Car charging",
  lights: "Lights",
  appliances: "Appliances",
  rest: "Other + sub-panel",
};

/** "Where it went" panel rows — finer than the stack layers. */
export const PANEL_LABELS = {
  hvacUnsplit: "HVAC (not split)",
  heat: "Heating",
  heatHotWater: "Heating + hot water",
  cool: "Cooling",
  hotWater: "Hot water",
  unclassified: "Unclassified HVAC",
  standby: "HVAC standby",
  controls: "HVAC controls & pumps",
  car: "Car charging",
  lights: "Lights",
  appliances: "Appliances",
  other: "Other circuits",
  unmonitored: "Washer/dryer/sub-panel",
  baseCharge: "Base charge",
} as const;

export const COPY = {
  title: "SPAN — trends",
  explorerLink: "Explorer",
  trendsLink: "Trends",
  whereItWent: "Where it went",
  openInExplorer: "Open in explorer →",
  grains: { month: "Months", week: "Weeks", year: "Years" } as Record<TrendGrain, string>,
  units: { kwh: "kWh", usd: "$" },
  prev: "← Earlier",
  next: "Later →",
  houseTotal: "House",
  houseHeadline: "House, not counting the car",
  carLegend: "Car charging ↓",
  carActualSoFar: "Car, actual so far",
  carLine: (kwh: string, usd: string) => `Car charging: ${kwh} · ${usd}. Not in the house figures.`,
  bathsSubline: (baths: string) => `baths ${baths} · showers not detected yet`,
  heatHotWaterSubline: "days averaging 58°F or below, when the two can't be told apart",
  partialFootnote: "* partial period",
  projectedTag: "projected",
  actualSoFar: "Actual so far",
  projectedFootnote: (name: string, daysDone: string, daysTotal: string, house: string, car: string | null) =>
    `* ${name} is projected to the full period at the pace so far: house ${house}${car ? `, car ${car}` : ""} in ${daysDone} of ${daysTotal} days. Faded bars = projection, solid lines = actual so far.`,
  panelActualNote: "Actual so far, not projected.",
  loading: "Loading…",
  error: "Couldn't load trends. Try again shortly.",
  clearSelection: "Click a bar to rank one period; click it again to see the whole range.",
};

/** Bar / header label for one period. */
export function periodLabel(p: TrendPeriod, grain: TrendGrain): string {
  const soFar = p.complete ? "" : " so far";
  switch (grain) {
    case "month":
      if (p.partialStart) {
        const span = `${monthDay.format(p.fromMs)}–${dayOnly.format(p.toMs - 1)}`;
        return p.complete ? span : `${monthDay.format(p.fromMs)} on, so far`;
      }
      return `${monthYear.format(p.fromMs)}${soFar}`;
    case "week":
      return `Week of ${monthDay.format(p.fromMs)}${soFar}`;
    case "year": {
      const y = yearOnly.format(p.fromMs);
      if (p.partialStart) return `${y} · from ${monthDay.format(p.fromMs)}${p.complete ? "" : ", so far"}`;
      return `${y}${soFar}`;
    }
  }
}

/** Short x-axis tick for a bar. */
export function tickLabel(p: TrendPeriod, grain: TrendGrain): string {
  switch (grain) {
    case "month":
      return monthOnly.format(p.fromMs);
    case "week":
      return monthDay.format(p.fromMs);
    case "year":
      return yearOnly.format(p.fromMs);
  }
}

/** Header label for the whole shown range. */
export function rangeLabel(ps: TrendPeriod[], grain: TrendGrain): string {
  if (ps.length === 0) return "";
  if (ps.length === 1) return periodLabel(ps[0], grain);
  const a = ps[0];
  const b = ps[ps.length - 1];
  switch (grain) {
    case "month":
      return `${monthYear.format(a.fromMs)}–${monthYear.format(b.fromMs)}`;
    case "week":
      return `Week of ${monthDay.format(a.fromMs)}–week of ${monthDay.format(b.fromMs)}`;
    case "year":
      return `${yearOnly.format(a.fromMs)}–${yearOnly.format(b.fromMs)}`;
  }
}

export const fmtKwh = (kwh: number) =>
  kwh >= 100 ? `${Math.round(kwh).toLocaleString("en-US")} kWh` : `${kwh.toFixed(1)} kWh`;
export const fmtUsd = (usd: number) =>
  usd >= 100 ? `$${Math.round(usd).toLocaleString("en-US")}` : `$${usd.toFixed(2)}`;
const DAY_MS = 86400_000;
/** Day count for the projection footnote: whole when whole, else one decimal. */
export const fmtDays = (ms: number) => {
  const d = ms / DAY_MS;
  return Math.abs(d - Math.round(d)) < 0.05 ? String(Math.round(d)) : d.toFixed(1);
};
export const fmtPct = (share: number) => `${Math.round(share * 100)}%`;
