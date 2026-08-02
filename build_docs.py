#!/usr/bin/env python3
"""Build the static GitHub Pages site in docs/.

Runs simulations for every house_config_*.toml, copies plots to
docs/assets/<slug>/, writes multi-house stats.json, and includes the
cross-house sizing comparison chart.

Usage:
    .venv/bin/python build_docs.py
    cd docs && python3 -m http.server 8000   # preview at http://localhost:8000
"""

from __future__ import annotations

import calendar
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
ASSETS = DOCS / "assets"
SITE_TITLE = "Opels houses"
DEFAULT_HOUSE = "rehgraeble"
SIZING_SRC = ROOT / "outputs" / "hp_sizing_comparison.png"
SIZING_DEST = ASSETS / "hp_sizing_comparison.png"

PLOTS = [
    ("sim_full_year.png", "Full year: heat vs electricity"),
    ("sim_yearly_temps.png", "Yearly temperatures, demand & COP"),
    ("house_full_year.png", "House heat demand (no heat pump)"),
    ("radiator_check.png", "Radiator adequacy at design point"),
    ("radiator_room_energy.png", "Room energy split at design point"),
    ("sim_worst_case.png", "Worst-case electrical draw per month"),
    ("house_worst_case.png", "Worst-case house load per month"),
]

# Only produced for houses that carry a [ground_truth] section.
GROUND_TRUTH_PLOT = ("ground_truth_check.png", "Ground truth: measured vs simulated")

SCRIPTS = [
    ("run_simulation.py", ["full_year"]),
    ("run_simulation.py", ["worst_case"]),
    ("run_house.py", ["full_year"]),
    ("run_house.py", ["worst_case"]),
    ("room_check.py", []),
]


def house_plots(slug: str, house_cfg: dict) -> list[tuple[str, str]]:
    """Plot list for a house, ground-truth chart first if it was produced."""
    from house_model import OUTPUTS_ROOT

    if house_cfg.get("ground_truth") and (
        OUTPUTS_ROOT / slug / GROUND_TRUTH_PLOT[0]
    ).exists():
        return [GROUND_TRUTH_PLOT, *PLOTS]
    return list(PLOTS)


def discover_house_configs() -> list[tuple[str, str]]:
    from compare_sizing import discover_house_configs as _discover
    return _discover()


def run_simulations(env: dict) -> None:
    py = sys.executable
    for script, args in SCRIPTS:
        cmd = [py, str(ROOT / script), *args]
        print(f"  {' '.join(cmd)}")
        subprocess.run(cmd, cwd=ROOT, env=env, check=True)


DISPLAY_NAMES = {
    "rehgraeble": "Rehgräble",
    "lukra": "Lukra",
    "g_weg": "G-Weg",
}


def _house_label(house_cfg: dict, slug: str) -> str:
    return DISPLAY_NAMES.get(slug, slug.replace("_", " ").title())


def collect_stats(house_cfg: dict, slug: str) -> dict:
    from heating_curve import HeatingCurve
    from home_heat_sim import FittedHeatPump, HeatPumpSpec, load_config
    from house_model import House
    from run_simulation import compute_dhw, couple
    from weather import WeatherDriver

    cfg = load_config()
    house = House.from_config(house_cfg)
    delta_t = float(cfg["operation"]["delta_t_k"])
    price = float(cfg.get("cost", {}).get("electricity_price_eur_per_kwh", 0.25))
    spec = HeatPumpSpec.from_config(cfg, house_cfg)
    hp = FittedHeatPump(spec, delta_t_k=delta_t)
    heating_curve = HeatingCurve.from_config(cfg, house_cfg)
    house_file = f"house_config_{slug}.toml"
    drv = WeatherDriver.from_config(cfg, house_cfg)
    scenario = drv.full_year()
    df = scenario.data
    r = couple(house, hp, scenario, heating_curve)
    dhw = compute_dhw(house_cfg, hp, df)
    dt = scenario.dt_hours

    th_kwh = float(r["demand_w"].sum() * dt / 1000)
    el_kwh = float(r["p_el_total_w"].sum() * dt / 1000)
    hp_el_kwh = float(r["p_el_hp_w"].sum() * dt / 1000)
    backup_kwh = float(r["backup_w"].sum() * dt / 1000)
    scop = th_kwh / el_kwh if el_kwh else None
    peak_el_kw = float(r["p_el_total_w"].max() / 1000)
    backup_hours = int((r["backup_w"] > 1).sum())

    house_th_kwh = th_kwh
    house_peak_kw = float(r["demand_w"].max() / 1000)

    dhw_heat = dhw["heat_kwh"] if dhw else 0.0
    dhw_el = dhw["elec_kwh"] if dhw else 0.0
    dhw_solar = dhw.get("solar_kwh", 0.0) if dhw else 0.0
    dhw_scop = (dhw_heat - dhw_solar) / dhw_el if dhw_el else None
    total_el = el_kwh + dhw_el

    heating = r["demand_w"] > 1
    avg_flow = float(r["flow_c"][heating].mean()) if heating.any() else None

    months = df["month"].to_numpy()
    monthly = []
    for m in range(1, 13):
        mask = months == m
        if not mask.any():
            continue
        th = float(r["demand_w"][mask].sum() * dt / 1000)
        el = float(r["p_el_total_w"][mask].sum() * dt / 1000)
        monthly.append({
            "month": calendar.month_abbr[m],
            "heat_kwh": round(th),
            "elec_kwh": round(el),
            "cop": round(th / el, 2) if el else 0,
        })

    hc = {**cfg["heating_curve"], **house_cfg.get("heating_curve", {})}
    return {
        "label": _house_label(house_cfg, slug),
        "house_config": house_file,
        "location": drv.settings.get("location_label")
        or f"{drv.settings['latitude']:.3f}, {drv.settings['longitude']:.3f}",
        "latitude": drv.settings["latitude"],
        "longitude": drv.settings["longitude"],
        "weather": drv.source_label,
        "weather_year": drv.weather_year,
        "heat_pump": spec.name,
        "heating_curve": heating_curve.label(),
        "heating_curve_params": {
            "flow_at_design_c": float(hc["flow_at_design_c"]),
            "flow_at_foot_c": float(hc["flow_at_foot_c"]),
            "design_outdoor_temp_c": float(hc["design_outdoor_temp_c"]),
            "foot_outdoor_temp_c": float(hc["foot_outdoor_temp_c"]),
            "level_offset_k": float(hc.get("level_offset_k", 0)),
            "outdoor_inertia_hours": float(hc.get("outdoor_inertia_hours", 24)),
            "heating_limit_c": float(hc.get("heating_limit_c", 15)),
        },
        "electricity_price_eur_per_kwh": price,
        "heating": {
            "heat_kwh": round(th_kwh),
            "elec_kwh": round(el_kwh),
            "scop": round(scop, 2) if scop else None,
            "hp_elec_kwh": round(hp_el_kwh),
            "backup_kwh": round(backup_kwh),
            "peak_el_kw": round(peak_el_kw, 2),
            "backup_hours": backup_hours,
            "avg_flow_c": round(avg_flow, 1) if avg_flow else None,
        },
        "dhw": {
            "heat_kwh": round(dhw_heat),
            "solar_kwh": round(dhw_solar),
            "elec_kwh": round(dhw_el),
            "scop": round(dhw_scop, 2) if dhw_scop else None,
        } if dhw else None,
        "combined": {
            "elec_kwh": round(total_el),
            "cost_eur_per_year": round(total_el * price),
            "cost_eur_per_month": round(total_el * price / 12),
        },
        "house_demand": {
            "heat_kwh": round(house_th_kwh),
            "peak_kw": round(house_peak_kw, 2),
        },
        "monthly": monthly,
        "plots": [{"file": f, "title": t} for f, t in house_plots(slug, house_cfg)],
    }


def run_ground_truth(slug: str, env: dict) -> None:
    """Ground-truth check; a failure only drops the chart, it does not fail the build.

    It re-fetches weather for the metered years, so it is the one step that can
    break on a bad day at the weather API.
    """
    from house_model import OUTPUTS_ROOT

    py = sys.executable
    cmd = [py, str(ROOT / "compare_ground_truth.py"), "--house", slug]
    print(f"  {' '.join(cmd)}")
    try:
        subprocess.run(cmd, cwd=ROOT, env=env, check=True)
    except subprocess.CalledProcessError as exc:
        print(f"  WARNING: ground-truth check failed ({exc}); chart omitted",
              file=sys.stderr)
        (OUTPUTS_ROOT / slug / GROUND_TRUTH_PLOT[0]).unlink(missing_ok=True)


def copy_house_assets(slug: str, plots: list[tuple[str, str]]) -> None:
    from house_model import OUTPUTS_ROOT

    src_dir = OUTPUTS_ROOT / slug
    dest_dir = ASSETS / slug
    dest_dir.mkdir(parents=True, exist_ok=True)
    for filename, _ in plots:
        src = src_dir / filename
        if not src.exists():
            raise FileNotFoundError(f"Missing plot: {src} — run simulations first")
        shutil.copy2(src, dest_dir / filename)
        print(f"  copied {slug}/{filename}")


def build_sizing_comparison() -> None:
    py = sys.executable
    print("Running sizing comparison…")
    subprocess.run([py, str(ROOT / "compare_sizing.py")], cwd=ROOT, check=True)
    if not SIZING_SRC.exists():
        raise FileNotFoundError(f"Missing {SIZING_SRC} after compare_sizing.py")
    ASSETS.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SIZING_SRC, SIZING_DEST)
    print(f"  copied hp_sizing_comparison.png")


def main() -> None:
    from house_model import load_house_config

    configs = discover_house_configs()
    if not configs:
        print("No house_config_*.toml files found.", file=sys.stderr)
        sys.exit(1)

    DOCS.mkdir(exist_ok=True)
    houses: dict[str, dict] = {}
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    for slug, house_file in configs:
        print(f"\n=== {slug} ({house_file}) ===")
        os.environ["HOUSE_CONFIG"] = house_file
        env = os.environ.copy()
        print("Running simulations…")
        run_simulations(env)
        house_cfg = load_house_config()
        if house_cfg.get("ground_truth"):
            print("Running ground-truth check…")
            run_ground_truth(slug, env)
        print("Collecting stats…")
        stats = collect_stats(house_cfg, slug)
        stats["generated_at"] = generated_at
        houses[slug] = stats
        print("Copying plots…")
        copy_house_assets(slug, house_plots(slug, house_cfg))

    build_sizing_comparison()

    default = DEFAULT_HOUSE if DEFAULT_HOUSE in houses else next(iter(houses))
    site_stats = {
        "site_title": SITE_TITLE,
        "default_house": default,
        "generated_at": generated_at,
        "sizing_comparison": "assets/hp_sizing_comparison.png",
        "houses": houses,
    }
    stats_path = DOCS / "stats.json"
    stats_path.write_text(json.dumps(site_stats, indent=2) + "\n", encoding="utf-8")
    build_id_path = DOCS / "build-id.js"
    build_id_path.write_text(
        f'window.__BUILD_ID__ = "{generated_at}";\n',
        encoding="utf-8",
    )
    print(f"\n  wrote {stats_path.relative_to(ROOT)} ({len(houses)} houses)")
    print(f"  wrote {build_id_path.relative_to(ROOT)}")
    print(f"\nDone. Preview:\n  cd docs && python3 -m http.server 8000\n  → http://localhost:8000")


if __name__ == "__main__":
    main()
