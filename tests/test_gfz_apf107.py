"""gfz_apf107.py turns GFZ Potsdam's Kp_ap_Ap_SN_F107_since_1932.txt into IRI's apf107.dat, the
way CHAIN's copy is built, and refuses a malformed or truncated file rather than write a short or
wrong one.  The fixture holds GFZ's real 40-line header and its lines for 2026-11-18..29."""
import datetime as dt
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "gfz_apf107.py"
FIXTURE = ROOT / "tests" / "fixtures" / "gfz_Kp_ap_Ap_SN_F107_excerpt.txt"

# CHAIN's apf107.dat for the same days, except: F10.7 81- and 365-day means span only the 12
# days of the excerpt (94.8), and 2026-11-29 carries GFZ's completed eighth ap (6, so Ap 12)
# where CHAIN's copy froze the nowcast (0, Ap 11).
EXPECTED = """\
 26 11 18  9 15  5  6 12 12  7  6  9-11115.0 94.8 94.8
 26 11 19 39 12  5  5  6  7 15  5 12-11104.3 94.8 94.8
 26 11 20  3  6  4  3  0  3  5  3  3-11100.5 94.8 94.8
 26 11 21 12  3  4  6  3  5  6  4  5-11 96.6 94.8 94.8
 26 11 22  3  3  9  0  0  0  3  6  3-11 91.4 94.8 94.8
 26 11 23  0  0  0  4  2  6  3  5  3-11 88.1 94.8 94.8
 26 11 24  5  0  4  4  2  2  4  5  3-11 86.0 94.8 94.8
 26 11 25 12  6  7  4  0  2  3  3  5-11 84.7 94.8 94.8
 26 11 26  0  7  3  2  3  4  4  9  4-11 85.1 94.8 94.8
 26 11 27  7  3  0  0  0  0  3  9  3-11 88.6 94.8 94.8
 26 11 28 27 12 12 15 22 18 39 18 20-11 97.9 94.8 94.8
 26 11 29 18 22  7  6 12 18  5  6 12-11 99.2 94.8 94.8
"""


def _module():
    spec = importlib.util.spec_from_file_location("gfz_apf107", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _convert(path, *args):
    return subprocess.run([sys.executable, "-I", str(SCRIPT), str(path), *args],
                          capture_output=True, text=True)


def _edited(tmp_path, edit):
    lines = FIXTURE.read_text().splitlines(keepends=True)
    out = tmp_path / "gfz.txt"
    out.write_text("".join(edit(lines)))
    return out


def _set(lines, date, field, value):
    """Replace whitespace field `field` (from 0) of the data line for `date`, right-aligned in
    the same width, so the line keeps GFZ's fixed layout."""
    out = []
    for ln in lines:
        if ln.startswith(date):
            parts = re.split(r"(\s+)", ln.rstrip("\n"))   # fields at even indices
            old = parts[2 * field]
            parts[2 * field - 1] = parts[2 * field - 1][:max(1, len(parts[2 * field - 1]) + len(old) - len(value))]
            parts[2 * field] = value
            ln = "".join(parts) + "\n"
        out.append(ln)
    return out


def test_the_excerpt_converts_to_chains_lines():
    r = _convert(FIXTURE, "--start", "2026-11-18")
    assert r.returncode == 0, r.stderr
    assert r.stdout == EXPECTED


def test_gfz_line_layout_matches_the_generator_used_by_the_updater_tests():
    from tests.test_update_iri_indices import gfz_line
    real = [ln for ln in FIXTURE.read_text().splitlines() if ln.startswith("2026 11 18")][0]
    made = gfz_line(dt.date(2026, 11, 18), [9, 15, 5, 6, 12, 12, 7, 6], 117.7, 115.0,
                    kp=[2.333, 3.0, 1.333, 1.667, 2.667, 2.667, 2.0, 1.667], bsr=(2635, 24),
                    ap_daily=9, sn=108)
    assert made == real


def test_means_are_centred_and_truncated_at_the_ends():
    m = _module()
    vals = list(range(200))
    means = m.window_means(vals, 40)
    assert means[100] == 100            # centred: 60..140
    assert means[0] == 20               # first day: 0..40
    assert means[199] == 179            # last day: 159..199
    assert m.window_means(vals, 182)[199] == (17 + 199) / 2


def test_two_missing_f107_days_inside_the_data_are_interpolated(tmp_path):
    def edit(lines):
        lines = _set(lines, "2026 11 22", 26, "-1.0")
        return _set(lines, "2026 11 23", 26, "-1.0")
    r = _convert(_edited(tmp_path, edit), "--start", "2026-11-18")
    assert r.returncode == 0, r.stderr
    out = r.stdout.splitlines()
    assert out[4] == " 26 11 22  3  3  9  0  0  0  3  6  3-11 93.1 95.0 95.0"
    assert out[5] == " 26 11 23  0  0  0  4  2  6  3  5  3-11 89.5 95.0 95.0"


@pytest.mark.parametrize("field,value", [(22, "-1"), (26, "-1.0")])
def test_an_incomplete_last_day_ends_the_output_before_it(tmp_path, field, value):
    # GFZ's nowcast may list a day before its eighth ap or its noon F10.7 exists.
    r = _convert(_edited(tmp_path, lambda ls: _set(ls, "2026 11 29", field, value)),
                 "--start", "2026-11-18")
    assert r.returncode == 0, r.stderr
    out = r.stdout.splitlines()
    assert len(out) == 11
    assert out[-1].startswith(" 26 11 28 27 12 12 15 22 18 39 18 20-11 97.9")


def _fails(r):
    assert r.returncode != 0
    assert r.stdout == ""
    assert "gfz_apf107" in r.stderr


def test_a_missing_ap_inside_the_data_is_refused(tmp_path):
    _fails(_convert(_edited(tmp_path, lambda ls: _set(ls, "2026 11 22", 17, "-1")),
                    "--start", "2026-11-18"))


def test_a_truncated_last_line_is_refused(tmp_path):
    def cut(lines):
        return lines[:-1] + [lines[-1][:60]]
    _fails(_convert(_edited(tmp_path, cut), "--start", "2026-11-18"))


def test_a_skipped_day_is_refused(tmp_path):
    _fails(_convert(_edited(tmp_path, lambda ls: [ln for ln in ls if not ln.startswith("2026 11 24")]),
                    "--start", "2026-11-18"))


def test_a_garbled_value_is_refused(tmp_path):
    _fails(_convert(_edited(tmp_path, lambda ls: _set(ls, "2026 11 24", 26, "8x.0")),
                    "--start", "2026-11-18"))


def test_a_file_without_gfzs_column_header_is_refused(tmp_path):
    _fails(_convert(_edited(tmp_path, lambda ls: [ln for ln in ls if not ln.startswith("#YYY")]),
                    "--start", "2026-11-18"))


def test_a_file_that_starts_after_the_requested_start_is_refused():
    # Without --start the output must begin 1958-01-01, as CHAIN's does; an excerpt cannot.
    _fails(_convert(FIXTURE))


def test_a_missing_file_is_refused(tmp_path):
    _fails(_convert(tmp_path / "nope.txt"))


def test_an_html_error_page_is_refused(tmp_path):
    page = tmp_path / "gfz.txt"
    page.write_text("<html><body>500 Internal Server Error</body></html>\n")
    _fails(_convert(page, "--start", "2026-11-18"))


def test_an_oversized_number_is_refused_without_a_traceback(tmp_path):
    r = _convert(_edited(tmp_path, lambda ls: _set(ls, "2026 11 24", 24, "9" * 5000)),
                 "--start", "2026-11-18")
    _fails(r)
    assert "Traceback" not in r.stderr


@pytest.mark.parametrize("value", ["0.0", "-0.0"])
def test_a_zero_f107_is_refused(tmp_path, value):
    # GFZ marks a missing flux -1.0; a zero is neither that nor a flux.
    _fails(_convert(_edited(tmp_path, lambda ls: _set(ls, "2026 11 24", 26, value)),
                    "--start", "2026-11-18"))
