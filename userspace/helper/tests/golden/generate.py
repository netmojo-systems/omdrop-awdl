#!/usr/bin/env python3
"""Regenerate the golden cases from the Python programs the helper replaces.

Development only: the package and its tests never run this. Each case is a
directory under cases/ holding `args` (one argument per line, input paths
relative to this directory), the Python program's `stdout`, and its exit
`status`. The Python programs come from the omdrop-awdl revision named by BASE.

The checked-in inputs are used as they are. --refresh-captures copies the real
replies again from the lab captures under $RESULTS (BCM4387/results).
"""
import argparse
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "../../../.."))
# The last revision whose hooks ran these programs.
BASE = "efcb17a"

# omdrop-broadcom.sh's election_state and cmd_diag heredocs, verbatim.
ELECTION_STATE = r'''import os, re, subprocess, sys
etree, opmode, us, mine, lib = sys.argv[1:6]
txt = subprocess.run([sys.executable, os.path.join(lib, 'awdl-election.py'), etree],
                     capture_output=True, text=True).stdout
top = re.search(r'top_master\s*=\s*([0-9a-f:]{17})\s+metric\s+(\d+)', txt)
dep = re.search(r'tree_depth\s*=\s*(\d+)', txt)
try:
    b = open(opmode, 'rb').read()
    sync = ':'.join(f'{x:02x}' for x in b[4:10]) if len(b) >= 10 else us
except OSError:
    sync = us
master, mm = (top.group(1), top.group(2)) if top else (us, mine)
# Rooted on ourselves: the master metric IS our metric, not whatever the tree
# readback happened to hold.
if master == us:
    mm = mine
depth = dep.group(1) if dep else '0'
print(master, sync, depth, mm, mine)
'''

DIAG_STATE = r'''import struct, sys
opmode, chanseq, sync = sys.argv[1:4]
def load(path):
    try:
        return open(path, 'rb').read()
    except OSError:
        return b''
b = load(opmode)
if len(b) >= 10:
    mode, role, bcast = struct.unpack_from('<BBH', b, 0)
    master = ':'.join(f'{x:02x}' for x in b[4:10])
    print(f'opmode      mode={mode} role={role} bcast={bcast}  sync_master={master}')
else:
    print(f'opmode      unreadable ({len(b)} B)')
b = load(sync)
if len(b) >= 36:
    f = struct.unpack_from('<BHBHBBHHHHHH', b, 0)
    print(f'sync_params master_chan={f[4]} aw_period={f[6]} af_period={f[7]} '
          f'flags=0x{f[8]:04x} ext={f[9]} common={f[10]} presence={b[30]}')
else:
    print(f'sync_params unreadable ({len(b)} B)')
b = load(chanseq)
if len(b) >= 38:
    slots = [b[6 + 2 * i] for i in range(16)]
    print('chan_seq    ' + ' '.join(f'{c:>3}' for c in slots))
else:
    print(f'chan_seq    unreadable ({len(b)} B)')
'''

# Real replies, from the lab captures under BCM4387/results.
REAL = {
    "adv-t0.bin": "peerprobe-20260827T171033Z/adv.t0.bin",
    "adv-t1.bin": "peerprobe-20260827T171033Z/adv.t1.bin",
    "adv-opmode-t2.bin": "opmode-20260901T162142Z/adv.t2.bin",
    "adv-512.bin": "peerprobe-20260827T171033Z/awdl_advertisers.512.nodata.bin",
    "election-tree.bin": "peerprobe-20260827T171033Z/awdl_election_tree.256.nodata.bin",
    "stats-idle0.bin": "txoracle-20260827T085120Z/awdl0.awdl_stats.idle0.bin",
    "stats-idle1.bin": "txoracle-20260827T085120Z/awdl0.awdl_stats.idle1.bin",
    "stats-afterA.bin": "txoracle-20260827T085120Z/awdl0.awdl_stats.afterA.bin",
    "stats-afterB.bin": "txoracle-20260827T085120Z/awdl0.awdl_stats.afterB.bin",
    "chan-seq.bin": "readback-R1-20261114T165345Z/8-chan_seq.bin",
    "opmode-virgin.bin": "opmode-20260901T162142Z/opmode.virgin.bin",
    "opmode-postenable.bin": "opmode-20260901T162142Z/opmode.postenable.bin",
}


def synthetic(rng):
    """Inputs at and around every length and sign boundary the decoders test."""
    out = {f"empty.bin": b"", "three.bin": b"\x01\x02\x03"}
    for n in (25, 26, 40, 64):
        out[f"election-{n}.bin"] = bytes(rng.randrange(256) for _ in range(n))
    # Negative thresholds and RSSIs, and a tree rooted elsewhere.
    tree = bytearray(rng.randrange(256) for _ in range(42))
    tree[7:12] = bytes([0xb5, 0xc4, 0xf6, 0xba, 0xc9])
    out["election-negative.bin"] = bytes(tree)
    for n, total in ((44, 40), (104, 100), (124, 120), (1024, 960), (1024, 2000), (200, 0)):
        b = bytearray(rng.randrange(256) for _ in range(n))
        b[2:4] = struct.pack("<H", total)
        out[f"adv-{n}-{total}.bin"] = bytes(b)
    for name, ver, ln, n in (("v3", 3, 324, 324), ("short", 3, 324, 183),
                             ("v2", 2, 324, 324), ("len", 3, 300, 324),
                             ("exact", 3, 324, 184), ("odd", 3, 324, 327)):
        b = bytearray(rng.randrange(256) if rng.random() < 0.3 else 0 for _ in range(n))
        b[0:4] = struct.pack("<HH", ver, ln)
        out[f"stats-{name}.bin"] = bytes(b)
    for n in (9, 10, 35, 36, 37, 38):
        out[f"blob-{n}.bin"] = bytes(rng.randrange(256) for _ in range(n))
    return out


CASES = [
    ("election-real", ["election", "inputs/election-tree.bin"]),
    ("election-negative", ["election", "inputs/election-negative.bin"]),
    ("election-sizes", ["election", "inputs/election-26.bin", "inputs/election-40.bin",
                        "inputs/election-64.bin"]),
    ("election-short", ["election", "inputs/election-26.bin", "inputs/election-25.bin"]),
    ("election-missing", ["election", "inputs/missing.bin"]),
    ("election-none", ["election"]),
    ("state-real", ["election-state", "inputs/election-tree.bin", "inputs/opmode-postenable.bin",
                    "32:32:9c:49:0b:8b", "510"]),
    ("state-self-rooted", ["election-state", "inputs/election-negative.bin", "inputs/blob-10.bin",
                           "PLACEHOLDER_TOP", "510"]),
    ("state-no-tree", ["election-state", "inputs/election-25.bin", "inputs/blob-9.bin",
                       "32:32:9c:49:0b:8b", "510"]),
    ("state-missing", ["election-state", "inputs/missing.bin", "inputs/missing.bin",
                       "32:32:9c:49:0b:8b", "100"]),
    ("peers-real", ["peers", "inputs/adv-t0.bin", "inputs/adv-t1.bin",
                    "inputs/adv-opmode-t2.bin", "inputs/adv-512.bin"]),
    ("peers-sizes", ["peers", "inputs/adv-44-40.bin", "inputs/adv-104-100.bin",
                     "inputs/adv-124-120.bin", "inputs/adv-1024-960.bin",
                     "inputs/adv-1024-2000.bin", "inputs/adv-200-0.bin"]),
    ("peers-short", ["peers", "inputs/adv-44-40.bin", "inputs/three.bin"]),
    ("peers-missing", ["peers", "inputs/missing.bin"]),
    ("stats-real", ["stats", "inputs/stats-idle0.bin", "inputs/stats-idle1.bin",
                    "inputs/stats-afterA.bin", "inputs/stats-afterB.bin"]),
    ("stats-one", ["stats", "inputs/stats-idle0.bin"]),
    ("stats-rx", ["stats", "--rx", "inputs/stats-idle0.bin", "inputs/stats-afterB.bin"]),
    ("stats-all", ["stats", "--all", "inputs/stats-idle0.bin", "inputs/stats-afterB.bin"]),
    ("stats-all-odd", ["stats", "inputs/stats-odd.bin", "--all", "inputs/stats-v3.bin"]),
    ("stats-skips", ["stats", "inputs/stats-v2.bin", "inputs/stats-v3.bin", "inputs/stats-len.bin",
                     "inputs/stats-short.bin", "inputs/stats-exact.bin", "inputs/missing.bin"]),
    ("stats-none-valid", ["stats", "inputs/stats-v2.bin", "inputs/missing.bin"]),
    ("stats-no-files", ["stats"]),
    # A reply too short for its header ends the command with no table at all.
    ("stats-header-last", ["stats", "inputs/stats-v3.bin", "inputs/three.bin"]),
    ("stats-header-first", ["stats", "inputs/three.bin", "inputs/stats-v3.bin"]),
    ("diag-real", ["diag-state", "inputs/opmode-postenable.bin", "inputs/chan-seq.bin",
                   "inputs/blob-36.bin"]),
    ("diag-boundaries", ["diag-state", "inputs/blob-10.bin", "inputs/blob-38.bin",
                         "inputs/blob-37.bin"]),
    ("diag-short", ["diag-state", "inputs/blob-9.bin", "inputs/blob-37.bin",
                    "inputs/blob-35.bin"]),
    ("diag-missing", ["diag-state", "inputs/missing.bin", "inputs/missing.bin",
                      "inputs/missing.bin"]),
]


def python_argv(lib, scratch, args):
    cmd, rest = args[0], args[1:]
    if cmd == "election":
        return [sys.executable, os.path.join(lib, "awdl-election.py"), *rest]
    if cmd == "peers":
        return [sys.executable, os.path.join(lib, "awdl-peers.py"), *rest]
    if cmd == "stats":
        return [sys.executable, os.path.join(lib, "awdl-stats.py"), *rest]
    if cmd == "election-state":
        return [sys.executable, "-c", ELECTION_STATE, *rest, lib]
    if cmd == "diag-state":
        return [sys.executable, "-c", DIAG_STATE, *rest]
    raise ValueError(cmd)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--refresh-captures", action="store_true",
                        help="copy the real replies again from $RESULTS")
    opts = parser.parse_args()
    inputs = os.path.join(HERE, "inputs")
    cases = os.path.join(HERE, "cases")
    os.makedirs(inputs, exist_ok=True)
    if opts.refresh_captures:
        results = os.environ.get("RESULTS", os.path.expanduser("~/Projects/BCM4387/results"))
        for name, rel in REAL.items():
            shutil.copyfile(os.path.join(results, rel), os.path.join(inputs, name))
    missing = [n for n in REAL if not os.path.exists(os.path.join(inputs, n))]
    if missing:
        sys.exit(f"missing inputs {', '.join(missing)}: run with --refresh-captures")
    for name, data in synthetic(random.Random(20261216)).items():
        with open(os.path.join(inputs, name), "wb") as f:
            f.write(data)
    # The negative tree's own top master, so that case is rooted on us.
    with open(os.path.join(inputs, "election-negative.bin"), "rb") as f:
        top = ":".join(f"{x:02x}" for x in f.read()[15:21])

    # Built beside cases/ and swapped in only once every case has run.
    fresh = tempfile.mkdtemp(prefix=".cases.", dir=HERE)
    try:
        write_cases(fresh, top)
    except BaseException:
        shutil.rmtree(fresh)
        raise
    shutil.rmtree(cases, ignore_errors=True)
    os.rename(fresh, cases)


def write_cases(cases, top):
    with tempfile.TemporaryDirectory() as lib:
        for prog in ("awdl-election.py", "awdl-peers.py", "awdl-stats.py"):
            text = subprocess.run(["git", "-C", REPO, "show", f"{BASE}:userspace/{prog}"],
                                  check=True, capture_output=True).stdout
            with open(os.path.join(lib, prog), "wb") as f:
                f.write(text)
        for name, args in CASES:
            args = [top if a == "PLACEHOLDER_TOP" else a for a in args]
            run = subprocess.run(python_argv(lib, HERE, args), cwd=HERE, capture_output=True)
            d = os.path.join(cases, name)
            os.makedirs(d)
            with open(os.path.join(d, "args"), "w") as f:
                f.write("\n".join(args) + "\n")
            with open(os.path.join(d, "stdout"), "wb") as f:
                f.write(run.stdout)
            with open(os.path.join(d, "status"), "w") as f:
                f.write(f"{run.returncode}\n")


if __name__ == "__main__":
    main()
