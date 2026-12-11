"""Build data/rba_f11_hist.csv: RBA daily exchange rates before the current
F11.1 file, from the RBA's historical daily spreadsheets.

The RBA's current F11.1 CSV (data/rba_f11.csv, kept fresh by rba_refresh.py)
starts on 3 January 2023. Older daily rates are published only as .xls files,
one per period, on https://www.rba.gov.au/statistics/historical-data.html
("Exchange Rates – Daily"). This script turns those into one CSV in the same
shape as F11.1 — same columns, same date format — so engine/fx.py reads both
with the same code. The result is static and committed; nothing rebuilds it
at run time.

    pip install xlrd                    # .xls reader, needed only here
    python rba_history.py               # download the files, rebuild the CSV
    python rba_history.py --from DIR    # use .xls files already in DIR

Checks before anything is written:
  * every non-empty rate cell is a number, or one of the RBA's markers for
    "no rate that day" ("Closed", "--", "N/A", or a rate of 0), which become
    empty cells;
  * every rate is finite and positive, dates strictly increase across files;
  * the periods follow one another and end before data/rba_f11.csv starts,
    with no USD gap, the one into data/rba_f11.csv included, longer than the
    engine bridges (engine.fx.MAX_BACKTRACK_DAYS);
  * the RBA's own spreadsheet of the current period (2023-current.xls),
    read the same way, matches data/rba_f11.csv on every date and currency —
    a check that this reader reproduces the RBA's CSV exactly.

Currencies the current F11.1 file does not carry (the pre-euro European
currencies, SAR, SEK) are left out: the engine has no use for them.

Should the RBA move F11.1's start forward, rba_refresh.py refuses the new file
rather than lose the rates it drops. The RBA would then presumably publish
those years as another historical spreadsheet (say 2023-2026.xls) and rename
the current one. To move them into the history, in one commit: download the
new F11.1 to data/rba_f11.csv by hand (the curl line in the README), add the
new period to PERIODS, point CURRENT_XLS at the new current spreadsheet, and
rebuild. The continuity check needs the new data/rba_f11.csv in place first.
"""
from __future__ import annotations

import argparse
import csv
import io
import math
import os
import sys
import tempfile
import urllib.request
from datetime import date

from engine.fx import _HEADER_TO_CCY, DATA_FILE, HIST_FILE, MAX_BACKTRACK_DAYS, RbaRates

BASE_URL = "https://www.rba.gov.au/statistics/tables/xls-hist/"
PERIODS = ["1983-1986", "1987-1990", "1991-1994", "1995-1998", "1999-2002", "2003-2006",
           "2007-2009", "2010-2013", "2014-2017", "2018-2022"]
CURRENT_XLS = "2023-current"          # used only to check the reader against the CSV
USER_AGENT = "ibkr-tax-report (+https://github.com/chrisudf/ibkr-tax-report)"
MAX_BYTES = 5 * 1024 * 1024           # each real file is under 1 MB
NO_RATE = {"closed", "--", "n/a", "na"}
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class BuildError(Exception):
    pass


def fmt_date(d: date) -> str:
    """F11.1's date format (04-Jan-2023), without depending on the locale."""
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def fmt_rate(v: float) -> str:
    """The rate as the RBA publishes it. Some cells in the older spreadsheets
    hold a binary value a hair off the published figure (6.6754999999999995
    for 6.6755); 12 significant digits is far more than any rate carries (at
    most 4 decimals) and drops that noise."""
    return f"{v:.12g}"


# ------------------------------------------------------------ reading .xls


def read_xls(path: str) -> tuple[list[str], list[tuple[date, list[object]]]]:
    """The Data sheet as (Title-row headers, [(date, [cell values...])]).
    Cell values are floats, strings or None; column 0 (the date) is dropped
    from the values, so values[i] belongs to headers[i + 1]."""
    import xlrd   # noqa: PLC0415 — only this script needs it

    book = xlrd.open_workbook(path)
    sheet = book.sheet_by_name("Data")
    first_col = [str(v).strip() for v in sheet.col_values(0)]
    if "Title" not in first_col or "Series ID" not in first_col:
        raise BuildError(f"{os.path.basename(path)}: no Title / Series ID rows")
    headers = [str(v).strip() for v in sheet.row_values(first_col.index("Title"))]
    rows = []
    for r in range(first_col.index("Series ID") + 1, sheet.nrows):
        c0 = sheet.cell(r, 0)
        if c0.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
            continue
        if c0.ctype != xlrd.XL_CELL_DATE:
            raise BuildError(f"{os.path.basename(path)} row {r + 1}: "
                             f"{c0.value!r} where a date was expected")
        d = xlrd.xldate_as_datetime(c0.value, book.datemode).date()
        values: list[object] = []
        for c in range(1, sheet.ncols):
            cell = sheet.cell(r, c)
            if cell.ctype == xlrd.XL_CELL_NUMBER:
                values.append(float(cell.value))
            elif cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                values.append(None)
            else:
                values.append(str(cell.value))
        rows.append((d, values))
    return headers, rows


# ------------------------------------------------------------ building


def current_columns(path: str = DATA_FILE) -> list[list[str]]:
    """The header rows of the bundled F11.1 file that describe its columns
    (Title, Units, Series ID), so the history has exactly the same columns."""
    keep = {"Title", "Units", "Series ID"}
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = [r for r in csv.reader(fh) if r and r[0].strip() in keep]
    if [r[0].strip() for r in rows] != ["Title", "Units", "Series ID"]:
        raise BuildError(f"{path}: expected Title, Units and Series ID rows")
    return rows


def clean(value: object, where: str) -> float | None:
    """A rate cell as a float, or None for the RBA's "no rate" markers. A rate
    of 0 is one of them: the spreadsheets hold four, each between two normal
    days (TWD 9 Sep 1991; SDR 5 Jul 1994, 17 Jan and 21 Feb 1995)."""
    if value is None:
        return None
    if isinstance(value, str):
        if value.strip().lower() in NO_RATE or not value.strip():
            return None
        raise BuildError(f"{where}: unexpected text {value!r}")
    v = float(value)
    if v == 0:
        return None
    if not (math.isfinite(v) and v > 0):
        raise BuildError(f"{where}: invalid rate {v}")
    return v


def build_rows(sources: list[tuple[str, list[str], list[tuple[date, list[object]]]]],
               columns: list[str]) -> tuple[list[tuple[date, list[float | None]]], dict]:
    """Merge the periods into rows over `columns` (Title-row headers, without
    the leading "Title"). Returns the rows and, per source, the headers that
    were dropped because the current file does not carry them."""
    out: list[tuple[date, list[float | None]]] = []
    dropped: dict[str, list[str]] = {}
    for name, headers, rows in sources:
        index = {h: i - 1 for i, h in enumerate(headers) if i > 0 and h}
        missing = [h for h in columns if h not in index]
        dropped[name] = sorted(h for h in index if h not in columns)
        for d, values in rows:
            if out and d <= out[-1][0]:
                raise BuildError(f"{name}: {d} does not follow {out[-1][0]}")
            vals = [None if h in missing else clean(values[index[h]] if index[h] < len(values)
                                                     else None, f"{name} {d} {h}")
                    for h in columns]
            if any(v is not None for v in vals):
                out.append((d, vals))
    return out, dropped


def check_continuity(rows: list[tuple[date, list[float | None]]], columns: list[str],
                     next_start: date) -> None:
    """No USD gap the engine could not bridge, and the history must end just
    before the current file starts."""
    usd = columns.index("A$1=USD")
    days = [d for d, vals in rows if vals[usd] is not None]
    for a, b in zip(days, days[1:] + [next_start]):
        if (b - a).days > MAX_BACKTRACK_DAYS + 1:
            raise BuildError(f"USD gap from {a} to {b} is longer than the engine bridges "
                             f"({MAX_BACKTRACK_DAYS} days)")
    if days[-1] >= next_start:
        raise BuildError(f"history ends {days[-1]}, not before {DATA_FILE} starts ({next_start})")


def render(rows: list[tuple[date, list[float | None]]], header_rows: list[list[str]],
           periods: list[str]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")     # as git stores data/rba_f11.csv
    w.writerow(["F11.1  EXCHANGE RATES - HISTORICAL DAILY (built by rba_history.py)"])
    w.writerow(header_rows[0])                 # Title
    w.writerow(header_rows[1])                 # Units
    w.writerow(["Source", f"RBA historical daily exchange rates {periods[0]} to "
                          f"{periods[-1]}: {BASE_URL}"])
    w.writerow(header_rows[2])                 # Series ID
    for d, vals in rows:
        w.writerow([fmt_date(d)] + ["" if v is None else fmt_rate(v) for v in vals])
    return buf.getvalue()


def check_reader_against_current_csv(xls_path: str, columns: list[str]) -> int:
    """Read the RBA's 2023-current spreadsheet with the same code and compare
    it with the bundled F11.1 CSV wherever both have a date. Returns the number
    of values compared."""
    headers, raw = read_xls(xls_path)
    rows, _ = build_rows([(CURRENT_XLS, headers, raw)], columns)
    csv_rates = RbaRates([DATA_FILE]).rates
    compared = 0
    for d, vals in rows:
        for h, v in zip(columns, vals):
            ccy = _HEADER_TO_CCY.get(h)
            if not ccy or d not in csv_rates.get("USD", {}):
                continue
            want = csv_rates.get(ccy, {}).get(d)
            if want != v:
                raise BuildError(f"reader check: {h} on {d} is {v} in {CURRENT_XLS}.xls, "
                                 f"{want} in {DATA_FILE}")
            compared += 1
    if compared == 0:
        raise BuildError("reader check: no dates in common with the current CSV")
    return compared


def check_round_trip(path: str, rows: list[tuple[date, list[float | None]]],
                     columns: list[str]) -> int:
    """Load the written file with the engine's own reader: every rate the
    engine uses must come back in its column, on its date, unchanged."""
    loaded = RbaRates([path]).rates
    compared = 0
    for d, vals in rows:
        for h, v in zip(columns, vals):
            ccy = _HEADER_TO_CCY.get(h)
            if not ccy:
                continue
            got = loaded.get(ccy, {}).get(d)
            if (got is None) != (v is None) or (v is not None
                                                and not math.isclose(got, v, rel_tol=1e-12)):
                raise BuildError(f"round trip: {h} on {d} reads back as {got}, "
                                 f"the spreadsheet has {v}")
            compared += v is not None
    return compared


# ------------------------------------------------------------ main


def fetch(name: str, dest_dir: str) -> str:
    path = os.path.join(dest_dir, f"{name}.xls")
    req = urllib.request.Request(BASE_URL + f"{name}.xls", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise BuildError(f"{name}.xls is larger than {MAX_BYTES // (1024 * 1024)} MB")
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--from", dest="src", help="directory holding the .xls files")
    ap.add_argument("-o", "--output", default=HIST_FILE)
    args = ap.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        src = args.src or tmp
        paths = {n: (os.path.join(src, f"{n}.xls") if args.src else fetch(n, tmp))
                 for n in PERIODS + [CURRENT_XLS]}
        missing = [p for p in paths.values() if not os.path.isfile(p)]
        if missing:
            raise BuildError(f"missing: {', '.join(missing)}")
        header_rows = current_columns()
        columns = [h.strip() for h in header_rows[0][1:]]
        sources = [(n,) + read_xls(paths[n]) for n in PERIODS]
        rows, dropped = build_rows(sources, columns)
        first_current = RbaRates([DATA_FILE]).coverage("USD")[0]
        check_continuity(rows, columns, first_current)
        compared = check_reader_against_current_csv(paths[CURRENT_XLS], columns)

    tmp_out = args.output + ".tmp"
    with open(tmp_out, "w", encoding="utf-8", newline="") as fh:
        fh.write(render(rows, header_rows, PERIODS))
    try:
        round_trip = check_round_trip(tmp_out, rows, columns)
        os.replace(tmp_out, args.output)
    finally:
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
    usd = columns.index("A$1=USD")
    usd_days = [d for d, v in rows if v[usd] is not None]
    print(f"wrote {args.output}: {len(rows)} dates, USD {usd_days[0]} to {usd_days[-1]}")
    print(f"round trip: {round_trip} rates read back unchanged")
    print(f"reader check: {compared} values of {CURRENT_XLS}.xls match {DATA_FILE}")
    for name, cols in dropped.items():
        if cols:
            print(f"  {name}: left out {', '.join(cols)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BuildError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
