"""The git-lfs custom transfer protocol: one JSON message per line on stdin and stdout."""
import json
import os
import shutil
import sys
import tempfile

from . import storage, util
from .github import GitHubLFS
from .util import AgentError, check_oid, git_config, log, run, sha256_file


class Config:
    """Settings come from `git config lfsagent.<name>`."""

    def get(self, name, default=None):
        return git_config(f"lfsagent.{name}", default)

    def require(self, name):
        value = self.get(name)
        if value is None:
            raise AgentError(f"missing setting: git config lfsagent.{name}")
        return value

    def flag(self, name):
        """A boolean setting, false when unset. Git decides what counts as true."""
        result = run(["git", "config", "--type=bool", "--get", f"lfsagent.{name}"])
        if result.returncode == 1:  # not set
            return False
        if result.returncode != 0:
            raise AgentError(f"git config lfsagent.{name} must be true or false")
        return result.stdout.strip() == b"true"


def verify(path, oid, where):
    if sha256_file(path) != oid:
        raise AgentError(f"checksum mismatch for object from {where}")


def lfs_dir():
    result = run(["git", "rev-parse", "--absolute-git-dir"])
    if result.returncode != 0:
        return None
    return os.path.join(result.stdout.decode().strip(), "lfs")


def start_log():
    directory = lfs_dir()
    if directory:
        os.makedirs(directory, exist_ok=True)
        util.log_file = os.path.join(directory, "cache-agent.log")


def temp_dir():
    # Inside the git directory, so git-lfs can move downloads without copying.
    directory = lfs_dir()
    if not directory:
        return tempfile.mkdtemp(prefix="lfs-agent-")
    parent = os.path.join(directory, "tmp")
    os.makedirs(parent, exist_ok=True)
    return tempfile.mkdtemp(prefix="agent-", dir=parent)


def download(store, upstream, oid, size, workdir):
    path = os.path.join(workdir, oid)
    try:
        # A read-only cache is simply asked: it fetches what it lacks by itself.
        if store.read_only or store.exists(oid):
            store.get(oid, path)
            verify(path, oid, "storage")
            return path
    except (AgentError, OSError, ValueError) as error:
        log(f"storage read failed, using GitHub: {error}")
    upstream.download(oid, size, path)
    verify(path, oid, "GitHub")
    if store.read_only:
        return path
    try:
        store.put(oid, path)
    except (AgentError, OSError) as error:
        log(f"could not cache {oid[:12]} in storage: {error}")
    return path


def upload(store, upstream, mode, oid, size, path, cache_optional=False):
    verify(path, oid, "the local repository")
    if mode == "both":
        upstream.upload(oid, size, path)
    if store.read_only:
        return
    try:
        if not store.exists(oid):
            store.put(oid, path)
    except (AgentError, OSError, ValueError) as error:
        # In "storage" mode the cache holds the only copy, so it is never optional there.
        if not (cache_optional and mode == "both"):
            raise
        log(f"could not cache {oid[:12]} in storage: {error}")


def serve(lines, output):
    def send(message):
        output.write(json.dumps(message) + "\n")
        output.flush()

    store = upstream = mode = workdir = None
    cache_optional = False
    for line in lines:
        message = json.loads(line)
        event = message.get("event")
        if event == "init":
            try:
                start_log()
                config = Config()
                store = storage.create(config)
                mode = config.get("uploadMode", "both")
                if mode not in ("both", "storage"):
                    raise AgentError("lfsagent.uploadMode must be 'both' or 'storage'")
                if mode == "storage" and store.read_only:
                    raise AgentError("lfsagent.uploadMode = storage needs a cache that "
                                     "can be written to")
                cache_optional = config.flag("cacheOptional")
                upstream = GitHubLFS(message.get("remote") or "origin")
                workdir = temp_dir()
                send({})
            except (AgentError, OSError) as error:
                log(f"setup failed: {error}")
                send({"error": {"code": 1, "message": str(error)}})
        elif event in ("upload", "download"):
            oid = message.get("oid")
            reply = {"event": "complete", "oid": oid}
            try:
                check_oid(oid)
                size = message["size"]
                if event == "download":
                    reply["path"] = download(store, upstream, oid, size, workdir)
                else:
                    upload(store, upstream, mode, oid, size, message["path"], cache_optional)
                send({"event": "progress", "oid": oid, "bytesSoFar": size, "bytesSinceLast": size})
            except Exception as error:  # one bad object must not kill the whole transfer
                log(f"{event} of {str(oid)[:12]} failed: {error}")
                reply["error"] = {"code": 2, "message": str(error)}
            send(reply)
        elif event == "terminate":
            break
    if workdir:
        shutil.rmtree(workdir, ignore_errors=True)  # git-lfs has moved the downloads out


def main():
    serve(sys.stdin, sys.stdout)
