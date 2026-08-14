#!/usr/bin/env python3
"""
ws3901_gui.py -- a dark-themed NiceGUI viewer for the weather database written
by ws3901_db.py (Ecowitt WS3901 / WS90).

Design
------
Every user action (load latest values, draw a plot, delete data, refresh the
unit/metric lists) is handed to a short-lived *worker thread*. Workers never
touch the UI: they open their own database connection, do the query, and push a
result dict onto a thread-safe queue. A NiceGUI ``ui.timer`` drains that queue
every 100 ms on the event loop and updates the widgets. This keeps all database
I/O off the UI thread while funnelling every update through one safe path.

Back-ends: SQLite (default) or MySQL -- same flags as ws3901_db.py. The default
SQLite file is the one the logger uses:

    ~/.config/ecowitt_ws3901_weather_station/ws3901.db

Timestamps are stored in UTC and displayed in local time.

Examples
--------
    # open the default database and pop up a browser window
    python3 ws3901_gui.py

    # headless on a server: serve on all interfaces, no browser
    python3 ws3901_gui.py --no-browser --host 0.0.0.0 --port 8080

    # point at a MySQL database
    python3 ws3901_gui.py --mysql-host 10.0.0.9 --mysql-user weather \
        --mysql-database weather
"""

import argparse
import os
import queue
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from getpass import getpass

import plotly.graph_objects as go
from nicegui import app, ui

from p3lib.boot_manager import BootManager
from p3lib.uio import UIO

# ---------------------------------------------------------------------------
# Configuration (populated by main() before the server starts)
# ---------------------------------------------------------------------------
DEFAULT_DB = os.path.join(os.path.expanduser("~"), ".config",
                          "ecowitt_ws3901_weather_station", "ws3901.db")


@dataclass
class DbConfig:
    kind: str = "sqlite"                 # 'sqlite' | 'mysql'
    path: str = DEFAULT_DB
    host: str = None
    port: int = 3306
    user: str = None
    password: str = None
    database: str = None

    def describe(self):
        if self.kind == "sqlite":
            return f"SQLite: {self.path}"
        return f"MySQL: {self.database} @ {self.host}:{self.port}"


CONFIG = DbConfig()

# How metrics are grouped into ready-made "plots of interest". Only groups whose
# metrics actually exist in the database are offered.
GROUPS = [
    ("Temperature",    ["outdoor_temperature", "indoor_temperature", "dew_point",
                        "wind_chill", "heat_index", "feels_like"]),
    ("Humidity",       ["outdoor_humidity", "indoor_humidity"]),
    ("Wind speed",     ["wind_speed", "gust_speed", "max_daily_wind"]),
    ("Wind direction", ["wind_direction", "wind_direction_10min"]),
    ("Pressure",       ["pressure_abs", "pressure_rel"]),
    ("Rainfall",       ["rain_rate", "rain_event", "rain_hour", "rain_day",
                        "rain_week", "rain_month", "rain_year",
                        "piezo_rain_rate", "piezo_rain_event", "piezo_rain_hour",
                        "piezo_rain_day", "piezo_rain_week", "piezo_rain_month",
                        "piezo_rain_year"]),
    ("Solar & UV",     ["solar_radiation", "uv_index"]),
    ("Battery",        ["ws90_battery", "ws90_voltage"]),
]

DURATIONS = {
    "1 hour":  timedelta(hours=1),
    "6 hours": timedelta(hours=6),
    "1 day":   timedelta(days=1),
    "1 week":  timedelta(weeks=1),
    "1 month": timedelta(days=30),
    "1 year":  timedelta(days=365),
    "Custom":  None,
}

MAX_POINTS = 2000            # plotted points before we bucket-average
SINGLE = "Single parameter"  # sentinel plot-preset value
UNKNOWN = "(unknown)"        # label for rows whose ip column is NULL


# ---------------------------------------------------------------------------
# Database access. Each call opens and closes its own connection so that any
# worker thread can call these safely.
# ---------------------------------------------------------------------------
def _import_mysql():
    try:
        import pymysql
        return "pymysql", pymysql
    except ImportError:
        pass
    try:
        import mysql.connector as connector
        return "mysql.connector", connector
    except ImportError:
        pass
    return None, None


def _connect():
    if CONFIG.kind == "sqlite":
        import sqlite3
        return sqlite3.connect(CONFIG.path), "?"
    name, driver = _import_mysql()
    if driver is None:
        raise RuntimeError("MySQL support needs a driver: pip install PyMySQL")
    kwargs = dict(host=CONFIG.host, port=CONFIG.port, user=CONFIG.user,
                  password=CONFIG.password, database=CONFIG.database)
    if name == "pymysql":
        kwargs["charset"] = "utf8mb4"
    conn = driver.connect(**kwargs)
    cur = conn.cursor()
    cur.execute("SET time_zone = '+00:00'")   # so UNIX_TIMESTAMP() means UTC
    return conn, "%s"


def _ip_clause(ip):
    """Return (sql_fragment, params) selecting one unit (ip may be None)."""
    if ip is None:
        return "ip IS NULL", ()
    return "ip = ?", (ip,)


def _q(conn, ph, sql, params=()):
    if ph != "?":
        sql = sql.replace("?", ph)
    cur = conn.cursor()
    cur.execute(sql, params)
    return cur.fetchall()


def _fmt_utc(dt):
    """Format a UTC datetime for a ts comparison in the current back-end."""
    if CONFIG.kind == "sqlite":
        return dt.strftime("%Y-%m-%d %H:%M:%S.%f")
    return dt.replace(tzinfo=None)


def _parse_ts(value):
    """Normalise a stored ts (str for SQLite, datetime for MySQL) to UTC-aware."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc)
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            continue
    return None


def list_units():
    conn, ph = _connect()
    try:
        rows = _q(conn, ph,
                  "SELECT ip, COUNT(*) FROM readings GROUP BY ip ORDER BY ip")
    finally:
        conn.close()
    return [(r[0], r[1]) for r in rows]


def list_metrics(ip):
    """All numeric metrics for a unit: list of (metric, label, unit)."""
    clause, params = _ip_clause(ip)
    conn, ph = _connect()
    try:
        rows = _q(conn, ph,
                  f"SELECT metric, MAX(label), MAX(unit) FROM readings "
                  f"WHERE {clause} AND value_num IS NOT NULL "
                  f"GROUP BY metric ORDER BY MAX(label)", params)
    finally:
        conn.close()
    return [(r[0], r[1] or r[0], r[2] or "") for r in rows]


def latest(ip):
    """(utc_dt|None, [(metric,label,value_num,value_text,unit)]) for a unit."""
    clause, params = _ip_clause(ip)
    conn, ph = _connect()
    try:
        row = _q(conn, ph,
                 f"SELECT MAX(ts) FROM readings WHERE {clause}", params)
        maxts = row[0][0] if row else None
        if maxts is None:
            return None, []
        rows = _q(conn, ph,
                  f"SELECT metric, label, value_num, value_text, unit "
                  f"FROM readings WHERE {clause} AND ts = ? ORDER BY id",
                  params + (maxts,))
    finally:
        conn.close()
    return _parse_ts(maxts), rows


def series(ip, metric, start, end, max_points=MAX_POINTS):
    """Return [(utc_dt, value)] for one metric in [start, end), bucket-averaged
    down to about max_points if the raw range is larger."""
    clause, ipp = _ip_clause(ip)
    s, e = _fmt_utc(start), _fmt_utc(end)
    conn, ph = _connect()
    try:
        cnt = _q(conn, ph,
                 f"SELECT COUNT(*) FROM readings WHERE {clause} AND metric = ? "
                 f"AND ts >= ? AND ts < ? AND value_num IS NOT NULL",
                 ipp + (metric, s, e))[0][0]
        if cnt == 0:
            return []
        if cnt <= max_points:
            rows = _q(conn, ph,
                      f"SELECT ts, value_num FROM readings WHERE {clause} "
                      f"AND metric = ? AND ts >= ? AND ts < ? "
                      f"AND value_num IS NOT NULL ORDER BY ts",
                      ipp + (metric, s, e))
            return [(_parse_ts(r[0]), r[1]) for r in rows]

        bucket = max((end - start).total_seconds() / max_points, 1.0)
        if CONFIG.kind == "sqlite":
            rows = _q(conn, ph,
                      f"SELECT AVG(julianday(ts)) jd, AVG(value_num) v "
                      f"FROM readings WHERE {clause} AND metric = ? "
                      f"AND ts >= ? AND ts < ? AND value_num IS NOT NULL "
                      f"GROUP BY CAST((julianday(ts)-julianday(?))*86400/? "
                      f"AS INTEGER) ORDER BY jd",
                      ipp + (metric, s, e, s, bucket))
            out = []
            for jd, v in rows:
                secs = (jd - 2440587.5) * 86400.0
                out.append((datetime.fromtimestamp(secs, tz=timezone.utc), v))
            return out
        else:
            rows = _q(conn, ph,
                      f"SELECT FROM_UNIXTIME(FLOOR(AVG(UNIX_TIMESTAMP(ts)))) bt, "
                      f"AVG(value_num) v FROM readings WHERE {clause} "
                      f"AND metric = ? AND ts >= ? AND ts < ? "
                      f"AND value_num IS NOT NULL "
                      f"GROUP BY FLOOR(UNIX_TIMESTAMP(ts)/?) ORDER BY bt",
                      ipp + (metric, s, e, bucket))
            return [(_parse_ts(r[0]), r[1]) for r in rows]
    finally:
        conn.close()


def delete_all():
    conn, ph = _connect()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM readings")
        try:
            cur.execute("DELETE FROM raw_readings")
        except Exception:
            pass                       # table may not exist
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def compute_range(duration_label, custom_start, custom_end):
    """Return (start_utc, end_utc) for a duration preset or a custom date pair."""
    now = datetime.now(timezone.utc)
    if duration_label != "Custom":
        return now - DURATIONS[duration_label], now
    start = _local_date_to_utc(custom_start, end=False) if custom_start \
        else now - timedelta(days=1)
    end = _local_date_to_utc(custom_end, end=True) if custom_end else now
    if end <= start:
        end = start + timedelta(days=1)
    return start, end


def _local_date_to_utc(datestr, end):
    d = datetime.strptime(datestr, "%Y-%m-%d")
    t = dtime(23, 59, 59) if end else dtime(0, 0, 0)
    local = datetime.combine(d.date(), t).astimezone()   # naive -> local tz
    return local.astimezone(timezone.utc)


def to_local_naive(dt_utc):
    """UTC-aware -> naive local datetime (for Plotly x-axis)."""
    return dt_utc.astimezone().replace(tzinfo=None)


def local_tz_name():
    return datetime.now().astimezone().tzname() or "local"


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------
@ui.page("/")
def index():
    ui.dark_mode().enable()

    q: "queue.Queue[dict]" = queue.Queue()
    state = {
        "unit": None,             # selected ip (may be None == unknown)
        "metrics": [],            # [(metric,label,unit)] for the unit
        "busy": 0,
        "loading": False,         # True while we set widgets programmatically
    }

    def launch(fn, *a):
        """Run fn(*a) in a worker thread; results arrive via the queue."""
        state["busy"] += 1
        busy.set_visibility(True)

        def wrap():
            try:
                fn(*a)
            except Exception as exc:                       # noqa: BLE001
                q.put({"type": "error", "error": str(exc)})
            finally:
                q.put({"type": "_done"})
        threading.Thread(target=wrap, daemon=True).start()

    # ---- worker bodies (run off-thread; only ever touch the queue) --------
    def work_meta(select_ip="__keep__"):
        units = list_units()
        ip = state["unit"] if select_ip == "__keep__" else select_ip
        ips = [u[0] for u in units]
        if ip not in ips:
            ip = ips[0] if ips else None
        metrics = list_metrics(ip) if units else []
        q.put({"type": "meta", "units": units, "ip": ip, "metrics": metrics})

    def work_latest(ip):
        ts, rows = latest(ip)
        q.put({"type": "latest", "ts": ts, "rows": rows})

    def work_plot(ip, preset, param, dur, cstart, cend):
        start, end = compute_range(dur, cstart, cend)
        label_by = {m: (lbl, unit) for m, lbl, unit in state["metrics"]}
        if preset == SINGLE:
            metrics = [param] if param else []
            title = label_by.get(param, (param, ""))[0] if param else "No parameter"
        else:
            group = dict(GROUPS)[preset]
            metrics = [m for m, _, _ in state["metrics"] if m in group]
            title = preset
        traces = []
        units = set()
        for m in metrics:
            data = series(ip, m, start, end)
            lbl, unit = label_by.get(m, (m, ""))
            units.add(unit)
            traces.append({
                "name": f"{lbl} ({unit})" if unit else lbl,
                "x": [to_local_naive(t) for t, _ in data],
                "y": [v for _, v in data],
                "points": len(data),
            })
        yunit = units.pop() if len(units) == 1 else "mixed"
        q.put({"type": "plot", "title": title, "traces": traces,
               "yunit": yunit, "start": start, "end": end})

    def work_delete():
        delete_all()
        q.put({"type": "deleted"})

    # ---- queue -> UI dispatch --------------------------------------------
    def on_meta(msg):
        units = msg["units"]
        state["unit"] = msg["ip"]
        state["metrics"] = msg["metrics"]
        state["loading"] = True          # suppress cascade from set_options

        opts = {}
        for ip, cnt in units:
            key = ip if ip is not None else UNKNOWN
            opts[key] = f"{key}  ({cnt} rows)"
        unit_select.set_options(opts or {UNKNOWN: "no data"},
                                value=(state["unit"] if state["unit"] is not None
                                       else (UNKNOWN if units else None)))
        unit_select.set_visibility(len(units) > 1)
        ip_badge.set_text(f"Unit: {state['unit'] if state['unit'] else UNKNOWN}")

        # parameter dropdown (human-readable names)
        pmap = {m: (f"{lbl} ({unit})" if unit else lbl)
                for m, lbl, unit in state["metrics"]}
        param_select.set_options(pmap, value=(next(iter(pmap), None)))

        # plot presets: Single + groups that have >=1 available metric
        avail = {m for m, _, _ in state["metrics"]}
        preset_opts = [SINGLE] + [name for name, keys in GROUPS
                                  if avail.intersection(keys)]
        cur = preset_select.value if preset_select.value in preset_opts else \
            (preset_opts[1] if len(preset_opts) > 1 else SINGLE)
        preset_select.set_options(preset_opts, value=cur)
        _sync_param_enabled()

        state["loading"] = False
        refresh_latest()
        refresh_plot()

    def on_latest(msg):
        ts, rows = msg["ts"], msg["rows"]
        if ts is None:
            latest_time.set_text("No data for this unit yet.")
            latest_table.rows = []
        else:
            local = ts.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            latest_time.set_text(f"Latest reading: {local}  ({local_tz_name()})")
            latest_table.rows = [
                {"param": (lbl or m), "value": txt or (
                    "" if num is None else str(num))}
                for m, lbl, num, txt, unit in rows]
        latest_table.update()

    def on_plot(msg):
        fig = go.Figure()
        for tr in msg["traces"]:
            fig.add_trace(go.Scatter(x=tr["x"], y=tr["y"], mode="lines",
                                     name=tr["name"], connectgaps=False))
        total = sum(tr["points"] for tr in msg["traces"])
        s = msg["start"].astimezone().strftime("%d %b %H:%M")
        e = msg["end"].astimezone().strftime("%d %b %H:%M")
        fig.update_layout(
            template="plotly_dark",
            title=f"{msg['title']}   ({s} \u2192 {e}, {local_tz_name()})",
            margin=dict(l=55, r=20, t=50, b=40),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            legend=dict(orientation="h", y=-0.2),
            xaxis_title=None,
            yaxis_title=msg["yunit"] or None,
            uirevision="keep",
        )
        if total == 0:
            fig.add_annotation(text="No data in this range",
                               showarrow=False, font=dict(size=18))
        plot.update_figure(fig)

    def handle(msg):
        t = msg["type"]
        if t == "_done":
            state["busy"] = max(0, state["busy"] - 1)
            if state["busy"] == 0:
                busy.set_visibility(False)
            return
        if t == "error":
            ui.notify(msg["error"], type="negative", multi_line=True)
        elif t == "meta":
            on_meta(msg)
        elif t == "latest":
            on_latest(msg)
        elif t == "plot":
            on_plot(msg)
        elif t == "deleted":
            ui.notify("All readings deleted.", type="warning")
            launch(work_meta)

    def drain():
        try:
            while True:
                handle(q.get_nowait())
        except queue.Empty:
            pass

    # ---- actions ----------------------------------------------------------
    def current_unit_ip():
        v = unit_select.value
        return None if (v == UNKNOWN or v is None) else v

    def refresh_latest():
        launch(work_latest, current_unit_ip())

    def refresh_plot():
        launch(work_plot, current_unit_ip(), preset_select.value,
               param_select.value, duration_select.value,
               custom_start.value, custom_end.value)

    def on_unit_change():
        if state["loading"]:
            return
        state["unit"] = current_unit_ip()
        ip_badge.set_text(f"Unit: {unit_select.value or UNKNOWN}")
        launch(work_meta, current_unit_ip())

    def _sync_param_enabled():
        single = preset_select.value == SINGLE
        param_select.set_visibility(single)

    def on_preset_change():
        if state["loading"]:
            return
        _sync_param_enabled()
        refresh_plot()

    def on_param_change():
        if state["loading"]:
            return
        refresh_plot()

    def on_duration_change():
        if state["loading"]:
            return
        custom = duration_select.value == "Custom"
        custom_start.set_visibility(custom)
        custom_end.set_visibility(custom)
        refresh_plot()

    def confirm_delete():
        with ui.dialog() as dlg, ui.card():
            ui.label("Delete ALL readings?").classes("text-lg font-bold")
            ui.label("This permanently removes every row from the readings "
                     "table (all units) in:")
            ui.label(CONFIG.describe()).classes("text-sm text-amber-400")
            ui.label("The logger can keep writing afterwards. This cannot be "
                     "undone.")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=dlg.close).props("flat")
                def go_delete():
                    dlg.close()
                    launch(work_delete)
                ui.button("Delete everything", on_click=go_delete)\
                    .props("color=negative")
        dlg.open()

    def confirm_quit():
        with ui.dialog() as dlg, ui.card():
            ui.label("Quit the application?").classes("text-lg font-bold")
            ui.label("This shuts down the server for everyone connected.")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=dlg.close).props("flat")
                def go_quit():
                    dlg.close()
                    ui.notify("Shutting down\u2026")
                    ui.timer(0.4, app.shutdown, once=True)
                ui.button("Quit", on_click=go_quit).props("color=negative")
        dlg.open()

    # ---- layout -----------------------------------------------------------
    with ui.header().classes("items-center justify-between q-px-md"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("cloud").classes("text-2xl")
            ui.label("WS3901 Weather Viewer").classes("text-xl font-bold")
            ip_badge = ui.badge("Unit: \u2014").props("color=primary").classes(
                "text-sm q-px-sm")
        with ui.row().classes("items-center gap-2"):
            busy = ui.spinner(size="sm")
            busy.set_visibility(False)
            ui.button(icon="refresh", on_click=lambda: (refresh_latest(),
                      refresh_plot())).props("flat round").tooltip("Refresh")
            ui.button(icon="delete_forever", on_click=confirm_delete)\
                .props("flat round color=negative").tooltip("Delete all data")
            ui.button(icon="power_settings_new", on_click=confirm_quit)\
                .props("flat round color=negative").tooltip("Quit app")

    # Control panel
    with ui.card().classes("w-full"):
        ui.label("Control panel").classes("text-sm text-grey-5 uppercase")
        with ui.row().classes("items-end gap-4 w-full"):
            unit_select = ui.select({}, label="Unit",
                                    on_change=on_unit_change)\
                .props("dense outlined").classes("min-w-[180px]")
            unit_select.set_visibility(False)
            preset_select = ui.select([SINGLE], value=SINGLE, label="Plot",
                                      on_change=on_preset_change)\
                .props("dense outlined").classes("min-w-[170px]")
            param_select = ui.select({}, label="Parameter",
                                     on_change=on_param_change)\
                .props("dense outlined").classes("min-w-[220px]")
            duration_select = ui.select(list(DURATIONS), value="1 day",
                                        label="Duration",
                                        on_change=on_duration_change)\
                .props("dense outlined").classes("min-w-[130px]")
            custom_start = ui.date(on_change=on_param_change)\
                .props("label=From").classes("min-w-[130px]")
            custom_end = ui.date(on_change=on_param_change)\
                .props("label=To").classes("min-w-[130px]")
            custom_start.set_visibility(False)
            custom_end.set_visibility(False)

    # Content: latest values (left) + plot (right)
    with ui.row().classes("w-full gap-4 no-wrap items-stretch"):
        with ui.card().classes("min-w-[320px]"):
            ui.label("Latest values").classes("text-sm text-grey-5 uppercase")
            latest_time = ui.label("\u2014").classes("text-xs text-grey-5")
            latest_table = ui.table(
                columns=[
                    {"name": "param", "label": "Parameter", "field": "param",
                     "align": "left"},
                    {"name": "value", "label": "Value", "field": "value",
                     "align": "right"},
                ],
                rows=[], row_key="param").props("dense flat").classes(
                "w-full").style("max-height: 70vh")
        with ui.card().classes("flex-grow"):
            ui.label("Plot").classes("text-sm text-grey-5 uppercase")
            plot = ui.plotly(go.Figure(layout=dict(
                template="plotly_dark", paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="rgba(0,0,0,0)",
                margin=dict(l=55, r=20, t=40, b=40)))).classes(
                "w-full").style("height: 72vh")

    # queue pump + initial load + periodic latest refresh
    ui.timer(0.1, drain)
    launch(work_meta)
    ui.timer(15.0, refresh_latest)


# ---------------------------------------------------------------------------
# CLI / startup
# ---------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(
        description="Dark-themed NiceGUI viewer for the ws3901_db database.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Examples", 1)[-1] if "Examples" in __doc__ else "",
    )
    srv = p.add_argument_group("server")
    srv.add_argument("--host", default="0.0.0.0",
                     help="interface to bind (default: 0.0.0.0; use 127.0.0.1 "
                          "to hide server)")
    srv.add_argument("--port", type=int, default=8105,
                     help="port to serve on (default: 8105)")
    srv.add_argument("--no-browser", action="store_true",
                     help="do not open a browser window (for headless servers)")

    sq = p.add_argument_group("SQLite (default back-end)")
    sq.add_argument("--db", default=DEFAULT_DB, metavar="PATH",
                    help="SQLite database file (default: the logger's file "
                         "under ~/.config/ecowitt_ws3901_weather_station/)")

    my = p.add_argument_group("MySQL (used when --mysql-host is given)")
    my.add_argument("--mysql-host", metavar="HOST",
                    help="MySQL host; supplying it selects MySQL")
    my.add_argument("--mysql-port", type=int, default=3306)
    my.add_argument("--mysql-user", metavar="USER")
    my.add_argument("--mysql-password", metavar="PASS",
                    help="MySQL password (else $WS3901_MYSQL_PASSWORD or prompt)")
    my.add_argument("--mysql-database", default="ws3901", metavar="NAME")
    # Add args for auto boot cmd
    BootManager.AddCmdArgs(p)
    return p


def configure(args):
    if args.mysql_host:
        if not args.mysql_user:
            sys.exit("MySQL selected (--mysql-host) but no --mysql-user given.")
        password = args.mysql_password or os.environ.get("WS3901_MYSQL_PASSWORD")
        if password is None:
            password = getpass(f"MySQL password for "
                            f"{args.mysql_user}@{args.mysql_host}: ") \
                if sys.stdin.isatty() else ""
        CONFIG.kind = "mysql"
        CONFIG.host = args.mysql_host
        CONFIG.port = args.mysql_port
        CONFIG.user = args.mysql_user
        CONFIG.password = password
        CONFIG.database = args.mysql_database
    else:
        CONFIG.kind = "sqlite"
        CONFIG.path = os.path.abspath(args.db)
        parent = os.path.dirname(CONFIG.path)
        if parent:
            os.makedirs(parent, exist_ok=True)


def main():
    args = build_parser().parse_args()
    uio = UIO()
    handled = BootManager.HandleOptions(uio, args, False)
    if handled:
        return

    configure(args)
    print(f"Reading from {CONFIG.describe()}")
    ui.run(host=args.host, port=args.port, show=not args.no_browser,
        dark=True, reload=False, title="WS3901 Weather Viewer")


if __name__ in {"__main__", "__mp_main__"}:
    main()
