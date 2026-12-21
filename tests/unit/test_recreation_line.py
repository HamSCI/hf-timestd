"""radiod's line for one channel, from its anchor pair (ka9q-radio #331).

origin = ANCHOR_INPUT_SAMPLE * out/in - ANCHOR_RTP (mod 2**32), in output
samples.  Within one radiod run (one INPUT_EPOCH) a channel re-created on its
old line keeps its origin; one that comes back a block off moves it by
FILTER_BLOCKSIZE * out/in.  Numbers below are AC0G-B4's: 129.6 Msps in,
12 kHz out, a 20 ms block of 2,592,000 input samples = 240 output samples.
"""
from fractions import Fraction
from types import SimpleNamespace

import pytest

from hf_timestd.core.recreation_line import RecreationLine, line_from_status, move_samples

IN = 129_600_000
OUT = 12_000
L = 2_592_000


def _status(input_sample, rtp, epoch=7, out=OUT, blocksize=L, fs_in=IN):
    return SimpleNamespace(
        input_epoch=epoch, anchor_input_sample=input_sample, anchor_rtp=rtp,
        output_samprate=out, filter_blocksize=blocksize,
        frontend=SimpleNamespace(input_samprate=fs_in))


def test_line_reads_origin_and_block():
    line = line_from_status(_status(10_800_000, 1000))
    assert line == RecreationLine(epoch=7, origin=Fraction(0), block_out=Fraction(240))


def test_same_line_moves_zero():
    a = line_from_status(_status(10_800_000, 1000))
    b = line_from_status(_status(10_800_000 + 5 * L, 1000 + 5 * 240))
    assert move_samples(a, b) == 0


@pytest.mark.parametrize("blocks", [-1, 1])
def test_one_block_off_moves_one_block(blocks):
    a = line_from_status(_status(10_800_000, 1000))
    b = line_from_status(_status(10_800_000 + 9 * L, 1000 + 9 * 240 - blocks * 240))
    assert move_samples(a, b) == blocks * 240
    assert move_samples(a, b) / a.block_out == blocks


def test_move_across_the_rtp_wrap():
    a = line_from_status(_status(10_800_000, 2**32 - 100))
    b = line_from_status(_status(10_800_000 + L, (2**32 - 100 + 240 - 240) % 2**32))
    assert move_samples(a, b) == 240


def test_another_radiod_run_is_no_move():
    a = line_from_status(_status(10_800_000, 1000, epoch=7))
    b = line_from_status(_status(10_800_000, 1000 + 240, epoch=8))
    assert move_samples(a, b) is None


@pytest.mark.parametrize("missing", ["anchor_rtp", "anchor_input_sample",
                                     "output_samprate", "filter_blocksize"])
def test_missing_field_gives_no_line(missing):
    st = _status(10_800_000, 1000)
    setattr(st, missing, None)
    assert line_from_status(st) is None


def test_no_input_rate_or_garbage_gives_no_line():
    st = _status(10_800_000, 1000)
    st.frontend.input_samprate = 0
    assert line_from_status(st) is None
    assert line_from_status(object()) is None
    assert line_from_status(None) is None
    assert move_samples(None, line_from_status(_status(1, 1))) is None


def test_a_fractional_move_keeps_its_fraction_across_the_wrap():
    """An origin need not fall on a whole output sample (out/in = 1/3 here)."""
    a = line_from_status(_status(1, 2**32 - 1, out=1, blocksize=3, fs_in=3))
    b = line_from_status(_status(2, 2**32 - 1, out=1, blocksize=3, fs_in=3))
    assert move_samples(a, b) == Fraction(1, 3)
    assert move_samples(b, a) == Fraction(-1, 3)
