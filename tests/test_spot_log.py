"""The spot log rotates itself, and no spot gets lost on the way."""
import os
import threading
from pathlib import Path

import pytest

from psk_recorder.core import spot_log
from psk_recorder.core.ch_tailer import ChTailer
from psk_recorder.core.spot_log import SpotLog, rotated

DAY = 86400.0
LINE = "261231 020100 10136000 0 -11 0.2 1592 ~ CQ K1ABC FN42 FT8"


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Batcher:
    def __init__(self):
        self.rows = []

    def add(self, rows, **_kw):
        self.rows += rows


def tailer(path):
    got = Batcher()
    t = ChTailer(log_path=path, mode="ft8", radiod_id="r", host_call="AC0G",
                 host_grid="EM38ww", processing_version="x", cycle_batcher=got)
    # start() without its thread, so each poll happens when the test says.
    t._run = lambda: None
    t.start()
    return t, got


def test_a_new_day_rotates_and_seven_old_files_stay(tmp_path):
    clock = Clock(1000 * DAY)
    p = tmp_path / "r-ft8.log"
    log = SpotLog(p, clock=clock)
    for d in range(10):
        clock.t = (1000 + d) * DAY + 5
        log.write(f"day {d}\n")
    log.close()
    assert p.read_text() == "day 9\n"
    assert [rotated(p, n).read_text() for n in range(1, 8)] == [
        f"day {d}\n" for d in range(8, 1, -1)]
    assert not rotated(p, 8).exists()


def test_the_same_day_and_a_small_file_do_not_rotate(tmp_path):
    clock = Clock(1000 * DAY)
    p = tmp_path / "r-ft8.log"
    for _ in range(3):                      # a restart does not rotate either
        log = SpotLog(p, clock=clock)
        os.utime(p, (clock.t, clock.t))
        log.write("x\n")
        log.close()
        os.utime(p, (clock.t, clock.t))
    assert p.read_text() == "x\nx\nx\n"
    assert not rotated(p, 1).exists()


def test_a_large_file_left_by_an_old_version_goes_at_the_first_spot(tmp_path):
    p = tmp_path / "r-ft8.log"
    p.write_text("old\n" * 100)
    log = SpotLog(p, max_bytes=50)
    log.write("new\n")
    log.flush()
    assert p.read_text() == "new\n"
    assert rotated(p, 1).read_text() == "old\n" * 100


def test_a_file_last_written_yesterday_goes_at_the_first_spot(tmp_path):
    p = tmp_path / "r-ft8.log"
    p.write_text("old\n")
    os.utime(p, (1000 * DAY - 5, 1000 * DAY - 5))
    log = SpotLog(p, clock=Clock(1000 * DAY + 5))
    log.write("new\n")
    log.close()
    assert p.read_text() == "new\n"


def test_lines_count_only_what_this_process_wrote(tmp_path):
    p = tmp_path / "r-ft8.log"
    p.write_text("old\n" * 5)
    log = SpotLog(p, max_bytes=30)
    log.write("a\n")
    log.write("b\nc\n")
    assert log.lines == 3


@pytest.mark.parametrize("broken", ["rename", "open"])
def test_a_failed_rotation_keeps_writing_to_the_old_file(tmp_path, monkeypatch, broken):
    p = tmp_path / "r-ft8.log"
    clock = Clock(1000 * DAY)
    log = SpotLog(p, clock=clock)
    log.write("one\n")
    clock.t += DAY
    real = os.rename
    with monkeypatch.context() as m:
        if broken == "rename":
            def no(a, b):
                raise OSError("no")
            m.setattr(spot_log.os, "rename", no)
        else:
            def no_open(*a, **k):
                raise OSError("disk full")
            m.setattr(spot_log, "open", no_open, raising=False)
        log.write("two\n")
        log.flush()
    assert os.rename is real
    assert p.read_text() == "one\ntwo\n"
    clock.t += spot_log.RETRY_S + 1          # and tries again later
    log.write("three\n")
    log.flush()
    assert p.read_text() == "three\n"


def test_the_tailer_finishes_the_old_file_first(tmp_path):
    clock = Clock(1000 * DAY)
    p = tmp_path / "r-ft8.log"
    log = SpotLog(p, clock=clock)
    t, got = tailer(p)
    log.write(LINE + "\n"); log.flush()
    t._poll_once()
    assert len(got.rows) == 1
    log.write(LINE.replace("K1ABC", "K2ABC") + "\n"); log.flush()   # not read yet
    clock.t += DAY
    # The new file outgrows the old position before the next look.
    log.write("".join(LINE.replace("K1ABC", f"K{n}XYZ") + "\n" for n in range(3, 9)))
    log.flush()
    t._poll_once()
    assert [r["tx_call"] for r in got.rows] == ["K1ABC", "K2ABC"] + [
        f"K{n}XYZ" for n in range(3, 9)]
    t._poll_once()
    assert len(got.rows) == 8


def test_a_rotation_between_the_look_and_the_read_loses_nothing(tmp_path, monkeypatch):
    clock = Clock(1000 * DAY)
    p = tmp_path / "r-ft8.log"
    log = SpotLog(p, clock=clock)
    t, got = tailer(p)
    log.write(LINE + "\n"); log.flush()
    real, fired = Path.stat, []

    def stat(self, **kw):
        st = real(self, **kw)
        if self == p and not fired:
            fired.append(1)
            clock.t += DAY
            log.write(LINE.replace("K1ABC", "K2ABC") + "\n"); log.flush()
        return st
    monkeypatch.setattr(Path, "stat", stat)
    t._poll_once()
    t._poll_once()
    assert [r["tx_call"] for r in got.rows] == ["K1ABC", "K2ABC"]


def test_many_writers_and_many_rotations_lose_no_line(tmp_path):
    p = tmp_path / "r-ft8.log"
    log = SpotLog(p, max_bytes=2000, keep=1000)
    t, got = tailer(p)

    def work(k):
        for n in range(200):
            log.write(LINE.replace("K1ABC", f"K{k}AB{chr(65 + n % 26)}") + "\n")
            log.flush()
    threads = [threading.Thread(target=work, args=(k,)) for k in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    log.close()
    assert log.lines == 800
    text = "".join(f.read_text() for f in tmp_path.glob("r-ft8.log*"))
    assert text.count("\n") == 800 and all(x.endswith("FT8") for x in text.splitlines())
