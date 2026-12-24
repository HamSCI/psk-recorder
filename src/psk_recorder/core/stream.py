"""ChannelSink: per-channel Ring + SlotWorker driven by MultiStream callbacks.

One ChannelSink per (mode, frequency). The sink owns no socket and no
thread of its own for RTP reception — it receives sample batches via
the `on_samples` callback that a shared `MultiStream` dispatches after
demultiplexing by SSRC.

Timing model (anchor-once, sample-count projection — 2026-05-13).

  1. On the FIRST on_samples batch, we read one wall-clock anchor and
     save the corresponding total_samples_delivered counter.  Preferred
     source: ka9q.rtp_to_wallclock(first_rtp, channel_info), which gives
     us radiod's GPS_TIME / RTP_TIMESNAP snapshot — and hf-timestd's
     chain_delay_correction_ns if hf-timestd is publishing.  Fallback
     when channel_info is unavailable: `time.time()` minus n/sample_rate.

  2. Every subsequent batch's UTC is computed by pure sample-count
     projection from the anchor:
         utc_of_first = anchor_utc + (total_delivered - n - anchor_total) / sr
     No wall-clock re-reads. No channel_info refreshes.  This mirrors
     the wspr-recorder BandRecorder design (grid-propagated minute
     wallclocks via `first_wallclock + 60 * minute_count`) and is what
     guarantees every WAV / slot has exactly the same sample count
     and identical alignment to its predecessors.

Previous design (rtp_to_wallclock per batch, with channel_info refresh
on stream-restored) re-anchored the timing whenever a multicast gap
recovered.  Each refresh adopted radiod's then-current view of UTC,
introducing a wall-clock dependency that occasionally cascaded into
"decodes=N/N but spots=0" states (B4-100, 2026-05-13: PSK silently
fell from 275 spots/min to 0 over a few minutes; stop+start was the
only known cure).  The anchor-once model removes the silent-degradation
surface entirely.

Per METROLOGY.md §4.5 RTP-reference invariant, the recorder does not
diagnose timing health on its own — that is hf-timestd's job.  If the
host clock is badly wrong at anchor time, decode rate goes to zero and
the operator sees the symptom through the standard decode-health
signal (psk decodes_ok/decodes_total + sigmond's wav_snapshot), not
through any client-side wall-clock comparison.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Optional

import numpy as np

from ka9q import SlotClock, SlotClockDesyncError

from psk_recorder.config import FT4_CADENCE_SEC, FT8_CADENCE_SEC
from hamsci_dsp.timing import AnchorUTC, AuthorityReader
from psk_recorder.core.ring import Ring
from psk_recorder.core.slot import SlotWorker, SETTLE_SEC

logger = logging.getLogger(__name__)

RING_SECONDS = 60.0


def _stream_break(quality) -> Optional[str]:
    """Why this delivery breaks the stream's line, or None when it continues
    it.  ka9q-python 3.31 marks the first delivery of a new epoch
    (``epoch_start``, ``epoch_reason``); the first epoch of a stream
    (``start``) is no break.  ka9q-python 3.30 has no epochs: there the
    break shows as a STREAM_INTERRUPTION gap, and the delivery carrying it
    starts at the first packet after the break."""
    if getattr(quality, "epoch_start", False):
        reason = getattr(quality, "epoch_reason", "") or ""
        if reason and reason != "start":
            return reason
    for gap in getattr(quality, "batch_gaps", None) or ():
        source = getattr(gap, "source", None)
        if getattr(source, "value", source) == "stream_interruption":
            return "stream_interruption"
    return None


class ChannelSink:
    """Ring + SlotWorker for one channel, fed by MultiStream callbacks."""

    def __init__(
        self,
        mode: str,
        frequency_hz: int,
        sample_rate: int,
        preset: str,
        encoding: int,
        spool_dir: Path,
        log_fd,
        decoder_path: str,
        keep_wav: bool = False,
        authority_reader: Optional[AuthorityReader] = None,
        decoder_kind: str = "decode_ft8",
        spool_spots: bool = False,
        decoder_depth: int = 3,
        decoder_jt9_args=(),
        jt9_decoder=None,
    ):
        self._mode = mode
        self._frequency_hz = frequency_hz
        self._sample_rate = sample_rate
        self._preset = preset
        self._encoding = encoding

        cadence = FT4_CADENCE_SEC if mode == "ft4" else FT8_CADENCE_SEC

        self._ring = Ring(
            max_seconds=RING_SECONDS,
            sample_rate=sample_rate,
        )

        # Epoch-aligned, RTP-referenced slot timing.  The clock is anchored
        # off radiod's GPS-true RTP timestamp (on_samples) and harvested by
        # the SlotWorker thread; the lock guards the shared clock state.
        self._clock = SlotClock(
            cadence_sec=cadence, sample_rate=sample_rate, settle_sec=SETTLE_SEC,
        )
        self._clock_lock = threading.Lock()
        # RTP timestamp just past the newest delivered sample (the clock's
        # high-water mark).  Written by on_samples, read by the SlotWorker.
        self._latest_rtp: Optional[int] = None

        self._slot_worker = SlotWorker(
            ring=self._ring,
            mode=mode,
            frequency_hz=frequency_hz,
            cadence_sec=cadence,
            spool_dir=spool_dir / mode,
            log_fd=log_fd,
            decoder_path=decoder_path,
            clock=self._clock,
            get_latest_rtp=lambda: self._latest_rtp,
            clock_lock=self._clock_lock,
            get_anchor_utc_now=self._anchor_utc_now,
            decoder_kind=decoder_kind,
            keep_wav=keep_wav,
            spool_spots=spool_spots,
            decoder_depth=decoder_depth,
            decoder_jt9_args=decoder_jt9_args,
            on_timing_fault=self._on_wallclock_timing_fault,
            on_desync=self._reset_timing,
            jt9_decoder=jt9_decoder,
        )

        self._total_delivered: int = 0
        # Deliveries that broke the stream's line (a new epoch, or a
        # STREAM_INTERRUPTION gap on ka9q-python 3.30); each re-anchors.
        self.stream_breaks: int = 0
        # ChannelInfo carrying gps_time / rtp_timesnap / chain_delay — used to
        # map RTP→UTC ONCE at anchor time (and again only at a genuine stream
        # restart, via on_stream_restored).  We do NOT re-read it per batch to
        # second-guess the grid: SlotClock's grid is RTP-driven and drift-
        # immune, so we defer to radiod's RTP and never re-anchor on status
        # jitter.
        self._channel_info = None
        # Holds the first anchor until radiod's pair is recent (FreshPairGate).
        from hamsci_dsp.timing import FreshPairGate
        self._pair_gate = FreshPairGate()
        # Diagnostic: how the current SlotClock anchor was derived.
        self._anchor_source: str = ""        # "rtp_to_utc[+authority]" | "wallclock_fallback"
        # The anchor itself — its UTC is the wrap hint for every re-pin, and
        # its snapshot is what the §3 timing_authority_applied report
        # describes (the registration the labels ride, not a fresh read).
        self._anchor: Optional[AnchorUTC] = None
        # The fixed RTP reference the ring + grid are keyed to (set once at the
        # first anchor; reset only on a genuine stream restart).
        self._anchor_rtp: Optional[int] = None
        # §18 authority reader — supplies the dynamic RTP→UTC offset.
        self._reader = authority_reader if authority_reader is not None else AuthorityReader()

    def _anchor_utc_now(self) -> Optional[float]:
        """Current UTC of the FIXED ``_anchor_rtp`` per radiod's live
        ``rtp_to_utc`` + §18 authority offset, or None if not yet anchored /
        no channel_info.

        This is the slide-follow hook.  ``_anchor_rtp`` never moves (so the
        ring stays valid), but radiod's RTP↔UTC mapping slowly slides; the
        SlotWorker calls this each tick and re-pins every slot's RTP window to
        the *current* mapping, so the windows track the slide instead of
        freezing.  It is a smooth, sub-sample nudge — NOT the per-batch
        compare-and-flush re-anchor that stormed.
        """
        if self._anchor_rtp is None or self._channel_info is None:
            return None
        from ka9q import rtp_to_utc
        from hamsci_dsp.timing import acquire_anchor_utc
        # The wrap hint must be the anchor's OWN instant, never "now": the
        # anchor RTP is fixed and ages, and once it is older than P/2
        # (49.7 h at 12 kHz) a "now" hint picks the wrong wrap epoch and the
        # whole grid jumps by one period.  AC0G-B4 2026-09-08: +99.42 h,
        # ~24k empty slots per channel, 136 spots uploaded four days ahead.
        anchor = self._anchor
        a = acquire_anchor_utc(
            first_rtp=self._anchor_rtp,
            channel_info=self._channel_info,
            rtp_to_utc=rtp_to_utc,
            authority_reader=self._reader,
            sample_rate=self._sample_rate,
            anchor_hint_utc=anchor.utc if anchor is not None else None,
        )
        return a.utc if a.rtp_referenced else None

    @property
    def anchor(self) -> Optional[AnchorUTC]:
        """The anchor the SlotClock is pinned to (None until the first batch
        or after a reset).  Its ``timing_authority_applied()`` is this
        channel's honest §3 report."""
        return self._anchor

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def frequency_hz(self) -> int:
        return self._frequency_hz

    def stats_snapshot(self) -> dict:
        sw = self._slot_worker
        return {
            "mode": self._mode,
            "freq": self._frequency_hz,
            # Delivery progress is the health signal the recovery ladder
            # reads.  A sink whose delivered count stops advancing is not
            # receiving, whatever its thread is doing -- exactly the state
            # a radiod restart leaves behind, since the SSRC it was
            # reading no longer exists.
            "delivered": self._total_delivered,
            "stream_breaks": self.stream_breaks,
            "decodes_ok": sw.decodes_ok,
            "decodes_fail": sw.decodes_fail,
            "slots_empty": sw.slots_empty,
        } | dict(zip(("inflight", "oldest_inflight_s"), sw.inflight_snapshot()))

    def start(self) -> None:
        self._slot_worker.start()
        logger.info(
            "%s %d Hz: sink started (sr=%d)",
            self._mode.upper(), self._frequency_hz, self._sample_rate,
        )

    def stop(self) -> None:
        self._slot_worker.stop()
        logger.info(
            "%s %d Hz: sink stopped (total_delivered=%d)",
            self._mode.upper(), self._frequency_hz, self._total_delivered,
        )

    def set_channel_info(self, channel_info) -> None:
        """Attach the ChannelInfo carrying gps_time/rtp_timesnap/chain_delay.

        Called by the recorder right after multi.add_channel() returns.
        Without it, on_samples falls back to wall-clock anchoring (the
        old broken path) and logs a one-time warning per channel.
        """
        self._channel_info = channel_info

    def on_samples(self, samples: np.ndarray, quality) -> None:
        """MultiStream callback — feed the RTP-referenced SlotClock + ring.

        Each batch is tagged with the absolute sample offset of its FIRST
        sample, derived from radiod's GPS-true RTP timestamp
        (``quality.last_rtp_timestamp``) via the shared ``ka9q.SlotClock`` —
        NOT from a delivered-sample-count projection.  This is the fix for
        the long-standing "decodes=N/N but spots=0" drift (the audio handed
        to the decoder now always lines up with the RTP grid point its WAV
        is labelled with).  The slot harvesting + WAV write happen on the
        SlotWorker thread; here we only anchor (once) and push.
        """
        n = len(samples)
        if n == 0:
            return
        last_rtp = getattr(quality, "last_rtp_timestamp", None)
        if not last_rtp:
            # No RTP timestamp yet (pre-first-packet) — nothing to anchor to.
            return
        last_rtp = int(last_rtp) & 0xFFFFFFFF
        # RTP timestamp of this batch's first sample.  ka9q-python names it
        # (delivered_rtp_start, from the resequencer's own emission count,
        # fills included).  Without it the batch ends ~at the last packet's
        # timestamp, so first sample = last_rtp - n: that packet is the last
        # RECEIVED, which runs ahead while the resequencer holds packets
        # (client audit 2026-11-29, 2.3 item 4).  Either way every batch is
        # pinned to a true GPS-stamped RTP value; nothing accumulates.
        delivered = getattr(quality, "delivered_rtp_start", None)
        if delivered is not None:
            batch_first_rtp = int(delivered) & 0xFFFFFFFF
        else:
            batch_first_rtp = (last_rtp - n) & 0xFFFFFFFF

        # A delivery that does not continue the last one: SlotClock would
        # keep the old line's high-water, and a backward jump would harvest
        # nothing until the new line passed it.  Re-anchor on this delivery.
        why = _stream_break(quality)
        if why is not None and self._anchor_rtp is not None:
            self.stream_breaks += 1
            logger.warning(
                "%s %d Hz: stream broke (%s); re-anchoring on this batch",
                self._mode.upper(), self._frequency_hz, why,
            )
            self._reset_timing()

        # Right after a radiod restart the pair held may predate it; an anchor
        # on it would mislabel every slot.  Drop this batch and ask again.
        if not self._clock.anchored and not self._pair_gate.ready(self._channel_info):
            return

        try:
            with self._clock_lock:
                if not self._clock.anchored:
                    anchor = self._anchor_utc_for(batch_first_rtp, n)
                    anchor_utc, source = anchor.utc, anchor.source
                    self._clock.anchor(batch_first_rtp, anchor_utc)
                    self._anchor = anchor
                    self._anchor_source = source
                    # The fixed RTP reference for the ring + the slide-follow
                    # re-pin (see _anchor_utc_now).  Set once; only changes on a
                    # genuine stream restart (on_stream_restored resets the clock).
                    self._anchor_rtp = batch_first_rtp
                    logger.info(
                        "%s %d Hz: SlotClock anchored via %s",
                        self._mode.upper(), self._frequency_hz, source,
                    )
                start_off = self._clock.offset_of_rtp(batch_first_rtp)
        except SlotClockDesyncError as exc:
            # F18: recover like SlotClock.advance() — drop the anchor (and
            # the ring: its offsets live in the dead reference space) and
            # re-anchor on the next batch, instead of letting the desync
            # propagate up through MultiStream's receive thread.
            logger.error(
                "%s %d Hz: SlotClock desync in on_samples — %s; dropping "
                "anchor + ring to force a clean re-anchor",
                self._mode.upper(), self._frequency_hz, exc,
            )
            self._reset_timing()
            return

        self._ring.push(samples, start_off)
        self._latest_rtp = last_rtp
        self._total_delivered += n

    def _anchor_utc_for(self, rtp_ts: int, n: int) -> AnchorUTC:
        """Map ``rtp_ts`` -> UTC via the suite-shared anchor helper.

        Preferred: radiod's GPS/RTP timebase (``ka9q.rtp_to_utc``) plus the
        hf-timestd §18 dynamic RTP→UTC offset.  Fallback: the host wall clock
        naming this batch's first sample (``n`` samples back).  The logic lives
        once in ``hamsci_dsp.timing.acquire_anchor_utc`` so every sigmond
        recorder anchors identically — no per-client copies to drift.
        """
        from ka9q import rtp_to_utc
        from hamsci_dsp.timing import acquire_anchor_utc
        a = acquire_anchor_utc(
            first_rtp=rtp_ts,
            channel_info=self._channel_info,
            rtp_to_utc=rtp_to_utc,
            authority_reader=self._reader,
            samples_behind=n,
            sample_rate=self._sample_rate,
        )
        return a

    def on_stream_dropped(self, reason: str) -> None:
        logger.warning(
            "%s %d Hz: stream dropped — %s",
            self._mode.upper(), self._frequency_hz, reason,
        )

    def on_stream_restored(self, channel_info) -> None:
        # Re-anchor on stream restoration.  MultiStream only fires this
        # callback after _drop_timeout_sec (default 15s) of silence AND
        # a successful ensure_channel() — i.e. a real radiod restart or
        # comparable outage, never a sub-second multicast hiccup.  On
        # such a restart, MultiStream resets ``slot.quality =
        # StreamQuality()``, so ``quality.total_samples_delivered``
        # restarts at 0.  Holding the pre-restart anchor across that
        # discontinuity produces wildly negative ``delta_samples`` in
        # on_samples(), every projected UTC misses every slot window,
        # and decodes silently fall to 0/0 forever (observed B4-100
        # 2026-05-14: radiod bounced at 20:13/20:14, every band silent
        # for 3 h until manual stop+start).
        #
        # The original comment here cited "mistuning after a multicast
        # hiccup", but MultiStream's 15s threshold makes that scenario
        # impossible to reach via this callback — transient packet loss
        # never fires on_stream_restored.  Re-anchoring is the
        # intended behavior.
        self._channel_info = channel_info
        self._reset_timing()
        logger.info(
            "%s %d Hz: stream restored — re-anchoring on next batch",
            self._mode.upper(), self._frequency_hz,
        )

    def _reset_timing(self) -> None:
        """Drop the SlotClock anchor + ring so the next batch re-anchors
        from radiod's live channel_info (the StatusListener keeps it
        fresh — audit F19).  Shared recovery for on_stream_restored and
        the SlotClockDesyncError guards (audit F18); mirrors the reset
        SlotClock.advance() forces internally on the same exception.
        """
        with self._clock_lock:
            self._clock.reset()
        self._ring.clear()
        self._latest_rtp = None
        self._anchor_source = ""
        self._anchor_rtp = None
        self._anchor = None
        # New RTP reference space -> the SlotWorker must re-seed its boundary.
        self._slot_worker.reset_boundary()

    def _on_wallclock_timing_fault(self, early_by_sec: float) -> None:
        """Wall-clock slot guard recovery (SlotWorker._wallclock_guard).

        Harvested slots are finishing before their nominal end — the
        RTP→UTC anchor runs ahead of true UTC (B4 2026-07-23: anchors
        grabbed during radiod startup were +10 min ahead; zero decodes,
        so no dt-based guard could see it).  Recover with the same reset
        as on_stream_restored, but keep the existing channel_info: the
        StatusListener refreshes its (gps_time, rtp_timesnap) in place,
        so the next batch re-anchors off radiod's LIVE mapping rather
        than the corrupt startup snapshot.  If the fresh anchor is also
        bad, the guard re-fires (strike pacing bounds the loop) and each
        firing is a LOUD announced incident, never a silent stall.
        """
        self._reset_timing()
        logger.error(
            "%s %d Hz: wall-clock timing fault (%.1fs ahead) — anchor "
            "dropped; re-anchoring on next batch from live channel_info",
            self._mode.upper(), self._frequency_hz, early_by_sec,
        )

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def frequency_hz(self) -> int:
        return self._frequency_hz

    @property
    def preset(self) -> str:
        return self._preset

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def encoding(self) -> int:
        return self._encoding
