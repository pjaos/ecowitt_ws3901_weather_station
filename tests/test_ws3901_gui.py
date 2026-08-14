"""
Tests for the viewer module ``ws3901_gui``.

These exercise the importable surface: the read-side database layer
(list_units / list_metrics / latest / series / delete_all), the time/range
helpers, argument parsing (incl. the p3lib boot-manager args) and configure().

They do NOT drive a browser. The NiceGUI page itself is only built inside a
client context, so it is out of scope here; the worker threads call exactly the
module-level DB functions that are tested directly below.
"""

import os
from datetime import datetime, timedelta, timezone

import pytest

from ecowitt_ws3901_weather_station import ws3901_gui as gui
from ecowitt_ws3901_weather_station import ws3901_db as db


# ---------------------------------------------------------------------------
# Keep the module-level CONFIG from leaking between tests.
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def restore_config():
    saved = dict(gui.CONFIG.__dict__)
    yield
    gui.CONFIG.__dict__.clear()
    gui.CONFIG.__dict__.update(saved)


@pytest.fixture
def use_sqlite():
    """Point the GUI at a given SQLite file for the duration of a test."""
    def _use(path):
        gui.CONFIG.kind = "sqlite"
        gui.CONFIG.path = path
        return path
    return _use


# ---------------------------------------------------------------------------
# _ip_clause()
# ---------------------------------------------------------------------------
def test_ip_clause_none():
    assert gui._ip_clause(None) == ("ip IS NULL", ())


def test_ip_clause_value():
    assert gui._ip_clause("192.168.1.50") == ("ip = ?", ("192.168.1.50",))


# ---------------------------------------------------------------------------
# _parse_ts()
# ---------------------------------------------------------------------------
def test_parse_ts_string_with_microseconds():
    dt = gui._parse_ts("2026-08-14 10:00:00.123456")
    assert dt == datetime(2026, 8, 14, 10, 0, 0, 123456, tzinfo=timezone.utc)
    assert dt.tzinfo == timezone.utc


def test_parse_ts_string_without_microseconds():
    dt = gui._parse_ts("2026-08-14 10:00:00")
    assert dt == datetime(2026, 8, 14, 10, 0, 0, tzinfo=timezone.utc)


def test_parse_ts_datetime_gets_utc():
    naive = datetime(2026, 8, 14, 10, 0, 0)
    assert gui._parse_ts(naive).tzinfo == timezone.utc


def test_parse_ts_garbage_returns_none():
    assert gui._parse_ts("not a date") is None
    assert gui._parse_ts(None) is None


# ---------------------------------------------------------------------------
# _fmt_utc() depends on the active back-end
# ---------------------------------------------------------------------------
def test_fmt_utc_sqlite_returns_string():
    gui.CONFIG.kind = "sqlite"
    s = gui._fmt_utc(datetime(2026, 8, 14, 10, 0, 0, tzinfo=timezone.utc))
    assert s == "2026-08-14 10:00:00.000000"


def test_fmt_utc_mysql_returns_naive_datetime():
    gui.CONFIG.kind = "mysql"
    out = gui._fmt_utc(datetime(2026, 8, 14, 10, 0, 0, tzinfo=timezone.utc))
    assert isinstance(out, datetime)
    assert out.tzinfo is None


# ---------------------------------------------------------------------------
# compute_range()
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("label, delta", [
    ("1 hour", timedelta(hours=1)),
    ("6 hours", timedelta(hours=6)),
    ("1 day", timedelta(days=1)),
    ("1 week", timedelta(weeks=1)),
    ("1 month", timedelta(days=30)),
    ("1 year", timedelta(days=365)),
])
def test_compute_range_presets(label, delta):
    start, end = gui.compute_range(label, None, None)
    assert end - start == delta
    assert start.tzinfo == timezone.utc
    assert end.tzinfo == timezone.utc


def test_compute_range_custom():
    start, end = gui.compute_range("Custom", "2026-08-13", "2026-08-14")
    assert start.tzinfo == timezone.utc
    assert end.tzinfo == timezone.utc
    assert start < end


def test_compute_range_custom_end_before_start_is_corrected():
    # end <= start -> end is pushed to start + 1 day
    start, end = gui.compute_range("Custom", "2026-08-14", "2026-08-13")
    assert end == start + timedelta(days=1)


def test_compute_range_custom_missing_dates_defaults_to_last_day():
    start, end = gui.compute_range("Custom", None, None)
    # defaults to roughly the last 24 hours
    assert abs((end - start).total_seconds() - 86400) < 2


def test_local_date_to_utc_end_of_day():
    start = gui._local_date_to_utc("2026-08-14", end=False)
    end = gui._local_date_to_utc("2026-08-14", end=True)
    assert start.tzinfo == timezone.utc
    assert end.tzinfo == timezone.utc
    # end is later in the same local day
    assert end > start


# ---------------------------------------------------------------------------
# to_local_naive() / local_tz_name()
# ---------------------------------------------------------------------------
def test_to_local_naive_strips_tzinfo():
    out = gui.to_local_naive(datetime(2026, 8, 14, 10, 0, tzinfo=timezone.utc))
    assert out.tzinfo is None


def test_local_tz_name_nonempty():
    assert isinstance(gui.local_tz_name(), str)
    assert gui.local_tz_name() != ""


# ---------------------------------------------------------------------------
# Read-side DB layer against a real SQLite file built by the logger.
# ---------------------------------------------------------------------------
def test_list_units(make_sqlite_db, use_sqlite):
    use_sqlite(make_sqlite_db(ip="192.168.1.50"))
    units = gui.list_units()
    assert units == [("192.168.1.50", 28)]


def test_list_metrics_numeric_only_and_labelled(make_sqlite_db, use_sqlite,
                                                 tmp_path):
    # Add one non-numeric reading to prove it is excluded from the plot list.
    records = db.decode_records({
        "wh25": [{"intemp": "20.0", "unit": "C"}],
    })
    records.append({"metric": "sensor_status", "label": "Sensor status",
                    "value_text": "OK", "value_num": None, "unit": ""})
    path = str(tmp_path / "mixed.db")
    store = db.open_sqlite(path)
    store.init_schema()
    store.insert(datetime.now(timezone.utc), records, ip="1.1.1.1")
    store.close()
    use_sqlite(path)

    metrics = gui.list_metrics("1.1.1.1")
    keys = {m for m, _, _ in metrics}
    assert "indoor_temperature" in keys
    assert "sensor_status" not in keys          # non-numeric excluded
    # labels + units are returned
    lookup = {m: (lbl, unit) for m, lbl, unit in metrics}
    assert lookup["indoor_temperature"] == ("Indoor temperature", "C")


def test_latest(make_sqlite_db, use_sqlite):
    when = datetime(2026, 8, 14, 10, 0, 0, tzinfo=timezone.utc)
    use_sqlite(make_sqlite_db(ip="192.168.1.50", dt=when))
    ts, rows = gui.latest("192.168.1.50")
    assert ts == when
    assert len(rows) == 28
    by_metric = {r[0]: r for r in rows}
    assert by_metric["outdoor_temperature"][2] == pytest.approx(27.2)


def test_latest_empty(empty_sqlite_db, use_sqlite):
    use_sqlite(empty_sqlite_db)
    assert gui.latest(None) == (None, [])


def test_series_raw_path(make_sqlite_db, use_sqlite):
    when = datetime(2026, 8, 14, 10, 0, 0, tzinfo=timezone.utc)
    use_sqlite(make_sqlite_db(ip="192.168.1.50", dt=when))
    start = when - timedelta(hours=1)
    end = when + timedelta(hours=1)
    pts = gui.series("192.168.1.50", "outdoor_temperature", start, end)
    assert len(pts) == 1
    ts, val = pts[0]
    assert ts == when
    assert val == pytest.approx(27.2)


def test_series_empty_when_metric_absent(make_sqlite_db, use_sqlite):
    when = datetime(2026, 8, 14, 10, 0, 0, tzinfo=timezone.utc)
    use_sqlite(make_sqlite_db(dt=when))
    start, end = when - timedelta(hours=1), when + timedelta(hours=1)
    assert gui.series("192.168.1.50", "does_not_exist", start, end) == []


def test_series_bucket_averaging(big_series_db, use_sqlite):
    path, ip, metric, start, end = big_series_db(n=10000, step_seconds=60)
    use_sqlite(path)
    pts = gui.series(ip, metric, start, end, max_points=2000)
    assert 0 < len(pts) <= 2000                 # downsampled
    times = [t for t, _ in pts]
    assert times == sorted(times)               # ascending
    assert start <= times[0] <= end
    assert start <= times[-1] <= end
    assert all(t.tzinfo == timezone.utc for t in times)


def test_delete_all(make_sqlite_db, use_sqlite):
    use_sqlite(make_sqlite_db(ip="192.168.1.50", store_raw=True))
    assert gui.list_units() != []
    gui.delete_all()
    assert gui.list_units() == []
    assert gui.latest(None) == (None, [])


def test_delete_all_without_raw_table(make_sqlite_db, use_sqlite):
    # No raw_readings table exists; delete_all must not raise.
    use_sqlite(make_sqlite_db(ip="192.168.1.50", store_raw=False))
    gui.delete_all()
    assert gui.list_units() == []


# ---------------------------------------------------------------------------
# Argument parsing (includes p3lib BootManager args) + configure()
# ---------------------------------------------------------------------------
def test_gui_parser_defaults():
    args = gui.build_parser().parse_args([])
    assert args.host == "0.0.0.0"
    assert args.port == 8105
    assert args.no_browser is False
    assert args.mysql_port == 3306
    assert args.mysql_database == "ws3901"
    assert args.db.endswith(os.path.join("ecowitt_ws3901_weather_station",
                                          "ws3901.db"))


def test_gui_parser_flags():
    args = gui.build_parser().parse_args(
        ["--no-browser", "--host", "127.0.0.1", "--port", "9000"])
    assert args.no_browser is True
    assert args.host == "127.0.0.1"
    assert args.port == 9000


def test_gui_parser_includes_bootmanager_args():
    opts = {s for act in gui.build_parser()._actions for s in act.option_strings}
    assert "--enable_auto_start" in opts
    assert "--disable_auto_start" in opts


def test_configure_sqlite(tmp_path):
    target = tmp_path / "cfg" / "w.db"
    args = gui.build_parser().parse_args(["--db", str(target)])
    gui.configure(args)
    assert gui.CONFIG.kind == "sqlite"
    assert gui.CONFIG.path == os.path.abspath(str(target))
    assert target.parent.exists()               # parent dir created


def test_configure_mysql_with_password():
    args = gui.build_parser().parse_args(
        ["--mysql-host", "10.0.0.9", "--mysql-user", "weather",
         "--mysql-password", "secret", "--mysql-database", "weather",
         "--mysql-port", "3307"])
    gui.configure(args)
    assert gui.CONFIG.kind == "mysql"
    assert gui.CONFIG.host == "10.0.0.9"
    assert gui.CONFIG.user == "weather"
    assert gui.CONFIG.password == "secret"
    assert gui.CONFIG.database == "weather"
    assert gui.CONFIG.port == 3307


def test_configure_mysql_requires_user():
    args = gui.build_parser().parse_args(["--mysql-host", "10.0.0.9"])
    with pytest.raises(SystemExit):
        gui.configure(args)


def test_configure_mysql_password_from_env(monkeypatch):
    monkeypatch.setenv("WS3901_MYSQL_PASSWORD", "fromenv")
    args = gui.build_parser().parse_args(
        ["--mysql-host", "h", "--mysql-user", "u"])
    gui.configure(args)
    assert gui.CONFIG.password == "fromenv"


# ---------------------------------------------------------------------------
# DbConfig.describe()
# ---------------------------------------------------------------------------
def test_dbconfig_describe_sqlite():
    cfg = gui.DbConfig(kind="sqlite", path="/tmp/x.db")
    assert "SQLite" in cfg.describe()
    assert "/tmp/x.db" in cfg.describe()


def test_dbconfig_describe_mysql():
    cfg = gui.DbConfig(kind="mysql", host="h", port=3306, database="d")
    text = cfg.describe()
    assert "MySQL" in text and "d" in text and "h" in text
