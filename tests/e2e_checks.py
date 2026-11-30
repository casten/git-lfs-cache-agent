"""The end-to-end checks beyond pushing and pulling: large files, bad credentials, and so on.

Most use a throwaway local Git remote. The ones that need GitHub write only test branches
and the LFS objects they push; see the notes in e2e.py.
"""
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import e2e_common
from e2e_common import (ADAPTER, EXPIRY_NAME, IDENTITY, KEYS, NAMESPACE, NOWHERE, Failed, attempt,
                        check, configure, have_keys, in_directory, on_github_com, redact, remote_ref, sh, silo,
                        test_branch)
from lfs_agent import agent, github, storage, util
from lfs_agent.agent import Config

# A file already on the default branch of the test repository. It is only read. For another
# repository, name its file and SHA-256 in the environment.
FIXTURE = os.environ.get("LFS_E2E_FIXTURE", "The Epic of Gilgamesh.pdf")
FIXTURE_OID = os.environ.get("LFS_E2E_FIXTURE_OID",
                             "3f5567476f41919da91f9f0011bbd3c7d93ab19bd3119117e22c2227c3f9b176")
NO_FILE = "/nonexistent-lfs-e2e"
REVOKED_VARIABLE = "LFS_REVOKED_GITHUB_TOKEN"


def digest(path):
    if not os.path.isfile(path):
        return None
    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            sha.update(block)
    return sha.hexdigest()


def commit_file(record, repo, name, size):
    """Commit a new random LFS file and note it for cleanup. Returns its oid."""
    path = os.path.join(repo, name)
    with open(path, "wb") as handle:
        for _ in range(size // (1 << 20)):
            handle.write(os.urandom(1 << 20))
        handle.write(os.urandom(size % (1 << 20)))
    oid = digest(path)
    record["oids"].append(oid)
    record["cache_left"] = True
    sh("git", "lfs", "track", name, cwd=repo)
    sh("git", "add", ".gitattributes", name, cwd=repo)
    sh("git", *IDENTITY, "commit", "-q", "-m", name, cwd=repo)
    return oid


def setup(repo, record, own_login=False):
    sh("git", "lfs", "install", "--local", cwd=repo)
    configure(repo, record)
    if own_login and record["backend"] in KEYS:  # the login comes from the environment
        sh("git", "config", "lfsagent.s3.profile", "", cwd=repo)


def local_repo(record, directory):
    """A clone of an empty local remote that sends LFS files to the cache only."""
    sh("git", "init", "-q", "--bare", directory + ".git")
    sh("git", "clone", "-q", directory + ".git", directory)
    setup(directory, record)
    sh("git", "config", "lfsagent.uploadMode", "storage", cwd=directory)
    sh("git", "config", "lfsagent.upstreamUrl", NOWHERE, cwd=directory)
    return directory


def push(repo, env=None):
    return attempt("git", "push", "-q", "origin", "HEAD", cwd=repo, env={"GIT_TRACE": "1", **(env or {})})


def forget(repo, name):
    """Drop the local copies so that the next pull has to fetch."""
    shutil.rmtree(os.path.join(repo, ".git", "lfs", "objects"), ignore_errors=True)
    os.remove(os.path.join(repo, name))


def pull(repo, name=None, env=None):
    include = [f"--include={name}"] if name else []
    return attempt("git", "lfs", "pull", *include, cwd=repo, env={"GIT_TRACE": "1", **(env or {})})


def remote_head(repo):
    return attempt("git", "rev-parse", "HEAD", cwd=repo + ".git").stdout.strip()


def agent_log(repo):
    path = os.path.join(repo, ".git", "lfs", "cache-agent.log")
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def large(record, work, size):
    repo = local_repo(record, os.path.join(work, "repo"))
    oid = commit_file(record, repo, "large.bin", size)
    start = time.monotonic()
    result = push(repo)
    check(record, result.returncode == 0 and ADAPTER in result.stderr + result.stdout,
          f"pushed {size >> 20} MB to the cache through the agent")
    record["notes"].append(f"push took {time.monotonic() - start:.0f} s")
    forget(repo, "large.bin")
    start = time.monotonic()
    result = pull(repo)
    check(record, result.returncode == 0 and digest(os.path.join(repo, "large.bin")) == oid,
          f"pulled {size >> 20} MB from the cache, checksum matches")
    record["notes"].append(f"pull took {time.monotonic() - start:.0f} s")


def refused(record, work, bad):
    """With credentials the cache refuses: GitHub still serves; the cache alone does not."""
    clone = os.path.join(work, "github-clone")
    sh("git", "clone", "-q", record["repo"], clone, env={"GIT_LFS_SKIP_SMUDGE": "1"})
    setup(clone, record, own_login=True)
    pull(clone, FIXTURE, env=bad)
    check(record, digest(os.path.join(clone, FIXTURE)) == FIXTURE_OID,
          "download still works, from GitHub")
    log = agent_log(clone)
    check(record, bool(log), "a warning is written to the agent log")
    record["notes"].append("agent log: " + redact(log.splitlines()[0])[:400])


def refused_cache_only(record, repo, name, oid, bad):
    forget(repo, name)
    result = pull(repo, env=bad)
    check(record, digest(os.path.join(repo, name)) != oid and "error" in
          (result.stdout + result.stderr).lower(), "cache-only download fails")
    before = remote_head(repo)
    commit_file(record, repo, "refused.bin", 2000)
    result = push(repo, env=bad)
    check(record, result.returncode != 0 and remote_head(repo) == before,
          "cache-only push fails and the remote is not updated")


def seeded_repo(record, work):
    """A cache-only repository holding one pushed and verified file."""
    repo = local_repo(record, os.path.join(work, "repo"))
    return repo, commit_file(record, repo, "seed.bin", 2000)


def invalid(record, work):
    repo, oid = seeded_repo(record, work)
    check(record, push(repo).returncode == 0, "with good credentials the push works")
    bad = broken_cache(record, repo, work)
    refused(record, work, bad)
    refused_cache_only(record, repo, "seed.bin", oid, bad)


def cache_location(record, repo, name):
    """A setting that points this clone at a cache location of its own, called name."""
    if record["backend"] == "artifactory":
        configured = sh("git", "config", "lfsagent.artifactory.repo", cwd=repo).strip()
        return "lfsagent.artifactory.repo", f"{configured}/{name}"
    if record["backend"] == "k8s":
        return "lfsagent.k8s.path", f"/data/{name}"
    return "lfsagent.s3.prefix", name


def broken_cache(record, repo, work):
    """An environment in which this repository cannot use its cache."""
    backend = record["backend"]
    if backend == "artifactory":
        bad = {"JFROG_CLI_HOME_DIR": os.path.join(work, "empty-jf")}  # no server configured
    elif backend == "k8s":
        bad = {"KUBECONFIG": os.devnull}  # no cluster or login
    else:
        bad = {"AWS_ACCESS_KEY_ID": "AKIAINVALIDINVALID00", "AWS_SECRET_ACCESS_KEY": "invalid",
               "AWS_SESSION_TOKEN": "", "AWS_CONFIG_FILE": NO_FILE,
               "AWS_SHARED_CREDENTIALS_FILE": NO_FILE}
        sh("git", "config", "lfsagent.s3.profile", "", cwd=repo)
    return bad


# --- optional cache and http.extraHeader -----------------------------------------------------

def github_clone(record, directory):
    sh("git", "clone", "-q", record["repo"], directory, env={"GIT_LFS_SKIP_SMUDGE": "1"})
    setup(directory, record)
    sh("git", "checkout", "-q", "-b", test_branch(record["branch"]), cwd=directory)
    return directory


def push_branch(record, repo, env=None):
    return attempt("git", "push", "origin", f"HEAD:refs/heads/{test_branch(record['branch'])}",
                   cwd=repo, env={"GIT_TRACE": "1", **(env or {})})


def on_github(repo, oid, size):
    return "download" in in_directory(
        repo, lambda: github.GitHubLFS("origin")._batch("download", oid, size)[0])


def has_object(repo, oid, size):
    """on_github, for a server that reports a missing object as an error."""
    try:
        return on_github(repo, oid, size)
    except util.AgentError:
        return False


def in_cache(repo, oid):
    return in_directory(repo, lambda: storage.create(Config()).exists(oid))


def branch_head(record):
    return remote_ref(record["repo"], f"refs/heads/{test_branch(record['branch'])}")


def optional_cache(record, work, save):
    """lfsagent.cacheOptional: a push to GitHub survives a cache that cannot store."""
    repo = github_clone(record, os.path.join(work, "clone"))
    bad = broken_cache(record, repo, work)
    oid = commit_file(record, repo, "optional.bin", 2000)
    record["branch_left"] = True
    save()
    result = push_branch(record, repo, bad)
    check(record, result.returncode != 0 and branch_head(record) is None,
          "by default a broken cache fails the push and no branch is created")
    check(record, not in_cache(repo, oid), "the cache does not have the object")

    sh("git", "config", "lfsagent.cacheOptional", "true", cwd=repo)
    result = push_branch(record, repo, bad)
    check(record, result.returncode == 0 and ADAPTER in result.stderr,
          "with cacheOptional=true the push succeeds through the agent")
    check(record, branch_head(record) == sh("git", "rev-parse", "HEAD", cwd=repo).strip(),
          "the branch is on GitHub")
    check(record, on_github(repo, oid, 2000), "GitHub LFS has the object")
    check(record, not in_cache(repo, oid), "the cache still does not have it")
    warnings = [line for line in agent_log(repo).splitlines() if "could not cache" in line]
    check(record, bool(warnings), "the failure to cache is written to the agent log")
    record["notes"] += [redact(line)[:400] for line in warnings[:1]]

    other = os.path.join(work, "other")
    sh("git", "clone", "-q", "--branch", record["branch"], record["repo"], other,
       env={"GIT_LFS_SKIP_SMUDGE": "1"})
    setup(other, record)
    pull(other, "optional.bin")
    check(record, digest(os.path.join(other, "optional.bin")) == oid and in_cache(other, oid),
          "a later clone with a working cache downloads the file and caches it")

    only = local_repo(record, os.path.join(work, "only"))
    sh("git", "config", "lfsagent.cacheOptional", "true", cwd=only)
    bad = broken_cache(record, only, work)
    commit_file(record, only, "only.bin", 2000)
    result = push(only, env=bad)
    check(record, result.returncode != 0 and remote_head(only) != sh(
        "git", "rev-parse", "HEAD", cwd=only).strip(),
          "in storage mode the push still fails despite cacheOptional=true")


def config_environment(*settings):
    """Git settings passed in the environment only, so that a token never reaches a file."""
    env = {"GIT_CONFIG_COUNT": str(len(settings)), "GIT_TERMINAL_PROMPT": "0",
           "GIT_ASKPASS": "", "SSH_ASKPASS": ""}
    for index, (key, value) in enumerate(settings):
        env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = key, value
    return env


def extra_header(record, work, save):
    """http.extraHeader as the only GitHub login, as CI checkout steps set it up."""
    address = urllib.parse.urlsplit(record["repo"])
    filled = sh("git", "credential", "fill",
                input=f"protocol={address.scheme}\nhost={address.netloc}\n\n",
                env={"GIT_TERMINAL_PROMPT": "0"})
    token = dict(line.split("=", 1) for line in filled.splitlines() if "=" in line)["password"]
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    key = f"http.{address.scheme}://{address.netloc}/.extraheader"
    no_helper = ("credential.helper", "")
    good = config_environment(no_helper, (key, f"AUTHORIZATION: basic {encoded}"))
    wrong = base64.b64encode(b"x-access-token:ghp_" + b"0" * 36).decode()
    bad = config_environment(no_helper, (key, f"AUTHORIZATION: basic {wrong}"))
    none = config_environment(no_helper)

    repo = github_clone(record, os.path.join(work, "clone"))
    oid = commit_file(record, repo, "header.bin", 2000)
    record["branch_left"] = True
    save()
    for env, label in ((none, "with no login at all"), (bad, "with a wrong header")):
        result = push_branch(record, repo, env)
        check(record, result.returncode != 0 and branch_head(record) is None,
              f"the push fails {label}")
    result = push_branch(record, repo, good)
    outputs = [result.stdout, result.stderr]
    check(record, result.returncode == 0 and ADAPTER in result.stderr,
          "the push succeeds through the agent with only http.extraHeader")
    check(record, on_github(repo, oid, 2000), "GitHub LFS has the object")

    in_directory(repo, lambda: e2e_common.evict(storage.create(Config()), oid))
    shutil.rmtree(os.path.join(repo, ".git", "lfs", "objects"))
    os.remove(os.path.join(repo, "header.bin"))
    result = pull(repo, env=good)
    outputs += [result.stdout, result.stderr, agent_log(repo)]
    check(record, digest(os.path.join(repo, "header.bin")) == oid,
          "the agent downloads from GitHub with only http.extraHeader")
    check(record, in_cache(repo, oid), "and caches the object")
    check(record, not any(secret in text for text in outputs for secret in (token, encoded)),
          "the token appears in neither Git's trace output nor the agent log")


# --- simultaneous uploads --------------------------------------------------------------------

def at_once(repo, path, oid, mode, with_github):
    """Two uploaders in this process, held back until both are ready to write.

    This guarantees the overlap that two separate pushes only make likely.
    Returns (errors, writes to the cache, writes to GitHub).
    """
    def work():
        barrier = threading.Barrier(2)
        errors, cache_writes, github_writes = [], [], []
        send = github._open

        def counting(url, method="GET", headers=None, data=None):
            if method == "PUT":
                github_writes.append(url)
            return send(url, method, headers, data)

        class Held:
            read_only = False

            def __init__(self):
                self.store = storage.create(Config())

            def exists(self, oid):
                found = self.store.exists(oid)
                barrier.wait(600)
                return found

            def put(self, oid, source):
                cache_writes.append(oid)
                self.store.put(oid, source)

        class Upstream:
            def __init__(self):
                self.client = github.GitHubLFS("origin") if with_github else None

            def upload(self, oid, size, source):
                barrier.wait(600)
                self.client.upload(oid, size, source)

        def one(store, upstream):
            try:
                agent.upload(store, upstream, mode, oid, os.path.getsize(path), path)
            except Exception as error:
                barrier.abort()  # do not leave the other one waiting
                errors.append(redact(f"{error}"))

        threads = [threading.Thread(target=one, args=(Held(), Upstream())) for _ in range(2)]
        github._open = counting
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        finally:
            github._open = send
        return errors, len(cache_writes), len(github_writes)

    return in_directory(repo, work)


def cached_digest(repo, oid, work):
    path = os.path.join(work, "check-" + oid[:12])

    def fetch():
        storage.create(Config()).get(oid, path)
        return digest(path)

    return in_directory(repo, fetch)


def new_file(record, path, size):
    with open(path, "wb") as handle:
        handle.write(os.urandom(size))
    oid = digest(path)
    record["oids"].append(oid)
    record["cache_left"] = True
    return oid


def concurrent(record, work, with_github, size=20 << 20):
    # 1. two real pushes, started together, of the same content from two repositories
    repos = [local_repo(record, os.path.join(work, name)) for name in ("one", "two")]
    oid = commit_file(record, repos[0], "same.bin", size)
    shutil.copy(os.path.join(repos[0], "same.bin"), os.path.join(repos[1], "same.bin"))
    sh("git", "lfs", "track", "same.bin", cwd=repos[1])
    sh("git", "add", ".gitattributes", "same.bin", cwd=repos[1])
    sh("git", *IDENTITY, "commit", "-q", "-m", "same.bin", cwd=repos[1])
    pushes = [subprocess.Popen(["git", "push", "-q", "origin", "HEAD"], cwd=repo,
                               env={**os.environ, "GIT_TRACE": "1"}, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
              for repo in repos]
    outputs = [process.communicate(timeout=900)[1] for process in pushes]
    check(record, all(p.returncode == 0 for p in pushes) and all(ADAPTER in o for o in outputs),
          f"two clones pushing the same {size >> 20} MB file at once both succeed")
    check(record, cached_digest(repos[0], oid, work) == oid, "the cached object is intact")

    # 2. forced overlap: both find the cache empty, then both write
    for number in range(1, 4):
        path = os.path.join(work, f"forced{number}.bin")
        oid = new_file(record, path, size)
        errors, writes, _ = at_once(repos[0], path, oid, "storage", False)
        record["notes"] += errors
        check(record, not errors and writes == 2 and cached_digest(repos[0], oid, work) == oid,
              f"round {number}: both write to the cache at once, no errors, object intact")

    if not with_github:
        return
    # 3. the same, also uploading to GitHub; the object stays in GitHub's LFS storage
    clone = os.path.join(work, "github")
    sh("git", "clone", "-q", record["repo"], clone, env={"GIT_LFS_SKIP_SMUDGE": "1"})
    setup(clone, record)
    path = os.path.join(work, "github.bin")
    oid = new_file(record, path, 1 << 20)
    errors, writes, sent = at_once(clone, path, oid, "both", True)
    record["notes"] += errors + [f"uploads sent to GitHub: {sent}"]
    check(record, not errors and writes == 2 and sent == 2,
          "both upload the same new 1 MB file to GitHub and the cache at once, no errors")
    check(record, cached_digest(clone, oid, work) == oid, "the cached object is intact")
    target = os.path.join(work, "from-github.bin")
    in_directory(clone, lambda: github.GitHubLFS("origin").download(oid, 1 << 20, target))
    check(record, digest(target) == oid, "the object on GitHub is intact")


def start(repo, *command):
    return subprocess.Popen(["git", *command], cwd=repo, env={**os.environ, "GIT_TRACE": "1"},
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True)


def run_together(record, what, commands):
    """Start (repository, git arguments...) at the same moment; both must succeed."""
    processes = [start(*command) for command in commands]
    outputs = [process.communicate(timeout=900)[1] for process in processes]
    failed = [redact(o[-600:]) for p, o in zip(processes, outputs) if p.returncode != 0]
    record["notes"] += failed
    check(record, not failed and all(ADAPTER in o for o in outputs), what)


def no_warnings(record, repos):
    logs = [line for repo in repos for line in agent_log(repo).splitlines()]
    record["notes"] += [redact(line)[:400] for line in logs]
    check(record, not logs, "the agent logged no warnings")


def pointer_size(repo, name):
    with open(os.path.join(repo, name), encoding="utf-8") as handle:
        return int(re.search(r"^size (\d+)$", handle.read(), re.M)[1])


def download_at_once(repo, oid, size, work):
    """Two downloaders held until both have found the cache empty.

    Returns (errors and warnings, checksums of what each got, writes to the cache).
    """
    def run():
        barrier = threading.Barrier(2)
        errors, writes, results = [], [], []

        class Held:
            read_only = False

            def __init__(self):
                self.store = storage.create(Config())

            def exists(self, oid):
                found = self.store.exists(oid)
                barrier.wait(600)
                return found

            def get(self, oid, destination):
                self.store.get(oid, destination)

            def put(self, oid, source):
                writes.append(oid)
                self.store.put(oid, source)

        def one(number, store, upstream):
            directory = os.path.join(work, f"download{number}")
            os.makedirs(directory)
            try:
                results.append(digest(agent.download(store, upstream, oid, size, directory)))
            except Exception as error:
                barrier.abort()
                errors.append(redact(f"{error}"))

        threads = [threading.Thread(target=one, args=(n, Held(), github.GitHubLFS("origin")))
                   for n in range(2)]
        # a failure to cache is only logged, so collect the log
        previous, util.log_file = util.log_file, os.path.join(work, "download.log")
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            if os.path.exists(util.log_file):
                with open(util.log_file, encoding="utf-8") as handle:
                    errors += [redact(line)[:400] for line in handle.read().splitlines()]
        finally:
            util.log_file = previous
        return errors, results, len(writes)

    return in_directory(repo, run)


def concurrent_download(record, work, stamp, size=20 << 20):
    # 1. the cache has the file: two clones pull it at once
    seed = local_repo(record, os.path.join(work, "seed"))
    oid = commit_file(record, seed, "same.bin", size)
    check(record, push(seed).returncode == 0, "seeded the cache")
    clones = []
    for name in ("one", "two"):
        directory = os.path.join(work, name)
        sh("git", "clone", "-q", seed + ".git", directory, env={"GIT_LFS_SKIP_SMUDGE": "1"})
        setup(directory, record)
        sh("git", "config", "lfsagent.upstreamUrl", NOWHERE, cwd=directory)
        clones.append(directory)
    run_together(record, f"two clones pulling the same cached {size >> 20} MB file at once succeed",
                 [(c, "lfs", "pull") for c in clones])
    check(record, all(digest(os.path.join(c, "same.bin")) == oid for c in clones),
          "both got the right content")
    no_warnings(record, clones)

    # 2. the cache does not have it: both fetch from GitHub and both save a copy. A cache
    # location of its own keeps this from touching anything else.
    key, value = cache_location(record, clones[0], f"e2e-race-{stamp}")
    record["override"] = [key, value]  # also used when removing the cached copy
    record["oids"].append(FIXTURE_OID)
    seeded = record["oids"].pop(0)  # the seed object is at the usual location
    try:
        clones = []
        for name in ("three", "four", "forced"):
            directory = os.path.join(work, name)
            sh("git", "clone", "-q", record["repo"], directory, env={"GIT_LFS_SKIP_SMUDGE": "1"})
            setup(directory, record)
            clones.append(directory)
        forced = clones.pop()

        def cached():
            return in_directory(forced, lambda: storage.create(Config()).exists(FIXTURE_OID))

        check(record, not cached(), "the test's cache location starts empty")
        run_together(record, "two clones pulling an uncached file from GitHub at once succeed",
                     [(c, "lfs", "pull", f"--include={FIXTURE}") for c in clones])
        check(record, all(digest(os.path.join(c, FIXTURE)) == FIXTURE_OID for c in clones),
              "both got the right content")
        no_warnings(record, clones)
        check(record, cached_digest(forced, FIXTURE_OID, work) == FIXTURE_OID,
              "the copy saved in the cache is intact")

        in_directory(forced, lambda: e2e_common.evict(storage.create(Config()), FIXTURE_OID))
        errors, results, writes = download_at_once(forced, FIXTURE_OID,
                                                   pointer_size(forced, FIXTURE), work)
        record["notes"] += errors
        check(record, not errors and results == [FIXTURE_OID] * 2 and writes == 2,
              "forced: both miss, both download and both save at once, no errors or warnings")
        check(record, cached_digest(forced, FIXTURE_OID, work) == FIXTURE_OID,
              "the copy saved in the cache is intact")
    finally:
        # remove the seed object from its usual location; the rest is removed with the override
        override = record.pop("override")
        in_directory(seed, lambda: e2e_common.evict(storage.create(Config()), seeded))
        record["override"] = override


def same_clone(record, work, size=20 << 20):
    """Two `git push` commands running at once from one clone."""
    repo = local_repo(record, os.path.join(work, "repo"))
    shared = commit_file(record, repo, "shared.bin", size)
    base = sh("git", "rev-parse", "HEAD", cwd=repo).strip()
    oids = [shared]
    for branch in ("first", "second"):
        sh("git", "checkout", "-q", "-b", branch, base, cwd=repo)
        oids.append(commit_file(record, repo, f"{branch}.bin", size))
    run_together(record, "two pushes from one clone, sharing a file, both succeed",
                 [(repo, "push", "-q", "origin", branch) for branch in ("first", "second")])
    refs = sh("git", "for-each-ref", "--format=%(refname:short)", cwd=repo + ".git").split()
    check(record, {"first", "second"} <= set(refs), "both branches reached the remote")
    check(record, all(cached_digest(repo, oid, work) == oid for oid in oids),
          "all three cached objects are intact")
    no_warnings(record, [repo])
    temporary = os.path.join(repo, ".git", "lfs", "tmp")
    left = [n for n in os.listdir(temporary) if n.startswith("agent-")] if os.path.isdir(temporary) else []
    check(record, not left, "no agent temporary files are left behind")


# --- expired credentials ---------------------------------------------------------------------

def session_environment(output):
    credentials = json.loads(output)
    expires = datetime.datetime.fromisoformat(credentials["Expiration"].replace("Z", "+00:00"))
    return ({"AWS_ACCESS_KEY_ID": credentials["AccessKeyId"],
             "AWS_SECRET_ACCESS_KEY": credentials["SecretAccessKey"],
             "AWS_SESSION_TOKEN": credentials["SessionToken"],
             "AWS_CONFIG_FILE": NO_FILE, "AWS_SHARED_CREDENTIALS_FILE": NO_FILE},
            expires.timestamp())


def short_lived(record, work, save):
    """Create a short-lived credential. Returns (environment, expiry time)."""
    backend, context = record["backend"], record["context"]
    if backend == "artifactory":
        token = json.loads(sh("jf", "atc", "--expiry=120", "--server-id=local"))["access_token"]
        home = os.path.join(work, "jf")
        os.makedirs(home, mode=0o700)
        sh("jf", "config", "add", "local", "--url=http://127.0.0.1:8082", "--access-token-stdin",
           "--interactive=false", env={"JFROG_CLI_HOME_DIR": home}, input=token)
        return {"JFROG_CLI_HOME_DIR": home}, time.time() + 120
    if backend == "s3":
        profile = [] if have_keys("s3") else ["--profile", "lfs-transfer-agent"]
        return session_environment(sh("aws", *profile, "--region", "us-east-2", "sts",
                                      "get-session-token", "--duration-seconds", "900",
                                      "--query", "Credentials", "--output", "json"))
    if backend == "minio":
        record["resources"] = ["minio-user"]
        save()
        password = os.urandom(20).hex()
        result = silo(context, f'read p; mcli admin user add t {EXPIRY_NAME} "$p" >/dev/null && '
                      f"mcli admin policy attach t readwrite --user {EXPIRY_NAME} >/dev/null",
                      input=password + "\n")
        check(record, result.returncode == 0, "created a MinIO test user")
        return session_environment(sh(
            "aws", "--region", "us-east-1", "--endpoint-url", record["minio_endpoint"], "sts",
            "assume-role", "--role-arn", "arn:aws:iam::000000000000:role/test",
            "--role-session-name", "expiry", "--duration-seconds", "900", "--query",
            "Credentials", "--output", "json",
            env={"AWS_ACCESS_KEY_ID": EXPIRY_NAME, "AWS_SECRET_ACCESS_KEY": password,
                 "AWS_SESSION_TOKEN": "", "AWS_CONFIG_FILE": NO_FILE,
                 "AWS_SHARED_CREDENTIALS_FILE": NO_FILE}))
    kubectl = ["kubectl", "--context", context, "-n", NAMESPACE]
    record["resources"] = ["k8s-rbac"]
    save()
    sh(*kubectl, "create", "serviceaccount", EXPIRY_NAME)
    meta = {"name": EXPIRY_NAME}
    sh(*kubectl, "apply", "-f", "-", input=json.dumps({"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": meta, "rules": [
            {"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]},
            {"apiGroups": [""], "resources": ["pods/exec"], "resourceNames": ["lfs-storage"],
             "verbs": ["get", "create"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": meta,
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": EXPIRY_NAME},
         "subjects": [{"kind": "ServiceAccount", "name": EXPIRY_NAME, "namespace": NAMESPACE}]}]}))

    def cluster(field):
        return sh("kubectl", "config", "view", "--raw", "--minify", "--context", context, "-o",
                  "jsonpath={.clusters[0].cluster.%s}" % field)

    token = sh(*kubectl, "create", "token", EXPIRY_NAME, "--duration=10m").strip()
    path = os.path.join(work, "kubeconfig")
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        json.dump({"apiVersion": "v1", "kind": "Config", "current-context": context,
                   "clusters": [{"name": "c", "cluster": {
                       "server": cluster("server"),
                       "certificate-authority-data": cluster("certificate-authority-data")}}],
                   "users": [{"name": "u", "user": {"token": token}}],
                   "contexts": [{"name": context, "context": {"cluster": "c", "user": "u",
                                                             "namespace": NAMESPACE}}]}, handle)
    return {"KUBECONFIG": path}, time.time() + 600


def expiry_start(record, work, save):
    """Make the credential and show that it works. Returns what expiry_finish needs."""
    os.makedirs(work)
    environment, expires = short_lived(record, work, save)
    repo, oid = seeded_repo(record, work)
    if record["backend"] in KEYS:
        sh("git", "config", "lfsagent.s3.profile", "", cwd=repo)
    result = push(repo, env=environment)
    forget(repo, "seed.bin")
    pulled = pull(repo, env=environment)
    check(record, result.returncode == 0 and pulled.returncode == 0
          and digest(os.path.join(repo, "seed.bin")) == oid,
          "while fresh, the short-lived credential can push and pull")
    return {"environment": environment, "expires": expires, "repo": repo, "oid": oid}


def expiry_finish(record, work, state):
    refused(record, work, state["environment"])
    refused_cache_only(record, state["repo"], "seed.bin", state["oid"], state["environment"])


# --- GitHub credentials ----------------------------------------------------------------------

def token_rejected(repo, token):
    if on_github_com(repo):
        api, scheme = "https://api.github.com/user", "Bearer"
    else:  # the Gitea API
        address = urllib.parse.urlsplit(repo)
        api, scheme = f"{address.scheme}://{address.netloc}/api/v1/user", "token"
    request = urllib.request.Request(api, headers={"Authorization": f"{scheme} {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30):
            return False
    except urllib.error.HTTPError as error:
        return error.code == 401


def bad_login(repo, token, server):
    """In this clone only, replace the real credential helpers."""
    sh("git", "config", "--add", "credential.helper", "", cwd=repo)
    if token:  # the helper reads the token from the environment; it is never written down
        sh("git", "config", "--add", "credential.helper",
           '!f() { test "$1" = get && echo username=x && echo "password=$LFS_E2E_TOKEN"; }; f',
           cwd=repo)
        address = urllib.parse.urlsplit(server)
        filled = sh("git", "credential", "fill", cwd=repo,
                    env={"LFS_E2E_TOKEN": token, "GIT_CONFIG_COUNT": "0"},
                    input=f"protocol={address.scheme}\nhost={address.netloc}\n\n")
        if f"password={token}\n" not in filled:
            raise Failed("could not override the GitHub login in the test clone")


def github_login(record, work, token, label):
    """GitHub refuses the login: the cache still serves; anything needing GitHub fails."""
    if token:
        check(record, token_rejected(record["repo"], token), f"GitHub itself rejects the {label}")
    # no login settings from the environment either, only the ones bad_login adds
    env = {"LFS_E2E_TOKEN": token or "", "GIT_ASKPASS": "", "SSH_ASKPASS": "",
           "GIT_CONFIG_COUNT": "0", "GIT_TERMINAL_PROMPT": "0"}
    backend = record["backend"]

    miss = os.path.join(work, "miss")
    sh("git", "clone", "-q", record["repo"], miss, env={"GIT_LFS_SKIP_SMUDGE": "1"})
    setup(miss, record)
    key, value = cache_location(record, miss, "e2e-empty")
    sh("git", "config", key, value, cwd=miss)  # a cache location that has nothing in it
    bad_login(miss, token, record["repo"])
    result = pull(miss, FIXTURE, env=env)
    status = re.search(r"HTTP (\d{3})", result.stdout + result.stderr)
    check(record, digest(os.path.join(miss, FIXTURE)) != FIXTURE_OID
          and bool(status) and status.group(1) == "401",
          "download fails with HTTP 401 when the cache does not have the file")
    record["notes"].append(f"download: GitHub answered HTTP {status.group(1)}")

    repo, oid = seeded_repo(record, work)
    check(record, push(repo).returncode == 0, "seeded the cache")
    endpoint = record["repo"].removesuffix(".git") + ".git/info/lfs"
    sh("git", "config", "lfsagent.upstreamUrl", endpoint, cwd=repo)
    bad_login(repo, token, record["repo"])
    forget(repo, "seed.bin")
    pull(repo, env=env)
    check(record, digest(os.path.join(repo, "seed.bin")) == oid,
          "download from the cache still works")
    sh("git", "config", "lfsagent.uploadMode", "both", cwd=repo)
    before = remote_head(repo)
    commit_file(record, repo, "upload.bin", 2000)
    result = push(repo, env=env)
    status = re.search(r"HTTP (\d{3})", result.stdout + result.stderr)
    check(record, result.returncode != 0 and remote_head(repo) == before
          and bool(status) and status.group(1) == "401",
          "upload to GitHub fails with HTTP 401 and the remote is not updated")
    if status:
        record["notes"].append(f"upload: GitHub answered HTTP {status.group(1)}")


def storage_mode(record, work, save):
    """github.com refuses refs whose LFS objects it does not have; Gitea accepts them."""
    clone = os.path.join(work, "clone")
    sh("git", "clone", "-q", record["repo"], clone, env={"GIT_LFS_SKIP_SMUDGE": "1"})
    setup(clone, record)
    sh("git", "config", "lfsagent.uploadMode", "storage", cwd=clone)
    branch = test_branch(record["branch"])
    sh("git", "checkout", "-q", "-b", branch, cwd=clone)
    oid = commit_file(record, clone, "storage-mode.bin", 2000)
    record["branch_left"] = True
    save()
    result = attempt("git", "push", "origin", f"HEAD:refs/heads/{branch}", cwd=clone)
    if not on_github_com(record["repo"]):
        check(record, result.returncode == 0 and remote_ref(
            record["repo"], f"refs/heads/{branch}") is not None,
            "GitHub accepts a branch whose LFS object it was never sent")
        check(record, in_cache(clone, oid), "the cache has the object")
        check(record, not has_object(clone, oid, 2000), "GitHub does not have it")
        other = os.path.join(work, "other")
        sh("git", "clone", "-q", "--branch", branch, record["repo"], other,
           env={"GIT_LFS_SKIP_SMUDGE": "1"})
        setup(other, record)
        pull(other, "storage-mode.bin")
        check(record, digest(os.path.join(other, "storage-mode.bin")) == oid,
              "another clone gets the file from the cache")
        return
    check(record, result.returncode != 0 and "GH008" in result.stderr,
          "GitHub refuses the push with GH008 (unknown LFS object)")
    check(record, remote_ref(record["repo"], f"refs/heads/{branch}") is None,
          "no branch was created")
