#!/usr/bin/env python3
"""
Poll an Ecowitt WS3901 (WS3900 console + WS90 array) over the local LAN and log
every reading into a database.

Storage back-ends:
    * SQLite  (default)  -- a single local file, zero setup, stdlib only.
    * MySQL   (optional) -- used automatically when --mysql-host is supplied.
                            Needs a driver:  pip install PyMySQL
                            (mysql-connector-python also works).

The console is read exactly the way read_ws3901.py reads it: an unauthenticated
GET to  http://<ip>/get_livedata_info . This tool re-uses that fetch/decode
logic and adds a normalising layer (splitting "27.2 C" into value 27.2 + unit
"C") plus a small, portable schema.

By default the SQLite file lives under the user's config directory:

    ~/.config/ecowitt_ws3901_weather_station/ws3901.db   (created on first run)

Data is stored in "long"/tidy form -- one row per metric per poll, tagged with
the console IP so several units can share one database:

    readings(ts, ip, metric, label, value_num, value_text, unit)

That shape never needs migrating when the console exposes a new field (unknown
IDs are stored under an auto-generated key rather than being dropped), and it
makes time-series queries trivial, e.g.:

    SELECT ts, value_num FROM readings
    WHERE metric = 'outdoor_temperature'
    ORDER BY ts DESC LIMIT 100;

The tool runs continuously by default, storing a reading every --interval
seconds (30 by default), until you stop it with Ctrl-C. Use --once for a
single reading.

Examples:
    # keep logging into ./ws3901.db (SQLite) every 30s -- Ctrl-C to stop
    python3 ws3901_db.py 192.168.1.50

    # log every 60s into a custom SQLite file, keeping the raw JSON too
    python3 ws3901_db.py 192.168.1.50 --interval 60 --db weather.db --store-raw

    # take a single reading and exit
    python3 ws3901_db.py 192.168.1.50 --once

    # keep logging into MySQL every 30s
    python3 ws3901_db.py 192.168.1.50 \
        --mysql-host 10.0.0.9 --mysql-user weather --mysql-database weather
    # (password taken from --mysql-password, $WS3901_MYSQL_PASSWORD, or a prompt)

    # print the most recent stored reading, no network access
    python3 ws3901_db.py --latest --db weather.db

    # re-import a previously captured JSON dump (offline / testing)
    python3 ws3901_db.py --from-file dump.json --db weather.db
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from getpass import getpass

from p3lib.boot_manager import BootManager
from p3lib.uio import UIO

# ---------------------------------------------------------------------------
# Field-ID -> (db_key, human_label) maps. Mirrors read_ws3901.py; the db_key is
# a stable, query-friendly column value. Unknown IDs fall through to a generated
# key so no reading is ever silently lost.
# ---------------------------------------------------------------------------
COMMON_MAP = {
    "0x02": ("outdoor_temperature",      "Outdoor temperature"),
    "0x03": ("dew_point",                "Dew point"),
    "0x04": ("wind_chill",               "Wind chill"),
    "0x05": ("heat_index",               "Heat index"),
    "0x07": ("outdoor_humidity",         "Outdoor humidity"),
    "0x0A": ("wind_direction",           "Wind direction (deg)"),
    "0x0B": ("wind_speed",               "Wind speed"),
    "0x0C": ("gust_speed",               "Gust speed"),
    "0x15": ("solar_radiation",          "Solar radiation"),
    "0x17": ("uv_index",                 "UV index"),
    "0x19": ("max_daily_wind",           "Max daily wind"),
    "0x6D": ("wind_direction_10min",     "Wind direction 10-min avg (deg)"),
}

# Base rain keys/labels. For the piezoRain block these get a "piezo_" prefix.
RAIN_MAP = {
    "0x0D": ("rain_event", "Rain event"),
    "0x0E": ("rain_rate",  "Rain rate"),
    "0x10": ("rain_day",   "Rain day"),
    "0x11": ("rain_week",  "Rain week"),
    "0x12": ("rain_month", "Rain month"),
    "0x13": ("rain_year",  "Rain year"),
    "0x7C": ("rain_hour",  "Rain hour"),
    "srain_piezo": ("rain_state", "Rain state"),
}

_NUM_RE = re.compile(r"^\s*([-+]?\d+(?:\.\d+)?)\s*(.*)$")


def slug(s):
    """Turn arbitrary text into a safe, lowercase, snake_case key."""
    s = re.sub(r"[^A-Za-z0-9]+", "_", str(s).strip().lower())
    return s.strip("_") or "unknown"


def parse_value(text):
    """Split a display string like '27.2 C' or '50%' into (float|None, unit)."""
    m = _NUM_RE.match(str(text))
    if not m:
        return None, ""
    try:
        num = float(m.group(1))
    except ValueError:
        return None, ""
    return num, m.group(2).strip()


# ---------------------------------------------------------------------------
# Console access + decoding (adapted from read_ws3901.py)
# ---------------------------------------------------------------------------
def fetch_livedata(ip, timeout=10):
    """GET the live-data JSON from the console. Returns a dict."""
    url = f"http://{ip}/get_livedata_info"
    req = urllib.request.Request(url, headers={"User-Agent": "ws3901-db/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def decode_records(data):
    """
    Turn the console's grouped/ID-based JSON into a flat list of records:
        {metric, label, value_text, value_num, unit}
    """
    raw = []  # (key, label, value_text)

    # common_list: main outdoor sensor readings (from the WS90 array)
    for item in data.get("common_list", []):
        _id = item.get("id", "")
        if _id in COMMON_MAP:
            key, label = COMMON_MAP[_id]
        else:
            key, label = slug(f"common_{_id}"), f"common {_id}"
        text = f"{item.get('val', '')} {item.get('unit', '')}".strip()
        raw.append((key, label, text))

    # rain / piezoRain blocks (values here usually bake the unit into the string)
    for block in ("rain", "piezoRain"):
        piezo = block == "piezoRain"
        for item in data.get(block, []):
            _id = item.get("id", "")
            if _id in RAIN_MAP:
                bkey, blabel = RAIN_MAP[_id]
                if piezo:
                    key, label = "piezo_" + bkey, "Piezo " + blabel.lower()
                else:
                    key, label = bkey, blabel
            else:
                key, label = slug(f"{block}_{_id}"), f"{block} {_id}"
            raw.append((key, label, str(item.get("val", ""))))

    # wh25: the console's built-in indoor temp/humidity/pressure sensor
    for item in data.get("wh25", []):
        if "intemp" in item:
            raw.append(("indoor_temperature", "Indoor temperature",
                        f"{item['intemp']} {item.get('unit', '')}".strip()))
        if "inhumi" in item:
            raw.append(("indoor_humidity", "Indoor humidity", str(item["inhumi"])))
        if "abs" in item:
            raw.append(("pressure_abs", "Pressure (absolute)", str(item["abs"])))
        if "rel" in item:
            raw.append(("pressure_rel", "Pressure (relative)", str(item["rel"])))

    # wh90: the WS90 7-in-1 array's battery / status block
    for item in data.get("wh90", []):
        if "battery" in item:
            raw.append(("ws90_battery", "WS90 battery", str(item["battery"])))
        if "voltage" in item:
            raw.append(("ws90_voltage", "WS90 voltage", str(item["voltage"])))

    # Extra channel sensors (soil, extra temp/humidity, leak, etc.), if any
    for dkey in data:
        if dkey.startswith("ch_"):
            for item in data[dkey]:
                ch = item.get("channel", "?")
                name = item.get("name") or dkey
                val = item.get("temp") or item.get("humidity") or item.get("val") or ""
                raw.append((slug(f"{dkey}_ch{ch}"),
                            f"{dkey} ch{ch} ({name})".strip(), str(val)))

    records = []
    for key, label, text in raw:
        num, unit = parse_value(text)
        records.append({"metric": key, "label": label,
                        "value_text": text, "value_num": num, "unit": unit})
    return records


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
class Store:
    """A thin wrapper over a DB-API connection for SQLite or MySQL."""

    def __init__(self, conn, kind):
        self.conn = conn
        self.kind = kind                       # 'sqlite' | 'mysql'
        self.ph = "?" if kind == "sqlite" else "%s"

    # -- schema -----------------------------------------------------------
    def init_schema(self, store_raw=False):
        cur = self.conn.cursor()
        if self.kind == "sqlite":
            cur.execute("""
                CREATE TABLE IF NOT EXISTS readings (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts         TEXT    NOT NULL,
                    ip         TEXT,
                    metric     TEXT    NOT NULL,
                    label      TEXT,
                    value_num  REAL,
                    value_text TEXT,
                    unit       TEXT
                )""")
            # Migrate databases created before the ip column existed.
            cols = {row[1] for row in cur.execute("PRAGMA table_info(readings)")}
            if "ip" not in cols:
                cur.execute("ALTER TABLE readings ADD COLUMN ip TEXT")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_readings_metric_ts "
                        "ON readings(metric, ts)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_readings_ts "
                        "ON readings(ts)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_readings_ip_metric_ts "
                        "ON readings(ip, metric, ts)")
            if store_raw:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS raw_readings (
                        id      INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts      TEXT NOT NULL,
                        source  TEXT,
                        payload TEXT
                    )""")
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS readings (
                    id         BIGINT AUTO_INCREMENT PRIMARY KEY,
                    ts         DATETIME(6) NOT NULL,
                    ip         VARCHAR(64),
                    metric     VARCHAR(64) NOT NULL,
                    label      VARCHAR(128),
                    value_num  DOUBLE NULL,
                    value_text VARCHAR(255),
                    unit       VARCHAR(32),
                    INDEX idx_readings_metric_ts (metric, ts),
                    INDEX idx_readings_ts (ts),
                    INDEX idx_readings_ip_metric_ts (ip, metric, ts)
                ) DEFAULT CHARSET=utf8mb4""")
            # Migrate databases created before the ip column existed.
            cur.execute("SELECT COUNT(*) FROM information_schema.columns "
                        "WHERE table_schema = DATABASE() "
                        "AND table_name = 'readings' AND column_name = 'ip'")
            if cur.fetchone()[0] == 0:
                cur.execute("ALTER TABLE readings ADD COLUMN ip VARCHAR(64) AFTER ts")
                cur.execute("ALTER TABLE readings "
                            "ADD INDEX idx_readings_ip_metric_ts (ip, metric, ts)")
            if store_raw:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS raw_readings (
                        id      BIGINT AUTO_INCREMENT PRIMARY KEY,
                        ts      DATETIME(6) NOT NULL,
                        source  VARCHAR(128),
                        payload LONGTEXT
                    ) DEFAULT CHARSET=utf8mb4""")
        self.conn.commit()

    # -- helpers ----------------------------------------------------------
    def _ts(self, dt):
        if self.kind == "sqlite":
            return dt.strftime("%Y-%m-%d %H:%M:%S.%f")
        return dt.replace(tzinfo=None)          # naive UTC datetime for MySQL

    # -- writes -----------------------------------------------------------
    def insert(self, dt, records, ip=None, raw_payload=None, source=None):
        ts = self._ts(dt)
        cur = self.conn.cursor()
        sql = (f"INSERT INTO readings (ts, ip, metric, label, value_num, "
               f"value_text, unit) VALUES ({self.ph}, {self.ph}, {self.ph}, "
               f"{self.ph}, {self.ph}, {self.ph}, {self.ph})")
        rows = [(ts, ip, r["metric"], r["label"], r["value_num"],
                 r["value_text"], r["unit"]) for r in records]
        cur.executemany(sql, rows)
        if raw_payload is not None:
            cur.execute(f"INSERT INTO raw_readings (ts, source, payload) "
                        f"VALUES ({self.ph}, {self.ph}, {self.ph})",
                        (ts, source or "", raw_payload))
        self.conn.commit()
        return len(rows)

    # -- reads ------------------------------------------------------------
    def latest(self):
        cur = self.conn.cursor()
        cur.execute("SELECT MAX(ts) FROM readings")
        row = cur.fetchone()
        if not row or row[0] is None:
            return None, []
        maxts = row[0]
        cur.execute(f"SELECT metric, label, value_num, value_text, unit, ip "
                    f"FROM readings WHERE ts = {self.ph} ORDER BY id", (maxts,))
        return maxts, cur.fetchall()

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


def default_db_path():
    """Default SQLite location under the user's config directory."""
    base = os.path.join(os.path.expanduser("~"), ".config",
                        "ecowitt_ws3901_weather_station")
    return os.path.join(base, "ws3901.db")


def open_sqlite(path):
    import sqlite3
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)   # create the config dir on first run
    conn = sqlite3.connect(path)
    return Store(conn, "sqlite")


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


def open_mysql(host, port, user, password, database):
    if not re.fullmatch(r"[A-Za-z0-9_]+", database or ""):
        sys.exit(f"Invalid --mysql-database name: {database!r} "
                 "(use letters, digits and underscores only).")
    name, driver = _import_mysql()
    if driver is None:
        sys.exit("MySQL support needs a driver. Install one with:\n"
                 "    pip install PyMySQL\n"
                 "(mysql-connector-python also works).")
    # Connect without selecting a DB so we can create it if it's missing.
    if name == "pymysql":
        conn = driver.connect(host=host, port=port, user=user,
                              password=password, charset="utf8mb4",
                              autocommit=False)
    else:
        conn = driver.connect(host=host, port=port, user=user,
                              password=password)
    cur = conn.cursor()
    cur.execute(f"CREATE DATABASE IF NOT EXISTS `{database}` "
                f"DEFAULT CHARACTER SET utf8mb4")
    cur.execute(f"USE `{database}`")
    conn.commit()
    return Store(conn, "mysql")


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------
def print_latest(maxts, rows):
    if maxts is None:
        print("No readings stored yet.")
        return
    width = max((len(r[1] or r[0]) for r in rows), default=0)
    ip = next((r[5] for r in rows if r[5]), None)
    header = f"=== latest reading @ {maxts} (UTC)"
    header += f" -- {ip} ===" if ip else " ==="
    print(header)
    for metric, label, _num, text, _unit, _ip in rows:
        print(f"{(label or metric).ljust(width)}  {text}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(
        description="Log Ecowitt WS3901 readings to SQLite (default) or MySQL.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Examples:", 1)[-1].rstrip(),
    )
    p.add_argument("ip", nargs="?",
                   help="IP address of the WS3900 console, e.g. 192.168.1.50")

    src = p.add_argument_group("data source")
    src.add_argument("--from-file", metavar="PATH",
                     help="read a captured get_livedata_info JSON instead of "
                          "polling the network (offline / re-import / testing)")
    src.add_argument("--timeout", type=float, default=10,
                     help="HTTP timeout in seconds (default: 10)")

    poll = p.add_argument_group("polling")
    poll.add_argument("--interval", "-i", type=int, default=30, metavar="SECONDS",
                      help="seconds between readings when running continuously "
                           "(default: 30)")
    poll.add_argument("--once", action="store_true",
                      help="take a single reading and exit instead of looping")

    sq = p.add_argument_group("SQLite (default back-end)")
    sq.add_argument("--db", default=default_db_path(), metavar="PATH",
                    help="SQLite database file (default: "
                         "~/.config/ecowitt_ws3901_weather_station/ws3901.db)")

    my = p.add_argument_group("MySQL (used when --mysql-host is given)")
    my.add_argument("--mysql-host", metavar="HOST",
                    help="MySQL server host; supplying it selects MySQL")
    my.add_argument("--mysql-port", type=int, default=3306,
                    help="MySQL port (default: 3306)")
    my.add_argument("--mysql-user", metavar="USER", help="MySQL user")
    my.add_argument("--mysql-password", metavar="PASS",
                    help="MySQL password (else $WS3901_MYSQL_PASSWORD or prompt)")
    my.add_argument("--mysql-database", default="ws3901", metavar="NAME",
                    help="MySQL database (created if absent; default: ws3901)")

    out = p.add_argument_group("other")
    out.add_argument("--store-raw", action="store_true",
                     help="also keep the full raw JSON in a raw_readings table")
    out.add_argument("--latest", action="store_true",
                     help="print the most recent stored reading and exit "
                          "(no network access)")
    out.add_argument("--quiet", action="store_true",
                     help="don't print a per-poll confirmation line")
    # Add args for auto boot cmd
    BootManager.AddCmdArgs(p)
    return p


def open_store(args):
    if args.mysql_host:
        if not args.mysql_user:
            sys.exit("MySQL selected (--mysql-host) but no --mysql-user given.")
        password = (args.mysql_password
                    or os.environ.get("WS3901_MYSQL_PASSWORD"))
        if password is None:
            if sys.stdin.isatty():
                password = getpass(f"MySQL password for "
                                   f"{args.mysql_user}@{args.mysql_host}: ")
            else:
                password = ""
        return open_mysql(args.mysql_host, args.mysql_port, args.mysql_user,
                          password, args.mysql_database), \
            f"mysql:{args.mysql_host}/{args.mysql_database}"
    path = os.path.abspath(args.db)
    return open_sqlite(path), f"sqlite:{path}"


def get_data(args):
    """Return (data_dict, source_label)."""
    if args.from_file:
        with open(args.from_file, "r", encoding="utf-8") as fh:
            return json.load(fh), f"file:{args.from_file}"
    return fetch_livedata(args.ip, timeout=args.timeout), f"http:{args.ip}"


def main(argv=None):

    args = build_parser().parse_args(argv)

    uio = UIO()
    handled = BootManager.HandleOptions(uio, args, False)
    if handled:
        return

    # --latest is a pure read-back; no data source required.
    if args.latest:
        store, target = open_store(args)
        try:
            store.init_schema(store_raw=False)
            print_latest(*store.latest())
        finally:
            store.close()
        return

    if not args.ip and not args.from_file:
        build_parser().error("give the console IP (or --from-file), "
                             "or use --latest to read back.")

    store, target = open_store(args)
    store.init_schema(store_raw=args.store_raw)

    # Announce where readings are being written (SQLite: the resolved filename).
    if store.kind == "sqlite":
        print(f"Storing to SQLite database: {os.path.abspath(args.db)}")
    else:
        print(f"Storing to MySQL database: {args.mysql_database} "
              f"on {args.mysql_host}:{args.mysql_port}")

    def one_pass():
        data, source = get_data(args)
        records = decode_records(data)
        now = datetime.now(timezone.utc)
        raw_payload = json.dumps(data) if args.store_raw else None
        ip = args.ip if args.ip else source
        n = store.insert(now, records, ip=ip, raw_payload=raw_payload,
                         source=source)
        if not args.quiet:
            stamp = now.strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{stamp} UTC] stored {n} readings -> {target}")

    # Single reading and out.
    if args.once:
        try:
            one_pass()
        except urllib.error.URLError as e:
            store.close()
            sys.exit(f"Could not reach the console at {args.ip}: "
                     f"{getattr(e, 'reason', e)}")
        except json.JSONDecodeError:
            store.close()
            sys.exit("Got a response, but it wasn't valid JSON. "
                     "Check the IP points at the console, not a sensor.")
        finally:
            store.close()
        return

    # Default: keep running, one reading every --interval seconds.
    source_label = args.from_file or args.ip
    print(f"Logging from {source_label} every {args.interval}s. "
          f"Press Ctrl-C to stop.")
    try:
        while True:
            try:
                one_pass()
            except (urllib.error.URLError, json.JSONDecodeError) as e:
                # Keep the logger alive through transient network hiccups.
                reason = getattr(e, "reason", e)
                print(f"[warn] poll failed: {reason}", file=sys.stderr)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        store.close()


if __name__ == "__main__":
    main()
