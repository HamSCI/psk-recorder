"""Which speed flags psk-recorder sends to jt9, through jt9_decode.

UberSDR jt9 (madpsy/ubersdr_wsprd #3, #7) takes two options that cut FT8
and FT4 decoding cost:

- ``--fast-subtract`` smooths each decoded signal's subtraction at a low
  rate in place of two large FFTs.  Rob measured -39 % CPU at depth 3 on a
  Ryzen 5 5560U, for one decode in 7,412.
- ``-w N`` sets FFTW's plan patience; 2 means FFTW_MEASURE.  jt9 keeps the
  measured plans as ``jt9_wisdom-w2.dat`` in its data directory (``-a``).

A jt9 that lacks ``--fast-subtract`` (a WSJT-X build, an UberSDR build from
before October 2026) exits with status 2 when it meets it, and the decoder
would restart in a loop.  So psk-recorder reads ``jt9 --help`` once per path
and sends the flag only when the help lists it.  Every jt9 accepts ``-w``.

``--slot-header`` (jt9_decode) and ``--shm-band`` (UberSDR jt9) belong
together: each slot then carries its band and start time, so that jt9's a7
pass keeps a history per band and takes the calls of 30 s earlier.  Sent only
when both programs list their half, asked the same way.

The unit's working directory, /opt/git/sigmond/psk-recorder, stays
read-only under ProtectSystem=strict, so the plans go to JT9_DATA_DIR,
inside the unit's ReadWritePaths.
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

#: Where jt9 keeps -w's measured FFT plans.
JT9_DATA_DIR = "/var/lib/psk-recorder/jt9"

#: How long ``jt9 --help`` may take before it counts as unsupported.
PROBE_TIMEOUT_S = 10.0

# 0 FFTW_ESTIMATE, 1 WSJT-X's own, 2 FFTW_MEASURE.  jt9 also takes 3 and 4
# (PATIENT, EXHAUSTIVE), but planning FT8's large FFTs that patiently can
# outlast Jt9Decoder's stall limit; a killed jt9 never saves its plans, so
# each restart would plan again.
_PATIENCE_RANGE = range(0, 3)

_probed: Dict[str, bool] = {}
_wrapper_probed: Dict[str, bool] = {}
_header_probed: Dict[str, bool] = {}


def clear_cache() -> None:
    """Forget every probe result (tests)."""
    _probed.clear()
    _wrapper_probed.clear()
    _header_probed.clear()


def wrapper_takes_speed_flags(wrapper: str, *, run: Callable = subprocess.run) -> bool:
    """True when the jt9_decode at ``wrapper`` passes -w, -a and
    --fast-subtract through: its ``--help`` (on stderr) lists --fast-subtract.

    A wrapper built before 2026-12-24 answers -w or -a with "Unknown option"
    and exits 1, so every group would stop decoding until smd rebuilds it
    (`smd align` or `native-build`; a failed build keeps the old binary).
    Asked once per path for the process; any failure counts as False.
    """
    if wrapper in _wrapper_probed:
        return _wrapper_probed[wrapper]
    try:
        r = run([wrapper, "--help"], capture_output=True, text=True,
                timeout=PROBE_TIMEOUT_S, check=False)
        ok = r.returncode == 0 and "--fast-subtract" in f"{r.stdout or ''}{r.stderr or ''}"
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("jt9_decode --help probe of %s failed: %s", wrapper, exc)
        ok = False
    _wrapper_probed[wrapper] = ok
    return ok


def _help_lists(binary: str, option: str, run: Callable) -> bool:
    try:
        r = run([binary, "--help"], capture_output=True, text=True,
                timeout=PROBE_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("--help probe of %s failed: %s", binary, exc)
        return False
    return r.returncode == 0 and option in f"{r.stdout or ''}{r.stderr or ''}"


def probe_slot_header(wrapper: str, *, run: Callable = subprocess.run) -> bool:
    """True when the jt9_decode at ``wrapper`` lists ``--slot-header`` and the
    jt9 beside it lists ``--shm-band``.  sigmond builds the two at different
    times, so a station can hold one without the other; either program exits
    on an option it does not know, and decoding would stop."""
    return (_help_lists(wrapper, "--slot-header", run)
            and _help_lists(jt9_binary(wrapper), "--shm-band", run))


def takes_slot_header(wrapper: str, *, run: Callable = subprocess.run) -> bool:
    """probe_slot_header, asked once per path for the process."""
    if wrapper not in _header_probed:
        _header_probed[wrapper] = probe_slot_header(wrapper, run=run)
    return _header_probed[wrapper]


def jt9_binary(wrapper: str) -> str:
    """The jt9 that the jt9_decode wrapper at ``wrapper`` runs: its sibling."""
    return str(Path(wrapper).with_name("jt9"))


def supports_fast_subtract(jt9_bin: str, *, run: Callable = subprocess.run) -> bool:
    """True when ``jt9_bin --help`` lists ``--fast-subtract``.

    Asked once per path for the process.  A jt9 that cannot run, takes
    longer than PROBE_TIMEOUT_S, or exits non-zero counts as unsupported.
    """
    if jt9_bin in _probed:
        return _probed[jt9_bin]
    try:
        r = run([jt9_bin, "--help"], capture_output=True, text=True,
                timeout=PROBE_TIMEOUT_S, check=False)
        ok = r.returncode == 0 and "--fast-subtract" in f"{r.stdout or ''}{r.stderr or ''}"
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("jt9 --help probe of %s failed: %s", jt9_bin, exc)
        ok = False
    _probed[jt9_bin] = ok
    return ok


def _patience(value) -> int:
    if isinstance(value, bool):
        p = None
    elif isinstance(value, int):
        p = value
    elif isinstance(value, str) and value.strip().isdigit():
        p = int(value.strip())
    else:
        p = None
    if p is None or p not in _PATIENCE_RANGE:
        logger.warning("decoder_patience %r is not an integer 0-2; using 1", value)
        return 1
    return p


def jt9_extra_args(jt9_bin: str, *, fast_subtract: bool, patience,
                   data_dir: Optional[str],
                   run: Callable = subprocess.run) -> List[str]:
    """The arguments to append to jt9_decode's command line.

    Order: ``--fast-subtract``, ``-w N``, ``-a DIR``; each present only when
    it applies.
    """
    args: List[str] = []
    if fast_subtract:
        if supports_fast_subtract(jt9_bin, run=run):
            args.append("--fast-subtract")
        else:
            logger.warning("jt9 at %s does not list --fast-subtract in its --help; "
                           "decoding without it", jt9_bin)
    args += ["-w", str(_patience(patience))]
    if data_dir:
        args += ["-a", data_dir]
    return args
