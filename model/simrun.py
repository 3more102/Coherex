#!/usr/bin/env python3
"""
Coherex - simulator plumbing.

Icarus may be a native binary or may live inside WSL, and every driver in this
project needs to compile with a different set of `+define+`s (that is how the
mutation layer injects bugs).  Both concerns are isolated here so the rest of
the code can just say build(defines) / run(image, plusargs).
"""

from __future__ import annotations

import atexit
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time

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


# The WSL host is driven through one long-lived shell per worker thread rather
# than a fresh `wsl.exe` per command.  Spawning wsl.exe costs ~125 ms while the
# simulation it wraps costs ~60 ms, and at regression scale - 172 runs per
# mutant, twelve mutants - that overhead is paid thousands of times.  Holding
# the shell open also collapses the run-to-run spread (18.3 s -> 1.3 s on the
# same 172-run workload), which is what makes a timing here worth quoting.
_SENTINEL = "__COHEREX_RC__"
_shell_tls = threading.local()
_shells = []
_shells_lock = threading.Lock()


def _drain(stdout, q):
    """Pump a shell's stdout into a queue, so reads can have a deadline."""
    for line in stdout:
        q.put(line)
    q.put(None)                          # shell exited


class _Shell:
    """A persistent bash on the simulator host, plus its reader thread."""

    def __init__(self):
        self.proc = subprocess.Popen(
            ["wsl.exe", "-e", "bash", "-l"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1)
        self.q = queue.Queue()
        threading.Thread(target=_drain, args=(self.proc.stdout, self.q),
                         daemon=True).start()


def _shell():
    """This thread's shell, created on first use and after a kill.

    Login (`-l`) so PATH is what `bash -lc` used to give us; the profile cost
    is now paid once per thread instead of once per simulation.
    """
    sh = getattr(_shell_tls, "sh", None)
    if sh is not None and sh.proc.poll() is None:
        return sh
    sh = _Shell()
    _shell_tls.sh = sh
    with _shells_lock:
        _shells.append(sh.proc)
    return sh


def _kill_shell():
    """Drop this thread's shell so the next call builds a fresh one."""
    sh = getattr(_shell_tls, "sh", None)
    if sh is not None:
        try:
            sh.proc.kill()
        except Exception:
            pass
    _shell_tls.sh = None


@atexit.register
def _close_shells():
    with _shells_lock:
        for proc in _shells:
            try:
                proc.kill()
            except Exception:
                pass


def _sh(cmdline, timeout=1800, cwd=None):
    """Run one shell command line on the simulator host."""
    if not _WSL:
        r = subprocess.run(cmdline, shell=True, capture_output=True, text=True,
                           timeout=timeout, cwd=cwd or ROOT)
        return r.returncode, r.stdout, r.stderr

    sh = _shell()
    wd = simpath(cwd or ROOT)
    # `{ ...; } 2>&1` so stderr is captured for every command in a compound
    # line and not just the last one, and $? is saved before anything else can
    # overwrite it.  The sentinel is not given a line of its own; it is located
    # anywhere in the line instead, so a command whose output has no trailing
    # newline still comes back byte-for-byte as subprocess.run returned it.
    sh.proc.stdin.write(f"cd {wd} && {{ {cmdline} ; }} 2>&1; __rc=$?; "
                        f"echo \"{_SENTINEL} $__rc\"\n")
    sh.proc.stdin.flush()

    # The timeout is enforced from here rather than by wrapping the command in
    # WSL's `timeout`, because a wrapper only works for real executables -
    # `timeout 1800 exit 7` dies with "command not found" - and _sh has always
    # accepted an arbitrary shell command line.
    out = []
    deadline = time.monotonic() + timeout
    while True:
        try:
            line = sh.q.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            _kill_shell()
            raise subprocess.TimeoutExpired(cmdline, timeout)
        if line is None:
            _kill_shell()
            raise RuntimeError("coherex: persistent WSL shell died")
        idx = line.find(_SENTINEL)
        if idx >= 0:
            out.append(line[:idx])       # tail of a newline-less last line
            return int(line[idx:].split()[1]), "".join(out), ""
        out.append(line)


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
