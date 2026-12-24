"""jt9_decode passes --fast-subtract, -w N and -a DIR through to jt9.

Builds the vendored wrapper into tmp_path and points it at a fake jt9 that
writes its argv to a file.  The wrapper may exit non-zero or hang once its
jt9 dies; the test kills it if needed and reads the file either way.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

VENDOR = Path(__file__).resolve().parents[1] / "vendor" / "jt9-decode"


def _have_qt() -> bool:
    if shutil.which("moc") is None or shutil.which("g++") is None:
        return False
    return subprocess.run(["pkg-config", "--exists", "Qt5Core"]).returncode == 0


@pytest.fixture(scope="module")
def wrapper(tmp_path_factory):
    if not _have_qt():
        pytest.skip("Qt5Core, moc or g++ missing: cannot build jt9_decode")
    build = tmp_path_factory.mktemp("jt9-decode")
    src = build / "src"
    shutil.copytree(VENDOR, src, ignore=shutil.ignore_patterns("jt9_decode", "*.moc", "*.o"))
    r = subprocess.run(["make", "-C", str(src)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    return src / "jt9_decode"


@pytest.fixture
def fake_jt9(tmp_path):
    out = tmp_path / "argv.txt"
    script = tmp_path / "jt9"
    script.write_text(f'#!/bin/sh\nfor a in "$@"; do echo "$a"; done > {out}\nexit 0\n')
    script.chmod(0o755)
    return script, out


def run_wrapper(wrapper, fake_jt9, extra):
    script, out = fake_jt9
    cmd = [str(wrapper), "-j", str(script), "-m", "FT8", "-d", "3", "-T", *extra]
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
    try:
        p.wait(timeout=20)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
    assert out.exists(), "the wrapper never started jt9"
    return out.read_text().splitlines()


def test_default_args_unchanged(fake_jt9, wrapper):
    argv = run_wrapper(wrapper, fake_jt9, [])
    assert argv[argv.index("-w") + 1] == "1"
    assert argv[argv.index("-a") + 1] == "."
    assert "--fast-subtract" not in argv


def test_new_args_reach_jt9(fake_jt9, wrapper, tmp_path):
    argv = run_wrapper(wrapper, fake_jt9,
                       ["--fast-subtract", "-w", "2", "-a", str(tmp_path)])
    assert "--fast-subtract" in argv
    assert argv[argv.index("-w") + 1] == "2"
    assert argv[argv.index("-a") + 1] == str(tmp_path)
    assert argv.count("-w") == 1 and argv.count("-a") == 1


def test_built_wrapper_passes_the_probe(wrapper):
    from psk_recorder.core import jt9_flags
    jt9_flags.clear_cache()
    try:
        assert jt9_flags.wrapper_takes_speed_flags(str(wrapper)) is True
    finally:
        jt9_flags.clear_cache()
