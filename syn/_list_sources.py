#!/usr/bin/env python3
"""Shared helper: resolve TEMPO source files / top module from info.yaml.

synth_cmos5l.sh, lint.sh and fpga/build_ice40.sh all need the same answer to
two questions: "which of info.yaml's source_files actually exist under src/
right now" and "what counts as the SRAM blackbox stub (which some flows must
skip)". This script is the single place that answers both, so the RTL can
land file-by-file (it is being written concurrently with these scripts)
without the three shell scripts drifting out of sync on how they detect it.

Output contract: one item per line on stdout, nothing else - so callers can
safely capture it with `$(...)`/`mapfile`. All diagnostics go to stderr.

Blackbox detection is generic (grep the first 4KB of the file for a
`(* blackbox *)` attribute) rather than hardcoding the SRAM macro's filename,
so it keeps working if the macro is renamed or another blackbox is added.
"""
import argparse
import os
import re
import sys

try:
    import yaml
except ImportError:
    yaml = None

BLACKBOX_RE = re.compile(r"\(\*\s*blackbox\s*\*\)")


def load_info(info_yaml):
    if yaml is None:
        sys.stderr.write(
            "_list_sources.py: PyYAML is not importable by this interpreter. "
            "Use the project venv (.venv/bin/python) or `pip install pyyaml`.\n"
        )
        sys.exit(2)
    if not os.path.isfile(info_yaml):
        sys.stderr.write("_list_sources.py: info.yaml not found: %s\n" % info_yaml)
        sys.exit(2)
    with open(info_yaml) as f:
        return yaml.safe_load(f) or {}


def is_blackbox_file(path):
    try:
        with open(path, "r", errors="replace") as f:
            head = f.read(4096)
    except OSError:
        return False
    return bool(BLACKBOX_RE.search(head))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--info", required=True, help="path to info.yaml")
    ap.add_argument(
        "--src", required=True,
        help="source directory that info.yaml's source_files list is relative to",
    )
    ap.add_argument(
        "--exclude-blackbox", action="store_true",
        help="skip files whose first 4KB contain a (* blackbox *) attribute",
    )
    ap.add_argument(
        "--print-top", action="store_true",
        help="print only project.top_module and exit (ignores --exclude-blackbox)",
    )
    args = ap.parse_args()

    info = load_info(args.info)
    project = info.get("project", {}) or {}

    if args.print_top:
        top = project.get("top_module", "")
        if not top:
            sys.stderr.write(
                "_list_sources.py: project.top_module missing from %s\n" % args.info
            )
            sys.exit(1)
        print(top)
        return

    files = project.get("source_files", []) or []
    n_missing = 0
    n_bb = 0
    n_listed = 0
    for name in files:
        path = os.path.join(args.src, name)
        if not os.path.isfile(path):
            sys.stderr.write("_list_sources.py: skipping missing file: %s\n" % path)
            n_missing += 1
            continue
        if args.exclude_blackbox and is_blackbox_file(path):
            sys.stderr.write("_list_sources.py: skipping blackbox stub: %s\n" % path)
            n_bb += 1
            continue
        print(os.path.abspath(path))
        n_listed += 1

    sys.stderr.write(
        "_list_sources.py: %d of %d info.yaml source_files present (%d listed, "
        "%d blackbox-excluded, %d missing)\n"
        % (len(files) - n_missing, len(files), n_listed, n_bb, n_missing)
    )


if __name__ == "__main__":
    main()
