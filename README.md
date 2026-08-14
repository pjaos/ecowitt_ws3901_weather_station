# ecowitt_ws3901_weather_station

Log live data from an **Ecowitt WS3901** display (WS3900 console) fitted with a
**WS90** 7‑in‑1 sensor array to a local database, and browse it in a
dark‑themed web GUI. Everything runs on your LAN — no cloud account, no
third‑party service, and the console is read over its unauthenticated local
HTTP endpoint (`http://<ip>/get_livedata_info`).

The project provides two commands:

- **`ws3901_db`** — a headless logger that polls the console and writes readings
  to SQLite (default) or MySQL. Runs continuously, and can install itself as a
  systemd service so it starts at boot.
- **`ws3901_gui`** — a [NiceGUI](https://nicegui.io) app for viewing the stored
  data: a live "latest values" panel, interactive time‑series plots, selectable
  duration and parameters, plus data‑management controls.

---

## Features

- Reads the WS90 array (temperature, humidity, wind, rain, solar/UV, pressure),
  the console's built‑in indoor sensor, and battery/status — plus any extra
  channels the console exposes. Unknown fields are stored, never dropped.
- Two storage back‑ends: **SQLite** (zero setup) or **MySQL** (multi‑host).
- Readings are tagged with the console **IP**, so several units can share one
  database.
- Timestamps stored in **UTC**, displayed in **local time**.
- Web GUI with a dark theme, live latest‑values table, grouped or single‑
  parameter plots, duration presets (1h / 6h / day / week / month / year /
  custom), large ranges automatically down‑sampled for responsiveness, and
  guarded "delete all" and "quit" actions.
- Optional **auto‑start at boot** via systemd (through `p3lib`).

---

## Requirements

- Python **3.10.12+** (with `venv` and `pip`, which are standard).
- An Ecowitt WS3901 / WS3900 console with a WS90 array, reachable on your LAN.
- [Poetry](https://python-poetry.org/) to build the wheel. The build script
  also runs `pyflakes3` (lint) and `pytest` before building, so those need to be
  available when you build.

The application's own dependencies (`nicegui`, `plotly`, `p3lib`, `pymysql`,
`pillow`, `psutil`, `rich`) are installed automatically into a private virtual
environment by the installer described below — you don't install them by hand.

The console must have its **local HTTP API** available on the network. If you
can open `http://<console-ip>/get_livedata_info` in a browser and see JSON, you
are ready.

---

## Installation

There are two ways to get the tools running: install the built commands with the
bundled `install.py` (recommended for normal use), or run from source with
Poetry (for development).

### Option A — Install with the bundled installer (recommended)

`install.py` builds nothing itself; it takes a **wheel** and installs it into an
isolated virtual environment, then creates the `ws3901_db` and `ws3901_gui`
commands (and a GUI launcher icon) for you.

```bash
# 1. Build the wheel with the build script (from the repo root).
./build.sh

# 2. Install it. "install" is the default command, so it can be omitted.
python3 install.py install linux/ecowitt_ws3901_weather_station-*.whl
```

`./build.sh` runs the code checks (`check_code.sh`, i.e. `pyflakes3`) and the
tests (`run_tests.sh`, i.e. `pytest`) first, and stops if either fails, then
builds the wheel with Poetry into the **`linux/`** directory. (If the scripts
aren't executable yet, run `chmod +x *.sh`, or invoke them as `bash build.sh`.)

What this does and where things go:

- Installs **per‑user by default** into
  `~/.ecowitt_ws3901_weather_station/<version>/` (each version in its own venv),
  and places the command launchers in **`~/.local/bin`** on Linux/macOS.
  Make sure that directory is on your `PATH`:
  ```bash
  echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc && source ~/.bashrc
  ```
- On **Windows**, launchers are written to
  `%LOCALAPPDATA%\Programs\ecowitt_ws3901_weather_station\bin` and that folder is
  added to your PATH automatically (you may be prompted to reboot).
- A **GUI launcher icon** is created automatically — a GNOME application entry on
  Linux, and a desktop icon on Windows and macOS — so `ws3901_gui` can be started
  from your desktop as well as the terminal.
- For a **system‑wide** install (launchers in `/usr/local/bin`), add
  `--mode system` and run with `sudo`.
- The version is auto‑detected from the wheel filename; pass `--version` to
  override, or `--base PATH` to install somewhere other than the default base.

Managing installs:

```bash
python3 install.py status              # list installed versions (current marked *)
python3 install.py switch --latest     # or: python3 install.py switch <version>
python3 install.py uninstall --all     # remove everything (or: --version <v>)
```

Once installed, both commands are on your PATH:

```bash
ws3901_db 192.168.1.50
ws3901_gui
```

### Option B — Run from source (development)

```bash
git clone <your-repo-url> ecowitt_ws3901_weather_station
cd ecowitt_ws3901_weather_station
poetry install
```

Then run the tools through Poetry (the logger has a console script; start the
GUI as a module):

```bash
poetry run ws3901_db 192.168.1.50
poetry run python -m ecowitt_ws3901_weather_station.ws3901_gui
```

> The rest of this README shows the installed commands (`ws3901_db …`,
> `ws3901_gui …`). If you're running from source, prefix them with
> `poetry run` as above.

---

## Finding your console's IP address

Check your router's DHCP client list, or the Ecowitt/WSView app under the
device's network settings. A quick sanity check from the command line:

```bash
curl http://192.168.1.50/get_livedata_info
```

If that returns JSON, use that IP with the tools below.

---

## Logging data — `ws3901_db`

By default the logger polls every **30 seconds** and writes to a SQLite file
under your config directory, creating the folder on first run:

```
~/.config/ecowitt_ws3901_weather_station/ws3901.db
```

Basic usage (replace the IP with your console's):

```bash
ws3901_db 192.168.1.50
```

Common variations:

```bash
# poll every 60 s and keep the full raw JSON alongside decoded rows
ws3901_db 192.168.1.50 --interval 60 --store-raw

# take a single reading and exit
ws3901_db 192.168.1.50 --once

# write to a specific SQLite file
ws3901_db 192.168.1.50 --db /var/lib/ws3901/weather.db

# print the most recent stored reading (no network access) and exit
ws3901_db --latest

# re-import a previously captured JSON dump (offline / testing)
ws3901_db --from-file dump.json
```

Useful options (`ws3901_db --help` lists them all):

| Option | Purpose |
| --- | --- |
| `IP` (positional) | Console IP address to poll. |
| `--interval, -i N` | Seconds between readings (default: 30). |
| `--once` | One reading, then exit. |
| `--from-file PATH` | Read a saved `get_livedata_info` JSON instead of the network. |
| `--db PATH` | SQLite file to write (default: the config‑dir file above). |
| `--store-raw` | Also keep the raw JSON in a `raw_readings` table. |
| `--latest` | Print the latest stored reading and exit. |
| `--quiet` | Suppress the per‑poll confirmation line. |
| `--mysql-host / --mysql-user / …` | Use MySQL instead of SQLite (see below). |

The logger keeps running until you stop it with `Ctrl‑C`, and it survives
transient network hiccups (a failed poll is logged and retried on the next
interval).

### MySQL back‑end

Supplying `--mysql-host` switches from SQLite to MySQL. The database and tables
are created automatically if they don't exist.

```bash
ws3901_db 192.168.1.50 \
    --mysql-host 10.0.0.9 --mysql-user weather --mysql-database weather
```

The password is taken from `--mysql-password`, else the
`WS3901_MYSQL_PASSWORD` environment variable, else an interactive prompt — so it
need not appear in your shell history.

---

## Start the logger at boot (systemd)

The logger integrates with `p3lib`'s boot manager to register itself as a
systemd service that runs the *exact command you invoke it with*. Include your
normal arguments alongside the auto‑start flag:

```bash
# install + enable a service that logs from 192.168.1.50 at boot
sudo ws3901_db 192.168.1.50 --interval 60 --enable_auto_start

# check whether the service is installed / running
ws3901_db --check_auto_start

# stop and remove the service
sudo ws3901_db --disable_auto_start
```

`--restart_service` is also available. Run `ws3901_db --help` to see the exact
set of auto‑start options provided by `p3lib` on your system. (Installing a
system service generally requires `sudo`; the boot manager records the absolute
path of the command, so a per‑user install still works.)

---

## Viewing data — `ws3901_gui`

The GUI reads the same database the logger writes. Start it from the terminal
(or from the desktop launcher icon created at install time):

```bash
ws3901_gui
```

By default it binds to `0.0.0.0:8105` and opens a browser window. On a headless
server, disable the browser and it will simply serve the page:

```bash
ws3901_gui --no-browser
# then open http://<server-ip>:8105/ from another machine
```

Point it at a specific database or at MySQL with the same flags as the logger:

```bash
# a specific SQLite file
ws3901_gui --db /var/lib/ws3901/weather.db

# a MySQL database
ws3901_gui --mysql-host 10.0.0.9 --mysql-user weather --mysql-database weather
```

In the GUI you can:

- See the **latest value of every parameter** (auto‑refreshing), with the
  selected unit's **IP address** shown in the header.
- Plot any numeric parameter, or a **grouped preset** (Temperature, Wind,
  Rainfall, Pressure, Solar & UV, …).
- Choose the plot **duration** — 1h, 6h, day, week, month, year, or a custom
  date range.
- **Delete all readings** or **quit the app**, each behind a confirmation
  dialog.

Options: `--host`, `--port`, `--no-browser`, `--db`, and the `--mysql-*` family;
the same `p3lib` auto‑start flags are available here too.

---

## How the data is stored

Readings are kept in a single tidy table — one row per metric per poll — which
never needs migrating when the console exposes a new field:

```
readings(id, ts, ip, metric, label, value_num, value_text, unit)
```

- `ts` — reading time in UTC (microsecond precision).
- `ip` — the console the reading came from.
- `metric` — a stable, query‑friendly key (e.g. `outdoor_temperature`).
- `label` — a human‑readable name (e.g. `Outdoor temperature`).
- `value_num` / `unit` — the numeric value and its unit (`27.2`, `C`), parsed
  out of `value_text` (`"27.2 C"`); non‑numeric readings keep `value_text` with
  a `NULL` `value_num`.

With `--store-raw`, the full JSON payload for each poll is also kept in a
`raw_readings` table. Example query:

```sql
SELECT ts, value_num
FROM readings
WHERE metric = 'outdoor_temperature'
ORDER BY ts DESC
LIMIT 100;
```

Databases created by earlier versions (before the `ip` column) are migrated
automatically the next time the logger or GUI opens them.

---

## Running the tests

From a source checkout (Option B above):

```bash
poetry run pytest
# or, using the bundled convenience script:
./run_tests.sh          # runs: poetry run pytest -v
```

The suite is offline and self‑contained: it uses throwaway SQLite files under
pytest's `tmp_path` and needs no network or MySQL server. It covers the decoder
and storage layer, the GUI's read‑side query/helper functions (including the
plot down‑sampling and time‑range logic), argument parsing, and the `ip`‑column
migration.

---

## Build & development scripts

Three helper scripts live in the repo root:

| Script | What it does |
| --- | --- |
| `check_code.sh` | Lints the sources with `pyflakes3`. |
| `run_tests.sh` | Runs the test suite (`poetry run pytest -v`). |
| `build.sh` | Runs `check_code.sh` and `run_tests.sh`, stages `pyproject.toml` into the package assets, then builds the wheel with Poetry into `linux/`. Stops on the first failure. |

The normal workflow is simply `./build.sh`, which won't produce a wheel unless
the lint and tests pass.

---

## Project layout

```
ecowitt_ws3901_weather_station/
├── pyproject.toml
├── README.md
├── install.py                  # wheel installer (creates the two commands)
├── build.sh                    # lint + test + build the wheel (into linux/)
├── check_code.sh               # pyflakes3 lint
├── run_tests.sh                # poetry run pytest -v
├── src/
│   └── ecowitt_ws3901_weather_station/
│       ├── __init__.py
│       ├── ws3901_db.py         # the logger
│       └── ws3901_gui.py        # the NiceGUI viewer
└── tests/
    ├── conftest.py              # shared fixtures + sample data
    ├── test_ws3901_db.py
    └── test_ws3901_gui.py
```

---

## Troubleshooting

- **`ws3901_db: command not found`** — the launcher directory isn't on your
  `PATH`. On Linux/macOS add `~/.local/bin` (see Installation); on Windows,
  reopen your terminal (or reboot) after installing.
- **"Could not reach the console"** — confirm the IP and that
  `http://<ip>/get_livedata_info` returns JSON from the machine running the
  logger. The console and that machine must be on the same network.
- **GUI shows no data** — make sure the logger has written to the *same*
  database the GUI is reading. If you used a custom `--db` for one, use it for
  both.
- **Port 8105 already in use** — pass a different `--port` to the GUI.
- **Reinstalling / switching versions** — use `python3 install.py status` to see
  what's installed, `switch` to change the active version, and `uninstall` to
  remove one or all versions.

---

## Author

Paul Austen — <pjaos@gmail.com>

*(Add a `LICENSE` file to declare how others may use this project.)*

## Acknowledgements

Development of this project was assisted by [Claude](https://claude.ai) (Anthropic's AI assistant),
which contributed to code, code review, bug identification, test generation, and this documentation.
