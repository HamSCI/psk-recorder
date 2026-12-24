"""core/jt9_flags: which speed flags psk-recorder sends to jt9."""
import logging
import subprocess

import pytest

from psk_recorder.core import jt9_flags
from psk_recorder.core.jt9_flags import jt9_binary, jt9_extra_args, supports_fast_subtract


class FakeRun:
    def __init__(self, stdout="", stderr="", returncode=0, exc=None):
        self.stdout, self.stderr, self.returncode, self.exc = stdout, stderr, returncode, exc
        self.calls = 0

    def __call__(self, argv, **kw):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


@pytest.fixture(autouse=True)
def _clear_cache():
    jt9_flags.clear_cache()
    yield
    jt9_flags.clear_cache()


def test_jt9_binary_is_the_wrappers_sibling():
    assert jt9_binary("/usr/local/bin/jt9_decode") == "/usr/local/bin/jt9"


def test_flags_when_supported():
    run = FakeRun(stdout="  --fast-subtract  Ours (FT8, FT4, FT2) ...")
    assert jt9_extra_args("/x/jt9", fast_subtract=True, patience=2,
                          data_dir="/d", run=run) == \
        ["--fast-subtract", "-w", "2", "-a", "/d"]


def test_help_on_stderr_counts():
    run = FakeRun(stderr="--fast-subtract")
    assert supports_fast_subtract("/e/jt9", run=run) is True


def test_unsupported_jt9_drops_flag_and_warns(caplog):
    caplog.set_level(logging.WARNING)
    run = FakeRun(stdout="usage: jt9 [OPTIONS] file1 ...")
    args = jt9_extra_args("/y/jt9", fast_subtract=True, patience=2, data_dir=None, run=run)
    assert args == ["-w", "2"]
    assert "/y/jt9" in caplog.text and "fast-subtract" in caplog.text


@pytest.mark.parametrize("run", [
    FakeRun(exc=FileNotFoundError()),
    FakeRun(exc=PermissionError()),
    FakeRun(exc=subprocess.TimeoutExpired("jt9", 10)),
    FakeRun(stdout="--fast-subtract", returncode=2),
])
def test_probe_failures_read_unsupported(run):
    assert supports_fast_subtract("/z/jt9", run=run) is False


def test_probe_runs_once_per_path():
    run = FakeRun(stdout="--fast-subtract")
    supports_fast_subtract("/c/jt9", run=run)
    supports_fast_subtract("/c/jt9", run=run)
    assert run.calls == 1


def test_fast_subtract_off_skips_probe():
    run = FakeRun(stdout="--fast-subtract")
    assert jt9_extra_args("/o/jt9", fast_subtract=False, patience=1,
                          data_dir=None, run=run) == ["-w", "1"]
    assert run.calls == 0


def test_patience_digit_string_accepted():
    assert jt9_extra_args("/q/jt9", fast_subtract=False, patience="2",
                          data_dir=None) == ["-w", "2"]


@pytest.mark.parametrize("bad", [7, -1, 3, 4, "fast", None, True, 2.5])
def test_bad_patience_uses_1(bad, caplog):
    caplog.set_level(logging.WARNING)
    assert jt9_extra_args("/p/jt9", fast_subtract=False, patience=bad,
                          data_dir=None) == ["-w", "1"]
    assert "patience" in caplog.text


def test_data_dir_constant():
    assert jt9_flags.JT9_DATA_DIR == "/var/lib/psk-recorder/jt9"


def test_wrapper_probe_reads_stderr_help():
    run = FakeRun(stderr="  --fast-subtract  Pass --fast-subtract to jt9")
    assert jt9_flags.wrapper_takes_speed_flags("/w/jt9_decode", run=run) is True


@pytest.mark.parametrize("run", [
    FakeRun(stderr="Usage: jt9_decode -j <jt9_path> [options]"),
    FakeRun(exc=FileNotFoundError()),
    FakeRun(exc=subprocess.TimeoutExpired("jt9_decode", 10)),
])
def test_old_or_broken_wrapper_reads_unsupported(run):
    assert jt9_flags.wrapper_takes_speed_flags("/old/jt9_decode", run=run) is False
