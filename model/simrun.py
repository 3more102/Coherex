#!/usr/bin/env python3
"""
Coherex - simulator plumbing.

Icarus may be a native binary or may live inside WSL, and every driver in this
project needs to compile with a different set of `+define+`s (that is how the
mutation layer injects bugs).  Both concerns are isolated here so the rest of
the code can just say build(defines) / run(image, plusargs).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(ROOT, "sim", "build")

RTL = ["rtl/mesi_l1_cache.v", "rtl/coherence_bus.v", "rtl/mem_model.v",
       "rtl/coherex_cluster.v"]
TB = ["tb/core_bfm.v", "tb/coherence_checker.v", "tb/bus_protocol_checker.v",
      "tb/cov_collector.v", "tb/tb_cluster.v"]


# ---------------------------------------------------------------------------
# Host abstraction
# ---------------------------------------------------------------------------
def _wsl_available():
    if sys.platform != "win32":
        return False
    try:
        r = subprocess.run(["wsl.exe", "-e", "bash", "-lc", "command -v iverilog"],
                           capture_output=True, text=True, timeout=60)
        return r.returncode == 0 and r.stdout.strip() != ""
    except Exception:
        return False


_NATIVE = shutil.which("iverilog") is not None
_WSL = (not _NATIVE) and _wsl_available()

if not _NATIVE and not _WSL:
    print("coherex: no iverilog found (native or WSL)", file=sys.stderr)


def backend():
    return "native" if _NATIVE else ("wsl" if _WSL else "none")


def simpath(p):
    """Path as the simulator host sees it."""
    p = os.path.abspath(p)
    if not _WSL:
        return p.replace("\\", "/")
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", p)
    if m:
        return f"/mnt/{m.group(1).lower()}/" + m.group(2).replace("\\", "/")
    return p.replace("\\", "/")


def _sh(cmdline, timeout=1800, cwd=None):
    """Run one shell command line on the simulator host."""
    if _WSL:
        wd = simpath(cwd or ROOT)
        argv = ["wsl.exe", "-e", "bash", "-lc", f"cd {wd} && {cmdline}"]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    else:
        r = subprocess.run(cmdline, shell=True, capture_output=True, text=True,
                           timeout=timeout, cwd=cwd or ROOT)
    return r.returncode, r.stdout, r.stderr


# ---------------------------------------------------------------------------
# Build / run
# ---------------------------------------------------------------------------
def build(defines=(), name="coherex", quiet=True):
    """Compile the cluster + TB.  Returns the image path, or None on failure."""
    os.makedirs(BUILD, exist_ok=True)
    img = os.path.join(BUILD, f"{name}.vvp")
    # -D, not +define+: iverilog only accepts the +define+ form inside a
    # command file and treats it as a source filename on the command line,
    # which fails as "No such file or directory" rather than as a bad option.
    dflags = " ".join(f"-D{d}" for d in defines)
    cmd = (f"iverilog -g2005 -Irtl -o {simpath(img)} {dflags} "
           + " ".join(RTL + TB))
    rc, out, err = _sh(cmd)
    if rc != 0:
        if not quiet:
            print(out + err)
        return None, out + err
    return img, out + err


def run(image, plusargs=(), timeout=600):
    """Run a compiled image; returns (rc, stdout)."""
    args = " ".join(plusargs)
    rc, out, err = _sh(f"vvp {simpath(image)} {args}", timeout=timeout)
    return rc, out + err


# ---------------------------------------------------------------------------
# Output parsing - the TB's result block is the contract between RTL and Python
# ---------------------------------------------------------------------------
_RE_TRACE = re.compile(r"^TRACE (\d+) (\d+) (LD|ST) 0x([0-9a-fA-F]+) 0x([0-9a-fA-F]+)")
_RE_RESULT = re.compile(r"^RESULT (\d+) r(\d+) 0x([0-9a-fA-F]+)")
_RE_FMEM = re.compile(r"^FINALMEM 0x([0-9a-fA-F]+) 0x([0-9a-fA-F]+)")
_RE_COV = re.compile(r"^COV ([A-G])((?: \d+)+)$")


def parse(out):
    """Turn a simulation log into a structured result."""
    res = {"trace": [], "regs": {}, "mem": {}, "cov": [], "errors": None,
           "status": None, "cycles": None, "txns": None, "checks": None,
           "ops": None, "errlines": []}
    for ln in out.splitlines():
        ln = ln.strip()
        m = _RE_TRACE.match(ln)
        if m:
            res["trace"].append((int(m.group(1)), int(m.group(2)), m.group(3),
                                 int(m.group(4), 16), int(m.group(5), 16)))
            continue
        m = _RE_RESULT.match(ln)
        if m:
            res["regs"][(int(m.group(1)), int(m.group(2)))] = int(m.group(3), 16)
            continue
        m = _RE_FMEM.match(ln)
        if m:
            res["mem"][int(m.group(1), 16)] = int(m.group(2), 16)
            continue
        m = _RE_COV.match(ln)
        if m:
            res["cov"].append((m.group(1), *[int(x) for x in m.group(2).split()]))
            continue
        # Order matters: "ERRORS 0" also startswith("ERROR"), so the summary
        # line has to be claimed before the per-error line test runs.
        if ln.startswith("ERRORS "):
            res["errors"] = int(ln.split()[1])
        elif ln.startswith("ERROR "):
            res["errlines"].append(ln)
        elif ln.startswith("STATUS "):
            res["status"] = ln.split()[1]
        elif ln.startswith("CYCLES "):
            res["cycles"] = int(ln.split()[1])
        elif ln.startswith("TXNS "):
            res["txns"] = int(ln.split()[1])
        elif ln.startswith("CHECKS "):
            res["checks"] = int(ln.split()[1])
        elif ln.startswith("OPS "):
            res["ops"] = [int(x) for x in ln.split()[1:]]
    return res


if __name__ == "__main__":
    print(f"backend      : {backend()}")
    print(f"root         : {ROOT}")
    print(f"root (sim)   : {simpath(ROOT)}")
    img, log = build(quiet=False)
    print(f"build        : {'OK ' + str(img) if img else 'FAILED'}")
    if log.strip():
        print(log)
