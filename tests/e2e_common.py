"""Helpers shared by the end-to-end test: the repository, the caches and cleanup."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
sys.path.insert(0, ROOT)

from lfs_agent import storage  # noqa: E402
from lfs_agent.agent import Config  # noqa: E402
from lfs_agent.github import GitHubLFS  # noqa: E402

REPO = "https://github.com/casten/lfs-example.git"
RESULTS = os.path.join(ROOT, "e2e-results")
BRANCH_PREFIX = "lfs-agent-test/"
BACKENDS = ("artifactory", "s3", "k8s")  # run by default
OPTIONAL = ("minio",)
KEYS = {"s3": ("LFS_TRANSFER_AGENT_ACCOUNT_KEY", "LFS_TRANSFER_AGENT_ACCOUNT_SECRET"),
        "minio": ("LFS_MINIO_ACCESS_KEY", "LFS_MINIO_SECRET_KEY")}
NOWHERE = "http://127.0.0.1:9/no-github"
ADAPTER = 'starting transfer adapter "cache-agent"'
IDENTITY = ["-c", "user.name=LFS agent test", "-c", "user.email=lfs-test@example.invalid",
            "-c", "commit.gpgsign=false"]
EXPIRY_NAME = "lfs-expiry-test"  # service account, role and MinIO user made by the expiry checks
NAMESPACE = "lfs-transfer-agent-test"


class Failed(Exception):
    pass


def named(text):
    """The tests are worded for GitHub; --server-name rewords them for another server."""
    return text.replace("GitHub", os.environ.get("LFS_E2E_SERVER") or "GitHub")


def on_github_com(repo):
    return "github.com" in (urllib.parse.urlsplit(repo).hostname or repo.split(":")[0])


def check(record, condition, what):
    what = named(what)
    record["checks"].append([what, bool(condition)])
    if not condition:
        raise Failed(what)
    print(f"  ok  {what}", flush=True)


def redact(text):
    """Hide anything long or token-shaped before it is printed or saved."""
    text = re.sub(r"(?i)\b(basic|bearer) [A-Za-z0-9+/=._-]{16,}", r"\1 <redacted>", text)
    return re.sub(r"gh[a-z]_[A-Za-z0-9]{20,}|[A-Za-z0-9+/_=.-]{100,}", "<redacted>", text)


def attempt(*args, cwd=None, env=None, input=None):
    """Run a command that is allowed to fail."""
    stdin = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(args, cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True,
                          text=True, timeout=900, **stdin)


def sh(*args, cwd=None, env=None, input=None):
    result = attempt(*args, cwd=cwd, env=env, input=input)
    output = result.stdout + result.stderr
    if result.returncode != 0:
        raise Failed(f"{' '.join(args[:4])}... exited {result.returncode}:\n{redact(output[-1500:])}")
    return output


def test_branch(name):
    """Guard for every write to the repository."""
    if not name.startswith(BRANCH_PREFIX):
        raise Failed(f"refusing to write to non-test branch {name!r}")
    return name


def remote_ref(repo, ref):
    output = subprocess.run(["git", "ls-remote", repo, ref], capture_output=True, text=True,
                            check=True, stdin=subprocess.DEVNULL, timeout=120).stdout
    return output.split()[0] if output else None


def ssh_url(repo):
    prefix = "https://github.com/"
    return "git@github.com:" + repo[len(prefix):] if repo.startswith(prefix) else repo


def web_branch_url(repo, branch):
    tree = "tree" if on_github_com(repo) else "src/branch"
    return f"{web_url(repo)}/{tree}/{branch}"


def web_url(repo):
    return repo.replace("git@github.com:", "https://github.com/", 1).removesuffix(".git")


def configure(directory, record):
    """Point a repository at the record's backend, using the example config."""
    backend = record["backend"]
    # LFS_E2E_<BACKEND>_CONFIG names a config to use instead of the example one
    config = os.environ.get(f"LFS_E2E_{backend.upper()}_CONFIG") or os.path.join(
        ROOT, "examples", f"{backend}.gitconfig")
    settings = [("include.path", os.path.abspath(config))]
    if backend in KEYS and have_keys(backend):
        settings.append(("lfsagent.s3.profile", ""))  # keys come from the environment instead
    if backend == "minio":
        settings += [("lfsagent.s3.endpointUrl", record["minio_endpoint"]),
                     ("lfsagent.s3.bucket", record["minio_bucket"])]
    if backend == "k8s":
        settings.append(("lfsagent.k8s.context", record["context"]))
    if record.get("override"):  # for example a cache location used by one test only
        settings.append(tuple(record["override"]))
    for key, value in settings:
        sh("git", "config", key, value, cwd=directory)


def clone(directory, record, branch=None, agent=True):
    sh("git", "clone", "-q", *(["--branch", branch] if branch else []), record["repo"], directory,
       env={"GIT_LFS_SKIP_SMUDGE": "1"})
    sh("git", "lfs", "install", "--local", cwd=directory)
    if agent:
        configure(directory, record)


def in_directory(directory, function):
    previous = os.getcwd()
    os.chdir(directory)
    try:
        return function()
    finally:
        os.chdir(previous)


def open_store(directory):
    return in_directory(directory, lambda: storage.create(Config()))


def describe(store, oid):
    """Where the object lives, for the summary."""
    if isinstance(store, storage.S3):
        options = dict(zip(store.options[::2], store.options[1::2]))
        return {"bucket": store.bucket, "key": store._key(oid),
                "region": options.get("--region"), "endpoint": options.get("--endpoint-url")}
    if isinstance(store, storage.Kubernetes):
        return {"namespace": store.namespace, "pod": store.pod, "context": store.context,
                "path": store._path(oid)}
    return {"server": store.server, "path": store._path(oid)}


def evict(store, oid):
    if isinstance(store, storage.S3):
        sh("aws", *store.options, "s3api", "delete-object", "--bucket", store.bucket,
           "--key", store._key(oid))
    elif isinstance(store, storage.Kubernetes):
        sh(*store._command('rm -f "$1"', store._path(oid)))
    else:
        store._jf("delete", store._path(oid), "--quiet")


def pull(directory, record, expect_agent):
    name = record["file"]
    output = sh("git", "lfs", "pull", f"--include={name}", cwd=directory,
                env={"GIT_TRACE": "1"})
    check(record, (ADAPTER in output) == expect_agent,
          "transfer used the agent" if expect_agent else "transfer did not use the agent")
    with open(os.path.join(directory, name), "rb") as handle:
        check(record, hashlib.sha256(handle.read()).hexdigest() == record["oid"],
              f"{name} has the right contents")


def have_keys(backend):
    return all(os.environ.get(name) for name in KEYS[backend])


def use_keys(backend, environment):
    """Reset the environment, then hand this backend's keys to the AWS CLI."""
    os.environ.clear()  # one backend's keys must not carry over to the next
    os.environ.update(environment)
    if backend in KEYS and have_keys(backend):
        key, secret = (os.environ[name] for name in KEYS[backend])
        os.environ.update(AWS_ACCESS_KEY_ID=key, AWS_SECRET_ACCESS_KEY=secret)
        os.environ.pop("AWS_SESSION_TOKEN", None)
        os.environ.pop("AWS_PROFILE", None)


def prepare_minio(record):
    """Fail before anything reaches GitHub if the server cannot be used."""
    endpoint, bucket = record["minio_endpoint"], record["minio_bucket"]
    command = ["aws", "--endpoint-url", endpoint, "--region", "us-east-1",
               "--cli-connect-timeout", "5"]
    if not have_keys("minio"):
        command += ["--profile", "lfs-minio"]
    try:
        sh(*command, "s3api", "head-bucket", "--bucket", bucket)
    except Failed as error:
        if "(404)" not in str(error):
            raise Failed(f"cannot use the server at {endpoint}: {error}") from None
        sh(*command, "s3api", "create-bucket", "--bucket", bucket)
    check(record, True, f"server is reachable and bucket {bucket} exists")


def prepare(record):
    if record["backend"] == "minio":
        prepare_minio(record)
    if record["backend"] == "k8s":
        kubectl = ["kubectl", "--context", record["context"]]
        sh(*kubectl, "apply", "-f", "-", input=json.dumps(
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}}))
        sh(*kubectl, "-n", NAMESPACE, "apply", "-f", os.path.join(ROOT, "k8s", "lfs-storage.yaml"))
        sh(*kubectl, "-n", NAMESPACE, "wait", "--for=condition=Ready", "pod/lfs-storage",
           "--timeout=240s")
        check(record, True, "storage pod is ready")


def silo(context, script, input=None):
    """Run an admin command inside the MinIO-compatible pod from examples/silo.yaml."""
    login = 'export MC_HOST_t="http://$MINIO_ROOT_USER:$MINIO_ROOT_PASSWORD@127.0.0.1:9000"; '
    return attempt("kubectl", "--context", context, "-n", NAMESPACE, "exec", "-i", "silo", "--",
                   "sh", "-c", login + script, input=input or "")


def scenario(record, run, work):
    backend, branch, name = (record[k] for k in ("backend", "branch", "file"))
    work = os.path.join(work, record["transport"])
    data = os.urandom(64 * 1024)
    oid = record["oid"] = hashlib.sha256(data).hexdigest()
    directory = os.path.join(work, backend)
    prepare(record)

    clone(directory, record)
    store = open_store(directory)
    record["location"] = describe(store, oid)
    check(record, not store.exists(oid), "cache does not have the object yet")
    sh("git", "checkout", "-q", "-b", test_branch(branch), cwd=directory)
    sh("git", "lfs", "track", name, cwd=directory)
    with open(os.path.join(directory, name), "wb") as handle:
        handle.write(data)
    record["oids"] = [oid]
    if run["mode"] == "keep":  # a local copy to compare against
        record["local_copy"] = os.path.join(RESULTS, run["id"], name)
        os.makedirs(os.path.dirname(record["local_copy"]), exist_ok=True)
        shutil.copyfile(os.path.join(directory, name), record["local_copy"])
    sh("git", "add", ".gitattributes", name, cwd=directory)
    sh("git", *IDENTITY, "commit", "-q", "-m", f"LFS agent test ({backend})", cwd=directory)
    record["commit"] = sh("git", "rev-parse", "HEAD", cwd=directory).strip()
    # Recorded before the push: a failed push may still leave things behind.
    record["branch_left"] = record["cache_left"] = True
    save(run)
    output = sh("git", "push", "origin", f"HEAD:refs/heads/{test_branch(branch)}",
                cwd=directory, env={"GIT_TRACE": "1"})
    check(record, ADAPTER in output, "pushed the branch through the agent")
    check(record, store.exists(oid), "cache has the object")
    actions = in_directory(directory,
                           lambda: GitHubLFS("origin")._batch("download", oid, len(data))[0])
    check(record, "download" in actions, "GitHub LFS has the object")
    shutil.rmtree(directory)
    check(record, not os.path.exists(directory), "local clone cleared")

    print("  -- pull from the cache", flush=True)
    clone(directory, record, branch)
    sh("git", "config", "lfsagent.upstreamUrl", NOWHERE, cwd=directory)
    pull(directory, record, expect_agent=True)
    shutil.rmtree(directory)

    print("  -- pull from GitHub without the agent", flush=True)
    clone(directory, record, branch, agent=False)
    pull(directory, record, expect_agent=False)
    shutil.rmtree(directory)

    print("  -- cache miss: agent falls back to GitHub", flush=True)
    evict(store, oid)
    check(record, not store.exists(oid), "cache entry removed")
    clone(directory, record, branch)
    pull(directory, record, expect_agent=True)
    check(record, store.exists(oid), "cache refilled from GitHub")


def leftovers(record):
    return record.get("branch_left") or record.get("cache_left") or record.get("resources")


def remove_resource(record, name):
    context = record["context"]
    if name == "k8s-rbac":
        for kind in ("rolebinding", "role", "serviceaccount"):
            sh("kubectl", "--context", context, "-n", NAMESPACE, "delete", kind, EXPIRY_NAME,
               "--ignore-not-found")
    elif name == "minio-user":
        silo(context, f"mcli admin user remove t {EXPIRY_NAME}")
        listing = silo(context, "mcli admin user list t")
        if listing.returncode != 0 or EXPIRY_NAME in listing.stdout:
            raise Failed("could not confirm that the MinIO test user is gone")


def remove(record, work):
    """Remove what a record created. Returns a list of what could not be done."""
    problems = []
    scratch = os.path.join(work, "cleanup")
    shutil.rmtree(scratch, ignore_errors=True)
    sh("git", "init", "-q", scratch)
    if record.get("cache_left"):
        try:
            configure(scratch, record)
            store = open_store(scratch)
            for oid in record.get("oids") or [record["oid"]]:
                if store.exists(oid):
                    evict(store, oid)
                if store.exists(oid):
                    raise Failed(f"{oid} still exists")
            record["cache_left"] = False
            print("  cleanup: removed the cached objects", flush=True)
        except Exception as error:
            problems.append(f"cached objects: {error}")
    if record.get("branch_left"):
        branch = record["branch"]
        try:
            ref = f"refs/heads/{test_branch(branch)}"
            if remote_ref(record["repo"], ref):
                sh("git", "push", "-q", record["repo"], "--delete", ref, cwd=scratch)
            if remote_ref(record["repo"], ref):
                raise Failed("branch still exists")
            record["branch_left"] = False
            print(f"  cleanup: test branch {branch} is gone", flush=True)
        except Exception as error:
            problems.append(f"branch {branch}: {error}")
    for name in list(record.get("resources") or []):
        try:
            remove_resource(record, name)
            record["resources"].remove(name)
            print(f"  cleanup: removed {name}", flush=True)
        except Exception as error:
            problems.append(f"{name}: {error}")
    if not problems and record.get("local_copy"):
        if os.path.exists(record["local_copy"]):
            os.remove(record["local_copy"])
        try:
            os.rmdir(os.path.dirname(record["local_copy"]))
        except OSError:
            pass  # other records' copies are still there
        record["local_copy"] = None
    for problem in problems:
        print(f"  CLEANUP FAILED: {problem}", flush=True)
    return problems


def save(run):
    os.makedirs(RESULTS, exist_ok=True)
    path = os.path.join(RESULTS, f"{run['id']}.json")
    with open(path + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(run, handle, indent=1)
    os.replace(path + ".tmp", path)
