"""WWVB's arrival times go on record wherever WWVB decodes.

The switch was `[wwvb] feed_fusion`, off in the template, so every station's
own config says `false` because the template did, not because anyone chose it.
The name promised something else too: fusion leaves WWVB out by rule.
`arrival_rows` replaces it, on unless a station turns it off.
"""
import inspect
import re
from pathlib import Path

import pytest

from hf_timestd.core.wwvb_fusion import arrival_rows_wanted

REPO = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("cfg, wanted", [
    ({}, True),
    ({"feed_fusion": False}, True),          # what the old template wrote everywhere
    ({"feed_fusion": True}, True),
    ({"arrival_rows": True}, True),
    ({"arrival_rows": False}, False),
    ({"arrival_rows": False, "feed_fusion": True}, False),
])
def test_on_unless_a_station_turns_it_off(cfg, wanted):
    assert arrival_rows_wanted(cfg) is wanted


def test_the_recorder_asks_this_question():
    from hf_timestd.core import core_recorder_v2
    src = inspect.getsource(core_recorder_v2)
    assert re.search(r"if arrival_rows_wanted\(cfg\):\s+try:\s+self\._setup_wwvb_fusion_feed\(", src)
    assert "get('feed_fusion'" not in src


def test_the_template_no_longer_writes_the_old_switch():
    text = (REPO / "config" / "timestd-config.toml.template").read_text()
    assert not re.search(r"^\s*feed_fusion\s*=", text, re.M)
    assert re.search(r"^# arrival_rows = true$", text, re.M)
