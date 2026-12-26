"""Six-minute symbols, checked against the tables NIST printed."""

import numpy as np
import pytest

from hf_timestd.core.wwvb_extended import (
    TIMING_WORD, decode_extended, slot_and_dst, symbol_bits,
)

SEQ1 = (
    "1111111001101101010100010010011001111000111"
    "0111010111101001011001010011100100011000101"
    "11000010000110100000111110110000001010110"
)
SEQ2 = (
    "1111110011011010101000100100110011110001110"
    "1110101111010010110010100111001000110001011"
    "10000100001101000001111101100000010101101"
)


def text(bits):
    return "".join(map(str, bits))


def test_the_two_sequences_nist_prints():
    assert text(symbol_bits(1)[:127]) == SEQ1
    assert text(symbol_bits(2)[:127]) == SEQ2


def test_symbol_layout():
    s = symbol_bits(57)
    assert len(s) == 360 and len(TIMING_WORD) == 106
    assert s[127:233] == TIMING_WORD
    assert s[233:] == s[:127][::-1]


OFF, ON, BEGINS, ENDS = (0, 0), (1, 1), (1, 0), (0, 1)


@pytest.mark.parametrize("hhmm,off,on,begins,ends", [
    ("00:10", 1, 2, 1, 2), ("03:40", 15, 16, 15, 16),
    ("04:10", 17, 18, 97, 98), ("10:40", 43, 44, 123, 124),
    ("11:10", 45, 46, 46, 45), ("13:10", 53, 54, 54, 53),
    ("23:40", 95, 96, 96, 95),
])
def test_table_11(hhmm, off, on, begins, ends):
    h, m = map(int, hhmm.split(":"))
    for number, state in ((off, OFF), (on, ON), (begins, BEGINS), (ends, ENDS)):
        slot, dst = slot_and_dst(number)
        assert 10 + 30 * slot == 60 * h + m
        assert state in dst


def received(number, start, total, noise, seed=0):
    rng = np.random.default_rng(seed)
    bits = rng.integers(0, 2, total)
    if number:
        bits[start:start + 360] = symbol_bits(number)
    z = (1 - 2.0 * bits) * np.exp(1j * 2.1)
    return z + noise * (rng.standard_normal(total) + 1j * rng.standard_normal(total)) / 2 ** 0.5


def test_finds_every_symbol():
    for n in range(1, 125):
        got = decode_extended(received(n, 37, 460, 0.3, n))
        assert (got.number, got.second_index) == (n, 37)


def test_works_with_noise_stronger_than_signal():
    hits = [decode_extended(received(53, 40, 460, 2.0, s)) for s in range(40)]
    right = [h for h in hits if h and (h.number, h.second_index) == (53, 40)]
    assert len(right) >= 36
    assert all(h is None or (h.number, h.second_index) == (53, 40) for h in hits)


def test_ordinary_frames_and_noise_give_nothing():
    assert all(decode_extended(received(0, 0, 460, 0.3, s)) is None for s in range(40))
    assert all(decode_extended(received(0, 0, 460, 50.0, s)) is None for s in range(40))


def test_too_short():
    assert decode_extended(np.ones(300, complex)) is None
