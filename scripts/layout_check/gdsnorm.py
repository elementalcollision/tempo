#!/usr/bin/env python3
"""Timestamp-normalised GDS hash, for "is this the same layout?" between builds.

A raw hash of the GDS differs between two runs of the same flow on the same
inputs: every BGNLIB and BGNSTR record carries the file's write time (two
12-byte date stamps). This zeroes those 24 bytes in every such record and
hashes the rest, so two builds that wrote the same geometry, cells and names
give the same value.

Usage: scripts/layout_check/gdsnorm.py <file.gds> [...]
Prints: <first 16 hex of sha1>  <records normalised>  <bytes>  <path>

Reference values (2026-09-21): sprint-6h 41f5ae42e64d83bd (runs/sprint6h,
its submission now in runs/v0.2-signoff-rollback/tt_submission, the
v0.2-signoff tag run and the x86 pod controls all agree); dens65clk17 on the
pod 3df5c51f2bf289f6; v0.3-signoff da2f004d33660ca0 (the local option-C
build, the v0.3-signoff tag run 35644092696 and tt_submission/ agree).
"""
import hashlib
import struct
import sys

BGNLIB, BGNSTR = 0x0102, 0x0502


def normhash(path):
    d = bytearray(open(path, "rb").read())
    i = n = 0
    while i + 4 <= len(d):
        length, rtype = struct.unpack(">HH", d[i:i + 4])
        if length < 4:
            break
        if rtype in (BGNLIB, BGNSTR):
            d[i + 4:i + 28] = bytes(24)
            n += 1
        i += length
    return hashlib.sha1(bytes(d[:i])).hexdigest(), n, len(d)


if __name__ == "__main__":
    for p in sys.argv[1:]:
        h, n, size = normhash(p)
        print(f"{h[:16]}  {n}  {size}  {p}")
