#!/usr/bin/env python3
"""One-off backfill of PyPI daily download totals from before pypistats.org's history.

pypistats.org, which scripts/fetch_client_stats.py reads every night, serves about 180
days, so the PyPI history under data/client_downloads began on 2026-04-08. This script
fills in the days before that from ClickPy (https://clickpy.clickhouse.com), ClickHouse's
public copy of the PyPI download log, which goes back to the first release in May 2019.

Only the package total is backfilled (dimension 'total'); the operating system and Python
version breakdowns still start where pypistats does. Mirror installers are left out, as
in pypistats' "without mirrors" totals that the nightly job stores: before 2022 they are
most of the downloads. Over the 256 days both sources cover (2026-04-08 to 2026-12-19),
ClickPy counts 0.4% more than pypistats.

Days that already have a total are never replaced, so the script is safe to run again.
It is not part of the nightly workflow.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path

import duckdb
import requests

from fetch_client_stats import write_parquet

CLICKPY_URL = "https://sql-clickhouse.clickhouse.com/"
CLICKPY_USER = "demo"  # public read-only account
USER_AGENT = "pypi-history-backfill/1.0"
REQUEST_TIMEOUT = 180
PACKAGE = "duckdb"
# The nightly job's pypistats history begins here; earlier days come from ClickPy.
PYPISTATS_START = date(2026, 4, 8)
# The installers pypistats treats as mirrors.
MIRROR_INSTALLERS = ("bandersnatch", "z3c.pypimirror", "Artifactory", "devpi")

log = logging.getLogger("backfill_pypi_history")


def fetch_clickpy(before: date) -> list[tuple[date, int]]:
    mirrors = ", ".join(f"'{m}'" for m in MIRROR_INSTALLERS)
    query = (
        f"SELECT date, sumIf(count, installer NOT IN ({mirrors})) AS downloads "
        "FROM pypi.pypi_downloads_per_day_by_version_by_installer_by_type "
        f"WHERE project = '{PACKAGE}' AND date < '{before}' "
        "GROUP BY date ORDER BY date FORMAT TSV"
    )
    response = requests.post(
        CLICKPY_URL,
        params={"user": CLICKPY_USER},
        data=query,
        headers={"User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT,
    )
    if response.status_code != 200:
        raise RuntimeError(f"ClickPy returned HTTP {response.status_code}: {response.text[:300]}")
    rows = []
    for line in response.text.splitlines():
        day, downloads = line.split("\t")
        rows.append((date.fromisoformat(day), int(downloads)))
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", default="data", type=Path)
    parser.add_argument("--before", default=PYPISTATS_START, type=date.fromisoformat,
                        help="backfill days before this date (default: %(default)s, where pypistats history starts)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    rows = fetch_clickpy(args.before)
    if not rows:
        log.error("ClickPy returned no rows for %s before %s", PACKAGE, args.before)
        return 1
    log.info("ClickPy: %d days, %s to %s, %d downloads", len(rows), rows[0][0], rows[-1][0], sum(r[1] for r in rows))

    conn = duckdb.connect()
    conn.execute("CREATE TEMP TABLE backfill (date DATE, downloads BIGINT)")
    conn.executemany("INSERT INTO backfill VALUES (?, ?)", rows)

    months = [m for (m,) in conn.execute("SELECT DISTINCT date_trunc('month', date)::DATE FROM backfill ORDER BY 1").fetchall()]
    written = unchanged = 0
    for month in months:
        target = (args.data_dir / "client_downloads" / "channel=pypi" / f"year={month.year}"
                  / f"month={month.month:02d}" / "client_downloads.parquet")
        if target.exists():
            existing = f"SELECT package, date, dimension, dimension_value, downloads FROM read_parquet('{target}')"
        else:
            existing = ("SELECT NULL::VARCHAR AS package, NULL::DATE AS date, NULL::VARCHAR AS dimension, "
                        "NULL::VARCHAR AS dimension_value, NULL::BIGINT AS downloads WHERE false")
        changed = write_parquet(
            conn,
            f"""
            WITH existing AS ({existing}),
            added AS (
                SELECT ? AS package, date, 'total' AS dimension, NULL::VARCHAR AS dimension_value, downloads
                FROM backfill
                WHERE date_trunc('month', date) = ?
                  AND date NOT IN (SELECT date FROM existing WHERE package = ? AND dimension = 'total')
            )
            SELECT * FROM existing UNION ALL SELECT * FROM added
            ORDER BY package, dimension, dimension_value, date
            """,
            target,
            [PACKAGE, month, PACKAGE],
        )
        written += changed
        unchanged += not changed
    log.info("%d month files written, %d unchanged", written, unchanged)
    return 0


if __name__ == "__main__":
    sys.exit(main())
