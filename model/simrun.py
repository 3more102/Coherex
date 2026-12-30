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


def _load_sources():
    """Read sim/sources.txt: the one file list shared with run_icarus.sh and
    modelsim.do, so a source added here cannot silently miss the other two
    flows."""
    rtl, tb = [], []
    with open(os.path.join(ROOT, "sim", "sources.txt")) as fh:
        for ln in fh:
            ln = ln.split("#", 1)[0].split()
            if not ln:
                continue
            kind, path = ln
            (rtl if kind == "RTL" else tb).append(path)
    return rtl, tb


RTL, TB = _load_sources()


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


# The WSL host is driven through a pool of long-lived shells rather than a
# fresh `wsl.exe` per command.  Spawning wsl.exe costs ~125 ms while the
# simulation it wraps costs ~60 ms, and at regression scale - 172 runs per
# mutant, twelve mutants - that overhead is paid thousands of times.  Holding
# the shells open also collapses the run-to-run spread (18.3 s -> 1.3 s on the
# same 172-run workload), which is what makes a timing here worth quoting.
#
# A pool rather than one shell per thread: regress() builds a fresh
# ThreadPoolExecutor on every call and mutate.py calls it twelve times, so
# thread-local shells would strand eight of them per call and finish a campaign
# with ~100 live bash processes.  Nothing is kept between commands - each one
# cd's for itself - so any caller can borrow any shell.
_SENTINEL = "__COHEREX_RC__"
_pool = queue.LifoQueue()                # idle shells, reused across campaigns
_live = []
_live_lock = threading.Lock()


def _drain(stdout, q):
    """Pump a shell's stdout into a queue, so reads can have a deadline."""
    for line in stdout:
        q.put(line)
    q.put(None)                          # shell exited


class _Shell:
    """A persistent bash on the simulator host, plus its reader thread.

    Login (`-l`) so PATH is what `bash -lc` used to give us; the profile cost
    is now paid once per shell instead of once per simulation.
    """

    def __init__(self):
        self.proc = subprocess.Popen(
            ["wsl.exe", "-e", "bash", "-l"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1)
        self.q = queue.Queue()
        threading.Thread(target=_drain, args=(self.proc.stdout, self.q),
                         daemon=True).start()


def _acquire():
    """Borrow an idle shell, opening one only if none is free."""
    while True:
        try:
            sh = _pool.get_nowait()
        except queue.Empty:
            sh = _Shell()
            with _live_lock:
                _live.append(sh.proc)
            return sh
        if sh.proc.poll() is None:
            return sh                    # else: died while idle, take another


def _discard(sh):
    """Retire a shell instead of returning it to the pool.

    KNOWN GAP: this kills the Windows-side wsl.exe front-end, not whatever it
    was running inside WSL (e.g. a still-running vvp on a timed-out sim). The
    WSL-side child is orphaned rather than reaped. In practice these shells
    are only discarded on a timeout or a dead pipe, both rare, so the leak is
    a handful of stray processes per unlucky run, not a resource problem
    under normal use - not fixed here because reaping it correctly needs the
    WSL-side PID, which this pool does not currently track.
    """
    try:
        sh.proc.kill()
    except Exception:
        pass


@atexit.register
def _close_shells():
    with _live_lock:
        for proc in _live:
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

    wd = simpath(cwd or ROOT)
    # `{ ...; } 2>&1` so stderr is captured for every command in a compound
    # line and not just the last one, and $? is saved before anything else can
    # overwrite it.  The sentinel is not given a line of its own; it is located
    # anywhere in the line instead, so a command whose output has no trailing
    # newline still comes back byte-for-byte as subprocess.run returned it.
    payload = (f"cd {wd} && {{ {cmdline} ; }} 2>&1; __rc=$?; "
               f"echo \"{_SENTINEL} $__rc\"\n")
    deadline = time.monotonic() + timeout

    # Two attempts, because a pooled shell can be dead before it is handed out
    # - `wsl --shutdown` or a WSL idle timeout takes every one of them down at
    # once, and Popen.poll() lags a kill besides.  The retry is confined to
    # shells that died without producing a byte, so no command can run twice.
    for attempt in (0, 1):
        sh = _acquire()
        try:
            sh.proc.stdin.write(payload)
            sh.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            _discard(sh)
            if attempt == 0:
                continue
            raise RuntimeError("coherex: persistent WSL shell died")

        # The timeout is enforced from here rather than by wrapping the command
        # in WSL's `timeout`, because a wrapper only works for real executables
        # - `timeout 1800 exit 7` dies with "command not found" - and _sh has
        # always accepted an arbitrary shell command line.
        out = []
        while True:
            try:
                line = sh.q.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                # Its output would arrive interleaved with the next command's,
                # so the shell is retired rather than returned to the pool.
                _discard(sh)
                raise subprocess.TimeoutExpired(cmdline, timeout)
            if line is None:
                _discard(sh)
                break                    # died: retry below if nothing ran
            idx = line.find(_SENTINEL)
            if idx >= 0:
                out.append(line[:idx])   # tail of a newline-less last line
                _pool.put(sh)
                return int(line[idx:].split()[1]), "".join(out), ""
            out.append(line)

        if attempt == 0 and not out:
            continue
        raise RuntimeError("coherex: persistent WSL shell died")


# ---------------------------------------------------------------------------
# Build / run
# ---------------------------------------------------------------------------
def build(defines=(), name="coherex", quiet=True):
    """Compile the cluster + TB.  Returns the image path, or None on failure.

    KNOWN GAP: `name` defaults to the same string ("coherex") for every
    caller that doesn't override it, and nothing here locks or namespaces the
    resulting sim/build/<name>.vvp. mutate.py always passes a per-mutant name
    (mut_<bug>), so it is safe; a manual run_litmus.py or simrun.py
    invocation left at the default is not, if run concurrently with another
    one - the two builds can interleave writes to the same file. Not fixed
    here because it only matters for a manual/concurrent usage pattern the
    project's own tooling never does.
    """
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
           "ops": None, "errlines": [], "summary_issues": []}
    summary_tags = {"ERRORS", "STATUS", "CYCLES", "TXNS", "CHECKS", "OPS"}
    seen_summary = set()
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
        parts = ln.split()
        if not parts:
            continue
        tag = parts[0]
        if tag in summary_tags:
            if tag in seen_summary:
                res["summary_issues"].append(f"duplicate {tag} line")
                continue
            seen_summary.add(tag)
            try:
                if tag == "STATUS":
                    if len(parts) != 2 or parts[1] not in ("PASS", "FAIL"):
                        raise ValueError()
                    value = parts[1]
                elif tag == "OPS":
                    if len(parts) != 5:
                        raise ValueError()
                    value = [int(x) for x in parts[1:]]
                    if any(v < 0 for v in value):
                        raise ValueError()
                else:
                    if len(parts) != 2:
                        raise ValueError()
                    value = int(parts[1])
                    if value < 0:
                        raise ValueError()
                res[tag.lower()] = value
            except ValueError:
                res["summary_issues"].append(f"malformed {tag} line")
        elif tag == "ERROR":
            res["errlines"].append(ln)
    for tag in sorted(summary_tags - seen_summary):
        res["summary_issues"].append(f"missing {tag} line")
    return res


if __name__ == "__main__":
    print(f"backend      : {backend()}")
    print(f"root         : {ROOT}")
    print(f"root (sim)   : {simpath(ROOT)}")
    img, log = build(quiet=False)
    print(f"build        : {'OK ' + str(img) if img else 'FAILED'}")
    if log.strip():
        print(log)
