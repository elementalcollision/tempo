#!/usr/bin/env python3
"""Run the FPGA fit check (.github/workflows/fpga.yaml) on a local Dagger engine
instead of GitHub's runners, and size TEMPO for larger FPGAs.

Jobs (each is its own `dagger` CLI process against the local engine, all at
once unless --parallel caps them; they share one cached base container):

  ice40      what GitHub runs: TinyTapeout/tt-gds-action/fpga/ice40up5k
             (tt-support-tools checked out at --tools-ref into ./tt, the pip
             installs, `python tt/tt_tool.py --create-user-config`, the OSS CAD
             Suite, `python tt/tt_fpga.py harden`: synth_ice40, nextpnr-ice40
             for the iCE40UP5K sg48, icepack). FIT = the step ends with a
             bitstream; NO FIT = a tool reports more resources than the device
             has; anything else is an ERROR (never reported as no fit).
  ecp5-25k   sizing: the same RTL (top of info.yaml, its source_files, generic
  ecp5-45k   memory, the SRAM blackbox stub excluded, exactly as
  ecp5-85k   syn/fpga/build_ice40.sh does) through synth_ecp5 and nextpnr-ecp5
             (CABGA381, --freq 50) on the 25k, 45k and 85k parts
  gowin      synth_gowin, then nextpnr-himbaechel for a GW2A-18 (Tang Primer
             20K class)
  xilinx     synth_xilinx -family xc7 -flatten (synthesis only)

The base container is python:3.11 with tt-support-tools' and test/'s pip
requirements and the OSS CAD Suite for linux-arm64 (the official YosysHQ
oss-cad-suite-build release 2026-11-09 unless --suite-tag); tt-support-tools is
at the commit of the 2026-11-10 report unless --tools-ref. Both layers are cached
by their pinned values. The tree under test is `git archive <ref>` (default
origin/main), i.e. exactly what CI would check out. Run steps get a fresh run
id every invocation and always run.

This is synthesis and place-and-route only: no FPGA board is used.

Sweeps (the defaults reproduce the plain jobs above: same commands, same job ids). The ECP5 and Gowin jobs take
comma-separated lists and every combination becomes its own job, named <job>-<settings>:

  --speed 6,7,8        nextpnr-ecp5 --speed (nothing passed = nextpnr's own default, grade 6)
  --synth MODES        ECP5 synthesis variants, any of: default | abc9 | retime | noabc9 | dff | nowidelut |
                       dff-nowidelut | noccu2 | cmp2softlogic. Each is `synth_ecp5 <flag> -top ...` with the flag
                       of the same name (abc9 = -abc9, dff = -dff, ...), except `noabc9`, which re-runs the
                       pre-abc9 flow by hand with the same -run labels (`abc -dress -lut 4:7` in place of
                       `abc9 -W 300`). In the Yosys 0.70 series synth_ecp5 is a wrapper of synth_lattice, whose
                       map_luts step always runs abc9: -abc9 and -retime are accepted without complaint, are not
                       in its help and change nothing (each such job carries a note); a yosys that rejects them
                       gives the job the status UNSUPPORTED.
  --seed 1,2,3        nextpnr --seed (default 1), for the ECP5 and Gowin jobs
  --gowin-speed G,..   Gowin device speed grade: C8/I7 (default) or C9/I8, the two that ran in the 2026-11-10 sweep;
                       another value is passed on as GW2A-LV18PG256<grade> and nextpnr says if the chip database
                       does not have it
  --crit               also write nextpnr's JSON timing report (--report) of every ECP5/Gowin job
  --parallel N         at most N jobs at once (default: all)

The target stays 50 MHz (nextpnr --freq 50, the sizing constraint) in every job; there is no option to change it.
A job PASSes only when nextpnr's post-route report says every clock meets 50 MHz and routing finished.

With any non-default setting the report is a compact sweep report; --publish then writes sweep.md, sweep.csv and
extracts of the best and worst runs and leaves report.md alone. --rejudge needs the same sweep options again.

Standard library only (it imports scripts/dagger_slow.py for the shared
dagger plumbing). Usage:

    python3 scripts/dagger_fpga.py                       # origin/main, every job
    python3 scripts/dagger_fpga.py --select ice40        # just the GitHub-equivalent fit check
    python3 scripts/dagger_fpga.py --out DIR --publish docs/data/dagger-fpga-DATE
    python3 scripts/dagger_fpga.py --rejudge DIR         # re-read the logs of an earlier run

Writes <out>/report.md (printed at the end), <out>/results.json and one
directory per job under <out>/jobs/ with the tool logs, exit statuses and
dagger's own progress log. --publish also copies the report and small text
extracts of the tool reports (no bitstream, no netlist) to DIR. Exit status:
0 every job reached a verdict (FIT / NO FIT / synthesized) without an ERROR,
1 a job ended in ERROR, 2 setup error, 130 interrupted.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dagger_slow as ds  # noqa: E402  (shared plumbing: source tree, dagger runner, formatting)

WORKFLOW = ".github/workflows/fpga.yaml"
ACTION = "TinyTapeout/tt-gds-action/fpga/ice40up5k@ihp-cmos5l"
BASE_IMAGE = "python:3.11"
TOOLS_REPO = "https://github.com/TinyTapeout/tt-support-tools"
SUITE_REPO = "YosysHQ/oss-cad-suite-build"
# Defaults: the versions the published report (docs/data/dagger-fpga-2026-11-10/report.md) was made with, so a
# rerun compares like with like. `--suite-tag latest` and `--tools-ref main` take whatever is current.
SUITE_TAG_DEFAULT = "2026-11-09"
TOOLS_REF_DEFAULT = "9d13ff3e3e6202090740110438c6a10c1d62ca0f"
SUITE_ARCH = "linux-arm64"
HEARTBEAT_S = 300
ALL_JOBS = ("ice40", "ecp5-25k", "ecp5-45k", "ecp5-85k", "gowin", "xilinx")
MARGIN_RES = ("TRELLIS_COMB", "TRELLIS_FF", "DP16KD", "MULT18X18D", "TRELLIS_IO", "TRELLIS_RAMW")
MARGIN_PCT = 85  # an ECP5 part "fits with margin" when nextpnr succeeds and no resource is above this
GOWIN_DEVICE = "GW2A-LV18PG256C8/I7"
GOWIN_FAMILY = "GW2A-18"
GOWIN_PACKAGE = "PBGA256"   # the package of GW2A-LV18PG256C8/I7 in the Apicula database
ECP5_PACKAGE = "CABGA381"
SIZING_FREQ = 50
GOWIN_SPEED_DEFAULT = "C8/I7"
SYNTH_MODES = {            # name -> (extra synth_ecp5 flags, flow)
    "default": ("", "plain"),
    "abc9": ("-abc9", "plain"),
    "retime": ("-retime", "plain"),
    "noabc9": ("", "noabc9"),
    "dff": ("-dff", "plain"),
    "nowidelut": ("-nowidelut", "plain"),
    "dff-nowidelut": ("-dff -nowidelut", "plain"),
    "noccu2": ("-noccu2", "plain"),
    "cmp2softlogic": ("-cmp2softlogic", "plain"),
}

q = shlex.quote
say = ds.say
fmt_dur = ds.fmt_dur
SetupError = ds.SetupError

# ----------------------------------------------------------- in-container

# Runs at the start of every job script. step NAME CMD... runs a command with
# its output teed (live in dagger's progress log) and kept in /out/NAME.log,
# its exit status in /out/NAME.exit and its wall time in NAME.start/.end; a
# failing tool never fails the exec, so nothing is lost.
PRELUDE = r"""
export PATH=/opt/oss-cad-suite/bin:$PATH
PY=/usr/local/bin/python
mkdir -p /out
step() { n=$1; shift; date +%s.%N > /out/$n.start; ( "$@"; echo $? > /out/$n.exit ) 2>&1 | tee /out/$n.log; date +%s.%N > /out/$n.end; }
cd /work
cp -a /opt/tt /work/tt
"""

VERSIONS_SCRIPT = r"""
echo "python=$(/usr/local/bin/python --version 2>&1)"
echo "pip=$(/usr/local/bin/python -m pip --version 2>&1 | cut -d' ' -f1-2)"
echo "tt_support_tools=$(git -C /opt/tt rev-parse HEAD 2>&1)"
echo "yosys=$(PATH=/opt/oss-cad-suite/bin:$PATH yosys -V 2>&1 | head -n 1)"
echo "yosys_path=$(PATH=/opt/oss-cad-suite/bin:$PATH command -v yosys)"
echo "nextpnr_ice40=$(PATH=/opt/oss-cad-suite/bin:$PATH nextpnr-ice40 --version 2>&1 | head -n 1)"
echo "nextpnr_ecp5=$(PATH=/opt/oss-cad-suite/bin:$PATH nextpnr-ecp5 --version 2>&1 | head -n 1)"
echo "nextpnr_himbaechel=$(PATH=/opt/oss-cad-suite/bin:$PATH nextpnr-himbaechel --version 2>&1 | head -n 1)"
echo "icepack=$(PATH=/opt/oss-cad-suite/bin:$PATH command -v icepack)"
echo "os=$(. /etc/os-release; echo $PRETTY_NAME)"
echo "arch=$(uname -m)"
echo "yowasp_yosys_on_path=$(command -v yosys || echo none)"
"""

ICE40_SCRIPT = PRELUDE + r"""
{ yosys -V; nextpnr-ice40 --version; command -v yosys nextpnr-ice40 icepack; } > /out/tools.txt 2>&1
step create $PY tt/tt_tool.py --create-user-config
step harden $PY tt/tt_fpga.py harden
ls -l build > /out/build.ls 2>&1
cp build/01-synth.log /out/yosys.log 2>/dev/null
cp build/02-nextpnr.log /out/nextpnr.log 2>/dev/null
if [ "$(cat /out/harden.exit 2>/dev/null)" != 0 ] && ls build/*.json >/dev/null 2>&1; then
  # harden failed: place and route again, same command, with timing failure allowed, so that
  # the utilisation and Fmax are on record whatever the reason was
  step pnr_allowfail nextpnr-ice40 -l /out/nextpnr_allowfail.log --pcf-allow-unconstrained --seed 10 --freq 12 \
    --package sg48 --up5k --timing-allow-fail --asc /tmp/allowfail.asc \
    --pcf /work/tt/fpga/tt_fpga_fabricfoxv2.pcf --json $(ls build/*.json | head -n 1)
fi
exit 0
"""

# Sizing: the top module and source list come from syn/_list_sources.py, the way
# syn/fpga/build_ice40.sh gets them (info.yaml's source_files, the (* blackbox *)
# SRAM stub excluded, TEMPO_MEM_IHP never defined, the TT wrapper not used).
SIZING_HEAD = PRELUDE + r"""
{ yosys -V; command -v yosys; } > /out/tools.txt 2>&1
TOP=$($PY syn/_list_sources.py --info info.yaml --src src --print-top 2>/dev/null)
SRC=$($PY syn/_list_sources.py --info info.yaml --src src --exclude-blackbox 2>/out/sources.txt | tr '\n' ' ')
echo "top=$TOP" >> /out/sources.txt
printf '%s\n' $SRC | sed 's#^/work/##' >> /out/sources.txt
"""

ECP5_SCRIPT = SIZING_HEAD + r"""
__SYNTH__
if [ "$(cat /out/synth.exit)" = 0 ]; then
  step pnr nextpnr-ecp5 -l /out/nextpnr.log --__DEV__ --package __PKG__ __SPEED__--json /tmp/d.json --freq __FREQ__ \
    --lpf-allow-unconstrained --timing-allow-fail --seed __SEED____REPORT__
fi
exit 0
"""

# the synthesis step: plain = one synth_ecp5 with the mode's flags; noabc9 = the same labels with abc instead of abc9
SYNTH_PLAIN = 'step synth yosys -l /out/yosys.log -p "read_verilog -sv $SRC; synth_ecp5 __FLAGS__-top $TOP -json /tmp/d.json"'
SYNTH_NOABC9 = (
    'step synth yosys -l /out/yosys.log -p "read_verilog -sv $SRC; synth_ecp5 -top $TOP -run :map_luts; '
    'check -latchonly -assert; techmap -map +/lattice/latches_map.v; abc -dress -lut 4:7; clean; '
    'synth_ecp5 -top $TOP -run map_cells: -json /tmp/d.json"')

# nextpnr-himbaechel refuses unconstrained I/O, so the Gowin job writes a throw-away constraint file:
# every top-level port bit on a plain I/O ball of the package (taken from the Apicula chip database
# shipped in the OSS CAD Suite). The pins are arbitrary: only the placer is exercised, no board.
GOWIN_SCRIPT = SIZING_HEAD + r"""
step synth yosys -l /out/yosys.log -p "read_verilog -sv $SRC; synth_gowin -top $TOP -json /tmp/d.json"
if [ "$(cat /out/synth.exit)" = 0 ]; then
  PYTHONPATH=/opt/oss-cad-suite/lib/python3.11/site-packages $PY - /tmp/d.json $TOP __PKGNAME__ __FAMILY__ > /tmp/d.cst 2>/out/cst.err <<'PY'
import json, sys, warnings
warnings.simplefilter("ignore")
from apycula import chipdb
js, top, package, family = sys.argv[1:5]
d = chipdb.load_chipdb(f"/opt/oss-cad-suite/lib/python3.11/site-packages/apycula/{family}.msgpack.xz")
pins = [p for p, (io, flags) in sorted(d.pinout[family][package].items(), key=lambda kv: (kv[0][0], int(kv[0][1:])))
        if not flags]
bits = []
for name, port in json.load(open(js))["modules"][top]["ports"].items():
    n = len(port["bits"])
    bits += [name] if n == 1 else [f"{name}[{i}]" for i in range(n)]
for b, p in zip(bits, pins):
    print(f'IO_LOC "{b}" {p};')
print(f"{len(bits)} port bits, {len(pins)} plain I/O balls", file=sys.stderr)
PY
  cp /tmp/d.cst /out/d.cst
  step pnr nextpnr-himbaechel -l /out/nextpnr.log --device __DEVICE__ --vopt family=__FAMILY__ --vopt cst=/tmp/d.cst \
    --json /tmp/d.json --freq __FREQ__ --timing-allow-fail --seed __SEED____REPORT__
fi
exit 0
"""

XILINX_SCRIPT = SIZING_HEAD + r"""
step synth yosys -l /out/yosys.log -p "read_verilog -sv $SRC; synth_xilinx -family xc7 -flatten -top $TOP -json /tmp/d.json"
exit 0
"""

# ------------------------------------------------------------ host-side lookups


def http_json(url: str):
    """GET a GitHub API URL with curl (the system python often lacks CA certificates)."""
    cmd = ["curl", "-fsSL", "--max-time", "60", "-H", "Accept: application/vnd.github+json",
           "-H", "User-Agent: tempo-dagger-fpga"]
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        cmd += ["-H", f"Authorization: Bearer {tok}"]
    p = subprocess.run(cmd + [url], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"curl exit {p.returncode}: {p.stderr.strip()}")
    return json.loads(p.stdout)


@dataclass
class Suite:
    tag: str
    url: str
    name: str
    size: int | None
    sha256: str | None


def resolve_suite(tag: str | None) -> Suite:
    """The OSS CAD Suite release (the latest if tag is None or "latest") and its linux-arm64 tarball."""
    if tag == "latest":
        tag = None
    try:
        rel = http_json(f"https://api.github.com/repos/{SUITE_REPO}/releases/" + (f"tags/{tag}" if tag else "latest"))
        for a in rel["assets"]:
            if f"-{SUITE_ARCH}-" in a["name"] and a["name"].endswith(".tgz"):
                dg = a.get("digest") or ""
                return Suite(rel["tag_name"], a["browser_download_url"], a["name"], a.get("size"),
                             dg.split(":", 1)[1] if dg.startswith("sha256:") else None)
        raise SetupError(f"release {rel['tag_name']} of {SUITE_REPO} has no {SUITE_ARCH} tarball")
    except SetupError:
        raise
    except Exception as e:  # API unreachable or rate-limited: fall back to the release redirect
        if not tag:
            p = subprocess.run(["curl", "-sSI", "-o", "/dev/null", "-w", "%{redirect_url}",
                                f"https://github.com/{SUITE_REPO}/releases/latest"], capture_output=True, text=True)
            m = re.search(r"/tag/([^/\s]+)$", p.stdout.strip())
            tag = m.group(1) if m else None
        if not tag:
            raise SetupError(f"cannot resolve the OSS CAD Suite release ({e}); pass --suite-tag YYYY-MM-DD")
        name = f"oss-cad-suite-{SUITE_ARCH}-{tag.replace('-', '')}.tgz"
        say(f"GitHub API unavailable ({e}); assuming the asset name {name}")
        return Suite(tag, f"https://github.com/{SUITE_REPO}/releases/download/{tag}/{name}", name, None, None)


def resolve_tools_ref(ref: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return ref
    p = subprocess.run(["git", "ls-remote", TOOLS_REPO, ref, f"refs/heads/{ref}", f"refs/tags/{ref}"],
                       capture_output=True, text=True)
    lines = [ln.split("\t") for ln in p.stdout.splitlines() if ln.strip()]
    if p.returncode != 0 or not lines:
        raise SetupError(f"cannot resolve {ref} in {TOOLS_REPO}: {p.stderr.strip() or 'no such ref'}")
    return lines[0][0]


# ---------------------------------------------------------------- dagger shell


def base_pipeline(image_ref: str, req: Path, tools_sha: str, suite: Suite) -> str:
    sha_check = f"echo {q(suite.sha256 + '  /tmp/suite.tgz')} | sha256sum -c - && " if suite.sha256 else ""
    fetch = (f"curl -fsSL --retry 5 --retry-delay 5 -o /tmp/suite.tgz {q(suite.url)} && {sha_check}"
             "tar -xzf /tmp/suite.tgz -C /opt && rm /tmp/suite.tgz && /opt/oss-cad-suite/bin/yosys -V")
    steps = [
        "container",
        f"from {q(image_ref)}",
        "with-env-variable LANG C.UTF-8",
        "with-env-variable PIP_ROOT_USER_ACTION ignore",
        "with-env-variable PIP_DISABLE_PIP_VERSION_CHECK 1",
        # gdstk (pinned by tt-support-tools) has no linux-aarch64 wheel: it builds from source and needs Qhull
        "with-exec -- sh -c 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq libqhull-dev'",
        f"with-exec -- sh -c {q(f'git clone -q {TOOLS_REPO} /opt/tt && git -C /opt/tt checkout -q {tools_sha}')}",
        "with-exec -- pip install -r /opt/tt/requirements.txt",
        f"with-file /tmp/test-requirements.txt $(host | file {q(str(req))})",
        "with-exec -- pip install -r /tmp/test-requirements.txt",
        f"with-exec -- sh -c {q(fetch)}",
    ]
    return " | ".join(steps)


def job_script(job: "Job", base: str, tree: Path, run_id: str, artifacts: Path) -> str:
    return " | ".join([
        base,
        f"with-directory /work $(host | directory {q(str(tree))})",
        "with-workdir /work",
        f"with-env-variable TEMPO_RUN_ID {q(run_id)}",   # busts the cache of everything after it
        f"with-exec --expect ANY -- sh -c {q(job.script)} tempo-fpga-job",
        "directory /out",
        f"export {q(str(artifacts))}",
    ])


def versions_script(base: str) -> str:
    return " | ".join([base, f"with-exec -- sh -c {q(VERSIONS_SCRIPT)}", "stdout"])


# ------------------------------------------------------------------- the jobs


@dataclass
class Job:
    jid: str
    script: str
    family: str                      # ice40 | ecp5 | gowin | xilinx
    device: str = ""
    status: str = "PENDING"          # FIT | NO FIT | TIMING FAIL | SYNTHESIZED | ERROR
    reasons: list[str] = field(default_factory=list)
    stat: dict = field(default_factory=dict)      # yosys: cell -> (count, raw line)
    util: dict = field(default_factory=dict)      # nextpnr: resource -> (used, avail, pct, raw line)
    fmax: list = field(default_factory=list)      # nextpnr: (clock, mhz, verdict, target, raw line)
    fits_margin: bool | None = None
    wall_s: float | None = None
    step_s: dict = field(default_factory=dict)
    dagger_rc: int | None = None
    timed_out: bool = False
    notes: list[str] = field(default_factory=list)
    # sweep settings (the defaults are exactly what the plain job runs)
    part: str = ""                   # ecp5: 25k | 45k | 85k
    speed: str = ""                  # ecp5: nextpnr --speed (empty: nextpnr's default); gowin: the speed grade
    synth: str = "default"           # ecp5: a key of SYNTH_MODES
    seed: int = 1
    freq: float = SIZING_FREQ
    sweep: bool = False              # any setting differs from the plain job
    route_ok: bool | None = None     # nextpnr finished routing (the Fmax lines are post-route)
    passed: bool | None = None       # every clock meets freq in nextpnr's post-route report
    unsupported: str = ""            # a synthesis flag this yosys does not have (its own error line)

    @property
    def dirname(self) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", self.jid).strip("_")


def fill(script: str, **kw) -> str:
    for k, v in kw.items():
        script = script.replace(f"__{k}__", str(v))
    return script


def gowin_dev(grade: str) -> str:
    return f"GW2A-LV18PG256{grade}"


def sweep_id(base: str, speed: str, synth: str, seed: int, plain: bool) -> str:
    if plain:
        return base
    bits = [base]
    if speed:
        bits.append("sp" + re.sub(r"[^A-Za-z0-9]", "", speed).lower())
    if synth != "default":
        bits.append(synth)
    bits.append(f"seed{seed}")
    return "-".join(bits)


def make_jobs(selected: list[str], opts: dict | None = None) -> list[Job]:
    """The jobs for --select; opts = {speeds, synths, seeds, gowin_speeds, crit} are lists whose product
    is taken for the ECP5 jobs (speed, synth, seed) and the Gowin job (gowin speed, seed). Empty/default = plain."""
    o = {"speeds": [""], "synths": ["default"], "seeds": [1], "gowin_speeds": [GOWIN_SPEED_DEFAULT],
         "freq": SIZING_FREQ, "crit": False}
    o.update(opts or {})
    rep = " --report /out/report.json" if o["crit"] else ""
    jobs: list[Job] = []
    for jid in ALL_JOBS:
        if jid not in selected:
            continue
        if jid == "ice40":
            jobs.append(Job("ice40", ICE40_SCRIPT, "ice40", "iCE40UP5K sg48 (TT FPGA board)"))
        elif jid == "xilinx":
            jobs.append(Job("xilinx", XILINX_SCRIPT, "xilinx", "xc7 (synthesis only)"))
        elif jid == "gowin":
            for gs in o["gowin_speeds"]:
                for seed in o["seeds"]:
                    plain = gs == GOWIN_SPEED_DEFAULT and seed == 1 and o["freq"] == SIZING_FREQ and not o["crit"]
                    jid2 = "gowin" if plain else "gowin-" + re.sub(r"[^A-Za-z0-9]", "", gs).lower() + f"-seed{seed}"
                    jobs.append(Job(jid2, fill(GOWIN_SCRIPT, DEVICE=gowin_dev(gs), FAMILY=GOWIN_FAMILY, PKGNAME=GOWIN_PACKAGE,
                                               FREQ=o["freq"], SEED=seed, REPORT=rep),
                                    "gowin", f"{gowin_dev(gs)} (family {GOWIN_FAMILY})", part="GW2A-18", speed=gs, seed=seed,
                                    freq=o["freq"], sweep=not plain))
        else:
            sz = jid.split("-")[1]
            for sp in o["speeds"]:
                for sy in o["synths"]:
                    for seed in o["seeds"]:
                        plain = (not sp and sy == "default" and seed == 1 and o["freq"] == SIZING_FREQ and not o["crit"])
                        flags, flow = SYNTH_MODES[sy]
                        synth = SYNTH_PLAIN.replace("__FLAGS__", flags + " " if flags else "") if flow == "plain" else SYNTH_NOABC9
                        script = fill(ECP5_SCRIPT.replace("__SYNTH__", synth), DEV=sz, PKG=ECP5_PACKAGE, FREQ=o["freq"],
                                      SPEED=f"--speed {sp} " if sp else "", SEED=seed, REPORT=rep)
                        dev = f"LFE5U-{sz.upper()} {ECP5_PACKAGE}" + (f" speed {sp}" if sp else "")
                        jobs.append(Job(sweep_id(jid, sp, sy, seed, plain), script, "ecp5", dev, part=sz, speed=sp, synth=sy,
                                        seed=seed, freq=o["freq"], sweep=not plain))
    return jobs


# --------------------------------------------------------------------- judging

STAT_CELL_RE = re.compile(r"^\s+(\S+)\s+(\d+)\s*$")
STAT_CELL_RE2 = re.compile(r"^\s+(\d+)\s+(\S+)\s*$")   # newer yosys: "<count> <cell>" columns
UTIL_RE = re.compile(r"^(?:Info:\s+)?\s*([A-Za-z0-9_]+):\s+(\d+)\s*/\s*(\d+)\s+(\d+)%")
FMAX_RE = re.compile(r"Max frequency for clock\s+'([^']+)':\s+([\d.]+) MHz \((PASS|FAIL) at ([\d.]+) MHz\)")


def last_stat_block(log: str) -> list[str]:
    """The cell table of the last `stat` yosys printed: lines after the last 'Number of cells' header."""
    lines = log.splitlines()
    idx = [i for i, ln in enumerate(lines) if re.search(r"Number of cells|^\s*\d+\s+cells\s*$", ln)]
    if not idx:
        return []
    block = []
    for ln in lines[idx[-1]:]:
        if block and (not ln.strip() or ln.startswith("===")):
            break
        block.append(ln)
    return block


def parse_stat(log: str) -> dict:
    out: dict[str, tuple[int, str]] = {}
    for ln in last_stat_block(log)[1:]:
        m = STAT_CELL_RE.match(ln)
        if m and m.group(1) in ("submodules", "cells"):
            continue
        if m and not m.group(1).isdigit():
            out[m.group(1)] = (int(m.group(2)), ln.strip())
            continue
        m = STAT_CELL_RE2.match(ln)
        if m and m.group(2) not in ("submodules", "cells", "wires", "ports", "memories", "processes"):
            out[m.group(2)] = (int(m.group(1)), ln.strip())
    return out


def last_util_block(log: str) -> dict:
    """The last 'Device utilisation' block of a nextpnr log (the one after the last stage that printed it)."""
    lines = log.splitlines()
    starts = [i for i, ln in enumerate(lines) if re.search(r"Device utili[sz]ation:", ln)]
    if not starts:
        return {}
    out: dict[str, tuple[int, int, int, str]] = {}
    for ln in lines[starts[-1] + 1:]:
        body = re.sub(r"^Info:\s*", "", ln).strip()
        m = re.match(r"([A-Za-z0-9_]+):\s+(\d+)\s*/\s*(\d+)\s+(\d+)%", body)
        if not m:
            break
        out[m.group(1)] = (int(m.group(2)), int(m.group(3)), int(m.group(4)), ln.strip())
    return out


def parse_fmax(log: str) -> list:
    """The last Fmax line of each clock (nextpnr prints one after placement and one after routing)."""
    last: dict[str, tuple] = {}
    for ln in log.splitlines():
        m = FMAX_RE.search(ln)
        if m:
            last[m.group(1)] = (m.group(1), float(m.group(2)), m.group(3), float(m.group(4)), ln.strip())
    return list(last.values())


def count(stat: dict, pattern: str) -> tuple[int, str]:
    hits = {c: v for c, v in stat.items() if re.fullmatch(pattern, c)}
    return sum(v[0] for v in hits.values()), "; ".join(v[1] for v in hits.values())


# headline resource rows per family: (label, cell regex)
HEADLINES = {
    "ice40": [("SB_LUT4", r"SB_LUT4"), ("SB_DFF* (all flip-flop types)", r"SB_DFF\w*"), ("SB_CARRY", r"SB_CARRY"),
              ("SB_RAM40_4K", r"SB_RAM40_4K\w*"), ("SB_SPRAM256KA", r"SB_SPRAM256KA")],
    "ecp5": [("LUT4", r"LUT4"), ("TRELLIS_FF", r"TRELLIS_FF"), ("CCU2C", r"CCU2C"), ("DP16KD", r"DP16KD"),
             ("MULT18X18D", r"MULT18X18D"), ("TRELLIS_DPR16X4", r"TRELLIS_DPR16X4"),
             ("L6MUX21 + PFUMX", r"L6MUX21|PFUMX")],
    "gowin": [("LUT1-4", r"LUT[1-4]"), ("ALU", r"ALU"), ("DFF* (all flip-flop types)", r"DFF\w*"),
              ("BSRAM (SP*, SDP*, DP*, pROM*)", r"SP\w*|SDP\w*|DP\w*|pROM\w*"),
              ("RAM16SDP4 (LUT RAM)", r"RAM16SDP\w*"), ("MUX2_LUT5-8", r"MUX2_LUT\d"), ("MULT*", r"MULT\w*")],
    "xilinx": [("LUT1-6", r"LUT[1-6]"), ("FD* (flip-flops and latches)", r"FD\w*|LDCE|LDPE"),
               ("CARRY4", r"CARRY4"), ("RAMB18E1 / RAMB36E1", r"RAMB(18|36)E1"), ("DSP48E1", r"DSP48E1"),
               ("MUXF7 / MUXF8", r"MUXF[78]"), ("RAM32M/RAM64M/RAM*X1D (LUT RAM)", r"RAM\d+\w*")],
}

# the resource names nextpnr-ice40 prints and that stand for device limits
NO_FIT_RE = re.compile(r"(Cannot|Unable to|Failed to) (place|route|find)|Insufficient|too many|exceed|not enough|overuse",
                       re.I)


def judge(job: Job, jobdir: Path) -> None:
    art = jobdir / "artifacts"
    rd = ds.read_text
    yosys = rd(art / "yosys.log") or rd(art / "synth.log") or ""
    pnr_name = "nextpnr.log"
    pnr = rd(art / pnr_name) or ""
    if job.family == "ice40" and not pnr:
        pnr = rd(art / "harden.log") or ""
    allowfail = rd(art / "nextpnr_allowfail.log") or ""
    rc = lambda n: ds.read_num(art / f"{n}.exit", int)          # noqa: E731
    dur = lambda n: ((ds.read_num(art / f"{n}.end", float) or 0) - (ds.read_num(art / f"{n}.start", float) or 0)  # noqa: E731
                     if (art / f"{n}.end").exists() and (art / f"{n}.start").exists() else None)
    job.step_s = {n: dur(n) for n in ("create", "harden", "synth", "pnr", "pnr_allowfail") if dur(n) is not None}
    job.stat = parse_stat(yosys)
    util_src = pnr if last_util_block(pnr) else allowfail
    job.util = last_util_block(util_src)
    job.fmax = parse_fmax(pnr) or parse_fmax(allowfail)
    fail: list[str] = []

    if job.timed_out:
        fail.append("timed out and was killed")
    if job.dagger_rc != 0:
        fail.append(f"dagger exited {job.dagger_rc}: " + ds.tail(rd(jobdir / "dagger.log"), 6).replace("\n", " | "))
    st = [v for c, v in ds.exec_spans(rd(jobdir / "dagger.log") or "").items() if "tempo-fpga-job" in c]
    if "CACHED" in st:
        fail.append("the job step was served from dagger's cache, not run")
    if not (art / "tools.txt").exists():
        fail.append("no artifacts were exported")

    over = [f"{r} {u}/{a}" for r, (u, a, _, _) in job.util.items() if a and u > a]

    if job.family == "ice40":
        create, harden = rc("create"), rc("harden")
        built = bool(re.search(r"\.bin\b", rd(art / "build.ls") or ""))
        if create != 0:
            fail.append(f"`tt_tool.py --create-user-config` exited {create}: "
                        + ds.tail(rd(art / "create.log"), 6).replace("\n", " | "))
        if harden is None:
            fail.append("tt_fpga.py harden did not run")
        elif harden == 0 and built:
            job.status = "FIT"
        elif harden == 0:
            fail.append("harden exited 0 but build/ holds no .bin")
        else:
            htxt = (rd(art / "harden.log") or "") + (rd(art / "nextpnr.log") or "")
            # TIMING FAIL only when nextpnr's last ERROR line is the timing check itself: the pre-route
            # "Info: Max frequency ... (FAIL at ...)" estimate is printed before routing and proves nothing
            errs = re.findall(r"^ERROR:.*$", htxt, re.M)
            timing = bool(errs) and bool(re.match(r"ERROR: Max frequency for clock .*FAIL", errs[-1]))
            if over:
                job.status = "NO FIT"
                job.reasons.append("nextpnr reports more resources than the device has: " + ", ".join(over))
            elif timing and job.util and not over:
                job.status = "TIMING FAIL"
                job.reasons.append("the resources fit (nextpnr utilisation within the device) but the "
                                   "12 MHz timing target failed, so harden ends without a bitstream")
            else:
                fail.append(f"tt_fpga.py harden exited {harden} and the log shows neither an over-full device "
                            "nor a timing failure: " + ds.tail(htxt, 8).replace("\n", " | "))
        if job.status == "FIT" and over:
            fail.append(f"a bitstream exists but nextpnr's utilisation shows overuse: {', '.join(over)}")
    else:
        slog = rd(art / "synth.log") or ""
        flag_err = re.search(r"^ERROR:.*$", slog, re.M)
        if rc("synth") != 0 and job.synth in ("abc9", "retime") and flag_err and re.search(r"[Uu]nknown option|syntax", flag_err.group(0)):
            job.status = "UNSUPPORTED"
            job.unsupported = flag_err.group(0).strip()
            job.reasons.append(f"synth_ecp5 {SYNTH_MODES[job.synth][0]} is rejected by this yosys: `{job.unsupported}`")
        elif rc("synth") != 0:
            fail.append(f"yosys exited {rc('synth')}: " + ds.tail(rd(art / "synth.log"), 6).replace("\n", " | "))
        elif not job.stat:
            fail.append("no cell table found in the yosys log")
        elif job.family == "xilinx":
            job.status = "SYNTHESIZED"
        elif rc("pnr") is None:
            fail.append("place and route did not run")
        elif over:
            job.status = "NO FIT"
            job.reasons.append("nextpnr reports more resources than the device has: " + ", ".join(over))
        elif rc("pnr") == 0 and job.util:
            job.status = "FIT"
            job.fits_margin = all(p <= MARGIN_PCT for r, (_, _, p, _) in job.util.items() if r in MARGIN_RES)
            if any(f[2] == "FAIL" for f in job.fmax):
                job.status = "FIT"
                job.notes.append(f"timing at {SIZING_FREQ} MHz not met (see Fmax); placed and routed")
        else:
            ptxt = rd(art / "pnr.log") or ""
            if NO_FIT_RE.search(ptxt) and job.util:
                fail.append("nextpnr failed without reporting overuse: " + ds.tail(ptxt, 6).replace("\n", " | "))
            else:
                fail.append(f"nextpnr exited {rc('pnr')}: " + ds.tail(ptxt, 8).replace("\n", " | "))
    if job.family == "ecp5" and job.synth in ("abc9", "retime") and job.status != "UNSUPPORTED":
        job.notes.append(f"synth_ecp5 {SYNTH_MODES[job.synth][0]} was accepted without a message but is not in synth_lattice's help: "
                         "this yosys' synth_ecp5 is a synth_lattice wrapper that always runs abc9 (map_luts: abc9 -W 300), "
                         "and the netlist is the same as the default job's (compare the cell counts)")
    if job.family in ("ecp5", "gowin") and job.status != "UNSUPPORTED":
        ptxt = rd(art / "pnr.log") or ""
        job.route_ok = rc("pnr") == 0 and "Program finished normally" in ptxt
        job.passed = bool(job.route_ok and job.fmax and all(f[2] == "PASS" and abs(f[3] - job.freq) < 1e-6 for f in job.fmax))
    if fail:
        job.status = "ERROR"
        job.reasons = fail + job.reasons


# ----------------------------------------------------------------------- sweep report

CRIT_START_RE = re.compile(r"Critical path report for clock '([^']+)'")
CRIT_END_RE = re.compile(r"Critical path report for|Max delay|Slack histogram|Checksum|Routing complete|Program finished|"
                         r"Placed .* cells|Running main analysis|Device utili")


def crit_block(pnr: str) -> list[str]:
    """The last 'Critical path report for clock' block of a nextpnr log (post-route when routing finished)."""
    lines = pnr.splitlines()
    starts = [i for i, ln in enumerate(lines) if CRIT_START_RE.search(ln)]
    if not starts:
        return []
    block = [lines[starts[-1]]]
    for ln in lines[starts[-1] + 1:]:
        if CRIT_END_RE.search(ln) and not ln.lstrip().startswith(("Info:    ", "Info:  ")):
            break
        block.append(ln)
    return block


def compact_crit(block: list[str], width: int = 120) -> list[str]:
    """A nextpnr critical path report without the per-sink 'Defined in' source paths; carry-chain name runs
    (_CIN_CCU2C_COUT repeated) are folded into `_CIN_CCU2C_COUT*N` and long names cut to `width`."""
    keep = [ln for ln in block if not re.match(r"Info:\s{20,}(Sink |Defined in:|/)", ln)]
    fold = lambda m: f"_CIN_CCU2C_COUT*{m.group(0).count('_CIN_CCU2C_COUT')}"  # noqa: E731
    keep = [re.sub(r"(?:_CIN_CCU2C_COUT){2,}", fold, ln) for ln in keep]
    return [ln if len(ln) <= width else ln[:width] + " ..." for ln in keep]


def sweep_row(j: Job) -> dict:
    if j.family == "ecp5":
        lut, ff = count(j.stat, r"LUT4")[0], count(j.stat, r"TRELLIS_FF")[0]
        comb = j.util.get("TRELLIS_COMB", (None,))[0]
    else:
        lut, ff = count(j.stat, r"LUT[1-4]")[0], count(j.stat, r"DFF\w*")[0]
        comb = j.util.get("LUT4", (None,))[0]
    if j.status == "UNSUPPORTED":
        res = "UNSUPPORTED"
    elif j.status == "ERROR":
        res = "ERROR"
    else:
        res = "PASS" if j.passed else "FAIL"
    return {"job": j.jid, "family": j.family, "part": j.part, "speed": j.speed or ("6 (default)" if j.family == "ecp5" else ""),
            "synth": j.synth if j.family == "ecp5" else "default", "seed": j.seed, "lut": lut if j.stat else None,
            "ff": ff if j.stat else None, "comb": comb, "fmax": max((f[1] for f in j.fmax), default=None),
            "result": res, "target": j.freq, "route_ok": j.route_ok, "pnr_s": j.step_s.get("pnr"),
            "synth_s": j.step_s.get("synth")}


def fmt_num(x, spec="") -> str:
    return "-" if x is None else format(x, spec)


def sweep_table(rows: list[dict]) -> list[str]:
    out = ["| job | part | speed | synthesis | seed | LUT4 (yosys) | FF (yosys) | comb. cells (nextpnr) | clk Fmax MHz | "
           f"result at {rows[0]['target']:g} MHz | pnr time |" if rows else "", "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        out.append(f"| {r['job']} | {r['part']} | {r['speed']} | {r['synth']} | {r['seed']} | {fmt_num(r['lut'])} | "
                   f"{fmt_num(r['ff'])} | {fmt_num(r['comb'])} | {fmt_num(r['fmax'], '.2f')} | {r['result']} | "
                   f"{fmt_dur(r['pnr_s']) if r['pnr_s'] is not None else '-'} |")
    return out


def best_worst(jobs: list[Job], family: str = "ecp5") -> tuple[Job | None, Job | None]:
    ok = [j for j in jobs if j.family == family and j.fmax and j.route_ok]
    if not ok:
        return None, None
    key = lambda j: max(f[1] for f in j.fmax)  # noqa: E731
    return max(ok, key=key), min(ok, key=key)


def crit_summary(out: Path, j: Job, srcdir: Path | None) -> list[str]:
    """Markdown lines on the top critical path of a job's nextpnr JSON timing report."""
    rp = out / "jobs" / j.dirname / "artifacts" / "report.json"
    if not rp.is_file():
        return ["(no JSON timing report for this job)"]
    cp = json.loads(rp.read_text())["critical_paths"][0]
    path = cp["path"]
    tot = sum(x["delay"] for x in path)
    by = {}
    for x in path:
        by[x["type"]] = by.get(x["type"], 0.0) + x["delay"]
    logic = [x for x in path if x["type"] == "logic"]
    carry = [x for x in logic if x["from"]["port"] == "FCI" and x["to"]["port"] == "FCO"]
    kinds: dict[str, int] = {}
    for x in logic:
        k = f"{x['from']['port']}->{x['to']['port']}"
        kinds[k] = kinds.get(k, 0) + 1
    entry = [x for x in logic if x not in carry]
    first, last = path[0], path[-1]
    srcs: dict[str, float] = {}
    for x in path:
        for loc in x.get("sources", []):
            m = re.match(r"/work/(src/[^:]+):(\d+)", loc)
            if m and srcdir:
                f = srcdir.parent / m.group(1)
                mod = "?"
                if f.is_file():
                    for i, ln in enumerate(f.read_text().splitlines(), 1):
                        if i > int(m.group(2)):
                            break
                        mm = re.match(r"\s*module\s+(\w+)", ln)
                        if mm:
                            mod = mm.group(1)
                srcs[f"{m.group(1)}:{m.group(2)} (module {mod})"] = srcs.get(f"{m.group(1)}:{m.group(2)} (module {mod})", 0) + 1
    inst = []
    for x in path:
        c = x.get("to", {}).get("cell") or x.get("from", {}).get("cell") or ""
        pre = re.sub(r"_(TRELLIS|LUT|CCU2C|L6MUX|PFUMX|ALU|DFF|MUX2)\w*$", "", ".".join(c.split(".")[:3])) if c.startswith("u_top.") \
            else re.sub(r"_(TRELLIS|LUT|CCU2C|L6MUX|PFUMX|ALU|DFF|MUX2)\w*$", "", c)
        pre = pre[:60]
        if not inst or inst[-1] != pre:
            inst.append(pre)
    clk = next(iter(json.loads(rp.read_text())["fmax"]), "?")
    return [
        f"Top path of `{j.jid}` (nextpnr `{rp.name}`, clock `{clk}`, {cp['from']} -> {cp['to']}): {tot:.2f} ns "
        f"({1000 / tot:.1f} MHz before the clock-skew adjustment nextpnr reports as Fmax).",
        "",
        f"- Start point: `{first['from']['cell']}` ({first['from']['port']}), a flip-flop (clk-to-q {first['delay']:.2f} ns)",
        f"- End point: `{last['to']['cell']}` port {last['to']['port']} (setup {last['delay']:.2f} ns)",
        f"- Delay split: logic {by.get('logic', 0):.2f} ns, routing {by.get('routing', 0):.2f} ns "
        f"({100 * by.get('routing', 0) / tot:.0f}%), clk-to-q {by.get('clk-to-q', 0):.2f} ns, setup {by.get('setup', 0):.2f} ns",
        f"- Logic levels: {len(entry)} cell traversals outside carry chains plus {len(carry)} carry-chain hops (FCI->FCO); "
        "by port pair: " + ", ".join(f"{k} x{n}" for k, n in sorted(kinds.items(), key=lambda kv: -kv[1])),
        "- Instance path (hierarchy, in order): " + " -> ".join(f"`{i}`" for i in inst),
        "- RTL locations nextpnr attaches to the path (source:line, enclosing module, number of segments): "
        + ("; ".join(f"`{k}` x{int(n)}" for k, n in sorted(srcs.items(), key=lambda kv: -kv[1])) or "none"),
    ]


def pivot(jobs: list[Job]) -> list[str]:
    cfgs = sorted({(j.part, j.speed or "6", j.synth) for j in jobs if j.family == "ecp5"})
    synths = [m for m in SYNTH_MODES if any(c[2] == m for c in cfgs)]
    keys = sorted({(c[0], c[1]) for c in cfgs}, key=lambda k: (int(k[0][:-1]), k[1]))
    out = ["| part, speed | " + " | ".join(synths) + " |", "|---|" + "---|" * len(synths)]
    for part, sp in keys:
        cells = []
        for sy in synths:
            fs = [max(f[1] for f in j.fmax) for j in jobs if j.family == "ecp5" and j.part == part and (j.speed or "6") == sp
                  and j.synth == sy and j.fmax and j.route_ok]
            np_ = sum(1 for j in jobs if j.family == "ecp5" and j.part == part and (j.speed or "6") == sp and j.synth == sy and j.passed)
            cells.append(f"{min(fs):.1f} to {max(fs):.1f} ({np_}/{len(fs)} pass)" if fs else "-")
        out.append(f"| {part}, speed {sp} | " + " | ".join(cells) + " |")
    return out


def sweep_section(ctx: dict, jobs: list[Job], date: str) -> str:
    freq = jobs[0].freq if jobs else SIZING_FREQ
    rows = [sweep_row(j) for j in jobs]
    w: list[str] = []
    w.append(f"## {freq:g} MHz sweep ({date})")
    w.append("")
    n = len(jobs)
    npass = sum(r["result"] == "PASS" for r in rows)
    w.append(f"{n} jobs on the local Dagger engine ({ctx.get('parallel', '?')} at a time; wall time {fmt_dur(ctx['jobs_s'])} for the jobs). "
             f"Target {freq:g} MHz in every job, the same nextpnr clock constraint (`--freq {freq:g}`); a job PASSes only when "
             f"nextpnr's post-route timing report says the clock domain meets {freq:g} MHz and routing finished. "
             f"**{npass} of {n} PASS.**")
    w.append("")
    v = ctx.get("versions", {})
    w.append(f"- Tree: {ctx['source']}; started {ctx['started']}, finished {ctx['finished']}; dagger {ctx['dagger_version']}, "
             f"{v.get('arch', '?')} container")
    w.append(f"- Tools: {v.get('yosys', '?')}; {v.get('nextpnr_ecp5', '?')}; {v.get('nextpnr_himbaechel', '?')}; "
             f"OSS CAD Suite `{ctx['suite'].tag if hasattr(ctx['suite'], 'tag') else ctx['suite']}`")
    w.append("")
    for fam, title in (("ecp5", "ECP5 (nextpnr-ecp5, CABGA381, synth_ecp5)"), ("gowin", "Gowin GW2A-18 (nextpnr-himbaechel)")):
        fr = [r for r in rows if r["family"] == fam]
        if not fr:
            continue
        w.append(f"### {title}")
        w.append("")
        fj = [j for j in jobs if j.family == fam]
        if fam == "ecp5":
            w.append(f"Clock Fmax in MHz, lowest to highest over the seeds (n pass of n), per part and speed grade and synthesis variant:")
            w.append("")
            w.extend(pivot(jobs))
            w.append("")
            w.append("Every job:")
            w.append("")
        w.extend(sweep_table(fr))
        w.append("")
        b, wo = best_worst(fj, fam)
        if b and wo:
            bf, wf = max(f[1] for f in b.fmax), max(f[1] for f in wo.fmax)
            w.append(f"Best: **{b.jid}** at {bf:.2f} MHz ({'PASS' if b.passed else 'FAIL'} at {freq:g}); worst: **{wo.jid}** at {wf:.2f} MHz.")
            w.append("")
            if ctx.get("out"):
                src = next(iter(Path(ctx["out"]).glob("source/**/src/tempo_top.v")), None)
                w.append(f"Critical path of the best {fam} run:")
                w.append("")
                w.extend(crit_summary(Path(ctx["out"]), b, src.parent if src else None))
                w.append("")
    return "\n".join(w) + "\n"


def write_sweep_publish(dest: Path, out: Path, ctx: dict, jobs: list[Job]) -> list[str]:
    """sweep.md, sweep.csv and small extracts of the best and worst run of each family (no bitstreams, no netlists)."""
    dest.mkdir(parents=True, exist_ok=True)
    date = time.strftime("%Y-%m-%d")
    (dest / "sweep.md").write_text(sweep_section(ctx, jobs, date))
    rows = [sweep_row(j) for j in jobs]
    keys = list(rows[0]) if rows else []
    with open(dest / "sweep.csv", "w") as fh:
        fh.write(",".join(keys) + "\n")
        for r in rows:
            fh.write(",".join("" if r[k] is None else str(r[k]) for k in keys) + "\n")
    written = ["sweep.md", "sweep.csv"]
    ex = dest / "extracts"
    ex.mkdir(parents=True, exist_ok=True)
    for fam in ("ecp5", "gowin"):
        fj = [j for j in jobs if j.family == fam]
        b, wo = best_worst(fj, fam)
        for tag, j in (("best", b), ("worst", wo)):
            if j is None:
                continue
            art = out / "jobs" / j.dirname / "artifacts"
            pnr = ds.read_text(art / "nextpnr.log") or ""
            parts = [f"# sweep {tag} {fam} run: {j.jid} ({j.device}; synthesis {j.synth}; seed {j.seed}; target {j.freq:g} MHz)",
                     f"# result: {sweep_row(j)['result']}", ""]
            blk = last_stat_block(ds.read_text(art / "yosys.log") or "")
            parts += ["## yosys stat (last cell table)", *(blk or ["(none)"]), ""]
            u = pnr.splitlines()
            starts = [i for i, ln in enumerate(u) if re.search(r"Device utili[sz]ation:", ln)]
            if starts:
                blk = [u[starts[-1]]]
                for ln in u[starts[-1] + 1:]:
                    if not re.match(r"(?:Info:\s*)?\s*[A-Za-z0-9_]+:\s+\d+\s*/\s*\d+\s+\d+%", ln):
                        break
                    blk.append(ln)
                parts += ["## nextpnr device utilisation (last block)", *blk, ""]
            parts += ["## nextpnr Fmax lines", *[ln for ln in u if FMAX_RE.search(ln)], ""]
            cb = crit_block(pnr)
            parts += ["## nextpnr critical path report (last, post-route; Sink and Defined-in lines dropped, carry-chain name runs folded, long names cut)",
                      *(compact_crit(cb) if cb else ["(none)"]), ""]
            parts += ["## nextpnr post-route timing summary lines", *[ln for ln in u if re.search(r"Max delay|Slack|Checksum", ln)], ""]
            fn = f"sweep-{fam}-{tag}-{j.dirname}.txt"
            (ex / fn).write_text("\n".join(parts) + "\n")
            written.append(f"extracts/{fn}")
    return written


# ---------------------------------------------------------------------- report


def esc(s: str) -> str:
    return re.sub(r"\s+", " ", s).replace("|", "\\|")


def headline_table(job: Job) -> list[str]:
    rows = ["| resource | count | yosys line |", "|---|---|---|"]
    for label, pat in HEADLINES[job.family]:
        n, raw = count(job.stat, pat)
        rows.append(f"| {label} | {n} | " + (f"`{esc(raw)}`" if raw else "(cell not present)") + " |")
    return rows


def util_table(job: Job) -> list[str]:
    rows = ["| resource | used | available | % | nextpnr line |", "|---|---|---|---|---|"]
    for r, (u, a, p, raw) in job.util.items():
        if u:
            rows.append(f"| {r} | {u} | {a} | {p}% | `{esc(raw)}` |")
    zero = [r for r, (u, _, _, _) in job.util.items() if not u]
    return rows + ([""] + [f"Unused (0 of the device's): {', '.join(zero)}."] if zero else [])


def verdict_line(job: Job) -> str:
    s = job.status
    if job.family == "ice40":
        return {"FIT": "FIT: `tt_fpga.py harden` finished with a bitstream",
                "NO FIT": "NO FIT: nextpnr reports more resources than the device has",
                "TIMING FAIL": "no bitstream: resources fit, the 12 MHz timing target failed (not a resource no-fit)",
                "ERROR": "ERROR (not a fit verdict): see the reasons"}.get(s, s)
    fm = "; ".join(f"Fmax {mhz:.2f} MHz, {vd} at {tgt:g} MHz" for _, mhz, vd, tgt, _ in job.fmax)
    fit = "placed and routed" + ("" if job.fits_margin else f" (a resource above {MARGIN_PCT}%)")
    return {"FIT": fit + (f"; {fm}" if fm else ""), "NO FIT": "NO FIT", "SYNTHESIZED": "synthesized (no place and route)",
            "ERROR": "ERROR"}.get(s, s)


def summary(jobs: list[Job]) -> list[str]:
    rows: list[str] = []
    for j in jobs:
        if j.family == "ice40":
            lc = j.util.get("ICESTORM_LC")
            rows.append(f"iCE40UP5K (the `fpga` workflow): **{verdict_line(j)}**"
                        + (f"; ICESTORM_LC {lc[0]} used of {lc[1]} ({lc[2]}%)" if lc else ""))
    ecp = [j for j in jobs if j.family == "ecp5"]
    if ecp:
        pick = next((j for j in ecp if j.status == "FIT" and j.fits_margin), None)
        comb = pick.util.get("TRELLIS_COMB") if pick else None
        rows.append("ECP5: " + (f"smallest part that fits with margin is **{pick.device}** (TRELLIS_COMB {comb[0]} of {comb[1]}, "
                                f"{comb[2]}%); " if pick and comb else "no part fits with margin; ")
                    + "; ".join(f"{j.jid.split('-')[1]} Fmax {j.fmax[0][1]:.2f} MHz" for j in ecp if j.fmax)
                    + f" against the {SIZING_FREQ} MHz target")
    for j in jobs:
        if j.family == "gowin":
            lut = j.util.get("LUT4")
            rows.append(f"Gowin {GOWIN_FAMILY}: {verdict_line(j)}" + (f"; LUT4 {lut[0]} of {lut[1]} ({lut[2]}%)" if lut else ""))
        if j.family == "xilinx":
            n, _ = count(j.stat, r"LUT[1-6]")
            rows.append(f"Xilinx xc7: {verdict_line(j)}; {n} LUTs")
    return rows


def report(ctx: dict, jobs: list[Job]) -> tuple[str, bool]:
    ok = all(j.status != "ERROR" for j in jobs)
    out: list[str] = []
    w = out.append
    v = ctx["versions"]
    w("# FPGA fit check on a local Dagger engine")
    w("")
    w("**Scope.** This is synthesis and place-and-route only: no FPGA board was used and no bitstream was "
      "loaded or run. The memory is the generic RAM of `src/tempo_mem.v` (`TEMPO_MEM_IHP` is never defined; the "
      "IHP SRAM macro stub is excluded from the sizing runs), not the IHP SRAM macro the ASIC uses. The firmware "
      "and the ASIC timing assume exactly 50 MHz (`info.yaml` `clock_hz`); the TT FPGA action's own nextpnr target "
      "is 12 MHz, the sizing runs use 50 MHz, and an Fmax above 50 MHz on one of these tools is not a statement "
      "about a board.")
    w("")
    w("## Summary")
    w("")
    out.extend(f"- {x}" for x in summary(jobs))
    w("")
    w("## Run")
    w("")
    w(f"- Tree: {ctx['source']}; tree object {ctx['tree_sha']}")
    if ctx.get("source_note"):
        w(f"- Note: {ctx['source_note']}")
    w(f"- Started: {ctx['started']}; finished: {ctx['finished']}")
    w(f"- Wall time: jobs {fmt_dur(ctx['jobs_s'])}; whole script {fmt_dur(ctx['total_s'])}; "
      f"base container build {fmt_dur(ctx['base_s'])} ({ctx['base_cache']})")
    w(f"- Dagger: {ctx['dagger_version']}; engine on this machine, {v.get('arch', '?')} container "
      f"({v.get('os', '?')}); image {ctx['image_ref']}")
    w(f"- GitHub equivalent: `{WORKFLOW}` runs `{ACTION}` (same steps at `@ttihp27a`); this run does the same steps "
      f"in the container, listed below")
    w(f"- tt-support-tools: `{TOOLS_REPO}` at {ctx['tools_ref']} = `{ctx['tools_sha']}` (resolved at run time if a branch or tag was given; "
      f"the action's `tools-ref` default is `main`)")
    w(f"- OSS CAD Suite: release `{ctx['suite'].tag}`, asset `{ctx['suite'].name}`"
      + (f" ({ctx['suite'].size} bytes)" if ctx['suite'].size else "")
      + (f", sha256 `{ctx['suite'].sha256}` verified in the build" if ctx['suite'].sha256 else ", no digest published, not verified"))
    w(f"- Tools: {v.get('yosys', '?')}; {v.get('nextpnr_ice40', '?')}; {v.get('nextpnr_ecp5', '?')}; "
      f"{v.get('nextpnr_himbaechel', '?')}; {v.get('python', '?')}")
    w(f"- Run id (cache bust of the job steps): {ctx['run_id']}")
    w("")
    w("### Commands")
    w("")
    w("Base container (cached by its pinned inputs): `python:3.11` image above; "
      f"`git clone {TOOLS_REPO} /opt/tt && git -C /opt/tt checkout <sha>`; `pip install -r /opt/tt/requirements.txt`; "
      "`pip install -r test/requirements.txt`; the suite tarball extracted to `/opt/oss-cad-suite`. "
      "`/opt/oss-cad-suite/bin` is first on PATH for the jobs (as `setup-oss-cad-suite` does), and python is "
      "called by its absolute path so that the pip packages stay visible.")
    w("")
    w("```")
    w("# ice40 (the GitHub steps, in /work = the tree, ./tt = tt-support-tools)")
    w("python tt/tt_tool.py --create-user-config")
    w("python tt/tt_fpga.py harden      # = yosys -DSYNTH synth_ice40 -top tt_fpga_top; nextpnr-ice40 --package sg48 --up5k")
    w("                                 #   --freq 12 --seed 10 --pcf-allow-unconstrained --pcf tt_fpga_fabricfoxv2.pcf; icepack")
    w("# sizing (top and sources from syn/_list_sources.py, blackbox stub excluded, no -D)")
    w("yosys -p 'read_verilog -sv $SRC; synth_ecp5 -top $TOP -json d.json'")
    w(f"nextpnr-ecp5 --{{25k,45k,85k}} --package {ECP5_PACKAGE} --json d.json --freq {SIZING_FREQ} --lpf-allow-unconstrained --timing-allow-fail --seed 1")
    w("yosys -p 'read_verilog -sv $SRC; synth_gowin -top $TOP -json d.json'")
    w(f"nextpnr-himbaechel --device {GOWIN_DEVICE} --vopt family={GOWIN_FAMILY} --vopt cst=d.cst --json d.json --freq {SIZING_FREQ} --timing-allow-fail --seed 1")
    w("# d.cst: IO_LOC lines for every top-level port bit on arbitrary plain I/O balls (placer exercise only)")
    w("yosys -p 'read_verilog -sv $SRC; synth_xilinx -family xc7 -flatten -top $TOP -json d.json'")
    w("```")
    w("")
    w("Differences from GitHub, all forced by the container: aarch64 Linux instead of x86_64 (the suite and the "
      "pip wheels are the linux-arm64 builds); `python:3.11` (Debian) instead of the runner's Ubuntu 24.04 with "
      "`actions/setup-python` 3.11; the tree has no `.git` (it is a `git archive`), and tt-support-tools is cloned "
      "with git instead of `actions/checkout`. `synth_xilinx` is run with `-flatten` so that the table is one "
      "design, not a hierarchy. The `ice40` job takes `info.yaml`'s whole source list, the SRAM stub included, as "
      "`tt_fpga.py` does (the stub is never instantiated without `TEMPO_MEM_IHP`); the sizing jobs exclude it as "
      "`syn/fpga/build_ice40.sh` does. The Gowin job gives nextpnr-himbaechel a throw-away constraint file (one "
      "arbitrary plain I/O ball per port bit) because it refuses unconstrained I/O.")
    w("")
    w("## Verdicts")
    w("")
    w("| job | device | verdict | time in the container |")
    w("|---|---|---|---|")
    for j in jobs:
        steps = ", ".join(f"{k} {fmt_dur(s)}" for k, s in j.step_s.items())
        w(f"| {j.jid} | {j.device} | {verdict_line(j)} | {steps or '-'} (wall {fmt_dur(j.wall_s)}) |")
    w("")
    ice = next((j for j in jobs if j.jid == "ice40"), None)
    if ice:
        w("## iCE40UP5K fit check (what the `fpga` workflow runs)")
        w("")
        w(f"**{verdict_line(ice)}.**")
        for r in ice.reasons:
            w("")
            w(f"- {r}")
        w("")
        w("Yosys `synth_ice40` cell counts (wrapper `tt_fpga_top` plus the project; the last `stat` of the run):")
        w("")
        out.extend(headline_table(ice))
        w("")
        w("nextpnr-ice40 `Device utilisation` (last block of the log):")
        w("")
        out.extend(util_table(ice) if ice.util else ["(nextpnr printed no utilisation block)"])
        w("")
        if ice.fmax:
            for c, mhz, vd, tgt, raw in ice.fmax:
                w(f"- Fmax of `{c}`: {mhz:.2f} MHz ({vd} at {tgt:g} MHz): `{esc(raw)}`")
        w(f"- Exit statuses: create-user-config {ice.step_s and ds.read_num(Path(ctx['out']) / 'jobs' / ice.dirname / 'artifacts' / 'create.exit', int)}, "
          f"harden {ds.read_num(Path(ctx['out']) / 'jobs' / ice.dirname / 'artifacts' / 'harden.exit', int)}")
        w("")
    ecp = [j for j in jobs if j.family == "ecp5"]
    if ecp:
        w("## ECP5 (nextpnr-ecp5)")
        w("")
        pick = next((j for j in ecp if j.status == "FIT" and j.fits_margin), None)
        w(f"Smallest part that fits with margin (nextpnr succeeds and every logic, flip-flop, RAM, multiplier and I/O resource at or below {MARGIN_PCT}%): "
          + (f"**{pick.device}**." if pick else "**none of the three**."))
        w("")
        for j in ecp:
            w(f"### {j.jid}: {verdict_line(j)}")
            w("")
            if j.stat:
                out.extend(headline_table(j))
                w("")
            if j.util:
                out.extend(util_table(j))
                w("")
            for c, mhz, vd, tgt, raw in j.fmax:
                w(f"- Fmax of `{c}`: {mhz:.2f} MHz ({vd} at {tgt:g} MHz): `{esc(raw)}`")
            for r in j.reasons + j.notes:
                w(f"- {r}")
            w("")
    for fam, title in (("gowin", "Gowin (synth_gowin, nextpnr-himbaechel)"), ("xilinx", "Xilinx 7-series (synth_xilinx, no place and route)")):
        for j in (x for x in jobs if x.family == fam):
            w(f"## {title}")
            w("")
            w(f"**{j.device}: {verdict_line(j)}.**")
            w("")
            if j.stat:
                out.extend(headline_table(j))
                w("")
            if j.util:
                out.extend(util_table(j))
                w("")
            for c, mhz, vd, tgt, raw in j.fmax:
                w(f"- Fmax of `{c}`: {mhz:.2f} MHz ({vd} at {tgt:g} MHz): `{esc(raw)}`")
            for r in j.reasons + j.notes:
                w(f"- {r}")
            w("")
    if ctx.get("notes"):
        w("## Notes")
        w("")
        for n in ctx["notes"]:
            w(f"- {n}")
        w("")
    errs = [j for j in jobs if j.status == "ERROR"]
    if errs:
        w("## Errors")
        w("")
        for j in errs:
            w(f"### {j.jid}")
            w("")
            for r in j.reasons:
                w(f"- {r}")
            w(f"- logs: jobs/{j.dirname}/artifacts/; dagger: jobs/{j.dirname}/dagger.log")
            w("")
    w("## Result: " + ("every job reached a verdict" if ok else "ERROR in at least one job"))
    return "\n".join(out) + "\n", ok


def write_extracts(dest: Path, out: Path, jobs: list[Job], ctx: dict) -> None:
    """Small text extracts of the tool reports: cell tables, utilisation blocks, Fmax lines, versions."""
    dest.mkdir(parents=True, exist_ok=True)
    for j in jobs:
        art = out / "jobs" / j.dirname / "artifacts"
        yosys = ds.read_text(art / "yosys.log") or ""
        pnr = ds.read_text(art / "nextpnr.log") or ds.read_text(art / "nextpnr_allowfail.log") or ""
        parts = [f"# {j.jid}: {j.device}", f"# verdict: {verdict_line(j)}", ""]
        blk = last_stat_block(yosys)
        parts += ["## yosys stat (last cell table of yosys.log)", *(blk or ["(none)"]), ""]
        u = pnr.splitlines()
        starts = [i for i, ln in enumerate(u) if re.search(r"Device utili[sz]ation:", ln)]
        if starts:
            blk = [u[starts[-1]]]
            for ln in u[starts[-1] + 1:]:
                if not re.match(r"(?:Info:\s*)?\s*[A-Za-z0-9_]+:\s+\d+\s*/\s*\d+\s+\d+%", ln):
                    break
                blk.append(ln)
            parts += ["## nextpnr device utilisation (last block)", *blk, ""]
        fm = [ln for ln in u if FMAX_RE.search(ln)]
        if fm:
            parts += ["## nextpnr Fmax lines", *fm, ""]
        for n in ("tools.txt", "sources.txt", "build.ls"):
            t = ds.read_text(art / n)
            if t:
                parts += [f"## {n}", *t.rstrip().splitlines(), ""]
        txt = "\n".join(parts) + "\n"
        (dest / f"{j.dirname}.txt").write_text(txt)


# ----------------------------------------------------------------------- main


def parse_args(argv):
    ap = argparse.ArgumentParser(
        description="Run the FPGA fit check on a local Dagger engine and size TEMPO for larger FPGAs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="jobs for --select: " + ", ".join(ALL_JOBS) + " (default: all)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--ref", default="origin/main", help="git ref whose committed tree is used (default origin/main)")
    g.add_argument("--source", metavar="DIR", help="use this directory as it is instead of a git ref")
    ap.add_argument("--repo", metavar="DIR", help="git repository to take --ref from (default: the one this script is in)")
    ap.add_argument("--tools-ref", default=TOOLS_REF_DEFAULT, help="tt-support-tools branch, tag or commit (default: "
                    "the commit of the 2026-11-10 report; a branch or tag is resolved to its SHA at run time)")
    ap.add_argument("--suite-tag", metavar="YYYY-MM-DD", default=SUITE_TAG_DEFAULT,
                    help=f"OSS CAD Suite release (default {SUITE_TAG_DEFAULT}, the report's; 'latest' for the newest)")
    ap.add_argument("--select", action="append", default=[], metavar="JOB", help="run only these jobs (repeatable)")
    ap.add_argument("--parallel", type=int, default=0, metavar="N", help="at most N jobs at once (default: all)")
    ap.add_argument("--speed", default="", metavar="N,..", help="nextpnr-ecp5 --speed grade(s), e.g. 6,7,8 (default: not passed)")
    ap.add_argument("--synth", default="default", metavar="MODE,..",
                    help="ECP5 synthesis variants: " + ", ".join(SYNTH_MODES) + " (default: default)")
    ap.add_argument("--seed", default="1", metavar="N,..", help="nextpnr --seed(s) for the ECP5 and Gowin jobs (default 1)")
    ap.add_argument("--gowin-speed", default=GOWIN_SPEED_DEFAULT, metavar="G,..",
                    help=f"Gowin device speed grade(s), e.g. C8/I7,C9/I8 (default {GOWIN_SPEED_DEFAULT})")
    ap.add_argument("--crit", action="store_true", help="also write nextpnr's JSON timing report (--report) of every ECP5/Gowin job")
    ap.add_argument("--timeout", type=float, default=0, metavar="MIN", help="kill a job after MIN minutes (default: none)")
    ap.add_argument("--out", metavar="DIR", help="run directory (default: dagger-fpga-<timestamp> in the system temp "
                    "directory); must not exist or be empty")
    ap.add_argument("--publish", metavar="DIR", help="also copy report.md and small text extracts of the tool reports here")
    ap.add_argument("--rejudge", metavar="DIR", help="do not run anything: re-read the logs of the run in DIR")
    ap.add_argument("--note", action="append", default=[], metavar="TEXT", help="a line for the report's Notes section (repeatable)")
    ap.add_argument("--dagger", default="dagger", help="the dagger CLI (default: dagger)")
    ap.add_argument("--dry-run", action="store_true", help="print the dagger scripts, run nothing")
    a = ap.parse_args(argv)
    bad = [s for s in a.select if s not in ALL_JOBS]
    if bad:
        ap.error(f"unknown job(s) {bad}; choose from {', '.join(ALL_JOBS)}")
    if a.parallel < 0 or a.timeout < 0:
        ap.error("--parallel and --timeout must not be negative")
    def items(opt: str, text: str) -> list[str]:
        xs = text.split(",")
        if any(not x for x in xs):
            ap.error(f"{opt}: empty item in {text!r}")
        if len(set(xs)) != len(xs):
            ap.error(f"{opt}: repeated item in {text!r}")
        return xs

    a.speeds = items("--speed", a.speed) if a.speed else [""]
    if any(x not in ("6", "7", "8", "") for x in a.speeds):
        ap.error("--speed takes 6, 7 or 8")
    try:
        a.seeds = [int(x) for x in items("--seed", a.seed)]
    except ValueError:
        ap.error("--seed takes integers")
    a.synths = items("--synth", a.synth)
    if any(x not in SYNTH_MODES for x in a.synths):
        ap.error(f"--synth takes {', '.join(SYNTH_MODES)}")
    a.gowin_speeds = items("--gowin-speed", a.gowin_speed)
    return a


def job_opts(a) -> dict:
    return {"speeds": a.speeds, "synths": a.synths, "seeds": a.seeds, "gowin_speeds": a.gowin_speeds, "crit": a.crit}


def check_workflow(tree: Path) -> None:
    wf = tree / WORKFLOW
    if not wf.is_file():
        raise SetupError(f"{WORKFLOW} not found in the tree under test")
    if ACTION not in wf.read_text():
        raise SetupError(f"{WORKFLOW} no longer uses {ACTION}; update scripts/dagger_fpga.py to match it")


def finish(args, out: Path, jobs: list[Job], ctx: dict, interrupted: bool) -> int:
    sweep = any(j.sweep for j in jobs)
    if sweep:
        ok = all(j.status not in ("ERROR",) for j in jobs)
        text = sweep_section(ctx, jobs, time.strftime("%Y-%m-%d"))
    else:
        text, ok = report(ctx, jobs)
    (out / "report.md").write_text(text)
    (out / "results.json").write_text(json.dumps(
        {"ctx": {k: (v.__dict__ if isinstance(v, Suite) else v) for k, v in ctx.items() if k != "out"},
         "ok": ok, "jobs": [j.__dict__ for j in jobs]}, indent=1, default=str) + "\n")
    if args.publish and sweep:
        written = write_sweep_publish(Path(args.publish), out, ctx, jobs)
        say(f"published (report.md left alone): {', '.join(written)}")
    elif args.publish:
        pub = Path(args.publish)
        pub.mkdir(parents=True, exist_ok=True)
        (pub / "report.md").write_text(text)
        write_extracts(pub / "extracts", out, jobs, ctx)
    print()
    print(text)
    print(f"report: {out / 'report.md'}")
    if interrupted:
        return 130
    return 0 if ok else 1


def run(args) -> int:
    t_script = time.monotonic()
    started = ds.now_utc()
    dagger = shutil.which(args.dagger)
    if not dagger and not args.dry_run and not args.rejudge:
        raise SetupError(f"the dagger CLI ({args.dagger}) is not on PATH")
    selected = args.select or list(ALL_JOBS)
    jobs = make_jobs(selected, job_opts(args))

    if args.rejudge:
        out = Path(args.rejudge).resolve()
        ctx = json.loads((out / "results.json").read_text())["ctx"]
        ctx["suite"] = Suite(**ctx["suite"])
        ctx["out"] = str(out)
        if args.note:
            ctx["notes"] = args.note
        for j in jobs:
            if (out / "jobs" / j.dirname).is_dir():
                j.dagger_rc = 0
                saved = next((x for x in json.loads((out / "results.json").read_text())["jobs"] if x["jid"] == j.jid), {})
                j.wall_s = saved.get("wall_s")
                j.dagger_rc = saved.get("dagger_rc", 0)
                judge(j, out / "jobs" / j.dirname)
        jobs = [j for j in jobs if (out / "jobs" / j.dirname).is_dir()]
        return finish(args, out, jobs, ctx, False)

    out = Path(args.out).resolve() if args.out else \
        Path(tempfile.gettempdir()).resolve() / time.strftime("dagger-fpga-%Y%m%d-%H%M%S")
    if out.exists() and any(out.iterdir()):
        raise SetupError(f"--out {out} exists and is not empty")
    out.mkdir(parents=True, exist_ok=True)

    src = ds.snapshot_dir(Path(args.source).resolve(), out / "source") if args.source \
        else ds.extract_ref(args.ref, args.repo, out / "source")
    say(f"tree: {src.label}")
    if src.note:
        say(f"note: {src.note}")
    tree_sha = "n/a (directory)"
    if not args.source:
        sha = re.search(r"\(([0-9a-f]{40})\)", src.label)
        sha = sha.group(1) if sha else src.label
        tree_sha = ds.git(ds.repo_root(args.repo), "rev-parse", f"{sha}^{{tree}}").strip()
    check_workflow(src.path)
    req = src.path / "test" / "requirements.txt"
    if not req.is_file():
        raise SetupError("test/requirements.txt not found in the tree under test")

    tools_sha = resolve_tools_ref(args.tools_ref)
    suite = resolve_suite(args.suite_tag)
    say(f"tt-support-tools {args.tools_ref} = {tools_sha}")
    say(f"OSS CAD Suite {suite.tag}: {suite.name}" + (f" ({suite.size} bytes)" if suite.size else ""))
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
    parallel = args.parallel or len(jobs)
    timeout_s = args.timeout * 60 if args.timeout else None

    if args.dry_run:
        base = base_pipeline(BASE_IMAGE + "@DIGEST", req, tools_sha, suite)
        print(f"# base + versions\n{versions_script(base)}\n")
        for j in jobs:
            print(f"# {j.jid}\n{job_script(j, base, src.path, run_id, out / 'jobs' / j.dirname / 'artifacts')}\n")
        return 0

    bdir = out / "base"
    rc, _, _ = ds.run_dagger(dagger, f"container | from {BASE_IMAGE} | image-ref", bdir, 300)
    image_ref = (ds.read_text(bdir / "dagger.out") or "").strip()
    if rc != 0 or "@sha256:" not in image_ref:
        raise SetupError(f"could not resolve {BASE_IMAGE} (dagger exit {rc}); see {bdir / 'dagger.log'}")
    base = base_pipeline(image_ref, req, tools_sha, suite)
    say(f"base container: {image_ref}; building (the OSS CAD Suite download is {suite.size or '~700'} bytes "
        "the first time)")
    rc, base_s, _ = ds.run_dagger(dagger, versions_script(base), bdir / "build", None)
    vtxt = ds.read_text(bdir / "build" / "dagger.out") or ""
    versions = dict(ln.split("=", 1) for ln in vtxt.splitlines() if "=" in ln)
    if rc != 0 or not versions.get("yosys"):
        raise SetupError(f"the base container did not build (dagger exit {rc}); see {bdir / 'build' / 'dagger.log'}")
    spans = ds.exec_spans(ds.read_text(bdir / "build" / "dagger.log") or "")
    cache = ", ".join(f"{lab} {'cached' if st == 'CACHED' else 'ran' if st == 'DONE' else st}"
                      for key, lab in (("git clone", "tt-support-tools clone"), ("/opt/tt/requirements.txt", "tt pip install"),
                                       ("test-requirements.txt", "test pip install"), ("suite.tgz", "suite download"))
                      for cmd, st in spans.items() if key in cmd)
    say(f"base build {fmt_dur(base_s)} ({cache}); {versions.get('yosys')}; {versions.get('nextpnr_ice40')}")

    jobs_t0 = time.monotonic()
    lock = threading.Lock()
    running: set[str] = set()
    n_done = 0
    stop = threading.Event()

    def work(job: Job) -> None:
        nonlocal n_done
        if stop.is_set():
            return
        jd = out / "jobs" / job.dirname
        with lock:
            running.add(job.jid)
        say(f"start  {job.jid}")
        try:
            job.dagger_rc, job.wall_s, job.timed_out = ds.run_dagger(
                dagger, job_script(job, base, src.path, run_id, jd / "artifacts"), jd, timeout_s)
        finally:
            with lock:
                running.discard(job.jid)
                n_done += 1
        say(f"done   {job.jid} (dagger exit {job.dagger_rc}, {fmt_dur(job.wall_s)})")

    interrupted = False
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=parallel)
    futures = [ex.submit(work, j) for j in jobs]
    try:
        while True:
            _, pending = concurrent.futures.wait(futures, timeout=HEARTBEAT_S)
            if not pending:
                break
            with lock:
                say(f"... {len(running)} running ({', '.join(sorted(running))}), {n_done}/{len(jobs)} finished, "
                    f"{fmt_dur(time.monotonic() - jobs_t0)} elapsed")
    except KeyboardInterrupt:
        interrupted = True
        stop.set()
        say("interrupted: stopping the dagger processes")
        for f in futures:
            f.cancel()
        ds.terminate_all()
    ex.shutdown(wait=True)
    jobs_s = time.monotonic() - jobs_t0

    for j in jobs:
        if j.dagger_rc is None:
            j.status, j.reasons = "ERROR", ["did not run (interrupted)"]
        else:
            judge(j, out / "jobs" / j.dirname)

    ctx = {"source": src.label, "tree_sha": tree_sha, "source_note": src.note, "started": started,
           "finished": ds.now_utc(), "dagger_version": ds.dagger_version(dagger), "image_ref": image_ref,
           "versions": versions, "base_s": base_s, "base_cache": cache or "cache state not found in dagger's log",
           "run_id": run_id, "jobs_s": jobs_s, "parallel": parallel, "total_s": time.monotonic() - t_script, "out": str(out),
           "tools_ref": args.tools_ref, "tools_sha": tools_sha, "suite": suite, "notes": args.note}
    if interrupted:
        ctx["source_note"] = (ctx["source_note"] + "; " if ctx["source_note"] else "") + "RUN INTERRUPTED"
    return finish(args, out, jobs, ctx, interrupted)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except SetupError as e:
        print(f"dagger_fpga: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
