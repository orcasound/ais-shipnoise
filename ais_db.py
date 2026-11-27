"""Private archive of AIShub position reports for moving vessels, stored as Parquet files in S3.

build_site.py calls store_reports() after every AIShub request. Each call writes one small file per report date:
    <ARCHIVE>/report_date=YYYY-MM-DD/<fetch time>.parquet
Reading a day's ~100 small files from S3 is slow, so `compact` (run by GitHub Actions after each build) merges each
finished day into one file in a sibling folder:
    <ARCHIVE>/../daily/report_date=YYYY-MM-DD/through_<last fetch time merged>.parquet
Nothing is ever deleted or overwritten. Queries read a day's newest daily file plus any raw files fetched after it, so
late reports are never missed; a later compaction folds them into a new daily file.

Query (reads with the AWS credentials in .env):
    python ais_db.py query --mmsi 316001234 --class Cargo --start 2026-10-01 --end "2026-10-02 12:00"
Compact (needs read and write access to the bucket):
    python ais_db.py compact --max-days 5

AIShub data may not be redistributed: the bucket is private, and report contents must never be printed in CI logs,
committed, or uploaded as Actions artifacts.
"""
import argparse
import csv
import io
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache

import boto3
from botocore.config import Config
import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from aishub import SOG_NOT_AVAILABLE, vessel_type

# s3://bucket/prefix, or a local directory (for testing)
ARCHIVE = os.environ.get("AIS_ARCHIVE", "s3://orcasound-ais-archive-648183724555-us-west-2-an/ais/reports")
MIN_SOG_KN = 0.5  # same "moving" threshold as the hydrophone pages
SETTLE = timedelta(hours=2)  # a day is compacted once this long has passed after its end
WORKERS = 32  # parallel S3 downloads

SCHEMA = pa.schema([
    ("mmsi", pa.int64()),
    ("report_time", pa.timestamp("s")),  # AIS position time, UTC
    ("fetched_at", pa.timestamp("s")),   # when we received it from AIShub, UTC
    ("latitude", pa.float64()),
    ("longitude", pa.float64()),
    ("sog", pa.float64()),
    ("cog", pa.float64()),
    ("heading", pa.int32()),
    ("rot", pa.int32()),
    ("navstat", pa.int32()),
    ("name", pa.string()),
    ("callsign", pa.string()),
    ("imo", pa.int64()),
    ("type_code", pa.int32()),
    ("vessel_class", pa.string()),
    ("length_m", pa.int32()),
    ("beam_m", pa.int32()),
    ("draught", pa.float64()),
    ("destination", pa.string()),
])


def _utc_naive(dt):
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _text(value):
    return " ".join(str(value).split()) or None if value else None


def _is_moving(boat):
    return MIN_SOG_KN < (boat.get("SOG") or 0) < SOG_NOT_AVAILABLE


def _row(b, fetched):
    a, bb, c, d = (b.get(k) or 0 for k in "ABCD")
    return {
        "mmsi": b["MMSI"],
        "report_time": datetime.strptime(b["TIME"], "%Y-%m-%d %H:%M:%S %Z"),
        "fetched_at": fetched,
        "latitude": b["LATITUDE"],
        "longitude": b["LONGITUDE"],
        "sog": b.get("SOG"),
        "cog": b.get("COG"),
        "heading": b.get("HEADING"),
        "rot": b.get("ROT"),
        "navstat": b.get("NAVSTAT"),
        "name": _text(b.get("NAME")),
        "callsign": _text(b.get("CALLSIGN")),
        "imo": b.get("IMO") or None,
        "type_code": b.get("TYPE") or None,
        "vessel_class": vessel_type(b.get("TYPE")) or None,
        "length_m": a + bb if a and bb else None,
        "beam_m": c + d if c and d else None,
        "draught": b.get("DRAUGHT") or None,
        "destination": _text(b.get("DEST")),
    }


def _split_s3(uri):
    bucket, _, prefix = uri.removeprefix("s3://").partition("/")
    return bucket, prefix.rstrip("/")


def daily_root(archive):
    """Where the compacted daily files live: a "daily" folder next to the raw archive folder."""
    archive = archive.rstrip("/")
    if archive.startswith("s3://"):
        return archive.rsplit("/", 1)[0] + "/daily"
    return os.path.join(os.path.dirname(os.path.abspath(archive)), "daily")


@lru_cache(maxsize=None)
def _s3():
    session = boto3.Session()
    if session.get_credentials() is None:
        raise RuntimeError("No AWS credentials: add AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY to .env")
    return session.client("s3", region_name=session.region_name or "us-west-2",
                          config=Config(max_pool_connections=WORKERS))


def _put(relative_path, data, archive):
    if archive.startswith("s3://"):
        bucket, prefix = _split_s3(archive)
        _s3().put_object(Bucket=bucket, Key=f"{prefix}/{relative_path}", Body=data)
    else:
        path = os.path.join(archive, relative_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)


def _list_days(root):
    """The report dates (YYYY-MM-DD strings) that have a folder under root."""
    if root.startswith("s3://"):
        bucket, prefix = _split_s3(root)
        pages = _s3().get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{prefix}/", Delimiter="/")
        names = [p["Prefix"].rstrip("/").rsplit("/", 1)[-1] for page in pages for p in page.get("CommonPrefixes", [])]
    else:
        names = os.listdir(root) if os.path.isdir(root) else []
    return {n.removeprefix("report_date=") for n in names if n.startswith("report_date=")}


def _list_files(root, day, after=None):
    """The .parquet files of one day under root, in name order, only those named after `after` if given."""
    if root.startswith("s3://"):
        bucket, prefix = _split_s3(root)
        folder = f"{prefix}/report_date={day}/"
        kwargs = {"Bucket": bucket, "Prefix": folder}
        if after:
            kwargs["StartAfter"] = folder + after
        pages = _s3().get_paginator("list_objects_v2").paginate(**kwargs)
        keys = [o["Key"] for page in pages for o in page.get("Contents", [])]
        return sorted(f"s3://{bucket}/{k}" for k in keys if k.endswith(".parquet"))
    folder = os.path.join(root, f"report_date={day}")
    names = os.listdir(folder) if os.path.isdir(folder) else []
    return [os.path.join(folder, n) for n in sorted(names) if n.endswith(".parquet") and (not after or n > after)]


def _plan(archive, first_day=None, last_day=None):
    """{day: (newest daily file or None, raw files fetched after it)} for the days in the inclusive range."""
    daily = daily_root(archive)
    raw_days, daily_days = _list_days(archive), _list_days(daily)
    days = sorted(d for d in raw_days | daily_days
                  if (first_day is None or d >= first_day.isoformat()) and (last_day is None or d <= last_day.isoformat()))

    def one(day):
        compacted = _list_files(daily, day)[-1:] if day in daily_days else []
        # through_20261120T001500Z.parquet merged the raw files up to and including 20261120T001500Z.parquet
        after = os.path.basename(compacted[0]).removeprefix("through_") if compacted else None
        raw = _list_files(archive, day, after) if day in raw_days else []
        return day, (compacted[0] if compacted else None, raw)

    with ThreadPoolExecutor(WORKERS) as pool:
        return dict(pool.map(one, days))


_tables = {}  # path -> table; archive files never change, so a process can reuse what it has read


def _read_one(path):
    if path not in _tables:
        if path.startswith("s3://"):
            bucket, key = path.removeprefix("s3://").split("/", 1)
            data = pa.BufferReader(_s3().get_object(Bucket=bucket, Key=key)["Body"].read())
        else:
            data = path
        _tables[path] = pq.read_table(data)
    return _tables[path]


def _read(paths, log):
    """All rows of the given files as one table, downloading in parallel."""
    todo = [p for p in paths if p not in _tables]
    if todo:
        step, t0 = max(1, len(todo) // 10), time.time()
        with ThreadPoolExecutor(WORKERS) as pool:
            for i, _ in enumerate(pool.map(_read_one, todo), 1):
                if len(todo) >= 20 and (i % step == 0 or i == len(todo)):
                    log(f"  downloaded {i}/{len(todo)} files ({time.time() - t0:.0f} s)")
    tables = [_tables[p] for p in paths]
    return pa.concat_tables(tables, promote_options="default") if tables else SCHEMA.empty_table()


def _quiet(_msg):
    pass


def _duckdb():
    conn = duckdb.connect()
    # DuckDB 1.5 crashes ("Failed to cast expression to type") on QUALIFY with a report_time range in this optimizer
    try:
        conn.execute("SET disabled_optimizers = 'top_n_window_elimination'")
    except duckdb.Error:  # optimizer renamed or removed in a later version
        pass
    return conn


def _arrow_table(result):
    """A query result as a pyarrow Table; the method name differs between DuckDB versions."""
    for name in ("to_arrow_table", "fetch_arrow_table", "arrow"):
        method = getattr(result, name, None)
        if method:
            table = method()
            return table if isinstance(table, pa.Table) else table.read_all()
    raise RuntimeError(f"DuckDB {duckdb.__version__} has no known way to return an Arrow table")


def store_reports(boats, fetched_at, archive=ARCHIVE):
    """Save the moving vessels from one AIShub response. Returns the number of reports stored.

    AIShub repeats a vessel's last report until it sends a new one; query_reports() drops those repeats.
    """
    fetched = _utc_naive(fetched_at).replace(microsecond=0)
    rows = [_row(b, fetched) for b in boats if b.get("TIME") and _is_moving(b)]
    by_date = {}
    for row in rows:
        by_date.setdefault(row["report_time"].date(), []).append(row)
    for day, day_rows in by_date.items():
        buf = io.BytesIO()
        pq.write_table(pa.Table.from_pylist(day_rows, schema=SCHEMA), buf, compression="zstd")
        _put(f"report_date={day.isoformat()}/{fetched:%Y%m%dT%H%M%SZ}.parquet", buf.getvalue(), archive)
    return len(rows)


def _as_datetime(value, end=False):
    """Datetime or 'YYYY-MM-DD[ HH:MM[:SS]]' UTC string -> naive UTC datetime. A date-only end means end of day."""
    if isinstance(value, datetime):
        return _utc_naive(value)
    if isinstance(value, date):
        value = value.isoformat()
    dt = datetime.fromisoformat(value)
    if end and len(value) == 10:
        dt += timedelta(days=1, seconds=-1)
    return dt


DEDUP = "QUALIFY row_number() OVER (PARTITION BY mmsi, report_time ORDER BY fetched_at) = 1"


def query_reports(mmsi=None, vessel_class=None, start=None, end=None, bbox=None, archive=ARCHIVE, log=None):
    """Reports oldest first, with AIShub's repeated reports removed. Any filter may be omitted.

    mmsi: one MMSI or a list. vessel_class: one class (e.g. "Cargo") or a list.
    start/end: datetimes or "YYYY-MM-DD[ HH:MM[:SS]]" UTC strings; the range is inclusive.
    bbox: (latmin, latmax, lonmin, lonmax), inclusive, the same order as aishub.fetch_by_area().
    log: optional function called with progress messages, e.g. print.
    """
    log = log or _quiet
    where, params = [], []
    for column, value in (("mmsi", mmsi), ("vessel_class", vessel_class)):
        if value is None:
            continue
        values = [value] if isinstance(value, (int, str)) else list(value)
        where.append(f"{column} IN ({','.join('?' * len(values))})")
        params += values
    if start is not None:
        start = _as_datetime(start)
        where.append("report_time >= ?")
        params.append(start)
    if end is not None:
        end = _as_datetime(end, end=True)
        where.append("report_time <= ?")
        params.append(end)
    if bbox is not None:
        where += ["latitude BETWEEN ? AND ?", "longitude BETWEEN ? AND ?"]
        params += list(bbox)

    t0 = time.time()
    log("Listing archive files...")
    # only the files for the requested days are read
    plan = _plan(archive, start and start.date(), end and end.date())
    paths = [p for compacted, raw in plan.values() for p in ([compacted] if compacted else []) + raw]
    compacted_days = sum(1 for compacted, _ in plan.values() if compacted)
    log(f"Reading {len(paths)} files for {len(plan)} days ({compacted_days} compacted, "
        f"{len(paths) - compacted_days} not yet compacted)")
    reports = _read(paths, log)  # noqa: F841 (queried by name below)

    sql = (
        "SELECT * FROM reports"
        + (f" WHERE {' AND '.join(where)}" if where else "")
        + f" {DEDUP} ORDER BY report_time, mmsi"
    )
    result = _duckdb().execute(sql, params)
    columns = [d[0] for d in result.description]
    rows = [dict(zip(columns, row)) for row in result.fetchall()]
    log(f"{len(rows)} matching reports from {reports.num_rows} rows in {time.time() - t0:.1f} s")
    return rows


def compact(archive=ARCHIVE, max_days=None, now=None, log=print):
    """Merge each finished day's raw files (and any earlier daily file) into a new daily file. Returns days compacted.

    Logs only dates and counts, never report contents, so it is safe to run in CI.
    """
    now = _utc_naive(now or datetime.now(timezone.utc))
    plan = _plan(archive)
    todo = [day for day, (_, raw) in plan.items()
            if raw and datetime.fromisoformat(day) + timedelta(days=1) + SETTLE <= now]
    log(f"{len(todo)} days to compact" + (f", doing the oldest {max_days}" if max_days and len(todo) > max_days else ""))
    for day in todo[:max_days]:
        compacted, raw = plan[day]
        t0 = time.time()
        reports = _read(([compacted] if compacted else []) + raw, _quiet)  # noqa: F841
        merged = _arrow_table(_duckdb().execute(f"SELECT * FROM reports {DEDUP} ORDER BY report_time, mmsi"))
        buf = io.BytesIO()
        pq.write_table(merged.select(SCHEMA.names).cast(SCHEMA), buf, compression="zstd")
        through = os.path.basename(raw[-1])
        _put(f"report_date={day}/through_{through}", buf.getvalue(), daily_root(archive))
        log(f"{day}: {len(raw)} new files{' + previous daily file' if compacted else ''} -> "
            f"{merged.num_rows} reports ({time.time() - t0:.1f} s)")
    return todo[:max_days]


def _stderr(msg):
    print(msg, file=sys.stderr, flush=True)


def main():
    parser = argparse.ArgumentParser(description="Query or compact the archive of AIShub reports for moving vessels.")
    parser.add_argument("--archive", default=ARCHIVE, help=f"s3:// URI or local directory (default: {ARCHIVE}, or $AIS_ARCHIVE)")
    sub = parser.add_subparsers(dest="command", required=True)
    q = sub.add_parser("query", help="Print matching reports as CSV")
    q.add_argument("--mmsi", type=int, nargs="+", help="One or more MMSI numbers")
    q.add_argument("--class", dest="vessel_class", nargs="+", help='Vessel class(es), e.g. Cargo Tanker "High-speed craft"')
    q.add_argument("--start", help='UTC start, e.g. 2026-10-01 or "2026-10-01 08:00"')
    q.add_argument("--end", help="UTC end (inclusive); a bare date means the end of that day")
    c = sub.add_parser("compact", help="Merge each finished day's small files into one daily file")
    c.add_argument("--max-days", type=int, help="Compact at most this many days (oldest first)")
    args = parser.parse_args()

    if args.command == "compact":
        compact(args.archive, args.max_days)
        return
    rows = query_reports(args.mmsi, args.vessel_class, args.start, args.end, archive=args.archive, log=_stderr)
    if rows:
        writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
