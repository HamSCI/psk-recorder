"""Tests for SlotWorker: clock-driven slot harvesting + decoder lifecycle.

Slot-boundary math now lives in ka9q.SlotClock (see ka9q-python
tests/test_slot_clock.py); these tests cover the SlotWorker's use of it —
harvesting completed slots, extracting their sample window from the ring by
absolute offset, writing the WAV, and the hung-decoder reap path.
"""

import io
import math
import threading
import tempfile
import unittest
from pathlib import Path

import numpy as np

from ka9q import SlotClock

from psk_recorder.core.ring import Ring
from psk_recorder.core.slot import SlotWorker

SR = 12000


def _make_worker(tmpdir, *, mode="ft8", cadence=15.0, ring=None,
                 keep_wav=False, decoder_path="/usr/local/bin/decode_ft8"):
    """Construct a SlotWorker wired to a SlotClock + ring + latest-rtp box."""
    if ring is None:
        ring = Ring(max_seconds=60, sample_rate=SR)
    clock = SlotClock(cadence_sec=cadence, sample_rate=SR, settle_sec=1.5)
    lock = threading.Lock()
    box = {"rtp": None}
    # get_anchor_utc_now returns the current UTC of the fixed anchor_rtp.  In
    # these tests there is no radiod slide, so it is just the anchored utc
    # (None until anchored).  ``box['anchor_utc']`` lets a test simulate a slide.
    def _anchor_utc_now():
        if "anchor_utc" in box:
            return box["anchor_utc"]
        return clock._anchor_utc  # None until clock.anchor() is called
    worker = SlotWorker(
        ring=ring,
        mode=mode,
        frequency_hz=14074000,
        cadence_sec=cadence,
        spool_dir=Path(tmpdir) / mode,
        log_fd=io.BytesIO(),
        decoder_path=decoder_path,
        clock=clock,
        get_latest_rtp=lambda: box["rtp"],
        clock_lock=lock,
        get_anchor_utc_now=_anchor_utc_now,
        keep_wav=keep_wav,
    )
    return worker, clock, ring, box


class SlotHarvestTickTests(unittest.TestCase):
    """tick() harvests a completed slot and writes its WAV."""

    def test_tick_writes_wav_when_slot_complete(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, clock, ring, box = _make_worker(
                tmpdir, keep_wav=True, decoder_path="/nonexistent/decode_ft8")
            # Anchor on a grid point (900000000 % 15 == 0) -> boundary0 @ off 0
            clock.anchor(rtp_timestamp=0, utc=900_000_000.0)
            # Fill 20 s of audio as 0.5 s chunks at contiguous offsets.
            for i in range(40):
                ring.push(np.ones(6000, dtype=np.float32), start_offset=i * 6000)
            # latest RTP = just past newest sample (240000 samples in)
            box["rtp"] = clock.rtp_of_offset(40 * 6000)   # 240000 > 180000+settle

            worker._tick()

            wavs = list((Path(tmpdir) / "ft8").glob("*.wav"))
            self.assertGreaterEqual(len(wavs), 1, "expected a WAV for slot0")
            # filename labels the epoch-aligned slot start (UTC 900000000)
            self.assertTrue(any("_14074.wav" in w.name for w in wavs))

    def test_tick_noop_before_anchor(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, clock, ring, box = _make_worker(tmpdir)
            box["rtp"] = 123456            # latest set, but clock not anchored
            worker._tick()                 # must not raise / must do nothing
            self.assertEqual(
                list((Path(tmpdir) / "ft8").glob("*.wav")), [])

    def test_incomplete_slot_not_harvested(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, clock, ring, box = _make_worker(
                tmpdir, keep_wav=True, decoder_path="/nonexistent/decode_ft8")
            clock.anchor(rtp_timestamp=0, utc=900_000_000.0)
            # only 10 s of data — slot0 (15 s) + settle not yet complete
            for i in range(20):
                ring.push(np.ones(6000, dtype=np.float32), start_offset=i * 6000)
            box["rtp"] = clock.rtp_of_offset(20 * 6000)   # 120000 < 198000
            worker._tick()
            self.assertEqual(
                list((Path(tmpdir) / "ft8").glob("*.wav")), [])


    def test_slot_window_follows_radiod_slide(self):
        """The extracted RTP window must track radiod's RTP↔UTC slide: for the
        SAME clean UTC boundary, a +1 s shift in the anchor's current UTC moves
        the window 1 s (12000 samples) earlier — i.e. we follow radiod instead
        of freezing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, clock, ring, box = _make_worker(
                tmpdir, keep_wav=True, decoder_path="/nonexistent/decode_ft8")
            clock.anchor(rtp_timestamp=0, utc=900_000_000.0)
            for i in range(80):                       # 40 s of audio
                ring.push(np.ones(6000, dtype=np.float32), start_offset=i * 6000)
            box["rtp"] = clock.rtp_of_offset(80 * 6000)   # latest_off = 480000
            captured: list[int] = []
            real = ring.extract_by_offset
            ring.extract_by_offset = lambda off, n: (captured.append(off)
                                                     or real(off, n))
            # No slide: boundary 900000015 → start_off (15 s)*12000 = 180000.
            worker._next_boundary_utc = 900_000_015.0
            box["anchor_utc"] = 900_000_000.0
            worker._tick()
            self.assertIn(180000, captured)
            # radiod's mapping of anchor_rtp slid +1.0 s → window 12000 earlier.
            captured.clear()
            worker._next_boundary_utc = 900_000_015.0
            box["anchor_utc"] = 900_000_001.0
            worker._tick()
            self.assertIn(168000, captured)


class DecodeTimeoutTests(unittest.TestCase):
    """A hung decode_ft8 must be killed + reaped, not leaked forever."""

    def _worker(self, tmpdir, keep_wav=False):
        worker, _clock, _ring, _box = _make_worker(tmpdir, keep_wav=keep_wav)
        return worker

    def test_hung_decode_killed_past_deadline(self):
        import os
        import subprocess
        import time
        with tempfile.TemporaryDirectory() as tmpdir:
            worker = self._worker(tmpdir)
            wav = Path(tmpdir) / "hung.wav"
            wav.write_bytes(b"RIFFfake")
            proc = subprocess.Popen(
                ["sleep", "300"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.addCleanup(SlotWorker._kill_proc, proc)
            fds_before = len(os.listdir("/proc/%d/fd" % os.getpid()))
            worker._pending_procs.append(
                (proc, wav, 0.0, time.monotonic() - 10_000)
            )
            worker._reap_finished()
            time.sleep(0.2)
            self.assertIsNotNone(proc.poll(), "hung proc was not killed")
            self.assertLess(proc.returncode, 0, "expected death by signal")
            self.assertEqual(len(worker._pending_procs), 0, "not dropped from pending")
            self.assertEqual(worker.decodes_fail, 1)
            self.assertFalse(wav.exists(), "spool wav not cleaned up")
            fds_after = len(os.listdir("/proc/%d/fd" % os.getpid()))
            self.assertLessEqual(fds_after, fds_before, "FD leak on kill path")

    def test_in_deadline_decode_left_pending(self):
        import subprocess
        import time
        with tempfile.TemporaryDirectory() as tmpdir:
            worker = self._worker(tmpdir, keep_wav=True)
            wav = Path(tmpdir) / "young.wav"
            wav.write_bytes(b"RIFFfake")
            proc = subprocess.Popen(
                ["sleep", "300"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.addCleanup(SlotWorker._kill_proc, proc)
            worker._pending_procs.append((proc, wav, 0.0, time.monotonic()))
            worker._reap_finished()
            self.assertIsNone(proc.poll(), "in-deadline proc wrongly killed")
            self.assertEqual(len(worker._pending_procs), 1, "in-deadline proc dropped")
            self.assertEqual(worker.decodes_fail, 0, "false failure counted")


class WallClockGuardTests(unittest.TestCase):
    """Wall-clock slot guard: impossibly-early harvests → alarm + recover.

    A complete slot labeled start_utc cannot finish before wall time
    start_utc + cadence; beyond-jitter early completion means the
    RTP→UTC anchor runs ahead of true UTC (B4 2026-07-23: +10 min,
    zero decodes, dt-based guards blind).
    """

    def _guarded_worker(self, tmpdir, threshold=5.0, strikes=3):
        worker, clock, ring, box = _make_worker(tmpdir)
        worker._wallclock_threshold = threshold
        worker._wallclock_max_strikes = strikes
        worker._wallclock_strikes = 0
        fired = []
        worker._on_timing_fault = fired.append
        return worker, fired

    def test_plausible_slot_no_strike(self):
        import time
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, fired = self._guarded_worker(tmpdir)
            # Slot finishing right at its nominal end (started cadence ago).
            start_utc = time.time() - worker._cadence_sec
            self.assertFalse(worker._wallclock_guard(start_utc))
            self.assertEqual(worker._wallclock_strikes, 0)
            self.assertEqual(fired, [])

    def test_late_slot_is_plausible(self):
        import time
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, fired = self._guarded_worker(tmpdir)
            worker._wallclock_strikes = 2
            # Harvest backlog: slot finished long after its nominal end.
            self.assertFalse(worker._wallclock_guard(time.time() - 300))
            self.assertEqual(worker._wallclock_strikes, 0, "late slot clears")

    def test_impossible_slots_accumulate_then_fire(self):
        import time
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, fired = self._guarded_worker(tmpdir, strikes=3)
            start_utc = time.time() + 600  # anchor ~10 min ahead
            self.assertFalse(worker._wallclock_guard(start_utc))
            self.assertFalse(worker._wallclock_guard(start_utc))
            self.assertEqual(fired, [])
            self.assertTrue(worker._wallclock_guard(start_utc))
            self.assertEqual(len(fired), 1)
            self.assertGreater(fired[0], 600)   # early_by ≈ 600 + cadence
            self.assertEqual(worker._wallclock_strikes, 0, "clean slate")

    def test_disabled_by_threshold(self):
        import time
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, fired = self._guarded_worker(tmpdir, threshold=0.0)
            for _ in range(5):
                self.assertFalse(worker._wallclock_guard(time.time() + 600))
            self.assertEqual(fired, [])

    def test_future_slots_without_samples_fire_too(self):
        """KFS-NW 2026-12-16: one wrong clock pair ran a channel 6,750 s
        ahead.  Those slots hold no samples, so the guard, which looked only
        at full slots, never fired; the next boundary stayed two hours off
        and the channel decoded nothing."""
        import time
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, clock, ring, box = _make_worker(tmpdir)
            worker._wallclock_threshold = 5.0
            worker._wallclock_max_strikes = 3
            fired = []
            worker._on_timing_fault = lambda early: (
                fired.append(early), worker.reset_boundary())
            now = time.time()
            clock.anchor(rtp_timestamp=0, utc=now - 40)
            for i in range(80):                       # 40 s of audio
                ring.push(np.ones(6000, dtype=np.float32), start_offset=i * 6000)
            box["rtp"] = clock.rtp_of_offset(80 * 6000)
            worker._next_boundary_utc = now - 10
            box["anchor_utc"] = now - 40 + 6750       # the other radiod's pair
            worker._tick()
            self.assertEqual(len(fired), 1)
            self.assertIsNone(worker._next_boundary_utc)
            self.assertLessEqual(worker.slots_empty, 3)

    def test_a_slot_later_than_now_is_never_decoded(self):
        """One future slot is under the three strikes that drop the anchor,
        yet its spots would carry a time that has not happened (KJ6MKI
        2026-12-16, 218 spots)."""
        import time
        for threshold, decoded in ((5.0, 0), (0.0, 1)):
            with self.subTest(threshold=threshold), tempfile.TemporaryDirectory() as tmpdir:
                worker, clock, ring, box = _make_worker(tmpdir)
                worker._wallclock_threshold = threshold
                forked = []
                worker._fork_decoder = lambda wav, start: forked.append(start)
                boundary = math.ceil(time.time() / 15) * 15 + 15.0
                clock.anchor(rtp_timestamp=0, utc=boundary)
                for i in range(40):
                    ring.push(np.ones(6000, dtype=np.float32), start_offset=i * 6000)
                box["rtp"] = clock.rtp_of_offset(40 * 6000)
                worker._tick()
                self.assertEqual(len(forked), decoded)
                self.assertEqual(worker.slots_refused, 1 - decoded)

    def test_fire_without_callback_does_not_raise(self):
        import time
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, _ = self._guarded_worker(tmpdir, strikes=1)
            worker._on_timing_fault = None
            self.assertTrue(worker._wallclock_guard(time.time() + 600))

    def test_env_parsing(self):
        import os
        from psk_recorder.core.slot import _wallclock_guard_env
        saved = {k: os.environ.get(k) for k in
                 ("PSK_WALLCLOCK_GUARD_SEC", "PSK_WALLCLOCK_GUARD_STRIKES")}
        try:
            os.environ["PSK_WALLCLOCK_GUARD_SEC"] = "7.5"
            os.environ["PSK_WALLCLOCK_GUARD_STRIKES"] = "2"
            self.assertEqual(_wallclock_guard_env(), (7.5, 2))
            os.environ["PSK_WALLCLOCK_GUARD_SEC"] = "garbage"
            os.environ["PSK_WALLCLOCK_GUARD_STRIKES"] = "0"
            threshold, strikes = _wallclock_guard_env()
            self.assertEqual(threshold, 5.0)
            self.assertEqual(strikes, 1, "strikes floor is 1")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class DesyncGuardTests(unittest.TestCase):
    """audit F18: a SlotClockDesyncError inside _tick's harvest must be
    caught and recovered via the on_desync callback (ChannelSink's
    _reset_timing) instead of re-raising as a 'SlotWorker tick error'
    every 500 ms forever with no recovery."""

    def test_tick_desync_fires_on_desync_and_returns(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, clock, ring, box = _make_worker(tmpdir)
            clock.anchor(rtp_timestamp=0, utc=900_000_000.0)
            fired = []
            worker._on_desync = lambda: fired.append(1)
            box["rtp"] = 2**30 + 10 * SR   # beyond the safe unwrap window
            worker._tick()                 # must not raise
            self.assertEqual(fired, [1])

    def test_tick_desync_without_callback_still_swallowed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            worker, clock, ring, box = _make_worker(tmpdir)
            clock.anchor(rtp_timestamp=0, utc=900_000_000.0)
            worker._on_desync = None
            box["rtp"] = 2**30 + 10 * SR
            worker._tick()                 # must not raise


if __name__ == "__main__":
    unittest.main()
