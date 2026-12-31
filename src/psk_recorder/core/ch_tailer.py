"""Spot-log tailer for psk-recorder (CONTRACT v0.6 §17).

Watches the per-mode spot-log file `<log_dir>/<radiod_id>-{ft8,ft4}.log`
that `decode_ft8` writes to, parses each new line, and inserts rows
into `psk.spots` via `sigmond.hamsci_sink.Writer.from_env()`.  Runs as a
daemon thread inside the PskRecorder process, parallel to the
HsPskReporterUploader's PSKReporter upload path.

`Writer.from_env()` stages rows into sigmond's local SQLite sink by
default (`/var/lib/sigmond/sink.db`); `hs-uploader`'s `SqliteSource`
is the reader half.  This tailer is the producer-side sink that path
depends on, and is additive — pskreporter uploads are unaffected.
The writer resolves to a clean no-op only when the sink path is
unwritable (e.g. a standalone host outside a sigmond install).

Wire format from `decode_ft8.c:363` (ka9q/ft8_lib):
    fprintf(stdout,"%4d/%02d/%02d %02d:%02d:%02d %3d %+4.2lf %'.1lf ~ %s\\n",
            year, mo, day, hr, mn, sec, score, dt, freq_hz, msg);

The `'.1lf` uses locale grouping — strip `,` (and any whitespace) from
the freq token before parsing.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from callhash import parse_message

from psk_recorder.core.spot_log import rotated

logger = logging.getLogger(__name__)

# decode_ft8 (ka9q/ft8_lib) reports a fixed ~0.65 s dt offset vs WSJT-X/jt9
# — verified 2026-06-05 by decoding the same on-time WAV with both (jt9
# +0.17 s, decode_ft8 +0.82 s; the recording is on-time, this is a decoder
# convention). Subtract it from FT8 dt so psk.spots and PSK Reporter uploads
# use the WSJT-X dt convention. FT4 carries its own offset and is left raw.
# Tunable via env; 0 restores the raw decoder value.
_FT8_DT_CAL_SEC = float(os.environ.get("PSK_FT8_DT_CAL_SEC", "0.65"))
# FT4 carries its own (larger, ceil-labelled) decode_ft8 offset. FT4 was too
# sparse/short-lived to catch a clean jt9 comparison 2026-06-06, so this 0.6
# default is from the production raw FT4 dt average (~+0.6, true dt ~0 for
# NTP-aligned TX). Refine via PSK_FT4_DT_CAL_SEC after a clean jt9 -5 vs
# decode_ft8 -4 measurement on a busy FT4 band.
_FT4_DT_CAL_SEC = float(os.environ.get("PSK_FT4_DT_CAL_SEC", "0.6"))


# ── Line parser ─────────────────────────────────────────────────────────────

# Format-detection regexes for the decoder line router.  The two formats are
# mutually exclusive on their leading token (decode_ft8 uses a ``/``-separated
# date; jt9's canonical log line starts with two whitespace-separated 6-digit
# fields then the integer band frequency).
_DECODE_FT8_PREFIX = re.compile(r"^\d{4}/\d{2}/\d{2}\s")       # YYYY/MM/DD …
_JT9_PREFIX = re.compile(r"^\d{6}\s+\d{6}\s+\d+\s")            # YYMMDD HHMMSS BAND_HZ …


# jt9's tag on an "a7" decode: the last token of the message, lower case (no
# FT8 message can contain it; they are upper case).  The a7 pass retries calls
# decoded in the previous slot of the same parity (30 s earlier) on the same
# band.  Our resident jt9 never has that history: jt9_decode sends nutc as HHMM
# without seconds, so jt9 cannot tell odd slots from even ones, and a group of
# bands shares one history table.  So a7 tries calls from the slot decoded just
# before, often another band's, and reports stations that were not there
# (K3LR/D, 2026-12-28: HC5TFS on 17 m "heard" on 60 m).  a7 runs after every
# other pass, so dropping its lines loses no other decode.  They stay in the
# spot log.  Remove this once jt9 gets the slot's HHMMSS and a history per band.
_JT9_A7_TAG = "a7"


def parse_decoder_line(
    line: str, *, mode: Optional[str] = None, table: Optional[Any] = None,
) -> Optional[dict]:
    """Detect the decoder line format (decode_ft8 or jt9) and parse.

    The per-mode log file (`<radiod_id>-<mode>.log`) carries lines from
    whichever decoder is configured.  We look at the leading byte run to
    route to the right parser.

    ``table`` is the shared :class:`callhash.CallHashTable`; when given,
    compound-callsign hashes (``<NNNNNNN>`` from the patched decode_ft8,
    or already-resolved ``<CALL>`` brackets) are substituted back to
    plaintext so we don't ship a spot whose call we actually know.

    Returns ``None`` on unrecognised structure (header line, blank,
    junk).  Caller should skip silently.
    """
    stripped = line.strip()
    if not stripped:
        return None
    if _DECODE_FT8_PREFIX.match(stripped):
        # decode_ft8 emits its own mode-agnostic format; if we don't
        # know the mode (router called without a hint), we leave it
        # blank — caller may set it from the log file path.
        return parse_decode_ft8_line(stripped, mode=mode or "", table=table)
    if _JT9_PREFIX.match(stripped):
        return parse_jt9_line(stripped, mode=mode, table=table)
    return None


def parse_decode_ft8_line(
    line: str, *, mode: str, table: Optional[Any] = None,
) -> Optional[dict]:
    """Parse one decode_ft8 stdout line into a psk.spots row.

    Returns None on any parse failure — callers should skip silently.
    `mode` is the mode tag from the slot worker ('ft8' or 'ft4'); the
    decoder line itself doesn't carry it.  Call/grid extraction and
    compound-callsign hash substitution are delegated to the shared
    :func:`callhash.parse_message` so all recorders behave identically.
    """
    line = line.strip()
    if not line or "~" not in line:
        return None
    head, _, message = line.partition("~")
    parts = head.split()
    if len(parts) < 5:
        return None
    try:
        # decode_ft8 emits timestamps in UTC; tag the parsed datetime
        # tz-aware so the sink writer serializes it unambiguously
        # rather than guessing a local timezone.
        ts = datetime.strptime(
            parts[0] + " " + parts[1], "%Y/%m/%d %H:%M:%S"
        ).replace(tzinfo=timezone.utc)
        score = int(parts[2])
        dt = float(parts[3])
        if mode == "ft8":
            # WSJT-X dt convention for the sink/uploads (see _FT8_DT_CAL_SEC).
            dt -= _FT8_DT_CAL_SEC
        elif mode == "ft4":
            dt -= _FT4_DT_CAL_SEC
        freq = float(parts[4].replace(",", "").replace(" ", ""))
    except (ValueError, IndexError):
        return None

    parsed = parse_message(message.strip(), table=table)
    return {
        "time":               ts,
        "mode":               mode,
        "decoder_kind":       "decode_ft8",
        "score":              score,
        "snr_db":             None,        # ft8_lib's `score` ≠ calibrated dB
        "spectral_width_hz":  None,        # not surfaced by decode_ft8
        "dt":                 dt,
        "frequency":          int(freq),
        "frequency_mhz":      freq / 1_000_000.0,
        "message":            parsed["message"],   # hash-resolved
        "tx_call":            parsed.get("tx_call", ""),
        "rx_call":            parsed.get("rx_call", ""),
        "grid":               parsed.get("grid", ""),
        "report":             parsed.get("report"),
    }


def parse_jt9_line(
    line: str, *, mode: Optional[str] = None, table: Optional[Any] = None,
) -> Optional[dict]:
    """Parse one canonical jt9 log line into a psk.spots row.

    ``slot.SlotWorker`` normalizes the resident jt9 wrapper's relayed stdout
    into this whitespace-delimited form (see ``docs/jt9-decoder.md`` §4)::

        YYMMDD HHMMSS BAND_FREQ_HZ SYNC SNR DT FREQ_OFFSET_HZ MARKER MESSAGE… MODE

    ``BAND_FREQ_HZ`` is the channel dial; absolute receive frequency =
    ``BAND_FREQ_HZ + FREQ_OFFSET_HZ`` (jt9 reports an audio offset, not RF).
    ``SNR`` is calibrated dB.  ``DT`` is already in the WSJT-X convention, so —
    unlike decode_ft8 — **no** dt calibration is applied here (jt9 *is*
    WSJT-X; ``_FT8_DT_CAL_SEC``/``_FT4_DT_CAL_SEC`` are decode_ft8→WSJT-X
    offsets).  Returns ``None`` on any parse failure, and for an a7 decode
    (see ``_JT9_A7_TAG``).
    """
    parts = line.strip().split()
    # 10 = YYMMDD HHMMSS BAND SYNC SNR DT FREQ MARKER MSG_ONE_TOKEN MODE
    if len(parts) < 10:
        return None
    try:
        # slot.py emits date+time in UTC; tag tz-aware so the sink writer
        # doesn't reinterpret them in a local timezone.
        ts = datetime.strptime(
            parts[0] + parts[1], "%y%m%d%H%M%S"
        ).replace(tzinfo=timezone.utc)
        band_freq_hz = int(parts[2])
        sync_score = int(parts[3])
        snr_db = int(parts[4])
        dt = float(parts[5])
        # jt9 emits the offset with a trailing '.' ("1234.").
        freq_offset_hz = int(float(parts[6]))
    except (ValueError, IndexError):
        return None

    abs_freq_hz = band_freq_hz + freq_offset_hz

    # parts[7] is the MARKER ('0'/'?'/'~') — not stored.  The last token is the
    # MODE tag; the message is everything between the marker and MODE.
    last = parts[-1]
    if last.upper() in ("FT8", "FT4"):
        detected_mode = last.lower()
        message_end = len(parts) - 1
    else:
        detected_mode = ""
        message_end = len(parts)
    message_tokens = parts[8:message_end]
    if not message_tokens:
        return None
    if message_tokens[-1] == _JT9_A7_TAG:
        return None     # before parse_message, so its calls stay out of the hash table

    parsed = parse_message(" ".join(message_tokens), table=table)
    return {
        "time":               ts,
        "mode":               detected_mode or (mode or ""),
        "decoder_kind":       "jt9",
        "score":              sync_score,
        "snr_db":             snr_db,        # jt9 SNR is calibrated dB
        "spectral_width_hz":  None,          # not surfaced by jt9 stdout
        "dt":                 dt,            # WSJT-X convention; no calibration
        "frequency":          abs_freq_hz,
        "frequency_mhz":      abs_freq_hz / 1_000_000.0,
        "message":            parsed["message"],   # hash-resolved
        "tx_call":            parsed.get("tx_call", ""),
        "rx_call":            parsed.get("rx_call", ""),
        "grid":               parsed.get("grid", ""),
        "report":             parsed.get("report"),
    }


# ── Tailer ──────────────────────────────────────────────────────────────────

class ChTailer:
    """One tailer per (radiod, mode) log file.

    Spawns a daemon thread that polls the log for new lines, parses
    them, and inserts rows into `psk.spots` via hamsci_sink.Writer.
    Clean no-op only when the sink path is unwritable.
    """

    POLL_INTERVAL_SEC = 1.0       # how often to read new lines
    FLUSH_INTERVAL_SEC = 15.0     # max age of an unflushed batch
    CALLHASH_SAVE_INTERVAL_SEC = 300.0  # persist callhash table at most every 5 min

    def __init__(
        self,
        *,
        log_path: Path,
        mode: str,
        radiod_id: str,
        host_call: str = "",
        host_grid: str = "",
        processing_version: str = "",
        batch_rows: int = 200,
        writer_factory=None,
        callhash_path: Optional[Path] = None,
        forward_to_pskreporter: bool = True,
        rx_source: str = "",
        cycle_batcher: Optional[object] = None,
        reporter_id: Optional[str] = None,
    ) -> None:
        self._log_path = Path(log_path)
        self._mode = mode
        self._radiod_id = radiod_id
        # Phase-3 per-instance reporter ID
        # (sigmond's MULTI-INSTANCE-ARCHITECTURE.md §3).  Falls back
        # to radiod_id so legacy single-instance deployments still
        # get a meaningful value in the spot row's reporter_id
        # field during the deprecation window.
        self._reporter_id = reporter_id or radiod_id
        self._host_call = host_call
        self._host_grid = host_grid
        self._processing_version = processing_version
        self._batch_rows = batch_rows
        self._writer_factory = writer_factory or _default_writer_factory
        self._writer = None
        # Canonical multi-rx source identifier — ``radiod:<status_address>``
        # for radiod-backed sources.  Defaults to ``radiod:<radiod_id>`` so
        # single-rx deployments and tests get a sensible non-empty value
        # without the caller having to supply one.  Phase A plumbing for
        # the multi-source pipeline planned in psk-recorder.
        self._rx_source = rx_source or f"radiod:{radiod_id}"
        # Optional :class:`PskCycleBatcher` reference (Phase C).  When
        # set, rows flow through the batcher (cycle-aligned commit, log
        # line in WSPR-parity format, foundation for cross-rx dedup in
        # Phase D) and the local writer is unused.  When None, this
        # tailer owns its own writer and inserts directly — legacy
        # Phase A/B behaviour, kept so single-tailer tests don't need
        # to spin up a batcher.
        self._cycle_batcher = cycle_batcher
        # Tags every row written to the local sink so the wsprdaemon
        # server's gw1-elected pskreporter_forwarder knows whether to
        # POST it to pskreporter.info. recorder.py derives it from
        # PSK_DELIVERY_PIPELINES: True only when server-merge is on and
        # direct is not (the standard route), False otherwise.
        self._forward_to_pskreporter = bool(forward_to_pskreporter)

        # WSJT-X compound-callsign hash table.  Per-radiod (shared
        # across modes — same compound calls show up on FT8 and FT4).
        # When callhash_path is provided, the table is persisted across
        # daemon restarts so the cumulative resolution grows over
        # time.  Lazy-imported so the tailer remains importable on
        # hosts that don't have sigmond installed.
        self._callhash_path = callhash_path
        self._callhash = self._make_callhash_table(callhash_path)
        self._last_callhash_save = 0.0
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._last_pos = 0
        self._inode: Optional[int] = None   # the file _last_pos counts in
        self._last_flush = 0.0

    # ----- lifecycle -----

    def start(self) -> None:
        """Build the writer and start the polling thread.

        Returns immediately. If the writer resolves to a no-op (sink
        path unwritable) we still start the thread, so health stays
        observable via `is_active`.  Failure to import the writer
        package is logged and the thread exits.
        """
        # Skip the local writer construction when a batcher will own
        # the SQLite path.  The batcher's writer thread builds its own
        # connection (matches sqlite3 thread-affinity).
        if self._cycle_batcher is None:
            try:
                self._writer = self._writer_factory(self._batch_rows)
            except Exception as e:
                logger.warning(
                    "ch_tailer disabled (%s): %s", self._mode, e,
                )
                return
            if self._writer.is_noop:
                logger.debug(
                    "ch_tailer %s: sink writer is a no-op "
                    "(sink path unwritable)", self._mode,
                )
        # Skip historical content — only tail from current end.
        if self._log_path.exists():
            try:
                st = self._log_path.stat()
                self._last_pos, self._inode = st.st_size, st.st_ino
            except OSError:
                self._last_pos = 0
        self._stop.clear()
        self._last_flush = time.monotonic()
        self._thread = threading.Thread(
            target=self._run, daemon=True,
            name=f"ch-tail-{self._mode}-{self._radiod_id}",
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        if self._writer is not None:
            try:
                self._writer.close()
            except Exception:
                pass
        # Final callhash persistence so any observations since the
        # last periodic save aren't lost.
        if self._callhash is not None and self._callhash_path is not None:
            try:
                self._callhash.save()
            except Exception as exc:
                logger.warning("ch_tailer %s: final callhash save failed: %s",
                               self._mode, exc)

    @property
    def is_active(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def health(self) -> str:
        # Batcher-backed tailers don't own a writer; the batcher's
        # writer is what reports up health-status.  Surface "ok" here
        # so the tailer's own thread liveness is the only signal we
        # gate on at this layer.
        if self._cycle_batcher is not None:
            return "ok"
        if self._writer is None:
            return "noop"
        return self._writer.health

    # ----- polling loop -----

    def _run(self) -> None:
        try:
            while not self._stop.wait(self.POLL_INTERVAL_SEC):
                self._poll_once()
        except Exception:
            logger.exception("ch_tailer %s: unhandled error in poll loop", self._mode)

    def _poll_once(self) -> None:
        # Only the legacy direct-write path needs a writer; the
        # batcher path has its own writer thread upstream.
        if self._writer is None and self._cycle_batcher is None:
            return
        try:
            stat = self._log_path.stat()
        except FileNotFoundError:
            return
        size = stat.st_size
        if self._inode is not None and stat.st_ino != self._inode:
            # The recorder rotated the log (core/spot_log.py).  What it wrote
            # between our last look and the rename waits in `<log>.1`.
            self._finish_rotated()
            self._last_pos = 0
        self._inode = stat.st_ino
        if size < self._last_pos:
            # Truncated in place; start again at the head.
            self._last_pos = 0
        if size > self._last_pos:
            try:
                with open(self._log_path, "rb") as fh:
                    if os.fstat(fh.fileno()).st_ino != self._inode:
                        return      # rotated just now; the next poll sees it
                    fh.seek(self._last_pos)
                    chunk = fh.read(size - self._last_pos)
                self._last_pos = size
            except OSError as e:
                logger.warning("ch_tailer %s: read failed: %s", self._mode, e)
                return
            self._consume(chunk.decode(errors="replace"))

        # Periodic flush even if no new data, so a partial batch
        # doesn't sit indefinitely.  Only applies to the legacy
        # direct-write path — the batcher's writer thread runs its
        # own deadline-based flushes.
        if (
            self._writer is not None
            and (time.monotonic() - self._last_flush)
                > self.FLUSH_INTERVAL_SEC
        ):
            try:
                self._writer.flush()
            except Exception as e:
                logger.warning("ch_tailer %s: flush failed: %s", self._mode, e)
            self._last_flush = time.monotonic()

    def _finish_rotated(self) -> None:
        old = rotated(self._log_path, 1)
        try:
            with open(old, "rb") as fh:
                if os.fstat(fh.fileno()).st_ino != self._inode:
                    logger.warning("ch_tailer %s: %s is not the log I was "
                                   "reading; its last lines may be lost",
                                   self._mode, old)
                    return
                fh.seek(self._last_pos)
                chunk = fh.read()
        except OSError as e:
            logger.warning("ch_tailer %s: cannot finish %s: %s",
                           self._mode, old, e)
            return
        if chunk:
            self._consume(chunk.decode(errors="replace"))

    def _consume(self, text: str) -> None:
        # Feed the whole chunk to the callhash table first so any
        # `<call>` announcements (compound or resolved) are captured
        # in our cumulative cache before per-line parsing.  This is
        # cheap (a single regex scan) and makes the table grow without
        # caring about line boundaries.
        if self._callhash is not None:
            try:
                self._callhash.observe(text)
            except Exception as exc:
                logger.warning("ch_tailer %s: callhash observe failed: %s",
                               self._mode, exc)

        # Canonical timing-provenance block (CLIENT-CONTRACT §18), read
        # once per chunk — all decodes in a chunk share the slot's
        # authority state. Sourced from hf-timestd's adjudicated
        # authority.json; degrades to the standalone-fallback marker when
        # hf-timestd is absent/stale. Identical shape across all clients.
        from hamsci_dsp.timing import (
            AuthorityReader, standalone_timing_authority,
        )
        try:
            _snap = AuthorityReader().read()
        except Exception as exc:
            logger.debug("authority.json read failed: %s", exc)
            _snap = None
        timing_authority = (
            _snap.to_timing_authority(self._radiod_id)
            if _snap is not None
            else standalone_timing_authority(self._radiod_id)
        )

        rows: list[dict] = []
        for line in text.splitlines():
            row = parse_decoder_line(line, mode=self._mode, table=self._callhash)
            if row is None:
                continue
            row["timing_authority"] = timing_authority
            row["host_call"] = self._host_call
            row["host_grid"] = self._host_grid
            row["radiod_id"] = self._radiod_id
            row["instance"] = self._radiod_id   # legacy field — removed in Phase 9
            row["reporter_id"] = self._reporter_id
            row["rx_source"] = self._rx_source
            # Phase D Cut 2: 100 Hz bucket of the absolute decode
            # frequency.  PSKReporter's own dedup tolerance, and large
            # enough to collapse the ~1-5 Hz inter-receiver jitter we
            # see when the same TX is decoded by multiple radiod
            # instances (different host PPS / clock disciplines).
            # ``SqliteSource.dedup_partition_by`` keys on this so
            # cross-rx duplicates pick a single winner per
            # (time, tx_call, freq_bucket) before reaching
            # PskReporterTcp.  Missing/invalid frequency falls to 0
            # so the dedup partition treats it as a single group
            # (any malformed rows lose to a valid duplicate).
            try:
                row["frequency_bucket_hz"] = (
                    int(row.get("frequency") or 0) // 100 * 100
                )
            except (TypeError, ValueError):
                row["frequency_bucket_hz"] = 0
            row["processing_version"] = self._processing_version
            row["forward_to_pskreporter"] = self._forward_to_pskreporter
            rows.append(row)
        if rows:
            if self._cycle_batcher is not None:
                # Phase C: dispatch to the shared batcher.  It handles
                # cycle bucketing, the SQLite write, and the
                # cycle-commit log line.  The batcher's own writer
                # thread owns the SQLite connection.
                try:
                    self._cycle_batcher.add(
                        rows,
                        rx_source=self._rx_source,
                        radiod_id=self._radiod_id,
                    )
                except Exception as e:
                    logger.warning(
                        "ch_tailer %s: batcher add failed (%d rows): %s",
                        self._mode, len(rows), e,
                    )
            else:
                # Legacy direct-write path — kept for single-tailer
                # tests + any deployment that hasn't been migrated to
                # the batcher yet.
                try:
                    self._writer.insert(rows)
                except Exception as e:
                    logger.warning(
                        "ch_tailer %s: insert failed (%d rows): %s",
                        self._mode, len(rows), e,
                    )

        # Periodic callhash persistence.  CALLHASH_SAVE_INTERVAL_SEC is
        # generous (5 min) to amortise the JSON write across many
        # observations.  No-op when nothing changed since the last save.
        if (
            self._callhash is not None
            and self._callhash_path is not None
            and (time.monotonic() - self._last_callhash_save)
                > self.CALLHASH_SAVE_INTERVAL_SEC
        ):
            try:
                self._callhash.save()
            except Exception as exc:
                logger.warning("ch_tailer %s: callhash save failed: %s",
                               self._mode, exc)
            self._last_callhash_save = time.monotonic()

    def _make_callhash_table(self, path: Optional[Path]):
        """Construct (or load) the per-radiod CallHashTable.

        Returns None when ``callhash`` isn't importable — keeps
        psk-recorder runnable on hosts without the callhash library.
        """
        try:
            from callhash import CallHashTable  # type: ignore[import-not-found]
        except ImportError as exc:
            logger.debug(
                "ch_tailer %s: callhash library unavailable (%s); "
                "compound-callsign hash resolution disabled",
                self._mode, exc,
            )
            return None
        if path is None:
            return CallHashTable()
        return CallHashTable.load_or_new(path)


def _default_writer_factory(batch_rows: int):
    """Lazy-import `hs_uploader.sink.Writer` for `psk.spots`.

    This import only happens when a tailer actually starts (falling back
    to `sigmond.hamsci_sink` for one release).  `Writer.from_env()`
    resolves the backend (the SQLite sink by default); the writer is itself a no-op
    when the sink path is unwritable.

    `schema_version=2` is the tag every staged row carries.  The
    `hs-uploader` reader (`SqliteSource.accepted_schema_versions=[2]`)
    filters on it — so the producer must tag rows at the matching
    version or the source silently treats them as stale-schema and
    yields nothing.
    """
    try:
        from hs_uploader.sink import Writer
    except ImportError:
        # Fallback for one release: sigmond's older import name.
        from sigmond.hamsci_sink import Writer
    return Writer.from_env(
        table="spots", mode="psk",
        schema_version=2, batch_rows=batch_rows,
    )
