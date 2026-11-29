"""The end-to-end checks beyond pushing and pulling: large files, bad credentials, and so on.

All of these use a throwaway local Git remote, so nothing is written to GitHub, except the
`storage-mode` check, which offers a test branch to GitHub and expects it to be refused.
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.request

from e2e_common import (ADAPTER, EXPIRY_NAME, IDENTITY, KEYS, NAMESPACE, NOWHERE, Failed, attempt,
                        check, configure, have_keys, redact, remote_ref, sh, silo, test_branch)

# A file already on the default branch of the test repository. It is only read.
FIXTURE = "The Epic of Gilgamesh.pdf"
FIXTURE_OID = "3f5567476f41919da91f9f0011bbd3c7d93ab19bd3119117e22c2227c3f9b176"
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
    path = os.path.join(repo, ".git", "lfs", "storage-agent.log")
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
    refused(record, work, bad)
    refused_cache_only(record, repo, "seed.bin", oid, bad)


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
            {"apiGroups": [""], "resources": ["pods/exec"], "resourceNames": ["k8s-lfs-cache"],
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

def token_rejected(token):
    request = urllib.request.Request("https://api.github.com/user",
                                     headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30):
            return False
    except urllib.error.HTTPError as error:
        return error.code == 401


def bad_login(repo, token):
    """In this clone only, replace the real credential helpers."""
    sh("git", "config", "--add", "credential.helper", "", cwd=repo)
    if token:  # the helper reads the token from the environment; it is never written down
        sh("git", "config", "--add", "credential.helper",
           '!f() { test "$1" = get && echo username=x && echo "password=$LFS_E2E_TOKEN"; }; f',
           cwd=repo)
        filled = sh("git", "credential", "fill", cwd=repo, env={"LFS_E2E_TOKEN": token},
                    input="protocol=https\nhost=github.com\n\n")
        if f"password={token}\n" not in filled:
            raise Failed("could not override the GitHub login in the test clone")


def github_login(record, work, token, label):
    """GitHub refuses the login: the cache still serves; anything needing GitHub fails."""
    if token:
        check(record, token_rejected(token), f"GitHub itself rejects the {label}")
    env = {"LFS_E2E_TOKEN": token or "", "GIT_ASKPASS": "", "SSH_ASKPASS": ""}
    backend = record["backend"]

    miss = os.path.join(work, "miss")
    sh("git", "clone", "-q", record["repo"], miss, env={"GIT_LFS_SKIP_SMUDGE": "1"})
    setup(miss, record)
    key, value = {"artifactory": ("lfsagent.artifactory.repo",
                                  "lfs-github-generic-local/e2e-empty"),
                  "k8s": ("lfsagent.k8s.path", "/data/e2e-empty")}.get(
                      backend, ("lfsagent.s3.prefix", "e2e-empty"))
    sh("git", "config", key, value, cwd=miss)  # a cache location that has nothing in it
    bad_login(miss, token)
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
    bad_login(repo, token)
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
    """Known limitation: GitHub refuses refs whose LFS objects it does not have."""
    clone = os.path.join(work, "clone")
    sh("git", "clone", "-q", record["repo"], clone, env={"GIT_LFS_SKIP_SMUDGE": "1"})
    setup(clone, record)
    sh("git", "config", "lfsagent.uploadMode", "storage", cwd=clone)
    branch = test_branch(record["branch"])
    sh("git", "checkout", "-q", "-b", branch, cwd=clone)
    commit_file(record, clone, "storage-mode.bin", 2000)
    record["branch_left"] = True
    save()
    result = attempt("git", "push", "origin", f"HEAD:refs/heads/{branch}", cwd=clone)
    check(record, result.returncode != 0 and "GH008" in result.stderr,
          "GitHub refuses the push with GH008 (unknown LFS object)")
    check(record, remote_ref(record["repo"], f"refs/heads/{branch}") is None,
          "no branch was created")
