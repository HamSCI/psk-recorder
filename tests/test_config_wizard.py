"""scripts/config-wizard.sh's own functions, run in bash.

The script is sourced without its main flow.  A stand-in `whiptail` answers
each dialog from a file and records what it was asked; a stand-in
`psk-recorder` prints the config and env the test gives it.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

from psk_recorder import config, configurator

REPO = Path(__file__).resolve().parent.parent
WIZARD = REPO / "scripts" / "config-wizard.sh"


@pytest.fixture
def wizard(tmp_path):
    text = WIZARD.read_text().split("# -------- main flow")[0]
    (tmp_path / "functions.sh").write_text(text)
    (tmp_path / "lib.sh").write_text(
        "HEIGHT=20; WIDTH=78; LIST_HEIGHT=10\npreflight_or_exit_2() { :; }\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "whiptail").write_text(
        '#!/bin/bash\n'
        'printf "%s\\n" "$@" >> "$ASKED"\n'
        'a=$(head -n1 "$ANSWERS"); sed -i 1d "$ANSWERS"\n'
        '[[ "$a" == ESC ]] && exit 1\n'
        'printf "%s" "$a" >&2\n')
    (bindir / "psk-recorder").write_text(
        '#!/bin/bash\n'
        'echo "$*" >> "$CALLS"\n'
        'case "$1" in config) cat "$SHOW" ;; env) cat "$ENVSHOW" ;; esac\n')
    for f in bindir.iterdir():
        f.chmod(0o755)
    envdir = tmp_path / "env"
    envdir.mkdir()

    def run(commands, *, blocks=(), answers=(), env_show=None, config_path=None):
        (tmp_path / "show.json").write_text(json.dumps({"radiod": list(blocks)}))
        (tmp_path / "envshow.json").write_text(json.dumps(env_show or {}))
        (tmp_path / "answers").write_text("".join(a + "\n" for a in answers))
        (tmp_path / "asked").write_text("")
        (tmp_path / "calls").write_text("")
        args = f"edit --config {config_path}" if config_path else "edit"
        r = subprocess.run(
            ["bash", "-c",
             f"set -- {args}; . {tmp_path}/functions.sh; SCRATCH_JSON='{{}}'; {commands}"],
            capture_output=True, text=True, timeout=60,
            env={**os.environ,
                 "PATH": f"{bindir}:{os.environ['PATH']}",
                 "SIGMOND_WIZARD_LIB_SH": str(tmp_path / "lib.sh"),
                 "PSK_RECORDER_HELP_TOML": str(REPO / "config" / "help.toml"),
                 "PSK_RECORDER_ENV_DIR": str(envdir),
                 "SIGMOND_ENV_CACHE": str(tmp_path / "no-cache.json"),
                 "ASKED": str(tmp_path / "asked"),
                 "CALLS": str(tmp_path / "calls"),
                 "ANSWERS": str(tmp_path / "answers"),
                 "SHOW": str(tmp_path / "show.json"),
                 "ENVSHOW": str(tmp_path / "envshow.json")})
        assert r.returncode == 0, r.stderr
        r.asked = (tmp_path / "asked").read_text()
        r.calls = (tmp_path / "calls").read_text()
        return r

    run.envdir = envdir
    return run


def _blocks_after(result):
    return json.loads(result.stdout.strip().splitlines()[-1])["radiod"]


SHOW_SCRATCH = 'collect_radiod; echo; echo "$SCRATCH_JSON"'


def test_a_new_block_is_one_the_recorder_reads(wizard):
    r = wizard(SHOW_SCRATCH, answers=["new", "manual", "rx2-status.local", "done"])
    blocks = _blocks_after(r)
    assert blocks == [{"status": "rx2-status.local"}]
    assert config.resolve_radiod_status(blocks[0]) == "rx2-status.local"


def test_editing_a_block_changes_the_radiod_it_uses(wizard):
    ft8 = {"freqs_hz": [14074000]}
    r = wizard(SHOW_SCRATCH, blocks=[{"status": "a-status.local", "ft8": ft8}],
               answers=["0", "edit", "manual", "b-status.local", "done"])
    assert _blocks_after(r) == [{"status": "b-status.local", "ft8": ft8}]


def test_editing_an_old_block_brings_it_up_to_date(wizard):
    r = wizard(SHOW_SCRATCH,
               blocks=[{"id": "rx888", "radiod_status": "a-status.local"}],
               answers=["0", "edit", "cached-current", "done"])
    assert _blocks_after(r) == [{"status": "a-status.local"}]


def test_delivery_changes_nothing_and_offers_no_route(wizard):
    (wizard.envdir / "AC0G-B4.env").write_text("")
    r = wizard("collect_delivery", answers=[""])
    assert "env apply" not in r.calls
    assert "--checklist" not in r.asked and "--yesno" not in r.asked
    assert "smd config upload psk-recorder AC0G-B4 --on" in r.asked
    assert "server-merge (default)" in r.asked


@pytest.mark.parametrize("env,files,config_path,shown", [
    ({"PSK_DELIVERY_PIPELINES": "server-raw"}, ["AC0G-B4"], None, "server-raw"),
    ({}, ["AC0G-B4"], None, "server-merge (default)"),
    ({}, [], None, "set by smd config upload"),
    ({}, ["A", "B"], None, "set by smd config upload"),
    ({"PSK_DELIVERY_PIPELINES": "server-merge"}, ["A", "B"],
     "/etc/psk-recorder/B.toml", "server-merge"),
])
def test_the_menu_shows_the_delivery_in_force(wizard, env, files, config_path, shown):
    for name in files:
        (wizard.envdir / f"{name}.env").write_text("")
    r = wizard("delivery_summary", env_show=env, config_path=config_path)
    assert r.stdout.strip() == shown
    if config_path:
        assert "--instance B" in r.calls


def _edit(tmp_path, monkeypatch, body, answers, instance="AC0G=B4"):
    from types import SimpleNamespace
    target = tmp_path / "c.toml"
    target.write_text(body)
    monkeypatch.setenv("SIGMOND_INSTANCE", instance)
    monkeypatch.setattr(configurator, "_wizard_available", lambda a: False)
    replies = iter(answers)
    monkeypatch.setattr("builtins.input", lambda *_: next(replies))
    rc = configurator.cmd_config_edit(SimpleNamespace(
        config=target, non_interactive=False, radiod_id=None))
    return rc, target.read_text()


def test_the_text_edit_changes_the_radiod_too(tmp_path, monkeypatch):
    rc, text = _edit(
        tmp_path, monkeypatch,
        '[station]\ncallsign = "AC0G"\ngrid_square = "EM38ww"\n\n'
        '[[radiod]]\nstatus = "a-status.local"\n', ["", "", "b-status.local"])
    assert rc == 0
    assert 'status = "b-status.local"' in text


def test_the_text_edit_sends_an_old_config_to_migrate(tmp_path, monkeypatch, capsys):
    body = ('[station]\ncallsign = "AC0G"\ngrid_square = "EM38ww"\n\n'
            '[[radiod]]\nid = "x"\nradiod_status = "a-status.local"\n')
    rc, text = _edit(tmp_path, monkeypatch, body, [])
    assert rc == 1 and text == body
    out = capsys.readouterr()
    assert "smd admin radiod migrate" in out.out + out.err
