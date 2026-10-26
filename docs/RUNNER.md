# Self-hosted CI runner for the GDS workflow

The `gds` job of `.github/workflows/gds.yaml` runs on a self-hosted GitHub
Actions runner because GitHub-hosted runners cannot finish the LibreLane
hardening inside their 6-hour job cap (the private-repository 2-core runner
needs ~7 h; the measurements are in `docs/spec/AREA.md`, "CI hardening
runtime"). The `lvs`, `precheck`, `gl_test` and `viewer` jobs only consume the
hardening artifacts and stay on GitHub-hosted runners.

## Where it is

| Item | Value |
|---|---|
| Host | M4 Mac mini (12 cores, 24 GB), reached over Tailscale with key-based ssh as `$REMOTE_HOST` (`user@host`, see "Settings for the scripts" below) |
| VM | OrbStack machine `tt-runner`, Ubuntu 24.04 arm64, Docker Engine 29 inside the VM |
| Runner | `mini-orb-tt`, labels `self-hosted, Linux, ARM64, tt-harden`, installed as a systemd service, runs as user `runner` |
| Runner files | `/home/runner/actions-runner` (`_work/` holds the checkouts and `runs/wokwi`) |
| Wheelhouse | `/home/runner/wheelhouse`, referenced by `/etc/pip.conf` (`find-links`) |

The gds job takes about 2 hours there (four OpenROAD threads; the VM sees
all 12 cores). The whole `gds` workflow takes about 4.5 hours, because the
`precheck` job starts after it on a GitHub-hosted runner and takes about 2
hours itself, almost all of it the KLayout sg13cmos5l DRC (4 h 31 min on the
`v0.3-signoff` tag run, run 35644092696: `gds` 2 h 20 min 56 s, `precheck`
2 h 9 min 59 s). The mini is configured never to sleep (`pmset`: sleep 0,
wake-on-LAN on); the VM and the runner service start with OrbStack.

## Why the VM looks the way it does

* **Docker Engine inside the VM**, not the host's OrbStack engine: the TT
  action runs LibreLane with `--dockerized`, which bind-mounts the runner's
  workspace and `PDK_ROOT` by their Linux paths. Those paths only exist
  inside the VM.
* **User `runner` with passwordless sudo**: the TT action hard-codes
  `PDK_ROOT=/home/runner/pdk` and installs apt packages
  (`librsvg2-bin pngquant ghdl-llvm`, pre-installed here as well).
* **Python 3.11 wheels for `klayout` and `gdstk`**: neither package ships
  Linux arm64 wheels, so `pip install -r tt/requirements.txt` would compile
  both on every run (klayout takes a long time). They were built once with
  a deadsnakes Python 3.11 (the version the action installs through
  `setup-python`) into the wheelhouse; `/etc/pip.conf` makes every pip on
  the VM look there first. When TT bumps either version, rebuild:

  ```bash
  ~/build311/bin/pip wheel --no-deps -w ~/wheelhouse gdstk==<ver> klayout==<ver>
  ```

## Operating it

From the Mac (all through the mini):

```bash
ssh "$REMOTE_HOST" '~/.orbstack/bin/orb -m tt-runner -u runner bash -c "cd ~/actions-runner && sudo ./svc.sh status"'
```

| Task | Command inside the VM (`orb -m tt-runner -u runner`) |
|---|---|
| Restart the runner service | `cd ~/actions-runner && sudo ./svc.sh stop && sudo ./svc.sh start` |
| Live job log | `journalctl -u 'actions.runner.*' -f` |
| Free disk after many runs | `rm -rf ~/actions-runner/_work/tempo/tempo/runs/wokwi; docker system prune -f` |
| Re-register (new token) | `./config.sh remove --token <t>` then `./config.sh --url https://github.com/elementalcollision/tempo --token <t> --name mini-orb-tt --labels tt-harden`; tokens come from `gh api -X POST repos/elementalcollision/tempo/actions/runners/registration-token --jq .token` |
| Update the runner | stop the service, download the new `actions-runner-linux-arm64-<ver>.tar.gz` over the directory, start it (or let GitHub auto-update it) |

GitHub side: repository Settings → Actions → Runners shows `mini-orb-tt`
online/offline; `gh api repos/elementalcollision/tempo/actions/runners`
does the same.

## Expected job outcomes

* `gds`: passes on the runner (2026-09-17: 2 h 8 min on the main dispatch,
  run 35195282199, 2 h 7 min on the `v0.2-signoff` tag run, run 35218140984,
  output identical to the local sprint-6h signoff both times; 2026-09-21:
  2 h 21 min on the `v0.3-signoff` tag run, run 35644092696, output identical
  to the local option-C hardening, normalised GDS hash da2f004d33660ca0).
  The first GDS run since then was dispatched on `main` at 9697a2f on
  2026-10-26 (13:13 UTC, run 40328753431) to show that the runner and the
  flow still work after 35 days without one, and passed, every job green. Its
  `gds` job took 2 h 2 min 36 s (13:13:43 to 15:16:19 UTC; the tag run's took
  2 h 20 min 56 s), and the whole workflow 4 h 17 min 47 s. Its checkout cleaned
  the workspace the tag run had left at 42399f0 and switched to `main` at
  9697a2f; tt-support-tools `ihp-sg13cmos5l` was at d66cf17 (the tag run's
  `gds` job used its parent f6bf5c5; the one commit between them adds an 8x4
  tile DEF and a `tile_sizes.yaml` entry), and `tt-gds-action@ihp-cmos5l`
  resolved to 3412659, as in the tag run. Whether the GDS, LEF and netlist it
  produced equal the tag run's has not been checked: its `tt_submission`
  artifact is 18,896,498 bytes against the tag run's 21,751,690, a difference
  that is not explained yet (`docs/STATUS.md`, "GDS dry run on `main`
  (2026-10-26)").
* `lvs`: RETRACE (pinned by `RETRACE_SHA` at `.github/workflows/lvs.yaml:36`,
  now 586f20c) passes on the `v0.3-signoff` build: 62,262 of 62,262
  placements, 20 passed, 1 skipped (the tag run at 0091088, in 147.91 s; on
  2026-09-23 at 586f20c, whose extractor also binds via shapes drawn directly
  in the top cell, checked locally and in CI, by the `lvs` dispatch run
  35862338455 on c8a455b against the tag run's `GDS_logs`, in 193.79 s: the
  report on v0.3 is identical, and the fire drill finds all six planted
  faults). The pin history: 2ff89c3 when `lvs.yaml` was added (2b7adca,
  2026-09-19); d3a46a6 (9d69b14), ee8f861 (4d016b6) and 0091088 (fb314df),
  all 2026-09-21; 586f20c (c8a455b, 2026-09-23). The `lvs` job of a `gds` run is
  `./.github/workflows/lvs.yaml` of the commit the run is on (`gds.yaml:32`),
  so the tag run at 42399f0 used 0091088, and a run on `main` uses 586f20c:
  the first full `gds` run at that pin is run 40328753431, whose `lvs` job
  passed on 2026-10-26 (3 min 53 s): 62,262 of 62,262 placements matched
  (only_gds 0, only_def 0, ambiguous 0), pytest 20 passed, 1 skipped in
  134.18 s.
* `precheck`: failed up to `v0.2-signoff` on the two known SRAM-macro checks
  (`docs/PRECHECK.md`), everything else passing. Since then the Layer check
  is fixed upstream and `v0.3-signoff`'s power grid passes the Pin check
  (9 of 9 locally); on the `v0.3-signoff` tag run it passed, 9 of 9, and
  with it the whole workflow. On the dry run on `main` (run 40328753431, on
  tt-support-tools d66cf17) the job passed in 2 h 15 min 5 s: its log shows
  the same seven "INFO: Running" steps as the tag run and "INFO: Precheck
  passed". Its results file was not inspected, so no check count is recorded
  for that run.
* `gl_test`: passes (system tests 6/6 on the `v0.2-signoff` and
  `v0.3-signoff` tag runs, and 6 of 6 on the dry run on `main`, run
  40328753431, in 7 min 11 s).
* `viewer`: passes since 2026-09-17 (on the `v0.3-signoff` tag run it
  republished the viewer with the v0.3 layout, and on the dry run on `main`,
  run 40328753431, it deployed again in 26 s after the reset of 2026-10-26
  described below); before that it **failed until GitHub Pages was enabled** for the repository
  ("Ensure GitHub Pages has been enabled", HTTP 404 from
  `actions/deploy-pages`). The job only publishes the 3D layout viewer and
  has no bearing on the submission artifact. Enabling Pages (Settings →
  Pages; source "GitHub Actions" since 2026-10-26, see below) makes it pass,
  but note that a Pages site built from a private repository is still
  publicly reachable on Pro and Team plans (access-controlled Pages needs
  Enterprise), so it publishes the layout viewer before the repository itself
  goes public. Pages was enabled on 2026-09-17, in legacy (branch) mode (its
  first `pages-build-deployment` run, 35207090844, built 77021da that day);
  the job also needs the `github-pages` environment declared on it (in
  `gds.yaml` since d4d5a8a) and, for tag runs, a deployment policy
  on that environment that allows tags (`v*`): the environment GitHub creates
  allows only the `main` branch, so a tag run's viewer job fails with
  `Tag "v0.2-signoff" is not allowed to deploy to github-pages` without a
  tag rule (Settings → Environments → github-pages → Deployment branches
  and tags). A `v*` tag rule was added on 2026-09-17, after which the tag
  run's viewer job passed on re-run and the viewer was published at
  <https://elementalcollision.github.io/tempo/>. Changed on 2026-10-26: from
  2026-09-17 until then the site was in legacy (branch) mode, which
  redeploys the files of the branch (`main`) on every push to it, over
  whatever the viewer job deployed (first at 87223d3 on 2026-09-21, 23:54
  UTC, after the tag run's viewer job; the last legacy
  `pages-build-deployment` run succeeded on 2026-10-22, at 9697a2f). The
  site was unpublished and re-created in "GitHub Actions" mode, so the
  `viewer` job of the `gds` workflow is now the only thing that publishes to
  it. Every path then returned 404 (checked 2026-10-26 at the URL above)
  until the `viewer` job of run 40328753431 on `main`, dispatched
  2026-10-26, deployed again (15:16:26 to 15:16:52 UTC); the URL returned
  HTTP 200 at 17:32 UTC that day. The `github-pages` environment still allows
  `main` (branch) and `v*` (tag), so a `gds` run on `main` or on a tag can
  deploy it, and the site shows what the last such `viewer` job deployed.

## Co-simulation sweeps in the VM

The same VM doubles as a simulation host (Icarus 12 from apt, a cocotb 2.0.1
venv at `/home/runner/cosimvenv`, a copy of the tree at `/home/runner/cosim`
rsynced from the mini's checkout, which OrbStack exposes at `/mnt/mac`). It
runs the ISS-vs-RTL co-simulation at about the local speed on its 12 cores:

```bash
scripts/remote_cosim.sh sync            # local tree -> mini -> VM
scripts/remote_cosim.sh run 101 120 60  # 120 seeds from 101, programs of 60 steps, all categories
scripts/remote_cosim.sh status          # mismatches and results so far (~/sweep.log in the VM)
```

The runner service and a sweep share the VM; a sweep started while the gds
job is hardening only slows both down. Since Homebrew on the mini was
updated (2026-09-18) the mini also runs the simulation natively (Icarus 13
and Python 3.12 from Homebrew, venv `~/tempo-venv`, the synced checkout):
`scripts/remote_cosim.sh native 461 80 80` starts such a sweep, `nstatus` /
`nlog` follow it; native and VM sweeps can run at the same time.

## Settings for the scripts

`scripts/remote_cosim.sh` and `scripts/remote_harden.sh` (and `lanes/remote.sh`
and `lanes/fleet.py`, which read the same variable) reach the mini with
`REMOTE_HOST=user@host`. The two `scripts/` have no default for it: they stop
with `REMOTE_HOST: set REMOTE_HOST ...` when it is unset. Export it, or put it in
`scripts/local.env`, which `scripts/env.sh` and the two scripts source if it
exists (copy `scripts/local.env.example`; the file is untracked and in
`.gitignore`). An exported variable wins over the file.

On the mini the scripts put this checkout (and the PDK) at the same path
relative to `$HOME` as on the machine they run on (the mini's `$HOME` is read
over ssh once per run); `REMOTE_REPO` and `REMOTE_PDK` override that, and
`MAC_REPO` (the checkout as the VM sees it, default `/mnt/mac$REMOTE_REPO`),
`ORB_MACHINE` and `ORB_USER` (default `tt-runner`, `runner`) name the VM
side. The local PDK is `$PDK_ROOT` (default `~/ttsetup/pdk`, as in
`scripts/env.sh`).

## Security note

Self-hosted runners execute whatever the triggering workflow contains. The
`gds` workflow runs only on `v*` tags and manual dispatch, which forks cannot
trigger, and every other workflow stays on GitHub-hosted runners. Keep it
that way while the runner is registered, and do not add `pull_request`
triggers to `gds.yaml`.

## Plan for the runner

Decided 2026-10-26: the runner is not kept once the repository is public.
It is used for the final `gds` run on `main` (by about 2027-01-08, with time
kept for one rerun) and for nothing after that. Before the repository is made
public, about 2027-01-14, in this order: `runs-on` of the `gds` job in
`gds.yaml` (line 16 at 9697a2f) is changed to a GitHub-hosted label, and
`mini-orb-tt` is deregistered (`./config.sh remove`, the first half of the
"Re-register" row above, or removal in Settings → Actions → Runners;
`gh api repos/elementalcollision/tempo/actions/runners` should then list
none). The final `gds` run has to finish before either change, since its
`gds` job runs on `mini-orb-tt`; its artifacts go into the final GitHub
Release before the repository is made public, since a public repository keeps
Actions artifacts for 90 days.
