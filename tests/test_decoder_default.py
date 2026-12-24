"""jt9 (the UberSDR build over shared memory) is the default FT8/FT4 decoder;
decode_ft8 (ka9q/ft8_lib) is the opt-in low-CPU choice and the fallback when
jt9_decode is not installed (rob, 2026-11-11)."""
import os
import stat
import tempfile
import tomllib
import unittest
from pathlib import Path

from psk_recorder.config import DEFAULTS
from psk_recorder.core import recorder as rec_mod

REPO = Path(__file__).resolve().parent.parent


def _resolve(paths):
    """Run the decoder resolution in _provision_all_receivers with no
    receivers, and return the (kind, path) it logged."""
    r = object.__new__(rec_mod.PskRecorder)
    r._paths = paths
    r._receivers = []
    r._lifetime_entries = []
    with unittest.TestCase().assertLogs(rec_mod.logger, "INFO") as cm:
        r._provision_all_receivers()
    line = next(m for m in cm.output if "decoder_kind=" in m and " path=" in m)
    kind = line.split("decoder_kind=")[1].split()[0]
    path = line.split(" path=")[1].split()[0]
    _resolve.warned = any(m.startswith("WARNING") for m in cm.output)
    return kind, path


class DecoderDefault(unittest.TestCase):
    def test_defaults_pick_jt9(self):
        self.assertEqual(DEFAULTS["paths"]["decoder_kind"], "jt9")

    def test_template_picks_jt9(self):
        t = tomllib.loads((REPO / "config/psk-recorder-config.toml.template")
                          .read_text())
        self.assertEqual(t["paths"]["decoder_kind"], "jt9")
        self.assertEqual(t["paths"]["decoder_jt9"], "/usr/local/bin/jt9_decode")

    def test_wizard_default_is_jt9(self):
        s = (REPO / "scripts/config-wizard.sh").read_text()
        self.assertIn('[[ -z "$decoder_kind" ]] && decoder_kind="jt9"', s)


class Jt9SpeedDefaults(unittest.TestCase):
    def test_defaults(self):
        self.assertIs(DEFAULTS["paths"]["decoder_fast_subtract"], True)
        self.assertEqual(DEFAULTS["paths"]["decoder_patience"], 2)
        self.assertEqual(DEFAULTS["paths"]["decoder_depth"], 3)


class _Rx:
    lifetime_entries = []


def _provision(paths):
    """Run _provision_all_receivers with one stand-in receiver; return the
    keyword arguments it would hand every ReceiverManager."""
    r = object.__new__(rec_mod.PskRecorder)
    r._paths = paths
    r._receivers = [_Rx()]
    r._lifetime_entries = []
    r._provision_with_backoff = lambda rx: None
    r._provision_all_receivers()
    return r._provision_kwargs


class Jt9SpeedWiring(unittest.TestCase):
    def setUp(self):
        from psk_recorder.core import jt9_flags
        self.flags = jt9_flags
        jt9_flags.clear_cache()
        self.addCleanup(jt9_flags.clear_cache)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wrapper = os.path.join(self.tmp.name, "jt9_decode")
        Path(self.wrapper).write_text(
            "#!/bin/sh\necho '  --fast-subtract  Pass --fast-subtract to jt9' >&2\n")
        os.chmod(self.wrapper, stat.S_IRWXU)
        jt9 = os.path.join(self.tmp.name, "jt9")
        Path(jt9).write_text("#!/bin/sh\necho '  --fast-subtract  Ours'\n")
        os.chmod(jt9, stat.S_IRWXU)
        self.data = os.path.join(self.tmp.name, "var", "jt9")
        old = jt9_flags.JT9_DATA_DIR
        jt9_flags.JT9_DATA_DIR = self.data
        self.addCleanup(setattr, jt9_flags, "JT9_DATA_DIR", old)

    def test_recorder_passes_jt9_args_and_makes_the_dir(self):
        kw = _provision({"decoder_jt9": self.wrapper,
                         "decoder_fast_subtract": True, "decoder_patience": 2})
        self.assertEqual(list(kw["decoder_jt9_args"]),
                         ["--fast-subtract", "-w", "2", "-a", self.data])
        self.assertTrue(os.path.isdir(self.data))

    def test_defaults_apply_when_keys_absent(self):
        kw = _provision({"decoder_jt9": self.wrapper})
        self.assertEqual(list(kw["decoder_jt9_args"]),
                         ["--fast-subtract", "-w", "2", "-a", self.data])

    def test_unwritable_data_dir_omits_a(self):
        blocker = os.path.join(self.tmp.name, "file")
        Path(blocker).write_text("")
        self.flags.JT9_DATA_DIR = os.path.join(blocker, "jt9")   # mkdir fails: a file in the way
        with self.assertLogs(rec_mod.logger, "WARNING"):
            kw = _provision({"decoder_jt9": self.wrapper})
        self.assertEqual(list(kw["decoder_jt9_args"]), ["--fast-subtract", "-w", "2"])

    def test_old_wrapper_gets_no_args(self):
        # A jt9_decode built before 2026-12-24 refuses -w, -a and
        # --fast-subtract ("Unknown option", exit 1): sending them would stop
        # every group's decoding until smd rebuilds the wrapper.
        Path(self.wrapper).write_text("#!/bin/sh\necho 'Usage: jt9_decode -j <jt9_path>' >&2\n")
        with self.assertLogs(rec_mod.logger, "WARNING") as cm:
            kw = _provision({"decoder_jt9": self.wrapper})
        self.assertEqual(tuple(kw["decoder_jt9_args"]), ())
        self.assertTrue(any(self.wrapper in m for m in cm.output))

    def test_decode_ft8_kind_gets_no_args(self):
        called = []
        orig = self.flags.supports_fast_subtract
        self.flags.supports_fast_subtract = lambda *a, **k: called.append(a) or orig(*a, **k)
        self.addCleanup(setattr, self.flags, "supports_fast_subtract", orig)
        kw = _provision({"decoder_kind": "decode_ft8", "decoder_jt9": self.wrapper,
                         "decoder_decode_ft8": "/x/decode_ft8"})
        self.assertEqual(tuple(kw["decoder_jt9_args"]), ())
        self.assertEqual(called, [])
        self.assertFalse(os.path.exists(self.data))


class DecoderResolution(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jt9 = os.path.join(self.tmp.name, "jt9_decode")
        Path(self.jt9).write_text("#!/bin/sh\n")
        os.chmod(self.jt9, stat.S_IRWXU)

    def test_unset_kind_uses_jt9_when_installed(self):
        self.assertEqual(_resolve({"decoder_jt9": self.jt9}), ("jt9", self.jt9))

    def test_missing_jt9_decode_falls_back_to_decode_ft8(self):
        missing = os.path.join(self.tmp.name, "nope")
        kind, path = _resolve({"decoder_jt9": missing,
                               "decoder_decode_ft8": "/x/decode_ft8"})
        self.assertEqual((kind, path), ("decode_ft8", "/x/decode_ft8"))
        self.assertTrue(_resolve.warned, "the fallback must be logged")

    def test_explicit_decode_ft8_is_honoured(self):
        self.assertEqual(
            _resolve({"decoder_kind": "decode_ft8", "decoder_jt9": self.jt9,
                      "decoder_decode_ft8": "/x/decode_ft8"}),
            ("decode_ft8", "/x/decode_ft8"))


if __name__ == "__main__":
    unittest.main()
