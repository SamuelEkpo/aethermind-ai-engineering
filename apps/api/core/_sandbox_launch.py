"""Sandbox launcher trampoline — runs ONE command inside the build sandbox.

This script is executed by :mod:`apps.api.core.sandbox` as a short-lived
child of the API process. It exists so the privilege/namespace setup
(which needs ``fork`` choreography) never happens inside the API process
itself: this trampoline forks the payload, confines it, waits for it,
and exits with the payload's exit code.

Modes:

- ``userns`` — the payload runs in fresh user/mount/PID/IPC/UTS
  namespaces. The trampoline (which stays in the host namespace and
  keeps the API's privileges) writes the child's ``uid_map``/``gid_map``
  so the payload can drop to a dedicated unprivileged uid that is also
  mapped inside the namespace. ``/proc`` inside is a fresh, empty tmpfs:
  no host process — in particular not the API process — is visible, so
  ``/proc/<api-pid>/environ`` simply does not exist in there. (A real
  procfs cannot be mounted in a user namespace on Docker-style hosts
  whose ``/proc`` has locked masked paths, so an empty tmpfs is the
  portable choice; builds do not need ``/proc``.)
- ``setuid`` — no namespaces (used when user namespaces are
  unavailable, e.g. a host kernel with ``unprivileged_userns_clone=0``),
  but the payload still drops to the dedicated uid and gets the same
  rlimits. Host ``/proc`` stays visible, but the API process's
  ``environ`` file is owner-only (0600) and the payload runs as a
  different uid, so it cannot be read.
- ``plain`` — same-uid fallback for non-root development machines:
  rlimits and the environment whitelist still apply, but there is no
  uid separation. The provider reports this honestly in its isolation
  string; it is never selected on a root-run deployment.

In every mode the payload gets: rlimits (CPU seconds, address space,
process count, file size, open files, no core dumps), a fresh process
group is NOT created (the payload shares the trampoline's group so the
caller can kill the whole tree with one ``killpg``), and
``PR_SET_PDEATHSIG`` so the confined tree dies with the trampoline.

Usage:
    python3 _sandbox_launch.py --mode MODE --uid UID --cwd DIR \
        --cpu SECONDS --nproc N --fsize BYTES --as BYTES -- argv...

The environment is inherited as-is; the caller passes the whitelisted
build environment. Exit code: the payload's exit code, or 128+signal.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import resource
import signal
import sys

_LIBC = ctypes.CDLL("libc.so.6", use_errno=True)

_CLONE_NEWUSER = 0x10000000
_CLONE_NEWNS = 0x00020000
_CLONE_NEWPID = 0x20000000
_CLONE_NEWIPC = 0x08000000
_CLONE_NEWUTS = 0x04000000
_MS_REC = 16384
_MS_PRIVATE = 1 << 18
_PR_SET_PDEATHSIG = 1


def _unshare(flags: int) -> None:
    if _LIBC.unshare(flags) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _mount(source: str, target: str, fstype: str, flags: int, data: str) -> None:
    if (
        _LIBC.mount(
            source.encode() or None,
            target.encode(),
            fstype.encode() or None,
            flags,
            data.encode(),
        )
        != 0
    ):
        err = ctypes.get_errno()
        raise OSError(err, f"mount {source!r} on {target!r}: {os.strerror(err)}")


def _apply_limits(args: argparse.Namespace) -> None:
    """Rlimits for the payload. Applied after any privilege drop setup
    that needs resources, immediately before exec."""
    if args.cpu > 0:
        resource.setrlimit(resource.RLIMIT_CPU, (args.cpu, args.cpu + 5))
    if args.as_bytes > 0:
        resource.setrlimit(resource.RLIMIT_AS, (args.as_bytes, args.as_bytes))
    if args.nproc > 0:
        resource.setrlimit(resource.RLIMIT_NPROC, (args.nproc, args.nproc))
    if args.fsize > 0:
        resource.setrlimit(resource.RLIMIT_FSIZE, (args.fsize, args.fsize))
    resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _write_all(path: str, content: str) -> None:
    """Write ``content`` to ``path`` in one checked, unbuffered pass."""
    fd = os.open(path, os.O_WRONLY)
    try:
        data = content.encode("ascii")
        while data:
            written = os.write(fd, data)
            data = data[written:]
    finally:
        os.close(fd)


def _exit_code(status: int) -> int:
    code = os.waitstatus_to_exitcode(status)
    return code if code >= 0 else 128 + (-code)


def _payload_exec(args: argparse.Namespace) -> None:
    """Final step inside the confined child: limits, drop, chdir, exec."""
    _apply_limits(args)
    if args.mode in ("userns", "setuid"):
        os.setgid(args.uid)
        os.setuid(args.uid)
    os.chdir(args.cwd)
    os.execvpe(args.argv[0], args.argv, os.environ)


def _run_userns(args: argparse.Namespace) -> int:
    """Fork a namespace-init child, write its id maps, reap the payload."""
    ns_ready_r, ns_ready_w = os.pipe()
    maps_done_r, maps_done_w = os.pipe()
    init_pid = os.fork()
    if init_pid == 0:
        # --- namespace init process (will become PID 1 of the new ns) ---
        try:
            os.close(ns_ready_r)
            os.close(maps_done_w)
            _LIBC.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
            _unshare(_CLONE_NEWUSER | _CLONE_NEWNS | _CLONE_NEWPID | _CLONE_NEWIPC | _CLONE_NEWUTS)
            os.write(ns_ready_w, b"1")
            os.close(ns_ready_w)
            os.read(maps_done_r, 1)  # wait until the trampoline wrote our maps
            os.close(maps_done_r)
            _mount("", "/", "", _MS_REC | _MS_PRIVATE, "")
            _mount("tmpfs", "/proc", "tmpfs", 0, "mode=0555,size=16m")
            payload_pid = os.fork()
            if payload_pid == 0:
                _payload_exec(args)
            _, status, _ = os.wait4(payload_pid, 0)
            os._exit(_exit_code(status))
        except BaseException:  # noqa: BLE001 — init must never linger
            os._exit(126)
    # --- trampoline: write the init child's id maps, then reap it ---
    # Raw os.write on purpose: buffered text IO reports map-write
    # errors only at close time (where they are easily swallowed), and
    # a silently unwritten uid_map would leave the payload unable to
    # drop privileges. Every write here is checked immediately.
    os.close(ns_ready_w)
    os.close(maps_done_r)
    os.read(ns_ready_r, 1)
    os.close(ns_ready_r)
    _write_all(f"/proc/{init_pid}/setgroups", "deny")
    _write_all(f"/proc/{init_pid}/uid_map", f"0 0 1\n{args.uid} {args.uid} 1\n")
    _write_all(f"/proc/{init_pid}/gid_map", f"0 0 1\n{args.uid} {args.uid} 1\n")
    os.write(maps_done_w, b"1")
    os.close(maps_done_w)
    _, status, _ = os.wait4(init_pid, 0)
    return _exit_code(status)


def _run_direct(args: argparse.Namespace) -> int:
    """setuid / plain modes: one fork, confine in the child, exec."""
    pid = os.fork()
    if pid == 0:
        try:
            _LIBC.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
            _payload_exec(args)
        except BaseException:  # noqa: BLE001
            os._exit(126)
    _, status, _ = os.wait4(pid, 0)
    return _exit_code(status)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="_sandbox_launch")
    parser.add_argument("--mode", choices=("userns", "setuid", "plain"), required=True)
    parser.add_argument("--uid", type=int, default=65534)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--cpu", type=int, default=0)
    parser.add_argument("--nproc", type=int, default=0)
    parser.add_argument("--fsize", type=int, default=0)
    parser.add_argument("--as-bytes", type=int, default=0)
    parser.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.argv and args.argv[0] == "--":
        args.argv = args.argv[1:]
    if not args.argv:
        parser.error("no command given after --")
    if args.mode == "userns":
        return _run_userns(args)
    return _run_direct(args)


if __name__ == "__main__":
    sys.exit(main())
