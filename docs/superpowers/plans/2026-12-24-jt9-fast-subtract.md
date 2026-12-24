# jt9 speed flags in psk-recorder: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** psk-recorder decodes FT8 and FT4 with jt9's `--fast-subtract` and `-w 2`, at depth 3, on every station whose jt9 supports them.

**Architecture:** The vendored `jt9_decode` wrapper passes three new arguments straight to jt9. A new Python module decides which of them to send: it reads `jt9 --help` once and builds the argument list from config. `Jt9Decoder` appends that list to its command line; the recorder computes it once and threads it down the same path `decoder_depth` takes today.

**Tech Stack:** Python 3.10+, pytest; C++11 with Qt5Core (`vendor/jt9-decode/Makefile`).

**Spec:** `docs/superpowers/specs/2026-12-24-jt9-fast-subtract-design.md`

## Global Constraints

- Defaults: `decoder_fast_subtract = true`, `decoder_patience = 2`, jt9 data dir `/var/lib/psk-recorder/jt9`.
- `decoder_depth` stays 3; no `--nn`; meteor-scatter and wspr-recorder untouched.
- Without the new arguments the wrapper starts jt9 exactly as today: `-s <name> -w 1 -m 1 -e . -a . -t <tmp>`.
- A jt9 whose `--help` lacks the text `--fast-subtract` never receives that flag; psk-recorder logs one WARNING naming the jt9 path.
- `-w` needs no probe; every jt9 accepts it.
- Tests run with `-o addopts=""`. Do not push; PyPI and the fleet pin follow a release.

## Review Focus

1. `jt9 --help` hangs, is missing, or exits non-zero: treat as unsupported, no exception, decoding starts (Task 2 test).
2. `decoder_patience` outside 0-4 or not an integer ("fast", 7): log a WARNING and use 1 (Task 2 test).
3. `/var/lib/psk-recorder/jt9` cannot be created: omit `-a`, log a WARNING, decoding starts (Task 3 test).
4. `decoder_kind = "decode_ft8"`: no flag reaches anything; behaviour unchanged (Task 3 test).
5. A restart of `jt9_decode` after a crash keeps the same flags (Task 3 test).

---

### Task 1: The wrapper passes `--fast-subtract`, `-w N`, `-a DIR` to jt9

**Files:**
- Modify: `vendor/jt9-decode/jt9_decode.cpp` (argument parser ~line 780-830, usage text, `args <<` ~line 974)
- Test: `tests/test_jt9_decode_args.py` (new)

**Interfaces:**
- Produces: `jt9_decode ... [--fast-subtract] [-w N] [-a DIR]`. Defaults `-w 1`, `-a .`, no `--fast-subtract`. `-t` stays multithread; the new names do not collide.

- [ ] **Step 1: Write the failing test.** The test builds the wrapper with `make -C vendor/jt9-decode` into a copy under `tmp_path` (skip with `pytest.skip` when `pkg-config --exists Qt5Core` or `moc` fails). It points `-j` at a fake jt9: a shell script that writes `"$@"` one per line to a file and exits 0. It runs the wrapper as `jt9_decode -j <fake> -m FT8 -d 3 -T <new args>` with stdin closed and `timeout=20`; the wrapper may exit non-zero or time out once its jt9 dies, so the test kills it if needed and reads the file either way.

```python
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
```

- [ ] **Step 2: Run it.** `uv run pytest -o addopts="" tests/test_jt9_decode_args.py -v` → `test_new_args_reach_jt9` FAILS (the wrapper rejects or ignores the options).
- [ ] **Step 3: Implement.** Parse `--fast-subtract` (bool), `-w` (int, default 1) and `-a` (QString, default "."); put them into the jt9 `args` list in place of the fixed `"1"` and `"."`, with `--fast-subtract` appended when set. Add each to `--help`. Note the change in `vendor/jt9-decode/PROVENANCE.md`.
- [ ] **Step 4: Run it.** Same command → both PASS.
- [ ] **Step 5: Commit.** `git commit -m "jt9_decode: pass --fast-subtract, -w and -a through to jt9"`

### Task 2: `core/jt9_flags.py` decides the flags

**Files:**
- Create: `src/psk_recorder/core/jt9_flags.py`
- Test: `tests/test_jt9_flags.py`

**Interfaces:**
- Produces:
  - `jt9_binary(wrapper: str) -> str`: `str(Path(wrapper).with_name("jt9"))`, the rule `Jt9Decoder._spawn_locked` uses today.
  - `supports_fast_subtract(jt9_bin: str, *, run=subprocess.run) -> bool`: runs `[jt9_bin, "--help"]` (timeout 10 s, output captured), True when stdout+stderr contains `--fast-subtract`. Cached per path for the process. Any OSError, timeout or non-zero exit: False.
  - `jt9_extra_args(jt9_bin: str, *, fast_subtract: bool, patience, data_dir: Optional[str], run=subprocess.run) -> list[str]`: order `["--fast-subtract", "-w", str(p), "-a", data_dir]`, each part present only when it applies.

- [ ] **Step 1: Write the failing tests.**

```python
def test_flags_when_supported():
    run = fake_run(stdout="  --fast-subtract  Ours (FT8, FT4, FT2) ...")
    assert jt9_extra_args("/x/jt9", fast_subtract=True, patience=2,
                          data_dir="/d", run=run) == \
        ["--fast-subtract", "-w", "2", "-a", "/d"]

def test_unsupported_jt9_drops_flag_and_warns(caplog):
    run = fake_run(stdout="usage: jt9 [OPTIONS] file1 ...")
    args = jt9_extra_args("/y/jt9", fast_subtract=True, patience=2, data_dir=None, run=run)
    assert args == ["-w", "2"]
    assert "/y/jt9" in caplog.text and "fast-subtract" in caplog.text

def test_probe_failures_read_unsupported():
    for exc in (FileNotFoundError(), subprocess.TimeoutExpired("jt9", 10)):
        assert supports_fast_subtract(f"/z{id(exc)}/jt9", run=raising(exc)) is False
    assert supports_fast_subtract("/n/jt9", run=fake_run(stdout="--fast-subtract", returncode=2)) is False

def test_probe_runs_once_per_path():
    run = fake_run(stdout="--fast-subtract")
    supports_fast_subtract("/c/jt9", run=run); supports_fast_subtract("/c/jt9", run=run)
    assert run.calls == 1

def test_fast_subtract_off_skips_probe():
    run = fake_run(stdout="--fast-subtract")
    assert jt9_extra_args("/o/jt9", fast_subtract=False, patience=1, data_dir=None, run=run) == ["-w", "1"]
    assert run.calls == 0

@pytest.mark.parametrize("bad", [7, -1, "fast", None])
def test_bad_patience_uses_1(bad, caplog):
    assert jt9_extra_args("/p/jt9", fast_subtract=False, patience=bad, data_dir=None) == ["-w", "1"]
    assert "patience" in caplog.text
```

  The tests clear the cache between cases (an autouse fixture calling the cache's `cache_clear()` or equivalent).
- [ ] **Step 2: Run them.** `uv run pytest -o addopts="" tests/test_jt9_flags.py -v` → FAIL (module missing).
- [ ] **Step 3: Implement** the three functions as the Interfaces block gives them. Patience accepts an int or a digit string in 0-4.
- [ ] **Step 4: Run them.** Same command → all PASS.
- [ ] **Step 5: Commit.** `git commit -m "jt9_flags: decide jt9's speed flags from config and jt9 --help"`

### Task 3: Config defaults and the path to `Jt9Decoder`

**Files:**
- Modify: `src/psk_recorder/config.py:90-94` (defaults beside `decoder_depth`)
- Modify: `src/psk_recorder/core/jt9_group.py` (`__init__` gains `extra_args: Sequence[str] = ()`; `_spawn_locked` uses `jt9_binary`, appends `extra_args` after `-T`, and names them in its INFO line)
- Modify: `src/psk_recorder/core/recorder.py:~556` (compute once), `core/receiver_manager.py:~164, ~283, ~317` and `core/slot.py:~167, ~220` (thread `decoder_jt9_args` beside `decoder_depth`)
- Modify: `config/psk-recorder-config.toml.template`, `docs/CONFIG.md` (the two keys, one commented line each, default and meaning)
- Test: `tests/test_jt9_group.py`, `tests/test_config.py`, and the recorder's existing test file for decoder wiring

**Interfaces:**
- Consumes: `jt9_binary`, `jt9_extra_args` from Task 2.
- Produces: config keys `decoder_fast_subtract` (default `True`) and `decoder_patience` (default `2`) in the `paths` defaults; keyword `decoder_jt9_args: Sequence[str] = ()` on `ReceiverManager` and `SlotWorker`; `Jt9Decoder(..., extra_args=...)`.

- [ ] **Step 1: Write the failing tests.**

```python
# test_config.py
def test_jt9_speed_defaults():
    paths = load_config(minimal_toml).paths   # however the file loads a config today
    assert paths["decoder_fast_subtract"] is True
    assert paths["decoder_patience"] == 2

# test_jt9_group.py
def test_extra_args_follow_T_and_survive_restart(fake_popen):
    d = Jt9Decoder("/usr/local/bin/jt9_decode", "ft8", depth=3, cadence_sec=15,
                   name="g", popen=fake_popen, sweep=lambda: None,
                   extra_args=["--fast-subtract", "-w", "2", "-a", "/v"])
    d.start(); first = fake_popen.cmds[-1]
    assert first[first.index("-T") + 1:] == ["--fast-subtract", "-w", "2", "-a", "/v"]
    d._restart_locked("test")   # under its lock, as the existing restart tests do
    assert fake_popen.cmds[-1] == first

# recorder wiring (existing recorder test file)
def test_recorder_passes_jt9_args(monkeypatch, tmp_path): ...
    # decoder_kind "jt9", data dir under tmp_path: ReceiverManager receives
    # decoder_jt9_args == jt9_extra_args(...) for that dir, and the dir exists.
def test_unwritable_data_dir_omits_a(monkeypatch, caplog): ...
    # mkdir raises PermissionError: args carry no "-a", one WARNING, no exception.
def test_decode_ft8_kind_gets_no_args(...): ...
    # decoder_kind "decode_ft8": decoder_jt9_args == () and jt9 --help never runs.
```

  Fill the three recorder tests with that file's own fixtures; the comments state what each asserts.
- [ ] **Step 2: Run them.** `uv run pytest -o addopts="" tests/test_jt9_group.py tests/test_config.py <recorder test file> -v` → the new tests FAIL.
- [ ] **Step 3: Implement.** In the recorder, for `decoder_kind == "jt9"` only: create `/var/lib/psk-recorder/jt9` (`mkdir(parents=True, exist_ok=True)`; on OSError warn and pass `data_dir=None`), call `jt9_extra_args(jt9_binary(decoder), fast_subtract=bool(paths["decoder_fast_subtract"]), patience=paths["decoder_patience"], data_dir=...)`, and pass the list down as `decoder_jt9_args`. The data dir comes from a module constant `JT9_DATA_DIR` in `jt9_flags.py` so the test can monkeypatch it.
- [ ] **Step 4: Run them.** Same command → PASS. Then the whole suite with a private temp dir: `mkdir -p ~/hamsci/tasks/psk-fs && TMPDIR=~/hamsci/tasks/psk-fs uv run pytest -o addopts="" tests/ -q --basetemp ~/hamsci/tasks/psk-fs/bt > ~/hamsci/tasks/psk-fs/suite.log 2>&1; tail -3 ~/hamsci/tasks/psk-fs/suite.log; rm -rf ~/hamsci/tasks/psk-fs` → no failures beyond any present on `main` before Task 1 (record those first).
- [ ] **Step 5: Commit.** `git commit -m "psk-recorder: decode with jt9 --fast-subtract and -w 2 (config: decoder_fast_subtract, decoder_patience)"`

## After the code (not tasks: they need Michael)

- A psk-recorder release and its pin in sigmond's `release/components.toml`; sigmond rebuilds the wrapper when the vendored source changes.
- The station check from the spec: AB4EJ, an hour before and after, decodes per slot within 1 % and psk-recorder CPU clearly lower; then a ledger item.
