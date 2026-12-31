"""The per-mode spot log, `<radiod_id>-<mode>.log`, kept to about a week.

Every decode thread appends to this file, and the tailer (ch_tailer.py) reads
each spot back out of it on its way to the sink.  So a rotation from outside
could lose spots: `copytruncate` throws away what nobody has read yet, and
after a plain rename the recorder would go on writing to the old file.  The
recorder therefore rotates its own log, under the lock its writers share, and
the tailer finishes the old file before it starts the new one.

Until 2026-12-31 nothing rotated these files.  On AC0G-B4 the FT8 log had
reached 2.35 GB in 66 days, and the stats loop read all of it once a minute to
count its lines.  Now the log counts the lines as they are written.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

#: Rotated files kept: `<log>.1` (newest) to `<log>.7`.  One a day.
KEEP = 7
#: A busy day may rotate early, so that no single file grows past this.
#: AC0G-B4 writes about 35 MB of FT8 lines a day.
MAX_BYTES = 128 * 1024 * 1024
#: After a rotation that failed, try again no sooner than this.
RETRY_S = 600.0


def rotated(path: Path, n: int) -> Path:
    return path.with_name(f"{path.name}.{n}")


def _day(t: float) -> int:
    return int(t // 86400)          # UTC day number


class SpotLog:
    """Append-only text file shared by the decode threads of one mode.

    Offers the `write`, `flush` and `close` the slot workers use."""

    def __init__(self, path: Path, *, max_bytes: int = MAX_BYTES,
                 keep: int = KEEP, clock=time.time) -> None:
        self.path = Path(path)
        self._max, self._keep, self._clock = max_bytes, keep, clock
        self._lock = threading.Lock()
        self._retry_at = 0.0
        self.lines = 0              # written since this process opened the log
        self._fh = open(self.path, "a", encoding="utf-8")
        st = os.fstat(self._fh.fileno())
        self._size = st.st_size
        # A log left by an earlier run belongs to the day it was last written.
        self._today = _day(st.st_mtime if st.st_size else self._clock())

    def write(self, text: str) -> int:
        with self._lock:
            if self._size and (_day(self._clock()) != self._today
                               or self._size >= self._max):
                self._rotate()
            n = self._fh.write(text)
            self._size += len(text.encode("utf-8", "replace"))
            self.lines += text.count("\n")
            return n

    def flush(self) -> None:
        with self._lock:
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            self._fh.close()

    def _rotate(self) -> None:
        """Rename the live file to .1 and start a new one.  A failure keeps
        the old file open and in use: a large log beats a lost spot."""
        now = self._clock()
        if now < self._retry_at:
            return
        try:
            self._fh.flush()
            for n in range(self._keep - 1, 0, -1):
                try:
                    os.replace(rotated(self.path, n), rotated(self.path, n + 1))
                except FileNotFoundError:
                    pass
            os.rename(self.path, rotated(self.path, 1))
            try:
                fresh = open(self.path, "a", encoding="utf-8")
            except OSError:
                os.rename(rotated(self.path, 1), self.path)
                raise
        except OSError as exc:
            self._retry_at = now + RETRY_S
            logger.warning("spot log %s: could not rotate (%s); still writing "
                           "to the old file", self.path, exc)
            return
        old, self._fh = self._fh, fresh
        old.close()
        logger.info("spot log %s: rotated at %d bytes", self.path, self._size)
        self._size, self._today = 0, _day(now)
