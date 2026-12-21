"""A channel's RTP line, read from radiod's anchor pair (ka9q-radio #331).

radiod reports, for every linear channel, which input sample an output RTP
timestamp came from: ANCHOR_INPUT_SAMPLE and ANCHOR_RTP.  The line's origin,

    origin = ANCHOR_INPUT_SAMPLE * out/in - ANCHOR_RTP   (mod 2**32),

counts output samples, and stays put for as long as one channel lives.  A
channel re-created within one radiod run (one INPUT_EPOCH) may come back on a
different line: on fleet-v3100's radiod about one re-creation in six comes
back exactly one block off (AC0G-B4, 2026-12-21).  Comparing the origin before
and after a re-creation measures that move exactly, in samples.  radiod's
(GPS_TIME, RTP_TIMESNAP) pair cannot: its lateness scatters by hundreds of ms.

This module only measures.  The recorder reports the move; the archive
writer's line break (``BinaryArchiveWriter.break_line``) is what keeps the
labels right.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Optional

from .rtp_domain import wrapped_signed32

RTP_MOD = 2 ** 32


@dataclass(frozen=True)
class RecreationLine:
    """One channel's line in one radiod run."""
    epoch: int              # INPUT_EPOCH: the radiod run the anchor belongs to
    origin: Fraction        # output samples, modulo 2**32
    block_out: Fraction     # one radiod block, in output samples


def _int(v) -> Optional[int]:
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v


def line_from_status(status) -> Optional[RecreationLine]:
    """The line a ka9q ``ChannelStatus`` describes, or None when any field
    it needs is missing (an older radiod, a reply before the first block)."""
    if status is None:
        return None
    epoch = _int(getattr(status, "input_epoch", None))
    sample = _int(getattr(status, "anchor_input_sample", None))
    rtp = _int(getattr(status, "anchor_rtp", None))
    out = _int(getattr(status, "output_samprate", None))
    blk = _int(getattr(status, "filter_blocksize", None))
    fs_in = _int(getattr(getattr(status, "frontend", None), "input_samprate", None))
    if None in (epoch, sample, rtp, out, blk, fs_in) or out <= 0 or fs_in <= 0 or blk <= 0:
        return None
    ratio = Fraction(out, fs_in)
    return RecreationLine(epoch=epoch,
                          origin=(sample * ratio - rtp) % RTP_MOD,
                          block_out=blk * ratio)


def move_samples(before: Optional[RecreationLine],
                 after: Optional[RecreationLine]) -> Optional[Fraction]:
    """How far the line moved, in output samples, signed: positive when the
    origin moved later.  None when either line is unknown or the two belong to
    different radiod runs (a restart renumbers the input; no move is defined)."""
    if before is None or after is None or before.epoch != after.epoch:
        return None
    d = after.origin - before.origin
    whole = math.floor(d)
    # The whole samples fold through the shared signed helper; the fraction
    # (an origin need not fall on a whole output sample) rides along.
    return wrapped_signed32(whole) + (d - whole)
