"""A stop signal quiesces every jt9 group before shutdown begins.

systemd sends SIGTERM to the whole cgroup, so the jt9_decode children die at
the same moment as the recorder.  Until the groups learn that shutdown has
begun, the stream threads keep feeding and each group takes its dead decoder
for a crash and spawns another (AC1SN 2026-12-05: six respawns in the second
after SIGTERM, each leaving a 48 MB shared-memory segment to sweep).
"""
import threading
from types import SimpleNamespace

from psk_recorder.core.receiver_manager import ReceiverManager
from psk_recorder.core.recorder import PskRecorder


class Dec:
    def __init__(self, fail=False):
        self.quiesced = False
        self.fail = fail
        self.name = "ft8-g0"

    def quiesce(self):
        if self.fail:
            raise RuntimeError("boom")
        self.quiesced = True


def test_receiver_quiesces_each_decoder_even_if_one_fails():
    decs = [Dec(), Dec(fail=True), Dec()]
    rx = SimpleNamespace(_jt9_decoders=decs, _radiod_id="X-status.local")
    ReceiverManager.quiesce_decoders(rx)
    assert decs[0].quiesced and decs[2].quiesced


def test_signal_quiesces_every_receiver_before_shutdown():
    seen = []
    rxs = [SimpleNamespace(quiesce_decoders=lambda i=i: seen.append(i), radiod_id=f"r{i}")
           for i in range(2)]
    rec = SimpleNamespace(_receivers=rxs, _running=True, _stop_event=threading.Event())
    PskRecorder._on_signal(rec, 15, None)
    assert seen == [0, 1]
    assert rec._stop_event.is_set() and rec._running is False
