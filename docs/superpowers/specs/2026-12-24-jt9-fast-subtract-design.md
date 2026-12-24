# jt9 speed flags in psk-recorder: design

Approved by Michael, 2026-12-24.

## Why

FT8 and FT4 decoding takes the largest share of CPU on a busy station. On
AB4EJ psk-recorder used about 2.6 cores in a 10 s sample, against 0.8 on
AC0G-B4 with the same configuration. AB4EJ then lacked the headroom to start
chirp-recorder.

Our UberSDR jt9 already carries two options that cut that cost, from Rob's
pull requests #3 and #7 to madpsy/ubersdr_wsprd (merged 2026-10-19 and
2026-11-27, in the v3.100 pin 3bfa5e8):

- `--fast-subtract` smooths each decoded signal's subtraction at a low rate
  in place of two large FFTs. It covers FT8, FT4 and FT2.
- `-w N` sets how patiently FFTW plans the decoders' kept FFTs. `-w 2` means
  FFTW_MEASURE.

Rob measured both on a Ryzen 5 5560U (AB4EJ's processor) over 504 live FT8
periods: at depth 3, `-w 2 --fast-subtract` took 396 s of CPU against 651 s,
39 % less, for 7,411 decodes against 7,412.

psk-recorder uses neither. Its wrapper, `vendor/jt9-decode/jt9_decode.cpp`,
starts jt9 with a fixed `-w 1` and never passes `--fast-subtract`.

## Goal

psk-recorder decodes FT8 and FT4 with `--fast-subtract` and `-w 2`, at depth
3 as now, on every station whose jt9 supports them.

Non-goals: no change of depth; no `--nn`; no change to meteor-scatter or
wspr-recorder.

Anti-goal: a station whose jt9 lacks the option must never lose its
decoding. A jt9 that meets an unknown option exits with status 2, and
psk-recorder would restart it in a loop.

## Constraints found in the code

- **The plan file needs a writable home.** With `-w 2`, jt9 imports and
  exports its measured plans as `jt9_wisdom-w2.dat` in its data directory
  (`-a`, default `.`), resolved against the working directory. The unit runs
  in `/opt/git/sigmond/psk-recorder`, which `ProtectSystem=strict` makes
  read-only. jt9 would then measure its plans at every start (Rob: about
  20 s the first time) and never keep them. In shared-memory mode `-a`
  touches nothing but that file.
- jt9 exports the file only on a clean end (status 0). jt9_decode's
  shutdown sends 999, and jt9's orphan check also returns 0, so a normal stop
  keeps the plans.
- sigmond (`lib/sigmond/jt9_decode.py`) rebuilds the wrapper whenever
  psk-recorder's vendored source changes, so a new psk-recorder pin carries
  the change to stations with no new rollout machinery.

## Approaches considered

1. **Flags fixed inside the wrapper.** Smallest diff. No way to turn them
   off and no protection for an older jt9. Rejected.
2. **The wrapper probes jt9 itself.** Puts the decision in vendored C++ that
   Python tests cannot reach. Rejected.
3. **The wrapper passes the flags through; psk-recorder decides.** Chosen.
   The config can turn each off, and Python decides whether the jt9 supports
   the option, where tests can reach it.

## Design

1. `jt9_decode` gains three arguments, each passed to jt9 unchanged:
   `--fast-subtract`, `-w N` (default 1, as now) and `-a DIR` (default `.`,
   as now). Without them the wrapper starts jt9 exactly as it does today.
2. psk-recorder's config gains `decoder_fast_subtract` (default `true`) and
   `decoder_patience` (default `2`; 1 restores WSJT-X's output to the bit).
3. Before starting a group's wrapper, psk-recorder reads `jt9 --help` once
   per process. When the help lists no `--fast-subtract`, it leaves that flag
   off and logs one warning that names the jt9 path. `-w` needs no probe:
   every jt9 accepts it.
4. psk-recorder passes `-a /var/lib/psk-recorder/jt9` and creates that
   directory at start. `/var/lib/psk-recorder` already sits in the unit's
   ReadWritePaths.
5. The startup log line for each group names the flags in use, so a station
   shows what it runs.

## Check on a station

One station, an hour before and an hour after, at the same hours of the
following day if the band changes too much: FT8 and FT4 decodes per slot,
psk-recorder's CPU (cgroup `cpu.stat`) and its CPU pressure. Pass: decodes
within 1 % and CPU clearly lower. AB4EJ serves as the test bed; AC0G-B4
stays with the archive-seam bench until 2026-12-24 17:50Z.

## Left to the builder

The names of the wrapper's new long options, the test layout, and where the
help probe's result lives.
