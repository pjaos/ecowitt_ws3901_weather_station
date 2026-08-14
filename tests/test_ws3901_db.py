"""
Tests for the logger module ``ws3901_db``.

Covered: the pure decoding helpers (slug / parse_value / decode_records), the
SQLite Store (schema, insert, latest, raw storage, ip-column migration), the
config-directory default, argument parsing (including the p3lib boot-manager
args), and the small MySQL guard that runs without a server.
"""

import os
import sqlite3
from datetime import datetime, timezone

import pytest

from ecowitt_ws3901_weather_station import ws3901_db as db


# ---------------------------------------------------------------------------
# slug()
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text, expected", [
    ("common 3", "common_3"),
    ("piezoRain 0x7D", "piezorain_0x7d"),
    ("Wind direction (deg)", "wind_direction_deg"),
    ("A/B-C", "a_b_c"),
    ("  Outdoor  Temp  ", "outdoor_temp"),
    ("", "unknown"),
    ("   ", "unknown"),
    ("!!!", "unknown"),
])
def test_slug(text, expected):
    assert db.slug(text) == expected


# ---------------------------------------------------------------------------
# parse_value()
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text, num, unit", [
    ("27.2 C", 27.2, "C"),
    ("50%", 50.0, "%"),
    ("1.804 kPa", 1.804, "kPa"),
    ("0.0 mm/Hr", 0.0, "mm/Hr"),
    ("8", 8.0, ""),
    ("-3.5 C", -3.5, "C"),
    ("+2 V", 2.0, "V"),
    ("1014.3 hPa", 1014.3, "hPa"),
])
def test_parse_value_numeric(text, num, unit):
    got_num, got_unit = db.parse_value(text)
    assert got_num == pytest.approx(num)
    assert got_unit == unit


@pytest.mark.parametrize("text", ["N/A", "----", "", "  ", "off"])
def test_parse_value_non_numeric(text):
    num, unit = db.parse_value(text)
    assert num is None
    assert unit == ""


# ---------------------------------------------------------------------------
# decode_records()
# ---------------------------------------------------------------------------
def test_decode_record_count(sample_livedata, sample_record_count):
    records = db.decode_records(sample_livedata)
    assert len(records) == sample_record_count


def test_decode_known_and_unknown_fields(sample_livedata):
    records = db.decode_records(sample_livedata)
    by_metric = {r["metric"]: r for r in records}

    # Known outdoor temperature: value + unit split out
    t = by_metric["outdoor_temperature"]
    assert t["label"] == "Outdoor temperature"
    assert t["value_num"] == pytest.approx(27.2)
    assert t["unit"] == "C"
    assert t["value_text"] == "27.2 C"

    # Humidity with a "%" glued to the number
    assert by_metric["outdoor_humidity"]["value_num"] == pytest.approx(50.0)
    assert by_metric["outdoor_humidity"]["unit"] == "%"

    # Unknown common IDs are kept, not dropped
    assert by_metric["common_3"]["label"] == "common 3"
    assert by_metric["common_5"]["value_num"] == pytest.approx(1.804)
    assert by_metric["common_5"]["unit"] == "kPa"


def test_decode_piezo_rain(sample_livedata):
    by_metric = {r["metric"]: r for r in db.decode_records(sample_livedata)}
    state = by_metric["piezo_rain_state"]
    assert state["label"] == "Piezo rain state"
    assert state["value_num"] == pytest.approx(0.0)
    assert state["unit"] == ""

    rate = by_metric["piezo_rain_rate"]
    assert rate["label"] == "Piezo rain rate"
    assert rate["unit"] == "mm/Hr"

    # Unknown piezo IDs survive under a generated key
    assert "piezorain_0x7d" in by_metric
    assert by_metric["piezorain_0x7d"]["label"] == "piezoRain 0x7D"


def test_decode_indoor_and_battery(sample_livedata):
    by_metric = {r["metric"]: r for r in db.decode_records(sample_livedata)}
    assert by_metric["indoor_temperature"]["value_num"] == pytest.approx(28.1)
    assert by_metric["indoor_humidity"]["value_num"] == pytest.approx(46.0)
    assert by_metric["pressure_abs"]["value_num"] == pytest.approx(1014.3)
    assert by_metric["ws90_battery"]["value_num"] == pytest.approx(5.0)
    assert by_metric["ws90_voltage"]["value_num"] == pytest.approx(3.14)


def test_decode_empty_payload():
    assert db.decode_records({}) == []


# ---------------------------------------------------------------------------
# default_db_path() / open_sqlite()
# ---------------------------------------------------------------------------
def test_default_db_path_under_config():
    path = db.default_db_path()
    expected_tail = os.path.join(".config", "ecowitt_ws3901_weather_station",
                                 "ws3901.db")
    assert path.endswith(expected_tail)
    assert path.startswith(os.path.expanduser("~"))


def test_open_sqlite_creates_parent_dir(tmp_path):
    nested = tmp_path / "a" / "b" / "c" / "w.db"
    assert not nested.parent.exists()
    store = db.open_sqlite(str(nested))
    try:
        assert nested.parent.exists()
        assert store.kind == "sqlite"
        assert store.ph == "?"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Store: schema, insert, latest, raw storage
# ---------------------------------------------------------------------------
def test_schema_has_ip_column_and_indexes(tmp_path):
    path = str(tmp_path / "s.db")
    store = db.open_sqlite(path)
    store.init_schema()
    store.close()

    conn = sqlite3.connect(path)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(readings)")]
    assert cols == ["id", "ts", "ip", "metric", "label",
                    "value_num", "value_text", "unit"]
    idx = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_readings_ip_metric_ts" in idx
    assert "idx_readings_metric_ts" in idx
    conn.close()


def test_insert_and_latest_roundtrip(make_sqlite_db, sample_record_count):
    when = datetime(2026, 8, 14, 10, 0, 0, tzinfo=timezone.utc)
    path = make_sqlite_db(ip="192.168.1.50", dt=when)

    store = db.open_sqlite(path)
    try:
        maxts, rows = store.latest()
    finally:
        store.close()

    assert maxts.startswith("2026-08-14 10:00:00")
    assert len(rows) == sample_record_count
    # rows are (metric, label, value_num, value_text, unit, ip)
    assert all(r[5] == "192.168.1.50" for r in rows)
    by_metric = {r[0]: r for r in rows}
    assert by_metric["outdoor_temperature"][2] == pytest.approx(27.2)


def test_insert_returns_row_count(tmp_path, sample_livedata,
                                  sample_record_count):
    path = str(tmp_path / "c.db")
    store = db.open_sqlite(path)
    store.init_schema()
    records = db.decode_records(sample_livedata)
    n = store.insert(datetime.now(timezone.utc), records, ip="1.2.3.4")
    store.close()
    assert n == sample_record_count


def test_store_raw_payload(tmp_path, sample_livedata):
    path = str(tmp_path / "raw.db")
    store = db.open_sqlite(path)
    store.init_schema(store_raw=True)
    records = db.decode_records(sample_livedata)
    store.insert(datetime.now(timezone.utc), records, ip="1.2.3.4",
                 raw_payload='{"hello": 1}', source="http:1.2.3.4")
    store.close()

    conn = sqlite3.connect(path)
    n = conn.execute("SELECT COUNT(*) FROM raw_readings").fetchone()[0]
    payload = conn.execute("SELECT payload FROM raw_readings").fetchone()[0]
    conn.close()
    assert n == 1
    assert payload == '{"hello": 1}'


def test_latest_on_empty_db(empty_sqlite_db):
    store = db.open_sqlite(empty_sqlite_db)
    try:
        maxts, rows = store.latest()
    finally:
        store.close()
    assert maxts is None
    assert rows == []


# ---------------------------------------------------------------------------
# Migration of a pre-ip database
# ---------------------------------------------------------------------------
def test_ip_column_migration(tmp_path, sample_livedata):
    path = str(tmp_path / "old.db")
    # Build the OLD schema (no ip column) and add a row.
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE readings (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "ts TEXT NOT NULL, metric TEXT NOT NULL, label TEXT, value_num REAL, "
        "value_text TEXT, unit TEXT)")
    conn.execute(
        "INSERT INTO readings(ts,metric,label,value_num,value_text,unit) "
        "VALUES (?,?,?,?,?,?)",
        ("2026-01-01 00:00:00.000000", "outdoor_temperature",
         "Outdoor temperature", 5.0, "5.0 C", "C"))
    conn.commit()
    conn.close()

    # Opening with the current code must migrate the table in place.
    store = db.open_sqlite(path)
    store.init_schema()
    store.insert(datetime(2026, 1, 2, tzinfo=timezone.utc),
                 db.decode_records(sample_livedata), ip="9.9.9.9")
    store.close()

    conn = sqlite3.connect(path)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(readings)")]
    assert "ip" in cols
    # The pre-existing row keeps a NULL ip...
    old_ip = conn.execute(
        "SELECT ip FROM readings WHERE value_num = 5.0").fetchone()[0]
    assert old_ip is None
    # ...and the freshly inserted rows carry the new ip.
    new_ips = {r[0] for r in conn.execute(
        "SELECT DISTINCT ip FROM readings WHERE ip IS NOT NULL")}
    assert new_ips == {"9.9.9.9"}
    conn.close()


# ---------------------------------------------------------------------------
# MySQL guard (no server required)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["bad;name", "drop table", "a-b", "space name"])
def test_open_mysql_rejects_bad_database_name(bad):
    # The name is validated before any driver import or connection attempt.
    with pytest.raises(SystemExit):
        db.open_mysql("host", 3306, "user", "pass", bad)


# ---------------------------------------------------------------------------
# Argument parsing (includes p3lib BootManager args)
# ---------------------------------------------------------------------------
def test_parser_defaults():
    args = db.build_parser().parse_args(["192.168.1.50"])
    assert args.ip == "192.168.1.50"
    assert args.interval == 30
    assert args.once is False
    assert args.store_raw is False
    assert args.latest is False
    assert args.mysql_port == 3306
    assert args.mysql_database == "ws3901"
    assert args.db.endswith(os.path.join("ecowitt_ws3901_weather_station",
                                          "ws3901.db"))


def test_parser_flags():
    args = db.build_parser().parse_args(
        ["1.2.3.4", "--once", "--interval", "60", "--store-raw", "--quiet"])
    assert args.once is True
    assert args.interval == 60
    assert args.store_raw is True
    assert args.quiet is True


def test_parser_selects_mysql():
    args = db.build_parser().parse_args(
        ["1.2.3.4", "--mysql-host", "h", "--mysql-user", "u"])
    assert args.mysql_host == "h"
    assert args.mysql_user == "u"


def test_parser_includes_bootmanager_args():
    # p3lib's BootManager.AddCmdArgs should have contributed auto-start options.
    opts = {s for act in db.build_parser()._actions for s in act.option_strings}
    assert "--enable_auto_start" in opts
    assert "--disable_auto_start" in opts


# ---------------------------------------------------------------------------
# get_data() / open_store()
# ---------------------------------------------------------------------------
def test_get_data_from_file(sample_json_file, sample_livedata):
    args = db.build_parser().parse_args(["--from-file", sample_json_file])
    data, source = db.get_data(args)
    assert data == sample_livedata
    assert source == f"file:{sample_json_file}"


def test_open_store_sqlite_branch(tmp_path):
    path = str(tmp_path / "os.db")
    args = db.build_parser().parse_args(["192.168.1.50", "--db", path])
    store, target = db.open_store(args)
    try:
        assert store.kind == "sqlite"
        assert target.startswith("sqlite:")
        assert target.endswith("os.db")
    finally:
        store.close()


def test_open_store_mysql_requires_user():
    args = db.build_parser().parse_args(["1.2.3.4", "--mysql-host", "h"])
    with pytest.raises(SystemExit):
        db.open_store(args)


# ---------------------------------------------------------------------------
# print_latest() output
# ---------------------------------------------------------------------------
def test_print_latest_outputs_ip_and_metrics(make_sqlite_db, capsys):
    path = make_sqlite_db(ip="192.168.1.50")
    store = db.open_sqlite(path)
    try:
        db.print_latest(*store.latest())
    finally:
        store.close()
    out = capsys.readouterr().out
    assert "192.168.1.50" in out
    assert "Outdoor temperature" in out


def test_print_latest_empty(capsys):
    db.print_latest(None, [])
    assert "No readings stored yet." in capsys.readouterr().out
