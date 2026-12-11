"""The bundled RBA history (data/rba_f11_hist.csv) and the pure parts of
rba_history.py, the script that builds it. Reading the RBA's .xls files needs
xlrd, which only that script uses; the build checks its reader against the
RBA's own CSV instead (see rba_history.check_reader_against_current_csv)."""
import csv
import math
from datetime import date, datetime

import pytest

import rba_history
from engine.fx import _HEADER_TO_CCY, DATA_FILE, HIST_FILE, MAX_BACKTRACK_DAYS, RbaRates
from rba_history import BuildError


def _data_rows(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return [r for r in csv.reader(fh) if r and r[0][:2].isdigit()]


# ---------------------------------------------------------------- the bundled file


def test_bundled_history_is_sound():
    days = [datetime.strptime(r[0], "%d-%b-%Y").date() for r in _data_rows(HIST_FILE)]
    assert days == sorted(set(days))                   # increasing, no date twice
    hist = RbaRates([HIST_FILE])
    assert hist.coverage("USD") == (date(1983, 12, 12), date(2022, 12, 30))
    for ccy, table in hist.rates.items():
        assert all(math.isfinite(v) and v > 0 for v in table.values()), ccy
    # USD: no gap the engine's backtracking cannot bridge, up to where F11.1 starts
    usd = sorted(hist.rates["USD"])
    f11_first = RbaRates([DATA_FILE]).coverage("USD")[0]
    assert max((b - a).days for a, b in zip(usd, usd[1:] + [f11_first])) \
        <= MAX_BACKTRACK_DAYS + 1


def test_bundled_history_has_only_columns_the_engine_reads():
    with open(HIST_FILE, encoding="utf-8-sig", newline="") as fh:
        (title,) = [r for r in csv.reader(fh) if r and r[0] == "Title"]
    unread = [h.strip() for h in title[1:] if h.strip() not in _HEADER_TO_CCY]
    assert unread == ["Trade-weighted Index May 1970 = 100"]    # as in F11.1 itself


# ---------------------------------------------------------------- the build script


@pytest.mark.parametrize("cell", [None, "", "Closed", "CLOSED", " --", "N/A", 0.0])
def test_no_rate_markers_become_blank(cell):
    assert rba_history.clean(cell, "x") is None


def test_rates_and_bad_cells():
    assert rba_history.clean(0.6775, "x") == 0.6775
    for cell, msg in [("abc", "unexpected text 'abc'"), (-1.0, "invalid rate -1.0"),
                      (float("nan"), "invalid rate nan"), (float("inf"), "invalid rate inf")]:
        with pytest.raises(BuildError, match=msg):
            rba_history.clean(cell, "x")


def test_rows_follow_the_headers_of_each_period():
    """Each period's spreadsheet has its own columns (DEM until 1998, EUR from
    1999): values are picked by header, and unknown headers are reported."""
    cols = ["A$1=USD", "A$1=EUR"]
    early = ("p1", ["Title", "A$1=DEM", "A$1=USD"],
             [(date(1990, 1, 2), [1.5, 0.8]),
              (date(1990, 1, 3), [" --", "Closed"])])          # no rate at all: dropped
    late = ("p2", ["Title", "A$1=EUR", "A$1=USD"], [(date(1999, 1, 4), [0.5175, 0.6195])])
    rows, dropped = rba_history.build_rows([early, late], cols)
    assert rows == [(date(1990, 1, 2), [0.8, None]), (date(1999, 1, 4), [0.6195, 0.5175])]
    assert dropped == {"p1": ["A$1=DEM"], "p2": []}
    with pytest.raises(BuildError, match="does not follow"):
        rba_history.build_rows([late, early], cols)


def test_continuity_up_to_the_current_file():
    cols = ["A$1=USD"]
    rows = [(date(2022, 12, 1), [0.67]), (date(2022, 12, 30), [0.6775])]
    with pytest.raises(BuildError, match="USD gap from 2022-12-01 to 2022-12-30"):
        rba_history.check_continuity(rows, cols, date(2023, 1, 3))
    rba_history.check_continuity(rows[1:], cols, date(2023, 1, 3))
    with pytest.raises(BuildError, match="USD gap from 2022-12-30 to 2023-01-20"):
        rba_history.check_continuity(rows[1:], cols, date(2023, 1, 20))
    with pytest.raises(BuildError, match="history ends 2022-12-30"):
        rba_history.check_continuity(rows[1:], cols, date(2022, 12, 30))


def test_rendered_file_reads_back_through_the_engine(tmp_path):
    header_rows = [["Title", "A$1=USD", "Trade-weighted Index May 1970 = 100", "A$1=EUR"],
                   ["Units", "USD", "Index", "EUR"],
                   ["Series ID", "FXRUSD", "FXRTWI", "FXREUR"]]
    cols = header_rows[0][1:]
    rows = [(date(1998, 12, 31), [0.6127, 54.2, None]),
            (date(1999, 1, 4), [0.6194999999999999, 54.6, 0.5175])]   # float noise as in the .xls
    p = tmp_path / "hist.csv"
    p.write_text(rba_history.render(rows, header_rows, ["1995-1998", "1999-2002"]),
                 encoding="utf-8", newline="")
    assert rba_history.check_round_trip(str(p), rows, cols) == 3
    text = p.read_text(encoding="utf-8")
    assert "\n31-Dec-1998,0.6127,54.2,\n04-Jan-1999,0.6195,54.6,0.5175\n" in text
    assert RbaRates([str(p)]).rate("EUR", date(1999, 1, 4)) == (0.5175, date(1999, 1, 4))
    # a column shifted on the way out is caught
    p.write_text(text.replace("0.6195,54.6,0.5175", "0.5175,54.6,0.6195"),
                 encoding="utf-8", newline="")
    with pytest.raises(BuildError, match="round trip: A\\$1=USD on 1999-01-04"):
        rba_history.check_round_trip(str(p), rows, cols)


def test_dates_are_written_as_f11_writes_them():
    assert rba_history.fmt_date(date(1999, 1, 4)) == "04-Jan-1999"
    assert rba_history.fmt_rate(6.6754999999999995) == "6.6755"
    assert rba_history.fmt_rate(10626.0) == "10626"
