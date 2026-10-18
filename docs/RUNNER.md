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
all 12 cores). The mini is configured never to sleep (`pmset`: sleep 0,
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
  2 h 7 min on the `v0.2-signoff` tag run, output identical to the local
  sprint-6h signoff both times; 2026-09-21: 2 h 21 min on the `v0.3-signoff`
  tag run, run 35644092696, output identical to the local option-C
  hardening, normalised GDS hash da2f004d33660ca0).
* `lvs`: RETRACE (pinned in `lvs.yaml`) passes on the `v0.3-signoff`
  build: 62,262 of 62,262 placements, 20 passed, 1 skipped (in the tag run
  at 0091088; checked locally at 586f20c on 2026-09-23, whose extractor also
  binds via shapes drawn directly in the top cell: the report on v0.3 is
  identical, and the fire drill finds all six planted faults).
* `precheck`: failed up to `v0.2-signoff` on the two known SRAM-macro checks
  (`docs/PRECHECK.md`), everything else passing. Since then the Layer check
  is fixed upstream and `v0.3-signoff`'s power grid passes the Pin check
  (9 of 9 locally); on the `v0.3-signoff` tag run it passed, 9 of 9, and
  with it the whole workflow.
* `gl_test`: passes (system tests 6/6 on the `v0.2-signoff` and
  `v0.3-signoff` tag runs).
* `viewer`: passes since 2026-09-17 (on the `v0.3-signoff` tag run it
  republished the viewer with the v0.3 layout); before that it **failed until GitHub Pages was enabled** for the repository
  ("Ensure GitHub Pages has been enabled", HTTP 404 from
  `actions/deploy-pages`). The job only publishes the 3D layout viewer and
  has no bearing on the submission artifact. Enabling Pages (Settings →
  Pages, source "GitHub Actions") makes it pass, but note that a Pages site
  built from a private repository is still publicly reachable on Pro and
  Team plans (access-controlled Pages needs Enterprise), so it publishes the
  layout viewer before the repository itself goes public. Pages was enabled
  on 2026-09-17; the job also needs the `github-pages` environment declared
  on it (in `gds.yaml` since d4d5a8a) and, for tag runs, a deployment policy
  on that environment that allows tags (`v*`): the environment GitHub creates
  allows only the `main` branch, so a tag run's viewer job fails with
  `Tag "v0.2-signoff" is not allowed to deploy to github-pages` without a
  tag rule (Settings → Environments → github-pages → Deployment branches
  and tags). A `v*` tag rule was added on 2026-09-17, after which the tag
  run's viewer job passed on re-run and the viewer is published at
  <https://elementalcollision.github.io/tempo/>.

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
that way when the repository becomes public, and do not add
`pull_request` triggers to `gds.yaml`.
