# home-heat-pump-simulator

DIY hourly heat pump simulation for family homes. Per-room modeling, weather data, DHW, ventilation, and cost estimate.

Three houses are configured: two that are being *planned* for a heat pump (Rehgräble, Lukra) and one that has been *running* on one since 2014 (G-Weg). The last one has metered electricity, so it doubles as the validation case — see [Ground-truth validation](#ground-truth-validation).

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Run

### Full simulation (house + heat pump)

Main entry point. Prints annual energy, JAZ, DHW, electricity bill, and saves a plot to `outputs/<house>/sim_full_year.png` (e.g. `outputs/rehgraeble/`).

```bash
# Default house config (template, no DHW/ventilation)
.venv/bin/python run_simulation.py full_year

# Your house (Rehgräble) — use this for real results
HOUSE_CONFIG=house_config_rehgraeble.toml .venv/bin/python run_simulation.py full_year

# Worst-case synthetic year (coldest calendar month from each year 2005–2023)
HOUSE_CONFIG=house_config_rehgraeble.toml .venv/bin/python run_simulation.py worst_case
```

`HOUSE_CONFIG` selects a file from `config/` (filename only is enough). Without it, `config/house_config.toml` is used — that template has no hot water or ventilation configured.

### House model only (no heat pump)

Heat demand from weather only; plot in `outputs/<house>/house_full_year.png`.

```bash
HOUSE_CONFIG=house_config_rehgraeble.toml .venv/bin/python run_house.py full_year
HOUSE_CONFIG=house_config_rehgraeble.toml .venv/bin/python run_house.py worst_case
```

### Room check (radiator adequacy + energy split)

Per-room checks at the design point: heat emitter adequacy (output at the design flow temperature vs. room heat load) and per-room energy split (transmission vs. ventilation). Plots in `outputs/<house>/radiator_check.png` and `outputs/<house>/radiator_room_energy.png`.

The flow temperature comes from the active house's heating curve, so radiator houses are checked around 55 °C and G-Weg's floor heating around 32 °C.

```bash
HOUSE_CONFIG=house_config_rehgraeble.toml .venv/bin/python room_check.py
HOUSE_CONFIG=house_config_g_weg.toml .venv/bin/python room_check.py
```

### Heat pump COP table (datasheet fit)

Reads `config/config.toml`, fits the Midea curve to datasheet points, prints COP/power table to the terminal.

```bash
.venv/bin/python home_heat_sim.py
```

### Cross-house heat pump sizing comparison

Compare peak thermal/electrical draw for every `house_config_*.toml` against the configured heat pump in `config.toml`, plus an optional smaller nominal size (default 12 kW, same COP curve scaled linearly). Writes `outputs/hp_sizing_comparison.png` and prints a text summary.

```bash
.venv/bin/python compare_sizing.py
.venv/bin/python compare_sizing.py --alt-kw 10
.venv/bin/python compare_sizing.py --houses rehgraeble,lukra
```

Per-house simulation plots live under `outputs/<house>/` (e.g. `outputs/rehgraeble/sim_full_year.png`). The sizing comparison is a single cross-house chart in `outputs/`.

### Ground-truth validation

G-Weg has been running on its heat pump for years, so the model can be checked against a meter instead of only against itself. Writes `outputs/g_weg/ground_truth_check.png`.

```bash
.venv/bin/python compare_ground_truth.py                  # defaults to --house g_weg
.venv/bin/python compare_ground_truth.py --house g_weg
```

Any house gets this check as soon as its config has a `[ground_truth]` section pointing at the measured data. Three independent comparisons:

1. **Annual electricity** — the Energieausweis reports metered grid electricity for heating + DHW per calendar year. The simulation is re-run on each of those years' actual weather.
2. **2025 monthly** — measured *whole-house* consumption vs. the simulated heat-pump share. The gap is the household load (lighting, appliances, cooking) that the model does not represent at all, and it should be roughly flat across the year.
3. **Energy signature** — the house was unoccupied from 2026-02-25, so from then on the meter is essentially the heat pump alone. Daily electricity is fitted as `base + slope × max(0, limit − T_out)` for both series. The base absorbs everything that does not follow the weather; the slope isolates envelope + COP, which is the part actually under test.

Current result: annual totals land within **−5 % to −16 %** (mean −11 %), but the signature slope is **+53 %** too steep. That combination is informative rather than contradictory — the model has neither solar nor internal gains, so its heat demand rises too steeply as it gets colder, while the datasheet COP is a *full-load* COP and is too optimistic in the other direction. The two errors largely cancel in the annual total. Read the annual figures as "about right for the wrong reasons" and treat the slope as the honest error bar.

## Configure

All config files live in `config/`:

| File | Purpose |
|------|---------|
| `config/config.toml` | Defaults: heat pump, heating curve (`[heating_curve]`), electricity price, **weather year** (`[weather]`) |
| `config/house_config_rehgraeble.toml` | Thilo's house: rooms, U-values, ventilation, DHW |
| `config/house_config_lukra.toml` | Lukra / Tobi's house (1993, no cellar); from `source_data/tobis-haus.md` |
| `config/house_config_g_weg.toml` | G-Weg (DHH near Mönchengladbach, 2014): the metered reference house; from `source_data/g_weg/` |
| `config/house_config.toml` | Generic template house |

### Per-house overrides

`config/config.toml` holds the defaults. A house config may override any of these, which is what lets a *planned* retrofit and an *existing* installation live side by side:

| Section in `house_config_*.toml` | Overrides |
|------|---------|
| `[heat_pump]` + `[heat_pump.datasheet]` | The unit actually installed, with its own datasheet points |
| `[heating_curve]` | Flow temperatures — e.g. a floor-heating curve (32 °C at NAT) instead of radiators (55 °C) |
| `[hot_water]` `monthly_m3` | Inline monthly water consumption instead of the shared profile |
| `[hot_water]` `standby_loss_kwh_per_day` | Tank standby loss (`Bereitschaftswärmeaufwand`) |
| `[solar_thermal]` `dhw_fraction_monthly` | Monthly share of DHW heat covered by solar instead of the heat pump |
| `[ground_truth]` | Measured data to validate against |

G-Weg uses all of them: a ROTEX HPSU compact 508 H/C with a 500 l solar store on floor heating, so its curve, its COP table, its tank loss and its solar coverage are all house-specific.

### Weather

Set the calendar year in `config/config.toml`. **Location** (latitude/longitude) comes from the active house config — each `house_config_*.toml` has a `[location]` section:

```toml
# config/house_config_lukra.toml
[location]
label = "Gifhorn, Niedersachsen"
latitude = 52.489
longitude = 10.546
```

```toml
# config/config.toml
[weather]
year = 2022          # Open-Meteo ERA5 hourly temps for this year
# latitude/longitude here are fallback only (when house config has no [location])
```

Use `year = 0` to run the full-year simulation on the PVGIS Typical Meteorological Year (stitched months from 2005–2023) instead of a single calendar year. On first use of a new year, hourly data is downloaded from Open-Meteo and cached in `source_data/weather_{lat}_{lon}_{year}.csv` — one cache file per location.

The **worst-case** plots (`sim_worst_case.png`, `house_worst_case.png`) stitch a synthetic year from the coldest calendar month in each year of `[weather.worst_case]` (default 2005–2023). Each candidate month is scored by:

1. **Heating degree hours** (duration × severity, base 15 °C)
2. **Longest cold spell** below 0 °C (tie-break)
3. **Minimum temperature** (tie-break)

The full hourly dataset (~8760 h) is run through the simulation with buffer inertia.

Weather caches (`source_data/weather_*.csv`, `worst_case_year_*.csv`) are **gitignored** and fetched on demand. The PVGIS TMY file and `water_monthly_default.json` stay in git as fallbacks.

First-time local setup (respects `HOUSE_CONFIG` for location):

```bash
HOUSE_CONFIG=house_config_lukra.toml .venv/bin/python weather.py fetch_history
HOUSE_CONFIG=house_config_lukra.toml .venv/bin/python run_simulation.py full_year
```

(`fetch_history` downloads 2005–2023 and clears any stale worst-case cache.)

Each heated level auto-gets a **circulation proxy** when `[building]` footprint is set: `net floor = footprint × (1 − wall_area_fraction) − sum(room areas)`. `wall_area_fraction` (default 0.12) is the wall/partition share. Covers Flur/Verkehrsfläche without listing every zone. No exterior walls, no radiators; floor/ceiling + infiltration losses only.

The heating curve (`[heating_curve]` in `config/config.toml`) sets flow temperature from a damped outdoor temp (default 24 h lag). `flow_at_design_c` is the design-point Vorlauf (NAT) and is also used by `room_check.py`. Plot: `outputs/<house>/sim_yearly_temps.png` (includes the curve).

Datasheets and weather data live in `source_data/`.

## Website (GitHub Pages)

Static dashboard **“Opels houses”** with a house switcher (Rehgräble, Lukra, G-Weg), per-house plots and stats, electricity-price slider, and a shared heat-pump sizing comparison chart. Houses with a `[ground_truth]` section additionally show their measured-vs-simulated chart.

### GitHub setup (one-time)

Repo **Settings → Pages**:

| Setting | Value |
|---------|-------|
| Source | Deploy from a branch |
| Branch | **`gh-pages`** |
| Folder | **`/ (root)`** |

The `gh-pages` branch is created automatically by the deploy workflow (or by `deploy_docs.sh`). `main` stays source code only.

### Deploy

**Automatic (recommended):** push to `main` — the [deploy workflow](.github/workflows/deploy-pages.yml) fetches weather history for **each** `house_config_*.toml` location, runs `build_docs.py` (all houses + sizing chart), and updates `gh-pages`.

**Manual:**

```bash
./deploy_docs.sh
```

### Local preview

```bash
.venv/bin/python build_docs.py
cd docs && python3 -m http.server 8000
# → http://localhost:8000
# Switch houses in the UI, or deep-link: ?house=lukra
```

Site assets after build:

| Path | Content |
|------|---------|
| `docs/stats.json` | Multi-house stats (`houses.rehgraeble`, `houses.lukra`, `houses.g_weg`) |
| `docs/assets/<slug>/` | Per-house simulation plots (plus `ground_truth_check.png` where available) |
| `docs/assets/hp_sizing_comparison.png` | Cross-house sizing chart |

Live site: **https://superdupercharged.github.io/home-heat-pump-simulator/**
