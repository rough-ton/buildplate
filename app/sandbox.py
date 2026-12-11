"""The design agent's sandbox (issue #48).

Buildplate runs as one unprivileged container, and Docker's default seccomp profile
blocks the namespaces that bubblewrap or nsjail need. Instead, every command the agent
runs goes through this launcher, which uses Linux Landlock (no privileges needed) and
resource limits, then executes the command:

- Files: read-only access to the system (/usr, /etc, /opt, /app, OpenSCAD libraries),
  read-write access to the design's own workspace and nothing else. The rest of /data
  (settings, keys, the database, other designs, sign-ins) can't be opened at all.
- Network (Landlock ABI 4, Linux 6.7+): TCP connections only to the listed ports; for
  shell commands that is just Buildplate's egress proxy (egress.py), which applies the
  run's network policy and never reaches private addresses.
- Processes: Landlock already stops a sandboxed process from ptrace-ing or reading the
  memory or environment of processes outside the sandbox. With ABI 6 (Linux 6.12+) it
  also can't signal them or use their abstract Unix sockets.
- Limits: CPU time, memory (address space), file size, no core dumps; the caller adds a
  wall-clock timeout and kills the whole process group.

Shell tools need ABI 4 or newer, so the network rules are enforced by the kernel. On
older kernels, or when the container blocks Landlock, the agent gets no shell (web
fetches still work, through Buildplate's own tool).

This file runs as a script (`python -I sandbox.py --rw DIR ... -- CMD ...`), so the
launcher part imports nothing from the app.
"""

from __future__ import annotations

import ctypes
import errno
import os
import resource
import sys

MIN_ABI = 4

# syscalls: the same numbers on every architecture (unified syscall table)
SYS_CREATE_RULESET, SYS_ADD_RULE, SYS_RESTRICT_SELF = 444, 445, 446
CREATE_RULESET_VERSION = 1
RULE_PATH_BENEATH, RULE_NET_PORT = 1, 2
PR_SET_NO_NEW_PRIVS = 38

FS_EXECUTE = 1 << 0
FS_WRITE_FILE = 1 << 1
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
FS_REFER = 1 << 13  # ABI 2
FS_TRUNCATE = 1 << 14  # ABI 3
FS_IOCTL_DEV = 1 << 15  # ABI 5
FS_FILE_RIGHTS = FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | FS_TRUNCATE | FS_IOCTL_DEV
FS_RO = FS_EXECUTE | FS_READ_FILE | FS_READ_DIR
NET_BIND_TCP, NET_CONNECT_TCP = 1 << 0, 1 << 1  # ABI 4
SCOPE_ABSTRACT_UNIX, SCOPE_SIGNAL = 1 << 0, 1 << 1  # ABI 6

DEVICES = ("/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom")


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64), ("handled_access_net", ctypes.c_uint64), ("scoped", ctypes.c_uint64)]


class _PathBeneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class _NetPort(ctypes.Structure):
    _fields_ = [("allowed_access", ctypes.c_uint64), ("port", ctypes.c_uint64)]


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def abi() -> tuple[int, str]:
    """The kernel's Landlock ABI version (0 when unavailable) and, if 0, why."""
    if not sys.platform.startswith("linux"):
        return 0, "The sandbox needs Linux."
    libc = _libc()
    libc.syscall.restype = ctypes.c_long
    v = libc.syscall(ctypes.c_long(SYS_CREATE_RULESET), None, ctypes.c_size_t(0), ctypes.c_uint32(CREATE_RULESET_VERSION))
    if v >= 0:
        return int(v), ""
    e = ctypes.get_errno()
    if e == errno.EOPNOTSUPP:
        return 0, "Landlock is turned off in this kernel (add landlock to the lsm= boot option)."
    if e == errno.ENOSYS:
        return 0, "This kernel has no Landlock support (it needs Linux 6.7 or newer)."
    if e == errno.EPERM:
        return 0, "The container's seccomp profile blocks Landlock. Update Docker (23 or newer allows it)."
    return 0, f"Landlock is unavailable ({os.strerror(e)})."


def status() -> dict:
    """What Settings shows about the sandbox."""
    v, reason = abi()
    ok = v >= MIN_ABI
    if v and not ok:
        reason = f"This kernel's Landlock (version {v}) can't restrict network connections; the shell needs Linux 6.7 or newer."
    return {"available": ok, "abi": v, "reason": "" if ok else reason, "signals_scoped": v >= 6}


# ---- the launcher ------------------------------------------------------------------------
def _fail(msg: str, code: int = 125) -> None:
    sys.stderr.write(f"buildplate sandbox: {msg}\n")
    sys.stderr.flush()
    os._exit(code)


def _check(libc, ret: int, what: str) -> int:
    if ret < 0:
        _fail(f"{what} failed: {os.strerror(ctypes.get_errno())}")
    return ret


def restrict(rw: list[str], ro: list[str], ports: list[int] | None, min_abi: int = MIN_ABI) -> int:
    """Apply Landlock to this process (inherited by everything it starts). ports None
    leaves the network alone; a list allows TCP connections to only those ports."""
    v, reason = abi()
    if v < min_abi:
        _fail(reason or f"Landlock version {v} is too old (need {min_abi}).")
    libc = _libc()
    libc.syscall.restype = ctypes.c_long
    libc.prctl.restype = ctypes.c_int
    _check(libc, libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "prctl(NO_NEW_PRIVS)")

    handled = (1 << 13) - 1  # ABI 1: execute .. make_sym
    if v >= 2:
        handled |= FS_REFER
    if v >= 3:
        handled |= FS_TRUNCATE
    if v >= 5:
        handled |= FS_IOCTL_DEV
    attr = _RulesetAttr(handled_access_fs=handled)
    size = 8
    if v >= 4 and ports is not None:
        attr.handled_access_net = NET_BIND_TCP | NET_CONNECT_TCP
        size = 16
    if v >= 6:
        attr.scoped = SCOPE_ABSTRACT_UNIX | SCOPE_SIGNAL
        size = 24
    fd = _check(libc, libc.syscall(ctypes.c_long(SYS_CREATE_RULESET), ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0)),
                "landlock_create_ruleset")

    def allow(path: str, access: int) -> None:
        try:
            pfd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        except OSError:
            return  # a path this system doesn't have
        try:
            if not os.path.isdir(path):
                access &= FS_FILE_RIGHTS
            rule = _PathBeneath(allowed_access=access & handled, parent_fd=pfd)
            _check(libc, libc.syscall(ctypes.c_long(SYS_ADD_RULE), ctypes.c_int(fd), ctypes.c_int(RULE_PATH_BENEATH),
                                      ctypes.byref(rule), ctypes.c_uint32(0)), f"landlock_add_rule({path})")
        finally:
            os.close(pfd)

    for p in ro:
        allow(p, FS_RO)
    for p in rw:
        allow(p, handled)
    if attr.handled_access_net:
        for port in ports or []:
            rule = _NetPort(allowed_access=NET_CONNECT_TCP, port=int(port))
            _check(libc, libc.syscall(ctypes.c_long(SYS_ADD_RULE), ctypes.c_int(fd), ctypes.c_int(RULE_NET_PORT),
                                      ctypes.byref(rule), ctypes.c_uint32(0)), f"landlock_add_rule(port {port})")
    _check(libc, libc.syscall(ctypes.c_long(SYS_RESTRICT_SELF), ctypes.c_int(fd), ctypes.c_uint32(0)), "landlock_restrict_self")
    os.close(fd)
    return v


def limits(cpu: int, mem_mb: int, fsize_mb: int) -> None:
    def set_(res: int, value: int, hard: int | None = None) -> None:
        try:
            resource.setrlimit(res, (value, value if hard is None else hard))
        except (ValueError, OSError):
            pass

    if cpu:
        set_(resource.RLIMIT_CPU, cpu, cpu + 5)
    if mem_mb:
        set_(resource.RLIMIT_AS, mem_mb * 1024 * 1024)
    if fsize_mb:
        set_(resource.RLIMIT_FSIZE, fsize_mb * 1024 * 1024)
    set_(resource.RLIMIT_CORE, 0)


def main(argv: list[str]) -> None:
    """sandbox.py [--rw DIR]... [--ro DIR]... [--port N]... [--no-net-rules] [--cpu S]
    [--mem MB] [--fsize MB] [--min-abi N] -- COMMAND [ARG]..."""
    if "--" not in argv:
        _fail("usage: sandbox.py [options] -- command", 2)
    split = argv.index("--")
    opts, cmd = argv[:split], argv[split + 1:]
    if not cmd:
        _fail("no command", 2)
    rw, ro, ports = [], [], []
    net = True
    cpu = mem = fsize = 0
    min_abi = MIN_ABI
    i = 0
    while i < len(opts):
        o = opts[i]
        if o == "--no-net-rules":
            net = False
            i += 1
            continue
        if i + 1 >= len(opts):
            _fail(f"{o} needs a value", 2)
        val = opts[i + 1]
        if o == "--rw":
            rw.append(val)
        elif o == "--ro":
            ro.append(val)
        elif o == "--port":
            ports.append(int(val))
        elif o == "--cpu":
            cpu = int(val)
        elif o == "--mem":
            mem = int(val)
        elif o == "--fsize":
            fsize = int(val)
        elif o == "--min-abi":
            min_abi = int(val)
        else:
            _fail(f"unknown option {o}", 2)
        i += 2
    limits(cpu, mem, fsize)
    restrict(rw, ro, ports if net else None, min_abi)
    # one argument is a shell command line (that is how Claude Code's shell prefix passes it)
    if len(cmd) == 1:
        cmd = ["/bin/bash", "-c", cmd[0]]
    try:
        os.execvp(cmd[0], cmd)
    except OSError as exc:
        _fail(f"couldn't run {cmd[0]}: {exc.strerror}", 127)


if __name__ == "__main__":
    main(sys.argv[1:])
