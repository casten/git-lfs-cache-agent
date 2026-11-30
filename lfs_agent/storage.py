"""Storage backends. Each one can tell whether it has an object, fetch it and store it,
except a read-only one, which can only be asked to fetch."""
import json
import os
import shutil

from .util import AgentError, check_oid, failure, object_key, run


class Artifactory:
    """A Generic repository, accessed through the JFrog CLI (which holds the token)."""

    read_only = False

    def __init__(self, config):
        self.repo = config.require("artifactory.repo")
        self.server = config.require("artifactory.server")
        self.env = dict(os.environ, CI="true", JFROG_CLI_REPORT_USAGE="false",
                        JFROG_CLI_AVOID_NEW_VERSION_WARNING="true")

    def _jf(self, *args):
        command = ["jf", "rt", *args, f"--server-id={self.server}"]
        result = run(command, env=self.env)
        if result.returncode != 0:
            raise failure(command, result)
        return result.stdout

    def _path(self, oid):
        return f"{self.repo}/{object_key(oid)}"

    def exists(self, oid):
        return bool(json.loads(self._jf("search", self._path(oid))))

    def get(self, oid, destination):
        scratch = destination + ".d"
        os.mkdir(scratch)
        try:
            self._jf("download", self._path(oid), scratch + os.sep, "--flat",
                     "--fail-no-op")
            os.replace(os.path.join(scratch, oid), destination)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def put(self, oid, source):
        self._jf("upload", source, self._path(oid), "--flat", "--fail-no-op")


class ArtifactoryRemote(Artifactory):
    """A Generic remote repository whose URL is the Git server's LFS object directory.

    Artifactory fetches from the Git server what it does not have yet, so nothing is ever
    stored from here. Objects are named by their id alone, as the Git server names them.
    """

    read_only = True

    def get(self, oid, destination):
        # Not "jf rt download": it searches first, and a remote repository only lists
        # what it has already cached.
        self._jf("curl", "-XGET", f"{self.repo}/{check_oid(oid)}", "-sS", "-f", "-L",
                 "-o", destination)


def artifactory(config):
    mode = config.get("artifactory.mode", "local")
    if mode not in ("local", "remote"):
        raise AgentError("lfsagent.artifactory.mode must be 'local' or 'remote'")
    return (ArtifactoryRemote if mode == "remote" else Artifactory)(config)


class S3:
    """An S3 bucket, or an S3-compatible service, accessed through the AWS CLI."""

    read_only = False

    def __init__(self, config):
        self.bucket = config.require("s3.bucket")
        self.prefix = config.get("s3.prefix", "").strip("/")
        self.options = []
        for name, flag in (("s3.endpointUrl", "--endpoint-url"),
                           ("s3.profile", "--profile"), ("s3.region", "--region")):
            value = config.get(name)
            if value:
                self.options += [flag, value]

    def _key(self, oid):
        return "/".join(filter(None, [self.prefix, object_key(oid)]))

    def _aws(self, *args):
        command = ["aws", *self.options, *args]
        return command, run(command)

    def exists(self, oid):
        command, result = self._aws("s3api", "head-object", "--bucket", self.bucket,
                                    "--key", self._key(oid))
        if result.returncode == 0:
            return True
        if b"(404)" in result.stderr:
            return False
        raise failure(command, result)

    def _copy(self, source, target):
        command, result = self._aws("s3", "cp", source, target, "--only-show-errors")
        if result.returncode != 0:
            raise failure(command, result)

    def get(self, oid, destination):
        self._copy(f"s3://{self.bucket}/{self._key(oid)}", destination)

    def put(self, oid, source):
        self._copy(source, f"s3://{self.bucket}/{self._key(oid)}")


class Kubernetes:
    """A PersistentVolumeClaim mounted in a helper pod, accessed with kubectl exec."""

    read_only = False

    def __init__(self, config):
        self.namespace = config.require("k8s.namespace")
        self.pod = config.get("k8s.pod", "lfs-storage")
        self.root = config.get("k8s.path", "/data").rstrip("/")
        self.context = config.get("k8s.context")

    def _command(self, script, *args, stdin=False):
        command = ["kubectl"]
        if self.context:
            command += ["--context", self.context]
        command += ["-n", self.namespace, "exec"]
        if stdin:
            command.append("-i")
        # Values are passed as positional parameters, never spliced into the script.
        return command + [self.pod, "--", "sh", "-c", script, "sh", *args]

    def _path(self, oid):
        return f"{self.root}/{object_key(oid)}"

    def exists(self, oid):
        command = self._command('if test -f "$1"; then echo yes; else echo no; fi',
                                self._path(oid))
        result = run(command)
        if result.returncode != 0:
            raise failure(command, result)
        return result.stdout.strip() == b"yes"

    def get(self, oid, destination):
        command = self._command('cat "$1"', self._path(oid))
        with open(destination, "wb") as handle:
            result = run(command, stdout=handle)
        if result.returncode != 0:
            raise failure(command, result)

    def put(self, oid, source):
        # Write to a temporary name and rename only if the whole object arrived intact.
        script = ('set -e; mkdir -p "${1%/*}"; t="$1.tmp.$$"; trap \'rm -f "$t"\' EXIT; '
                  'cat > "$t"; echo "$2  $t" | sha256sum -c - >/dev/null; mv "$t" "$1"')
        command = self._command(script, self._path(oid), oid, stdin=True)
        with open(source, "rb") as handle:
            result = run(command, stdin=handle)
        if result.returncode != 0:
            raise failure(command, result)


BACKENDS = {"artifactory": artifactory, "s3": S3, "k8s": Kubernetes}


def create(config):
    name = config.require("backend")
    if name not in BACKENDS:
        raise AgentError(f"unknown backend {name!r}; choose from {', '.join(BACKENDS)}")
    return BACKENDS[name](config)
