import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { HEATING_WEATHER_MAX_F, mergeColdDays, warmDaysSum } from "./heatingWeather";

const D1 = "2026-12-01T08:00:00Z";
const D2 = "2026-12-02T08:00:00Z";
const temps = new Map([[D1, 45], [D2, 62]]);

describe("mergeColdDays", () => {
  it("merges heat and hot water on cold days only", () => {
    expect(
      mergeColdDays(
        [
          { day: D1, key: "energy_heat_kwh", value: 1 },
          { day: D1, key: "energy_hot_water_kwh", value: 2 },
          { day: D1, key: "energy_idle_kwh", value: 0.5 },
          { day: D2, key: "energy_heat_kwh", value: 4 },
          { day: D2, key: "energy_hot_water_kwh", value: 8 },
        ],
        temps,
      ),
    ).toEqual({
      energy_heat_hot_water_kwh: 3,
      energy_idle_kwh: 0.5,
      energy_heat_kwh: 4,
      energy_hot_water_kwh: 8,
    });
  });

  it("keeps the split when the day has no temperature, and treats the limit as cold", () => {
    const row = { day: D1, key: "energy_heat_kwh", value: 1 };
    expect(mergeColdDays([row], new Map())).toEqual({ energy_heat_kwh: 1 });
    expect(mergeColdDays([row], new Map([[D1, HEATING_WEATHER_MAX_F]]))).toEqual({ energy_heat_hot_water_kwh: 1 });
  });
});

describe("warmDaysSum", () => {
  it("leaves cold days out", () => {
    expect(warmDaysSum([{ day: D1, value: 3 }, { day: D2, value: 5 }], temps)).toBe(5);
  });
});

it("uses the same limit as the Pi", () => {
  const py = readFileSync("../pi/report_baseline.py", "utf8");
  expect(Number(py.match(/^HEATING_WEATHER_MAX_F = ([\d.]+)/m)?.[1])).toBe(HEATING_WEATHER_MAX_F);
});
