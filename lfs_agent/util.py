import hashlib
import re
import subprocess
import sys
import time

OID_RE = re.compile(r"[0-9a-f]{64}")


class AgentError(Exception):
    pass


log_file = None  # set once the repository is known


def log(message):
    # stdout belongs to the git-lfs protocol. git-lfs shows our stderr only when tracing,
    # so warnings are also kept in a file.
    message = " ".join(str(message).split())
    print(f"lfs-storage-agent: {message}", file=sys.stderr, flush=True)
    if log_file:
        try:
            with open(log_file, "a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
        except OSError:
            pass  # logging must never break a transfer


def check_oid(oid):
    if not isinstance(oid, str) or not OID_RE.fullmatch(oid):
        raise AgentError(f"invalid object id: {oid!r}")
    return oid


def object_key(oid):
    check_oid(oid)
    return f"{oid[:2]}/{oid[2:4]}/{oid}"


def sha256_file(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def run(args, **kwargs):
    """Run a command without a shell; its output is captured, never sent to stdout."""
    kwargs.setdefault("stdout", subprocess.PIPE)
    if "input" not in kwargs:  # children must not read the protocol on our stdin
        kwargs.setdefault("stdin", subprocess.DEVNULL)
    try:
        return subprocess.run(args, stderr=subprocess.PIPE, **kwargs)
    except FileNotFoundError:
        raise AgentError(f"command not found: {args[0]}") from None


def failure(args, result):
    detail = result.stderr.decode(errors="replace").strip()[-500:]
    return AgentError(f"{args[0]} failed (exit {result.returncode}): {detail}")


def git_config(key, default=None):
    result = run(["git", "config", "--get", key])
    value = result.stdout.decode().strip()
    return value if result.returncode == 0 and value else default
