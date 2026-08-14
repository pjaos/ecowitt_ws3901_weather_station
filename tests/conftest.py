"""
Shared fixtures for the ws3901 test-suite.

Everything here is offline: no network, no real MySQL server. The database
tests use throwaway SQLite files under pytest's ``tmp_path``.
"""

import sqlite3
from datetime import datetime, timezone

import pytest

from ecowitt_ws3901_weather_station import ws3901_db as db


# A representative get_livedata_info payload that mirrors the real console
# output (including the quirks: unknown common IDs, piezo rain with units baked
# into the value string, and unknown piezo IDs). Decoding this yields 28 rows.
SAMPLE_LIVEDATA = {
    "common_list": [
        {"id": "0x02", "val": "27.2", "unit": "C"},
        {"id": "0x07", "val": "50", "unit": "%"},
        {"id": "3", "val": "27.6", "unit": "C"},           # unknown common ID
        {"id": "5", "val": "1.804", "unit": "kPa"},        # unknown common ID
        {"id": "0x03", "val": "15.9", "unit": "C"},
        {"id": "0x0B", "val": "2.46", "unit": "mph"},
        {"id": "0x0C", "val": "3.58", "unit": "mph"},
        {"id": "0x19", "val": "12.53", "unit": "mph"},
        {"id": "0x15", "val": "493.76", "unit": "W/m2"},
        {"id": "0x17", "val": "4", "unit": ""},
        {"id": "0x0A", "val": "8", "unit": ""},
        {"id": "0x6D", "val": "2", "unit": ""},
    ],
    "piezoRain": [
        {"id": "srain_piezo", "val": "0"},
        {"id": "0x0D", "val": "0.0 mm"},
        {"id": "0x0E", "val": "0.0 mm/Hr"},
        {"id": "0x7D", "val": "0.0 mm"},                   # unknown piezo ID
        {"id": "0x7C", "val": "0.0 mm"},
        {"id": "0x10", "val": "0.0 mm"},
        {"id": "0x11", "val": "0.2 mm"},
        {"id": "0x12", "val": "1.4 mm"},
        {"id": "0x13", "val": "1.4 mm"},
        {"id": "0x14", "val": "1.4 mm"},                   # unknown piezo ID
    ],
    "wh25": [
        {"intemp": "28.1", "unit": "C", "inhumi": "46%",
         "abs": "1014.3 hPa", "rel": "1014.3 hPa"},
    ],
    "wh90": [
        {"battery": "5", "voltage": "3.14"},
    ],
}

SAMPLE_RECORD_COUNT = 28   # 12 common + 10 piezo + 4 wh25 + 2 wh90


@pytest.fixture
def sample_livedata():
    """A deep-ish copy so a test can mutate it without affecting others."""
    import copy
    return copy.deepcopy(SAMPLE_LIVEDATA)


@pytest.fixture
def sample_record_count():
    """Number of rows decode_records() yields for the sample payload."""
    return SAMPLE_RECORD_COUNT


@pytest.fixture
def sample_json_file(tmp_path, sample_livedata):
    """Write the sample payload to a temp JSON file; return its path."""
    import json
    p = tmp_path / "livedata.json"
    p.write_text(json.dumps(sample_livedata), encoding="utf-8")
    return str(p)


@pytest.fixture
def make_sqlite_db(tmp_path):
    """
    Factory: build a populated SQLite database with the logger's own Store and
    return its path. Signature: make_sqlite_db(ip=..., dt=..., store_raw=...,
    records=...).
    """
    def _make(ip="192.168.1.50", dt=None, store_raw=False, records=None,
              name="weather.db"):
        path = str(tmp_path / name)
        store = db.open_sqlite(path)
        store.init_schema(store_raw=store_raw)
        if records is None:
            records = db.decode_records(SAMPLE_LIVEDATA)
        when = dt or datetime.now(timezone.utc)
        raw = '{"ok": true}' if store_raw else None
        store.insert(when, records, ip=ip, raw_payload=raw,
                     source=f"http:{ip}")
        store.close()
        return path
    return _make


@pytest.fixture
def empty_sqlite_db(tmp_path):
    """An initialised-but-empty database (schema only, no rows)."""
    path = str(tmp_path / "empty.db")
    store = db.open_sqlite(path)
    store.init_schema(store_raw=False)
    store.close()
    return path


@pytest.fixture
def big_series_db(tmp_path):
    """
    Factory building a large single-metric dataset directly (fast), for testing
    the bucket-averaging path. Signature: big_series_db(n, start, step_seconds).
    Returns (path, ip, metric, start_utc, end_utc).
    """
    from datetime import timedelta
    import math

    def _make(n=10000, start=None, step_seconds=60, ip="10.0.0.7",
              metric="outdoor_temperature"):
        start = start or datetime(2026, 1, 1, tzinfo=timezone.utc)
        path = str(tmp_path / "big.db")
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE readings (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "ts TEXT NOT NULL, ip TEXT, metric TEXT NOT NULL, label TEXT, "
            "value_num REAL, value_text TEXT, unit TEXT)")
        rows = []
        for i in range(n):
            t = start + timedelta(seconds=i * step_seconds)
            v = 15 + 10 * math.sin(i / 500.0)
            rows.append((t.strftime("%Y-%m-%d %H:%M:%S.%f"), ip, metric,
                         "Outdoor temperature", v, f"{v:.1f} C", "C"))
        conn.executemany(
            "INSERT INTO readings(ts,ip,metric,label,value_num,value_text,unit) "
            "VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()
        end = start + timedelta(seconds=n * step_seconds)
        return path, ip, metric, start, end
    return _make
