"""Each slot fed to the shared jt9 carries its band and start time.

jt9's a7 pass retries the calls heard 30 s earlier on the same band.  A group of
bands shares one jt9, which knew neither the band nor the seconds, so a7 took the
calls of whichever slot came just before (K3LR, 2026-12-28).
"""
import os
import struct
import subprocess
from pathlib import Path

import pytest

from psk_recorder.core import jt9_flags
from psk_recorder.core.jt9_group import Jt9Decoder, slot_header
from tests.test_jt9_decode_args import fake_jt9, run_wrapper, wrapper  # noqa: F401


class Client:
    frequency_hz = 14074000

    def on_jt9_dropped(self):
        raise AssertionError("the slot was dropped")


class Pipe:
    def __init__(self):
        self.data = b""

    def write(self, b):
        self.data += b

    def flush(self):
        pass


class Proc:
    pid = 1
    stdout = None

    def __init__(self):
        self.stdin = Pipe()

    def poll(self):
        return None


def fed(extra_args, takes=lambda wrapper: True, started=None):
    proc = Proc()

    def popen(cmd, **_):
        if started is not None:
            started.append(cmd)
        return proc

    dec = Jt9Decoder("/x/jt9_decode", "ft8", depth=3, cadence_sec=15.0, name="t",
                     sweep=lambda: None, now=lambda: 1.8e9, popen=popen,
                     extra_args=extra_args, takes_slot_header=takes)
    dec.start()
    assert dec.submit(Client(), b"\1\2" * 4, 1.8e9 + 45.0)
    return proc.stdin.data


def test_the_band_and_the_slot_start_come_before_the_samples():
    data = fed(["--slot-header"])
    assert struct.unpack("<4siq", data[:16]) == (b"JT9S", 14074000, 1800000045000)
    assert data[16:] == b"\1\2" * 4


def test_without_the_option_only_samples_are_sent():
    assert fed([]) == b"\1\2" * 4


def test_a_float_a_hair_early_still_names_its_own_second():
    assert struct.unpack("<4siq", slot_header(1, 1800000044.9999998))[2] == 1800000045000


def helps(**texts):
    def run(cmd, **_):
        return subprocess.CompletedProcess(cmd, 0, "", texts[Path(cmd[0]).name])
    return run


@pytest.mark.parametrize("wrapper_help, jt9_help, takes", [
    ("--slot-header", "--shm-band", True),
    ("--slot-header", "", False),
    ("", "--shm-band", False),
])
def test_sent_only_when_both_programs_take_it(wrapper_help, jt9_help, takes):
    jt9_flags.clear_cache()
    try:
        run = helps(jt9_decode=wrapper_help, jt9=jt9_help)
        assert jt9_flags.takes_slot_header("/x/jt9_decode", run=run) is takes
    finally:
        jt9_flags.clear_cache()


def test_the_wrapper_asks_jt9_for_a_history_per_band(fake_jt9, wrapper):  # noqa: F811
    assert "--shm-band" in run_wrapper(wrapper, fake_jt9, ["--slot-header"])
    fake_jt9[1].unlink()
    assert "--shm-band" not in run_wrapper(wrapper, fake_jt9, [])


def test_the_wrapper_exits_when_a_header_is_missing(wrapper, tmp_path):  # noqa: F811
    jt9 = tmp_path / "jt9"
    jt9.write_text("#!/bin/sh\nsleep 30\n")
    jt9.chmod(0o755)
    p = subprocess.run([str(wrapper), "-j", str(jt9), "-m", "FT8", "-T", "--slot-header"],
                       input=bytes(2 * 180000 + 16), stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=40, env=dict(os.environ))
    assert p.returncode == 3 and b"no slot header" in p.stderr


def test_a_start_after_a_program_was_swapped_asks_again():
    # jt9 rolled back while psk-recorder runs: an old one exits on --shm-band.
    started = []
    data = fed(["--slot-header", "-w", "2"], takes=lambda wrapper: False, started=started)
    assert data == b"\1\2" * 4
    assert started[0][-2:] == ["-w", "2"] and "--slot-header" not in started[0]


# A jt9 that prints its help and exits, as an old one does on --shm-band.
HELP = '#!/bin/sh\necho "  -q, --quiet    Quiet mode, no <DecodeFinished>"\nexec sleep 30\n'


def test_the_word_in_jt9s_help_is_not_a_finished_decode(wrapper, tmp_path):  # noqa: F811
    jt9 = tmp_path / "jt9"
    jt9.write_text(HELP)
    jt9.chmod(0o755)
    p = subprocess.Popen([str(wrapper), "-j", str(jt9), "-m", "FT8", "-T"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        out, _ = p.communicate(b"", timeout=25)
    finally:
        p.kill()
    assert b"<DecodeStats>" not in out
