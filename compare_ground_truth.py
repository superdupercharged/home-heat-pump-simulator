#!/usr/bin/env python3
"""Validate the simulation against a house that is actually metered.

The "g_weg" house has been running on its ROTEX HPSU compact 508 since 2014, so it
can tell us how far the model is off. Three independent checks, in decreasing order
of how much they can be trusted:

1. **Annual electricity** - the Energieausweis reports metered grid electricity for
   heating + DHW for 2023, 2024 and 2025. The simulation is re-run on each of those
   years' actual weather and compared 1:1.
2. **Monthly whole-house meter** - measured consumption month by month, with the
   household base load (fitted from the unoccupied window below) subtracted to
   estimate the heat-pump share, then compared to the simulation.
3. **Heat-pump-only window** - the house was unoccupied from 2026-02-25, so the
   hourly whole-house export is the heat pump plus a small residual base load,
   which makes the daily series a near-direct heat-pump signal.
4. **Energy signature** - daily electricity is fitted as
   ``base + slope x max(0, limit - T_out)`` for both the measured and the
   simulated series over that window. The base absorbs everything that does not
   follow the weather (and, on the measured side, everything the model does not
   know about), so the slope isolates envelope + COP: the part of the model that
   is actually under test.

Ground-truth pointers live in ``[ground_truth]`` of the house config.

Usage:
    .venv/bin/python compare_ground_truth.py
    .venv/bin/python compare_ground_truth.py --house g_weg
"""

from __future__ import annotations

import argparse
import calendar
import os
from dataclasses import dataclass
from pathlib import Path

import matplotlib
import numpy as np
import pandas as pd

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from heating_curve import HeatingCurve  # noqa: E402
from home_heat_sim import FittedHeatPump, HeatPumpSpec, load_config  # noqa: E402
from house_model import House, house_output_dir, load_house_config  # noqa: E402
from run_simulation import compute_dhw, couple  # noqa: E402
from weather import (  # noqa: E402
    WeatherScenario,
    load_calendar_year,
    load_hourly_range,
    parse_weather_config,
)

ROOT = Path(__file__).resolve().parent


@dataclass
class SimPeriod:
    """Simulated hourly electricity over an arbitrary weather period."""

    time: pd.Series
    t_out: np.ndarray
    heating_el_w: np.ndarray
    dhw_el_w: np.ndarray
    heat_w: np.ndarray

    @property
    def total_el_w(self) -> np.ndarray:
        return self.heating_el_w + self.dhw_el_w

    def daily(self) -> pd.DataFrame:
        """Daily energy [kWh] and mean outdoor temperature."""
        df = pd.DataFrame({
            "date": self.time.dt.tz_convert("UTC").dt.floor("D"),
            "t_out": self.t_out,
            "heating_kwh": self.heating_el_w / 1000.0,
            "dhw_kwh": self.dhw_el_w / 1000.0,
            "heat_kwh": self.heat_w / 1000.0,
        })
        out = df.groupby("date").agg(
            t_out=("t_out", "mean"),
            heating_kwh=("heating_kwh", "sum"),
            dhw_kwh=("dhw_kwh", "sum"),
            heat_kwh=("heat_kwh", "sum"),
        )
        out["total_kwh"] = out["heating_kwh"] + out["dhw_kwh"]
        return out


# --------------------------------------------------------------------------- #
# Simulation over an arbitrary weather period
# --------------------------------------------------------------------------- #

def simulate_period(house, hp, curve, house_cfg, weather: pd.DataFrame) -> SimPeriod:
    """Run the coupled model over a weather frame and add the DHW electricity.

    DHW is a monthly figure in this model, so it is spread evenly over the hours
    of each month.
    """
    scenario = WeatherScenario(name="period", data=weather.copy(),
                               dt_hours=1.0, use_inertia=True)
    r = couple(house, hp, scenario, curve)
    dhw = compute_dhw(house_cfg, hp, scenario.data)

    months = scenario.data["month"].to_numpy()
    dhw_el_w = np.zeros_like(r["p_el_total_w"])
    if dhw:
        for m, row in dhw["rows"].items():
            mask = months == m
            n = int(mask.sum())
            if n:
                dhw_el_w[mask] = row["elec_kwh"] * 1000.0 / n
    return SimPeriod(
        time=scenario.data["time"],
        t_out=r["outdoor"],
        heating_el_w=r["p_el_total_w"],
        dhw_el_w=dhw_el_w,
        heat_w=r["demand_w"],
    )


# --------------------------------------------------------------------------- #
# Measured data
# --------------------------------------------------------------------------- #

def load_measured(gt: dict) -> pd.DataFrame:
    """Hourly measured whole-house electrical power, indexed in UTC."""
    column = gt.get("hourly_power_column", "Hausverbrauch [W]")
    tz = gt.get("hourly_timezone", "Europe/Berlin")
    frames = []
    for rel in gt.get("hourly_csv", []):
        path = ROOT / rel
        raw = pd.read_csv(path, sep=";", decimal=",", encoding="utf-8-sig")
        raw.columns = [c.strip() for c in raw.columns]
        local = pd.to_datetime(raw["Zeitstempel"], format="%d.%m.%Y %H:%M:%S")
        # The export is in local wall-clock time; the DST switch hours are
        # ambiguous/non-existent and simply dropped.
        stamped = local.dt.tz_localize(tz, ambiguous="NaT", nonexistent="NaT")
        frame = pd.DataFrame({
            "time": stamped.dt.tz_convert("UTC"),
            "power_w": raw[column].astype(float),
        }).dropna(subset=["time"])
        frames.append(frame)
    if not frames:
        raise SystemExit("No [ground_truth] hourly_csv files configured")
    df = pd.concat(frames, ignore_index=True).sort_values("time")
    return df.drop_duplicates(subset="time").reset_index(drop=True)


def measured_daily(df: pd.DataFrame) -> pd.DataFrame:
    out = pd.DataFrame({
        "date": df["time"].dt.floor("D"),
        "kwh": df["power_w"] / 1000.0,
    }).groupby("date").agg(kwh=("kwh", "sum"), hours=("kwh", "size"))
    return out[out["hours"] >= 20]      # drop partial days at the export edges


@dataclass
class EnergySignature:
    """Daily electricity as base load + a linear ramp below a heating limit.

    ``kwh_per_day = base + slope * max(0, limit_c - t_out)``

    The weather-independent base and the weather-driven slope are what make
    measured and simulated data comparable here: the base of the measured series
    also contains things the model knows nothing about (fridge, router, robot
    mower, DHW standby cycling), while the slope is pure envelope + COP.
    """

    base_kwh_per_day: float
    slope_kwh_per_kd: float
    limit_c: float
    r2: float

    def predict(self, t_out) -> np.ndarray:
        hdd = np.clip(self.limit_c - np.asarray(t_out, dtype=float), 0.0, None)
        return self.base_kwh_per_day + self.slope_kwh_per_kd * hdd

    def weather_driven_kwh(self, t_out) -> float:
        hdd = np.clip(self.limit_c - np.asarray(t_out, dtype=float), 0.0, None)
        return float(self.slope_kwh_per_kd * hdd.sum())


def fit_energy_signature(t_out, kwh) -> EnergySignature:
    """Least-squares fit of the daily energy signature, scanning the heating limit."""
    t_out = np.asarray(t_out, dtype=float)
    kwh = np.asarray(kwh, dtype=float)
    total_var = float(((kwh - kwh.mean()) ** 2).sum())
    best = None
    for limit in np.arange(8.0, 20.5, 0.5):
        hdd = np.clip(limit - t_out, 0.0, None)
        design = np.column_stack([np.ones_like(hdd), hdd])
        (base, slope), *_ = np.linalg.lstsq(design, kwh, rcond=None)
        sse = float(((design @ [base, slope] - kwh) ** 2).sum())
        if best is None or sse < best[0]:
            best = (sse, base, slope, limit)
    sse, base, slope, limit = best
    r2 = 1.0 - sse / total_var if total_var else float("nan")
    return EnergySignature(float(base), float(slope), float(limit), r2)


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #

def annual_check(house, hp, curve, house_cfg, gt, lat, lon) -> pd.DataFrame:
    """Simulated vs Energieausweis electricity for each metered year."""
    rows = []
    for year_str, measured in sorted(gt["annual_heating_dhw_elec_kwh"].items()):
        year = int(year_str)
        weather = load_calendar_year(lat, lon, year)
        sim = simulate_period(house, hp, curve, house_cfg, weather)
        heating = sim.heating_el_w.sum() / 1000.0
        dhw = sim.dhw_el_w.sum() / 1000.0
        rows.append({
            "year": year,
            "t_out_mean": float(weather["t_out"].mean()),
            "measured_kwh": float(measured),
            "sim_heating_kwh": heating,
            "sim_dhw_kwh": dhw,
            "sim_total_kwh": heating + dhw,
            "sim_heat_kwh": sim.heat_w.sum() / 1000.0,
        })
    df = pd.DataFrame(rows)
    df["error_kwh"] = df["sim_total_kwh"] - df["measured_kwh"]
    df["error_pct"] = df["error_kwh"] / df["measured_kwh"] * 100.0
    return df


def hp_only_check(house, hp, curve, house_cfg, gt, lat, lon,
                  measured: pd.DataFrame) -> dict:
    """Daily comparison over the window where the meter sees (almost) only the HP."""
    start = pd.Timestamp(gt["heat_pump_only_from"], tz="UTC")
    meas_daily = measured_daily(measured)
    end = meas_daily.index.max()
    window = meas_daily[(meas_daily.index >= start) & (meas_daily.index <= end)]

    # Simulate from 1 January so the damped outdoor temperature and the ground
    # buffer are warmed up by the time the comparison window starts.
    weather = load_hourly_range(
        lat, lon, f"{start.year}-01-01", end.strftime("%Y-%m-%d"),
    )
    sim = simulate_period(house, hp, curve, house_cfg, weather)
    sim_daily = sim.daily()
    sim_daily = sim_daily[sim_daily.index >= start]

    joined = window.join(sim_daily, how="inner")
    meas_sig = fit_energy_signature(joined["t_out"], joined["kwh"])
    sim_sig = fit_energy_signature(joined["t_out"], joined["total_kwh"])
    joined["measured_hp_kwh"] = (joined["kwh"] - meas_sig.base_kwh_per_day).clip(lower=0.0)
    return {
        "daily": joined,
        "measured_signature": meas_sig,
        "sim_signature": sim_sig,
        "measured_weather_kwh": meas_sig.weather_driven_kwh(joined["t_out"]),
        "sim_weather_kwh": sim_sig.weather_driven_kwh(joined["t_out"]),
        "start": start,
        "end": end,
    }


def monthly_2025_check(house, hp, curve, house_cfg, measured, lat, lon,
                       base_kwh_per_day: float, year: int = 2025) -> pd.DataFrame:
    """Measured whole-house vs simulated heating+DHW, month by month.

    ``base_kwh_per_day`` comes from the energy-signature fit over the
    unoccupied window and is subtracted from the whole-house meter reading to
    estimate the heat-pump share (lighting, appliances, standby, etc.).
    """
    weather = load_calendar_year(lat, lon, year)
    sim = simulate_period(house, hp, curve, house_cfg, weather)
    sim_month = pd.DataFrame({
        "month": weather["month"].to_numpy(),
        "sim_kwh": sim.total_el_w / 1000.0,
    }).groupby("month")["sim_kwh"].sum()

    m = measured[measured["time"].dt.year == year]
    meas_month = pd.DataFrame({
        "month": m["time"].dt.month,
        "kwh": m["power_w"] / 1000.0,
    }).groupby("month")["kwh"].sum()

    out = pd.DataFrame({"measured_house_kwh": meas_month, "sim_hp_kwh": sim_month})
    out["household_base_kwh"] = [
        base_kwh_per_day * calendar.monthrange(year, month)[1]
        for month in out.index
    ]
    out["measured_hp_kwh"] = (
        out["measured_house_kwh"] - out["household_base_kwh"]
    ).clip(lower=0.0)
    out["hp_gap_kwh"] = out["measured_hp_kwh"] - out["sim_hp_kwh"]
    return out.dropna()


def monthly_error_stats(monthly: pd.DataFrame, annual: pd.DataFrame) -> dict:
    """Aggregate and per-month errors for the 2025 decomposition chart."""
    meas = float(monthly["measured_hp_kwh"].sum())
    sim = float(monthly["sim_hp_kwh"].sum())
    total_err = (sim - meas) / meas * 100.0 if meas else float("nan")
    per_month = (
        (monthly["sim_hp_kwh"] - monthly["measured_hp_kwh"])
        / monthly["measured_hp_kwh"] * 100.0
    )
    ea = annual[annual["year"] == 2025]
    ea_row = ea.iloc[0] if len(ea) else None
    return {
        "total_meas_hp_kwh": meas,
        "total_sim_kwh": sim,
        "total_error_pct": total_err,
        "mean_monthly_error_pct": float(per_month.mean()),
        "ea_2025_measured_kwh": float(ea_row["measured_kwh"]) if ea_row is not None else None,
        "ea_2025_error_pct": float(ea_row["error_pct"]) if ea_row is not None else None,
    }


def hp_only_error_stats(hp_only: dict) -> dict:
    """Daily errors over the unoccupied window (sim vs meter − base)."""
    d = hp_only["daily"]
    meas = d["measured_hp_kwh"].to_numpy(dtype=float)
    sim = d["total_kwh"].to_numpy(dtype=float)
    total_meas = float(meas.sum())
    total_sim = float(sim.sum())
    total_err = (total_sim - total_meas) / total_meas * 100.0 if total_meas else float("nan")
    valid = meas > 0.05
    daily_err = np.where(valid, (sim - meas) / meas * 100.0, np.nan)
    return {
        "total_meas_hp_kwh": total_meas,
        "total_sim_kwh": total_sim,
        "total_error_pct": total_err,
        "mean_daily_error_pct": float(np.nanmean(daily_err)),
        "n_days": int(valid.sum()),
    }


# --------------------------------------------------------------------------- #
# Plot
# --------------------------------------------------------------------------- #

def plot_comparison(annual: pd.DataFrame, monthly: pd.DataFrame, hp_only: dict,
                    house_label: str, hp_name: str, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig = plt.figure(figsize=(13.5, 9.8))
    grid = fig.add_gridspec(3, 2, height_ratios=[1.08, 1.0, 1.0],
                            hspace=0.45, wspace=0.24)
    ax_year = fig.add_subplot(grid[0, 0])
    month_cell = grid[0, 1].subgridspec(2, 1, height_ratios=[1.0, 0.30], hspace=0.08)
    ax_month = fig.add_subplot(month_cell[0])
    ax_month_note = fig.add_subplot(month_cell[1])
    ax_month_note.axis("off")
    ax_days = fig.add_subplot(grid[1, :])
    ax_scatter = fig.add_subplot(grid[2, 0])
    ax_info = fig.add_subplot(grid[2, 1])
    ax_info.axis("off")

    # --- Annual: measured (Energieausweis) vs simulated ---
    x = np.arange(len(annual))
    w = 0.36
    ax_year.bar(x - w / 2, annual["measured_kwh"], w, color="#1a7f37",
                label="measured (Energieausweis)")
    ax_year.bar(x + w / 2, annual["sim_heating_kwh"], w, color="#0969da",
                label="simulated heating")
    ax_year.bar(x + w / 2, annual["sim_dhw_kwh"], w,
                bottom=annual["sim_heating_kwh"], color="#54aeff",
                label="simulated DHW")
    for i, row in annual.reset_index(drop=True).iterrows():
        ax_year.text(i + w / 2, row["sim_total_kwh"] + 60,
                     f"{row['error_pct']:+.0f}%", ha="center", va="bottom",
                     fontsize=8, color="#57606a")
    ax_year.set_xticks(x, [str(y) for y in annual["year"]])
    ax_year.set_ylabel("electricity (kWh/year)")
    ax_year.set_title("Heating + hot water: measured vs simulated", fontsize=10)
    ax_year.grid(axis="y", alpha=0.25)
    ax_year.legend(fontsize=7)

    # --- Monthly 2025: whole house decomposed vs simulated HP ---
    mx = np.arange(len(monthly))
    base_day = hp_only["measured_signature"].base_kwh_per_day
    mstats = monthly_error_stats(monthly, annual)
    w_meas = 0.36
    w_sim = 0.28
    ax_month.bar(mx - w_meas / 2, monthly["measured_hp_kwh"], w_meas,
                 color="#fa8072", label="measured HP (meter − base)")
    ax_month.bar(mx - w_meas / 2, monthly["household_base_kwh"], w_meas,
                 bottom=monthly["measured_hp_kwh"], color="#d8dee4",
                 label=f"household base ({base_day:.1f} kWh/d)")
    ax_month.bar(mx + w_sim / 2, monthly["sim_hp_kwh"], w_sim, color="#0969da",
                 label="simulated heat pump")
    ax_month.plot(mx - w_meas / 2, monthly["measured_hp_kwh"], "o-",
                  color="#cf222e", lw=1.2, ms=3.5, zorder=4)
    ax_month.set_xticks(mx, [calendar.month_abbr[m] for m in monthly.index])
    ax_month.set_ylabel("electricity (kWh/month)")
    ax_month.set_title(
        f"2025 monthly: meter − {base_day:.1f} kWh/d base vs simulated HP\n"
        f"mean error {mstats['mean_monthly_error_pct']:+.0f} % per month, "
        f"{mstats['total_error_pct']:+.0f} % over the year "
        f"(sim {mstats['total_sim_kwh']:,.0f} vs est. HP "
        f"{mstats['total_meas_hp_kwh']:,.0f} kWh)",
        fontsize=9,
    )
    ax_month_note.text(
        0.0, 1.0,
        "Left chart: Energieausweis HP meter (heating + DHW only).\n"
        "Right: whole-house export minus empty-house base — not the\n"
        "same boundary, so the salmon bars over-state HP (~"
        f"{mstats['total_meas_hp_kwh']:,.0f} vs {mstats['ea_2025_measured_kwh']:,.0f} "
        f"kWh Energieausweis 2025).",
        fontsize=6.5, va="top", ha="left", color="#57606a", linespacing=1.25,
        transform=ax_month_note.transAxes,
    )
    ax_month.grid(axis="y", alpha=0.25)
    ax_month.legend(fontsize=7)

    # --- Daily series over the heat-pump-only window ---
    d = hp_only["daily"]
    meas_sig = hp_only["measured_signature"]
    sim_sig = hp_only["sim_signature"]
    hstats = hp_only_error_stats(hp_only)
    ax_days.plot(d.index, d["kwh"], color="#cf222e", lw=1.2, label="measured")
    ax_days.plot(d.index, d["measured_hp_kwh"], color="#fa8072", lw=0.9, ls="--",
                 label=f"measured − fitted base "
                       f"({meas_sig.base_kwh_per_day:.1f} kWh/d)")
    ax_days.plot(d.index, d["total_kwh"], color="#0969da", lw=1.2,
                 label="simulated (heating + DHW)")
    ax_t = ax_days.twinx()
    ax_t.plot(d.index, d["t_out"], color="#8b949e", lw=0.8, alpha=0.8)
    ax_t.set_ylabel("outdoor °C", color="#8b949e", fontsize=8)
    ax_t.tick_params(axis="y", labelcolor="#8b949e", labelsize=7)
    ax_days.set_ylabel("electricity (kWh/day)")
    ax_days.set_title(
        f"Unoccupied house, meter sees (almost) only the heat pump: "
        f"{hp_only['start']:%Y-%m-%d} … {hp_only['end']:%Y-%m-%d}\n"
        f"mean error {hstats['mean_daily_error_pct']:+.0f} % per day, "
        f"{hstats['total_error_pct']:+.0f} % over the window "
        f"(sim {hstats['total_sim_kwh']:,.0f} vs meter − base "
        f"{hstats['total_meas_hp_kwh']:,.0f} kWh)",
        fontsize=9,
    )
    ax_days.grid(alpha=0.25)
    ax_days.legend(fontsize=7, loc="upper right")

    # --- Daily electricity vs outdoor temperature (energy signature) ---
    ax_scatter.scatter(d["t_out"], d["kwh"], s=12, color="#cf222e",
                       alpha=0.6, label="measured")
    ax_scatter.scatter(d["t_out"], d["total_kwh"], s=12, color="#0969da",
                       alpha=0.6, label="simulated")
    xs = np.linspace(d["t_out"].min() - 1, d["t_out"].max() + 1, 200)
    ax_scatter.plot(xs, meas_sig.predict(xs), color="#cf222e", lw=1.3,
                    label=f"fit: {meas_sig.base_kwh_per_day:.1f} + "
                          f"{meas_sig.slope_kwh_per_kd:.2f}/K below "
                          f"{meas_sig.limit_c:.0f}°C")
    ax_scatter.plot(xs, sim_sig.predict(xs), color="#0969da", lw=1.3,
                    label=f"fit: {sim_sig.base_kwh_per_day:.1f} + "
                          f"{sim_sig.slope_kwh_per_kd:.2f}/K below "
                          f"{sim_sig.limit_c:.0f}°C")
    ax_scatter.set_xlabel("daily mean outdoor temperature (°C)", fontsize=8)
    ax_scatter.set_ylabel("electricity (kWh/day)", fontsize=8)
    ax_scatter.set_title("Energy signature: daily electricity vs outdoor T",
                         fontsize=10)
    ax_scatter.tick_params(labelsize=7)
    ax_scatter.grid(alpha=0.25)
    ax_scatter.legend(fontsize=7)

    # --- Info box ---
    meas_weather = hp_only["measured_weather_kwh"]
    sim_weather = hp_only["sim_weather_kwh"]
    slope_err = ((sim_sig.slope_kwh_per_kd / meas_sig.slope_kwh_per_kd - 1) * 100
                 if meas_sig.slope_kwh_per_kd else float("nan"))
    weather_err = ((sim_weather / meas_weather - 1) * 100
                   if meas_weather else float("nan"))
    annual_block = (
        "--- Annual, heating + DHW ---\n"
        + "".join(
            f"{int(r['year'])}  meas {r['measured_kwh']:>5,.0f}  "
            f"sim {r['sim_total_kwh']:>5,.0f}  {r['error_pct']:>+5.1f}%\n"
            for _, r in annual.iterrows()
        )
        + f"mean deviation      {annual['error_pct'].mean():>+5.1f}%"
    )
    signature_block = (
        f"--- Energy signature, {len(d)} days ---\n"
        f"               measured  simulated\n"
        f"base    kWh/d  {meas_sig.base_kwh_per_day:>8.2f}{sim_sig.base_kwh_per_day:>11.2f}\n"
        f"slope kWh/K·d  {meas_sig.slope_kwh_per_kd:>8.2f}"
        f"{sim_sig.slope_kwh_per_kd:>11.2f}\n"
        f"limit     °C   {meas_sig.limit_c:>8.1f}{sim_sig.limit_c:>11.1f}\n"
        f"R²             {meas_sig.r2:>8.3f}{sim_sig.r2:>11.3f}\n"
        f"weather   kWh  {meas_weather:>8,.0f}{sim_weather:>11,.0f}\n"
        f"slope {slope_err:+.0f} %, weather energy {weather_err:+.0f} %"
    )
    explanation = (
        "The model has no solar and no internal gains, so\n"
        "its heat demand rises too steeply as it gets colder;\n"
        "the datasheet COP is a full-load COP and is too\n"
        "optimistic in the other direction. The two errors\n"
        "largely cancel, which is why the annual totals land\n"
        "far closer than the signature slope does."
    )
    opts = dict(fontsize=7.5, family="monospace", linespacing=1.4,
                transform=ax_info.transAxes, ha="left", va="top")
    ax_info.text(0.0, 1.0, annual_block, **opts)
    ax_info.text(0.0, 0.55, signature_block, **opts)
    ax_info.text(0.0, -0.12, explanation,
                 **{**opts, "fontsize": 7.0, "color": "#57606a"})

    fig.suptitle(
        f"Ground-truth check — {house_label}\n{hp_name}",
        fontsize=12, y=0.985, linespacing=1.4,
    )
    fig.subplots_adjust(left=0.07, right=0.94, top=0.90, bottom=0.11)
    fig.savefig(path, dpi=115)
    plt.close(fig)
    return path


# --------------------------------------------------------------------------- #

def print_report(annual, monthly, hp_only, gt) -> None:
    an = gt.get("gebaeudenutzflaeche_m2")
    print("=== 1. Annual electricity, heating + DHW ===")
    print(f"  {'Year':<6}{'T_out':>7}{'measured':>11}{'sim':>9}{'sim heat':>10}"
          f"{'JAZ':>7}{'error':>9}")
    for _, r in annual.iterrows():
        jaz = r["sim_heat_kwh"] / r["sim_heating_kwh"] if r["sim_heating_kwh"] else 0
        print(f"  {int(r['year']):<6}{r['t_out_mean']:>6.1f}°C"
              f"{r['measured_kwh']:>9,.0f}kWh{r['sim_total_kwh']:>7,.0f}kWh"
              f"{r['sim_heat_kwh']:>8,.0f}kWh{jaz:>7.2f}{r['error_pct']:>8.1f}%")
    print(f"  mean deviation: {annual['error_pct'].mean():+.1f} %")
    if an:
        print(f"  specific (sim, mean): "
              f"{annual['sim_total_kwh'].mean() / an:.1f} kWh/(m²·a) over AN = {an:.0f} m²")

    print("\n=== 2. 2025 monthly: meter − base vs simulated heat pump ===")
    base_day = hp_only["measured_signature"].base_kwh_per_day
    print(f"  Household base load: {base_day:.2f} kWh/day "
          f"(from unoccupied-window signature fit)")
    print(f"  {'Month':<6}{'meter':>9}{'base':>8}{'meas HP':>9}{'sim HP':>9}{'gap':>9}")
    for m, r in monthly.iterrows():
        print(f"  {calendar.month_abbr[m]:<6}{r['measured_house_kwh']:>7,.0f}kWh"
              f"{r['household_base_kwh']:>6,.0f}kWh{r['measured_hp_kwh']:>7,.0f}kWh"
              f"{r['sim_hp_kwh']:>7,.0f}kWh{r['hp_gap_kwh']:>+7,.0f}kWh")
    print(f"  {'TOTAL':<6}{monthly['measured_house_kwh'].sum():>7,.0f}kWh"
          f"{monthly['household_base_kwh'].sum():>6,.0f}kWh"
          f"{monthly['measured_hp_kwh'].sum():>7,.0f}kWh"
          f"{monthly['sim_hp_kwh'].sum():>7,.0f}kWh"
          f"{monthly['hp_gap_kwh'].sum():>+7,.0f}kWh")
    mstats = monthly_error_stats(monthly, annual)
    print(f"  mean monthly error : {mstats['mean_monthly_error_pct']:+.1f} % "
          f"(sim vs est. HP, per month)")
    print(f"  total 2025 error   : {mstats['total_error_pct']:+.1f} % "
          f"(sim {mstats['total_sim_kwh']:,.0f} vs est. HP "
          f"{mstats['total_meas_hp_kwh']:,.0f} kWh)")
    if mstats["ea_2025_measured_kwh"] is not None:
        print(f"\n  Why this differs from section 1 (2025: "
              f"{mstats['ea_2025_error_pct']:+.1f} %):")
        print(f"    Left chart  — Energieausweis: heat-pump electricity for "
              f"heating + DHW only ({mstats['ea_2025_measured_kwh']:,.0f} kWh).")
        print(f"    Right chart — whole-house meter minus a flat {base_day:.1f} kWh/d "
              f"base fitted while the house was empty.")
        print(f"    That base is too low when people are home (cooking, laundry, "
              f"more standby), so the salmon bars pick up ~"
              f"{mstats['total_meas_hp_kwh'] - mstats['ea_2025_measured_kwh']:,.0f} kWh "
              f"of non-HP load. Same simulation, different measured boundary.")

    d = hp_only["daily"]
    ms, ss = hp_only["measured_signature"], hp_only["sim_signature"]
    print(f"\n=== 3. Heat-pump-only window "
          f"({hp_only['start']:%Y-%m-%d} … {hp_only['end']:%Y-%m-%d}) ===")
    print(f"  House unoccupied, so the meter is the heat pump plus a small residual.")
    print(f"  Days compared      : {len(d)}")
    print(f"  Measured total     : {d['kwh'].sum():,.0f} kWh "
          f"({d['kwh'].mean():.2f} kWh/day)")
    print(f"  Simulated total    : {d['total_kwh'].sum():,.0f} kWh "
          f"(heating {d['heating_kwh'].sum():,.0f} + DHW {d['dhw_kwh'].sum():,.0f})")
    hstats = hp_only_error_stats(hp_only)
    print(f"  Meter − base total : {hstats['total_meas_hp_kwh']:,.0f} kWh")
    print(f"  Mean daily error   : {hstats['mean_daily_error_pct']:+.1f} % "
          f"(sim vs meter − base)")
    print(f"  Total window error : {hstats['total_error_pct']:+.1f} %")
    print(f"\n  Energy signature  kwh/day = base + slope × max(0, limit − T_out)")
    print(f"  {'':<16}{'measured':>11}{'simulated':>12}")
    print(f"  {'base load':<16}{ms.base_kwh_per_day:>8.2f}kWh"
          f"{ss.base_kwh_per_day:>9.2f}kWh  per day")
    print(f"  {'slope':<16}{ms.slope_kwh_per_kd:>8.3f}   "
          f"{ss.slope_kwh_per_kd:>9.3f}     kWh per K·day")
    print(f"  {'heating limit':<16}{ms.limit_c:>8.1f}°C {ss.limit_c:>9.1f}°C")
    print(f"  {'R²':<16}{ms.r2:>8.3f}   {ss.r2:>9.3f}")
    mw, sw = hp_only["measured_weather_kwh"], hp_only["sim_weather_kwh"]
    print(f"  {'weather-driven':<16}{mw:>8,.0f}kWh{sw:>9,.0f}kWh"
          f"  ({(sw / mw - 1) * 100:+.1f}%)")
    corr = float(np.corrcoef(d["total_kwh"], d["kwh"])[0, 1])
    print(f"  Daily correlation  : r = {corr:.3f}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--house", default="g_weg",
                        help="house slug that carries [ground_truth] (default: g_weg)")
    args = parser.parse_args()

    os.environ["HOUSE_CONFIG"] = f"house_config_{args.house}.toml"
    cfg = load_config()
    house_cfg = load_house_config()
    gt = house_cfg.get("ground_truth")
    if not gt:
        raise SystemExit(
            f"house_config_{args.house}.toml has no [ground_truth] section"
        )

    spec = HeatPumpSpec.from_config(cfg, house_cfg)
    hp = FittedHeatPump(spec, delta_t_k=float(cfg["operation"]["delta_t_k"]))
    house = House.from_config(house_cfg)
    curve = HeatingCurve.from_config(cfg, house_cfg)
    settings = parse_weather_config(cfg, house_cfg)
    lat, lon = settings["latitude"], settings["longitude"]
    label = house_cfg.get("location", {}).get("label", args.house)

    print(f"House      : house_config_{args.house}.toml ({label})")
    print(f"Heat pump  : {spec.name}")
    print(f"{curve.label()}\n")

    measured = load_measured(gt)
    annual = annual_check(house, hp, curve, house_cfg, gt, lat, lon)
    hp_only = hp_only_check(house, hp, curve, house_cfg, gt, lat, lon, measured)
    base_day = hp_only["measured_signature"].base_kwh_per_day
    monthly = monthly_2025_check(
        house, hp, curve, house_cfg, measured, lat, lon, base_day,
    )

    print_report(annual, monthly, hp_only, gt)

    out = plot_comparison(
        annual, monthly, hp_only,
        house_label=f"{args.house} — {label}",
        hp_name=spec.name,
        path=house_output_dir() / "ground_truth_check.png",
    )
    print(f"\nComparison plot: {out}")


if __name__ == "__main__":
    main()
