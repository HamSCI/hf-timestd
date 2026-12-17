"""Encoding names go through ka9q.parse_encoding, the one parser.

Two private copies here disagreed: "s16" read as S16BE in one and as "no
encoding" in the other, and "no encoding" leaves radiod on its S16 preset
while the recorder reads floats.
"""
import re
from pathlib import Path

import pytest
from ka9q import Encoding

SOURCE = Path(__file__).resolve().parents[1] / "src/hf_timestd"


def test_no_private_table_of_encoding_names():
    copies = [str(p.relative_to(SOURCE)) for p in SOURCE.rglob("*.py")
              if re.search(r"""['"]s16[bl]e['"]\s*:""", p.read_text(), re.I)]
    assert not copies, f"use ka9q.parse_encoding instead: {copies}"


def _parsers():
    from hf_timestd.channel_manager import ChannelManager
    from hf_timestd.core.core_recorder_v2 import CoreRecorderV2
    return [ChannelManager._encoding_to_int, CoreRecorderV2._resolve_encoding]


@pytest.mark.parametrize("which", [0, 1])
def test_both_callers_read_names_alike(which, caplog):
    parse = _parsers()[which]
    assert parse("F32") == parse("float") == Encoding.F32LE
    assert parse("s16") == Encoding.S16BE
    assert parse("F16") == Encoding.F16LE
    assert parse("flaot") == Encoding.F32LE
    assert "flaot" in caplog.text
