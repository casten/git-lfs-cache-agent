import hashlib
import io
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from lfs_agent import agent, github, storage, util
from lfs_agent.util import AgentError, object_key

DATA = b"hello large file\x00\xff" * 1000
OID = hashlib.sha256(DATA).hexdigest()

FAKE_AWS = r'''#!/bin/sh
# Stand-in for the two AWS CLI commands used; "buckets" are directories in $FAKE_ROOT.
while [ "${1#--}" != "$1" ]; do shift 2; done
if [ "$1" = s3api ]; then
    test -f "$FAKE_ROOT/$4/$6" && exit 0
    echo "An error occurred (404) when calling the HeadObject operation: Not Found" >&2
    exit 254
fi
map() { case $1 in s3://*) echo "$FAKE_ROOT/${1#s3://}" ;; *) echo "$1" ;; esac; }
to=$(map "$4"); mkdir -p "$(dirname "$to")"
cp "$(map "$3")" "$to.$$" && mv "$to.$$" "$to"  # like S3, replace an object in one step
'''

FAKE_KUBECTL = r'''#!/bin/sh
# Stand-in for `kubectl exec`: run the command after "--" on this machine.
while [ "$1" != "--" ]; do shift; done
shift
exec "$@"
'''


class Settings:
    def __init__(self, **values):
        self.values = {key.replace("_", "."): value for key, value in values.items()}

    def get(self, name, default=None):
        return self.values.get(name, default)

    def require(self, name):
        return self.values[name]


class Memory:
    read_only = False

    def __init__(self):
        self.objects = {}

    def exists(self, oid):
        return oid in self.objects

    def get(self, oid, destination):
        with open(destination, "wb") as handle:
            handle.write(self.objects[oid])

    def put(self, oid, source):
        with open(source, "rb") as handle:
            self.objects[oid] = handle.read()


class FakeUpstream(Memory):
    def download(self, oid, size, destination):
        if oid not in self.objects:
            raise AgentError("not on GitHub")
        self.get(oid, destination)

    def upload(self, oid, size, source):
        self.put(oid, source)


class Temp(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.dir = holder.name
        self.source = self.write("source", DATA)

    def write(self, name, data, mode=0o644):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as handle:
            handle.write(data)
        os.chmod(path, mode)
        return path

    def read(self, path):
        with open(path, "rb") as handle:
            return handle.read()


class Transfers(Temp):
    def test_download_pulls_through_once(self):
        store, upstream = Memory(), FakeUpstream()
        upstream.objects[OID] = DATA
        path = agent.download(store, upstream, OID, len(DATA), self.dir)
        self.assertEqual(self.read(path), DATA)
        self.assertEqual(store.objects[OID], DATA)
        upstream.objects.clear()
        agent.download(store, upstream, OID, len(DATA), self.dir)

    def test_corrupt_storage_is_not_returned(self):
        store, upstream = Memory(), FakeUpstream()
        store.objects[OID] = b"damaged"
        upstream.objects[OID] = DATA
        self.assertEqual(self.read(agent.download(store, upstream, OID, len(DATA), self.dir)), DATA)

    def test_corrupt_upstream_is_rejected_and_not_cached(self):
        store, upstream = Memory(), FakeUpstream()
        upstream.objects[OID] = b"damaged"
        with self.assertRaises(AgentError):
            agent.download(store, upstream, OID, len(DATA), self.dir)
        self.assertEqual(store.objects, {})

    def test_upload_modes(self):
        for mode, expected in (("both", {OID: DATA}), ("storage", {})):
            store, upstream = Memory(), FakeUpstream()
            agent.upload(store, upstream, mode, OID, len(DATA), self.source)
            self.assertEqual(store.objects, {OID: DATA})
            self.assertEqual(upstream.objects, expected)

    def test_cache_failures_are_logged_to_a_file(self):
        class Broken(Memory):
            def exists(self, oid):
                raise AgentError("cache is\ndown")

            def put(self, oid, source):
                raise AgentError("still down")

        upstream = FakeUpstream()
        upstream.objects[OID] = DATA
        path = os.path.join(self.dir, "agent.log")
        with mock.patch.object(util, "log_file", path), mock.patch("sys.stderr", io.StringIO()):
            agent.download(Broken(), upstream, OID, len(DATA), self.dir)
        lines = self.read(path).decode().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("storage read failed, using GitHub: cache is down", lines[0])
        self.assertIn("could not cache", lines[1])

    def test_protocol_reports_errors_per_object(self):
        out = io.StringIO()
        lines = [json.dumps(m) for m in (
            {"event": "init", "operation": "download", "remote": "origin"},
            {"event": "download", "oid": "../../etc/passwd", "size": 1},
            {"event": "download", "oid": OID, "size": len(DATA)},
            {"event": "terminate"})]
        store = Memory()
        store.objects[OID] = DATA
        with mock.patch.object(storage, "create", return_value=store), \
                mock.patch.object(agent, "GitHubLFS"), \
                mock.patch.object(agent, "start_log"), \
                mock.patch("sys.stderr", io.StringIO()), \
                mock.patch.object(agent, "temp_dir", return_value=tempfile.mkdtemp(dir=self.dir)):
            agent.serve(lines, out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(replies[0], {})
        self.assertIn("error", replies[1])
        self.assertEqual([r["event"] for r in replies[2:]], ["progress", "complete"])
        self.assertNotIn("error", replies[3])


# A "jf" that serves "rt curl" from $FAKE_ROOT and refuses everything else.
FAKE_JF = '''#!/bin/sh
echo "$@" >>"$FAKE_ROOT/jf.log"
[ "$1 $2 $3" = "rt curl -XGET" ] || exit 9
file="$FAKE_ROOT/$4"
shift 4
[ -f "$file" ] || { echo "curl: (22) 404" >&2; exit 1; }
while [ "$1" != -o ]; do shift; done
cat "$file" >"$2"
'''


class RemoteRepository(Temp):
    def setUp(self):
        super().setUp()
        self.write("jf", FAKE_JF.encode(), 0o755)
        env = mock.patch.dict(os.environ, {"FAKE_ROOT": self.dir,
                                           "PATH": f"{self.dir}:{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)
        self.store = storage.create(Settings(backend="artifactory", artifactory_mode="remote",
                                             artifactory_repo="remote",
                                             artifactory_server="s"))
        os.mkdir(os.path.join(self.dir, "remote"))

    def commands(self):
        path = os.path.join(self.dir, "jf.log")
        return self.read(path).decode().splitlines() if os.path.exists(path) else []

    def download(self, upstream):
        return agent.download(self.store, upstream, OID, len(DATA), self.dir)

    def test_an_object_is_read_by_its_id_alone(self):
        self.write(f"remote/{OID}", DATA)
        self.assertEqual(self.read(self.download(FakeUpstream())), DATA)
        self.assertEqual(len(self.commands()), 1)
        self.assertIn(f"rt curl -XGET remote/{OID} ", self.commands()[0])

    def test_a_failed_or_damaged_read_uses_the_git_server_and_writes_nothing(self):
        upstream = FakeUpstream()
        upstream.objects[OID] = DATA
        for content in (None, b"damaged"):
            if content:
                self.write(f"remote/{OID}", content)
            with mock.patch.object(agent, "log") as log:
                self.assertEqual(self.read(self.download(upstream)), DATA)
            self.assertEqual(log.call_count, 1)
        self.assertEqual([c.split()[1] for c in self.commands()], ["curl", "curl"])

    def test_an_upload_goes_to_the_git_server_only(self):
        upstream = FakeUpstream()
        agent.upload(self.store, upstream, "both", OID, len(DATA), self.source)
        self.assertEqual(upstream.objects, {OID: DATA})
        self.assertEqual(self.commands(), [])

    def test_settings_that_cannot_work_are_refused(self):
        values = {"lfsagent.backend": "artifactory", "lfsagent.artifactory.repo": "r",
                  "lfsagent.artifactory.server": "s"}
        for extra, message in (
                ({"lfsagent.artifactory.mode": "remote", "lfsagent.uploadMode": "storage"},
                 "can be written to"),
                ({"lfsagent.artifactory.mode": "virtual"}, "'local' or 'remote'")):
            settings = {**values, **extra}
            out = io.StringIO()
            with mock.patch.object(agent.Config, "get",
                                   lambda _, name, default=None:
                                   settings.get(f"lfsagent.{name}", default)), \
                    mock.patch.object(agent.Config, "flag", return_value=False), \
                    mock.patch.object(agent, "start_log"), \
                    mock.patch("sys.stderr", io.StringIO()):
                agent.serve([json.dumps({"event": "init"})], out)
            self.assertIn(message, json.loads(out.getvalue())["error"]["message"])


class Unreachable:
    read_only = False

    def exists(self, oid):
        raise AgentError("cache unreachable")


class OptionalCache(Temp):
    def test_a_cache_failure_fails_the_upload_by_default(self):
        with self.assertRaises(AgentError):
            agent.upload(Unreachable(), FakeUpstream(), "both", OID, len(DATA), self.source)

    def test_an_optional_cache_failure_is_only_logged(self):
        upstream = FakeUpstream()
        with mock.patch.object(agent, "log") as log:
            agent.upload(Unreachable(), upstream, "both", OID, len(DATA), self.source, True)
        self.assertEqual(upstream.objects, {OID: DATA})
        self.assertIn("cache unreachable", log.call_args[0][0])

    def test_the_cache_is_never_optional_in_storage_mode(self):
        with self.assertRaises(AgentError):
            agent.upload(Unreachable(), FakeUpstream(), "storage", OID, len(DATA),
                         self.source, True)

    def test_the_setting_is_read_as_a_git_boolean(self):
        config = os.path.join(self.dir, "config")
        env = {"GIT_CONFIG_GLOBAL": config, "GIT_CONFIG_NOSYSTEM": "1", "GIT_DIR": self.dir}
        with mock.patch.dict(os.environ, env):
            self.assertFalse(agent.Config().flag("cacheOptional"))
            for value, expected in (("true", True), ("yes", True), ("false", False)):
                self.write("config", f"[lfsagent]\n\tcacheOptional = {value}\n".encode())
                self.assertIs(agent.Config().flag("cacheOptional"), expected)
            self.write("config", b"[lfsagent]\n\tcacheOptional = maybe\n")
            with self.assertRaises(AgentError):
                agent.Config().flag("cacheOptional")


class ExtraHeaders(Temp):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.path.join(self.dir, "config"),
                                           "GIT_CONFIG_NOSYSTEM": "1", "GIT_DIR": self.dir})
        env.start()
        self.addCleanup(env.stop)

    def configure(self, text):
        self.write("config", text.encode())

    def test_only_matching_urls_get_the_header(self):
        self.configure('[http "https://git.example/"]\n extraheader = AUTHORIZATION: basic abc\n')
        self.assertEqual(github.extra_headers("https://git.example/o/r.git/info/lfs"),
                         {"Authorization": "basic abc"})
        self.assertEqual(github.extra_headers("https://storage.example/object"), {})

    def test_most_specific_section_wins_and_empty_values_reset(self):
        self.configure('[http]\n extraheader = X-All: 1\n'
                       '[http "https://git.example/o/"]\n extraheader = X-Old: 1\n'
                       ' extraheader =\n extraheader = X-Org: 2\n extraheader = X-More: 3\n'
                       '[http "https://git.example/"]\n extraheader = X-Host: 4\n')
        self.assertEqual(github.extra_headers("https://git.example/o/r"),
                         {"X-Org": "2", "X-More": "3"})
        self.assertEqual(github.extra_headers("https://git.example/p/r"), {"X-Host": "4"})
        self.assertEqual(github.extra_headers("https://other.example/"), {"X-All": "1"})

    def test_an_authorization_header_replaces_the_credential_helper(self):
        self.configure('[http "https://git.example/"]\n extraheader = AUTHORIZATION: basic abc\n')
        client = github.GitHubLFS("origin")
        client.override = "https://git.example/o/r.git/info/lfs"
        with mock.patch.object(client, "_basic_auth") as helper:
            base, auth = client._endpoint("download")
        helper.assert_not_called()
        self.assertEqual(auth, {"Authorization": "basic abc"})
        signed = {"href": "https://storage.example/object?signature=1"}
        self.assertEqual(github.action_headers(signed, base, auth), {})

    def test_headers_are_not_forwarded_to_another_host(self):
        self.configure('[http "https://git.example/"]\n extraheader = X-Secret: abc\n')
        request = github.urllib.request.Request(
            "https://git.example/a", headers={"X-Secret": "abc", "Authorization": "basic abc"})
        handler = github._Redirects()
        away = handler.redirect_request(request, None, 302, "", {}, "https://other.example/b")
        self.assertEqual(away.headers, {})
        same = handler.redirect_request(request, None, 302, "", {}, "https://git.example/b")
        self.assertEqual(len(same.headers), 2)


class CommandBackends(Temp):
    def setUp(self):
        super().setUp()
        self.write("aws", FAKE_AWS.encode(), 0o755)
        self.write("kubectl", FAKE_KUBECTL.encode(), 0o755)
        env = mock.patch.dict(os.environ, {"FAKE_ROOT": self.dir,
                                           "PATH": f"{self.dir}:{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)

    def round_trip(self, store):
        self.assertFalse(store.exists(OID))
        store.put(OID, self.source)
        self.assertTrue(store.exists(OID))
        target = os.path.join(self.dir, "out")
        store.get(OID, target)
        self.assertEqual(self.read(target), DATA)

    def test_s3(self):
        self.round_trip(storage.S3(Settings(s3_bucket="bucket", s3_prefix="/pre/",
                                            s3_endpointUrl="http://localhost:9000")))
        self.assertTrue(os.path.exists(f"{self.dir}/bucket/pre/{object_key(OID)}"))

    def kubernetes(self):
        return storage.Kubernetes(Settings(k8s_namespace="ns", k8s_path=f"{self.dir}/data dir"))

    def test_k8s(self):
        self.round_trip(self.kubernetes())

    def test_k8s_rejects_a_damaged_upload(self):
        store = self.kubernetes()
        with self.assertRaises(AgentError):
            store.put(OID, self.write("bad", b"damaged"))
        self.assertFalse(store.exists(OID))
        self.assertEqual(os.listdir(os.path.dirname(store._path(OID))), [])


def together(*functions):
    """Run functions in parallel threads and return what each one raised, or None."""
    raised = [None] * len(functions)

    def call(index, function):
        try:
            function()
        except Exception as error:
            raised[index] = error

    threads = [threading.Thread(target=call, args=item) for item in enumerate(functions)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads), "an upload hung"
    return raised


class BothMissing:
    """A store whose two users both look, and find nothing, before either one writes."""

    read_only = False

    def __init__(self, store, barrier):
        self.store, self.barrier, self.puts = store, barrier, 0

    def exists(self, oid):
        found = self.store.exists(oid)
        self.barrier.wait(30)
        return found

    def put(self, oid, source):
        self.puts += 1
        self.store.put(oid, source)


class SimultaneousUploads(CommandBackends):
    """Two agents uploading the same file at once."""

    # the inherited single-agent tests already run in CommandBackends
    test_s3 = test_k8s = test_k8s_rejects_a_damaged_upload = None

    def race(self, make_store):
        barrier = threading.Barrier(2)
        stores = [BothMissing(make_store(), barrier) for _ in range(2)]
        upstream = FakeUpstream()
        errors = together(*(lambda s=s: agent.upload(s, upstream, "both", OID, len(DATA),
                                                     self.source) for s in stores))
        self.assertEqual(errors, [None, None])
        self.assertEqual([s.puts for s in stores], [1, 1])  # both really wrote
        target = os.path.join(self.dir, "out")
        stores[0].store.get(OID, target)
        self.assertEqual(self.read(target), DATA)

    def test_s3_both_write(self):
        self.race(lambda: storage.S3(Settings(s3_bucket="bucket")))

    def test_k8s_both_write(self):
        self.race(self.kubernetes)
        self.assertEqual(os.listdir(os.path.dirname(self.kubernetes()._path(OID))), [OID])

    def writer(self, store):
        """Start the script that stores an object, leaving its input open."""
        script = []
        done = subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch.object(storage, "run",
                               lambda command, **kwargs: script.extend(command) or done):
            store.put(OID, self.source)
        process = subprocess.Popen(script, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.kill)
        return process

    def feed(self, process, data):
        process.stdin.write(data)
        process.stdin.flush()

    def finish(self, process, data):
        self.feed(process, data)
        process.stdin.close()
        return process.wait(30)

    def test_k8s_interleaved_writes_do_not_mix(self):
        store, half = self.kubernetes(), len(DATA) // 2
        first, second = self.writer(store), self.writer(store)
        self.feed(first, DATA[:half])
        self.feed(second, DATA[:half])
        self.assertFalse(store.exists(OID))  # half-written objects are never visible
        self.assertEqual(self.finish(second, DATA[half:]), 0)
        self.assertEqual(self.finish(first, DATA[half:]), 0)
        self.assertEqual(self.read(store._path(OID)), DATA)
        self.assertEqual(os.listdir(os.path.dirname(store._path(OID))), [OID])

    def test_k8s_a_failing_writer_does_not_harm_the_other(self):
        for failing_last in (False, True):
            store = storage.Kubernetes(Settings(k8s_namespace="ns",
                                                k8s_path=f"{self.dir}/data{failing_last}"))
            good, bad = self.writer(store), self.writer(store)
            self.feed(good, DATA[:100])
            self.feed(bad, DATA[:100])
            if failing_last:
                self.assertEqual(self.finish(good, DATA[100:]), 0)
                self.assertNotEqual(self.finish(bad, b"cut short"), 0)
            else:
                self.assertNotEqual(self.finish(bad, b"cut short"), 0)
                self.assertEqual(self.finish(good, DATA[100:]), 0)
            self.assertEqual(self.read(store._path(OID)), DATA)
            self.assertEqual(os.listdir(os.path.dirname(store._path(OID))), [OID])

    def test_both_upload_to_the_git_server(self):
        FakeLFS.objects.clear()
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLFS)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/lfs"
        barrier, send = threading.Barrier(2), github._open

        def both_asked_first(target, method="GET", headers=None, data=None):
            if method == "PUT":
                barrier.wait(30)  # both were told to upload before either one did
            return send(target, method, headers, data)

        with mock.patch.object(github, "git_config", return_value=url), \
                mock.patch.object(github.GitHubLFS, "_basic_auth", return_value={}), \
                mock.patch.object(github, "_open", both_asked_first):
            clients = [github.GitHubLFS("origin") for _ in range(2)]
            errors = together(*(lambda c=c: c.upload(OID, len(DATA), self.source)
                                for c in clients))
        self.assertEqual(errors, [None, None])
        self.assertEqual(FakeLFS.objects, {OID: DATA})


class SimultaneousDownloads(CommandBackends):
    """Two agents downloading the same file at once."""

    test_s3 = test_k8s = test_k8s_rejects_a_damaged_upload = None  # run in CommandBackends

    def download_twice(self, stores, upstream):
        """Both download into their own directory; returns what the agents logged."""
        log = os.path.join(self.dir, "agent.log")
        paths = {}

        def one(number, store):
            workdir = tempfile.mkdtemp(dir=self.dir)
            paths[number] = agent.download(store, upstream, OID, len(DATA), workdir)

        with mock.patch.object(util, "log_file", log), mock.patch("sys.stderr", io.StringIO()):
            errors = together(*(lambda n=n, s=s: one(n, s) for n, s in enumerate(stores)))
        self.assertEqual(errors, [None, None])
        self.assertEqual([self.read(paths[0]), self.read(paths[1])], [DATA, DATA])
        return self.read(log).decode() if os.path.exists(log) else ""

    def both_miss(self, make_store):
        barrier = threading.Barrier(2)
        stores = [BothMissing(make_store(), barrier) for _ in range(2)]
        upstream = FakeUpstream()
        upstream.objects[OID] = DATA
        self.assertEqual(self.download_twice(stores, upstream), "")  # caching did not fail
        self.assertEqual([s.puts for s in stores], [1, 1])  # both fetched and cached it
        target = os.path.join(self.dir, "out")
        stores[0].store.get(OID, target)
        self.assertEqual(self.read(target), DATA)

    def both_hit(self, make_store):
        make_store().put(OID, self.source)
        # an empty upstream: a fall-back to it would fail
        self.assertEqual(self.download_twice([make_store(), make_store()], FakeUpstream()), "")

    def s3(self):
        return storage.S3(Settings(s3_bucket="bucket"))

    def test_s3_both_miss(self):
        self.both_miss(self.s3)

    def test_k8s_both_miss(self):
        self.both_miss(self.kubernetes)

    def test_s3_both_hit(self):
        self.both_hit(self.s3)

    def test_k8s_both_hit(self):
        self.both_hit(self.kubernetes)


class SameClone(CommandBackends):
    """Two agent processes working in one clone, as with two pushes started from it."""

    test_s3 = test_k8s = test_k8s_rejects_a_damaged_upload = None  # run in CommandBackends

    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.dir, "repo")
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        for key, value in (("backend", "k8s"), ("k8s.namespace", "ns"),
                           ("k8s.path", f"{self.dir}/data"), ("uploadMode", "storage")):
            subprocess.run(["git", "-C", self.repo, "config", f"lfsagent.{key}", value], check=True)

    def start(self, operation):
        program = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "git-lfs-cache-agent")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        process = subprocess.Popen([program], cwd=self.repo, env=env, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.kill)
        self.send(process, event="init", operation=operation, remote="origin")
        self.assertEqual(json.loads(process.stdout.readline()), {})
        return process

    def send(self, process, **message):
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def complete(self, process):
        while True:
            reply = json.loads(process.stdout.readline())
            if reply["event"] == "complete":
                self.assertNotIn("error", reply)
                return reply

    def end(self, process):
        self.send(process, event="terminate")
        process.stdin.close()
        self.assertEqual(process.wait(30), 0)

    def test_two_uploads(self):
        first, second = self.start("upload"), self.start("upload")
        for process in (first, second):  # both are working before either is read
            self.send(process, event="upload", oid=OID, size=len(DATA), path=self.source)
        for process in (first, second):
            self.complete(process)
            self.end(process)
        self.assertEqual(self.read(f"{self.dir}/data/{object_key(OID)}"), DATA)

    def test_one_agent_finishing_leaves_the_others_files(self):
        storage.Kubernetes(Settings(k8s_namespace="ns",
                                    k8s_path=f"{self.dir}/data")).put(OID, self.source)
        first, second = self.start("download"), self.start("download")
        self.send(first, event="download", oid=OID, size=len(DATA))
        path = self.complete(first)["path"]
        self.send(second, event="download", oid=OID, size=len(DATA))
        other = self.complete(second)["path"]
        self.assertNotEqual(path, other)
        self.end(second)  # removes its temporary files while the first is still running
        self.assertEqual(self.read(path), DATA)
        self.assertFalse(os.path.exists(other))
        self.end(first)


class FakeLFS(BaseHTTPRequestHandler):
    objects = {}
    fail_put = None  # "stored" or "lost": answer HTTP 500 to uploads

    def log_message(self, *args):
        pass

    def reply(self, body, status=200):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/verify"):
            return self.reply(b"", 200 if request["oid"] in self.objects else 404)
        operation, item = request["operation"], request["objects"][0]
        href = f"http://127.0.0.1:{self.server.server_port}/obj/{item['oid']}"
        actions = {}
        if operation == "download":
            actions = {"download": {"href": href}}
        elif item["oid"] not in self.objects:
            actions = {"upload": {"href": href}, "verify": {"href": href + "/verify"}}
        self.reply(json.dumps({"objects": [{**item, "actions": actions}]}).encode())

    def do_PUT(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        if self.fail_put != "lost":
            self.objects[self.path.rsplit("/", 1)[1]] = data
        self.reply(b"", 500 if self.fail_put else 200)

    def do_GET(self):
        self.reply(self.objects[self.path.rsplit("/", 1)[1]])


class Upstream(Temp):
    def test_batch_upload_and_download(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLFS)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/lfs"
        with mock.patch.object(github, "git_config", return_value=url), \
                mock.patch.object(github.GitHubLFS, "_basic_auth", return_value={}):
            client = github.GitHubLFS("origin")
            client.upload(OID, len(DATA), self.source)
            client.upload(OID, len(DATA), self.source)  # already there
            target = os.path.join(self.dir, "out")
            client.download(OID, len(DATA), target)
        self.assertEqual(self.read(target), DATA)

    def test_failed_upload_that_the_server_has_anyway_succeeds(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLFS)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/lfs"
        with mock.patch.object(github, "git_config", return_value=url), \
                mock.patch.object(github.GitHubLFS, "_basic_auth", return_value={}):
            client = github.GitHubLFS("origin")
            with mock.patch.dict(FakeLFS.objects, clear=True), \
                    mock.patch.object(FakeLFS, "fail_put", "lost"), \
                    self.assertRaisesRegex(AgentError, "HTTP 500"):
                client.upload(OID, len(DATA), self.source)
            with mock.patch.dict(FakeLFS.objects, clear=True), \
                    mock.patch.object(FakeLFS, "fail_put", "stored"):
                client.upload(OID, len(DATA), self.source)

    def test_login_stays_on_its_host(self):
        auth = {"Authorization": "Basic x"}
        base = "https://github.com/a/b.git/info/lfs"
        for href, expected in (("https://github.com/verify", auth),
                               ("https://objects.example.com/x", {}),
                               ("http://github.com/x", {}),
                               ("https://github.com/x?sig=1", {})):
            self.assertEqual(github.action_headers({"href": href}, base, auth), expected, href)

    def test_plain_http_is_refused(self):
        with self.assertRaises(AgentError):
            github.check_url("http://example.com/")


class Answer(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.seen.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


class GitSettings(Temp):
    """The parts of Git's configuration that matter when talking to a Git server."""

    def setUp(self):
        super().setUp()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith("GIT_") and not k.lower().endswith("_proxy")}
        clean.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://ghe.example.com/org/repo")

    def git(self, *args):
        subprocess.run(["git", *args], check=True, capture_output=True)

    def base(self, operation="download", remote="origin"):
        with mock.patch.object(github.GitHubLFS, "_basic_auth", return_value={}):
            return github.GitHubLFS(remote)._endpoint(operation)[0]

    def serve(self, context=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        if context:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            server.handle_error = lambda *args: None  # the refused handshake is expected
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_endpoint_comes_from_the_remote(self):
        self.assertEqual(self.base(), "https://ghe.example.com/org/repo.git/info/lfs")
        self.git("remote", "set-url", "--push", "origin", "https://push.example.com/org/repo.git")
        self.assertEqual(self.base("upload"), "https://push.example.com/org/repo.git/info/lfs")

    def test_lfsconfig_and_git_config_override_the_remote(self):
        with open(".lfsconfig", "w") as handle:
            handle.write("[lfs]\n\turl = https://lfs.example.com/api\n")
        self.assertEqual(self.base(), "https://lfs.example.com/api")
        self.assertEqual(self.base("upload"), "https://lfs.example.com/api")
        self.git("add", ".lfsconfig")
        os.remove(".lfsconfig")  # as during a clone, before the checkout
        self.assertEqual(self.base(), "https://lfs.example.com/api")
        self.git("config", "lfs.url", "https://mine.example.com/lfs")
        self.assertEqual(self.base(), "https://mine.example.com/lfs")
        self.git("config", "lfs.pushurl", "https://write.example.com/lfs")
        self.assertEqual(self.base("upload"), "https://write.example.com/lfs")
        self.assertEqual(self.base(), "https://mine.example.com/lfs")

    def test_per_remote_lfs_url(self):
        self.git("config", "remote.origin.lfsurl", "https://other.example.com/lfs")
        self.assertEqual(self.base(), "https://other.example.com/lfs")

    def test_ssh_targets(self):
        for url, expected in (
                ("git@ghe.example.com:org/repo.git", ("git@ghe.example.com", None, "org/repo.git")),
                ("ssh://git@ghe.example.com/org/repo", ("git@ghe.example.com", None, "org/repo")),
                ("ssh://git@ghe.example.com:2222/org/repo",
                 ("git@ghe.example.com", 2222, "org/repo"))):
            self.assertEqual(github.ssh_target(url), expected, url)
        for url in ("ssh://-oProxyCommand=x/repo", "ssh://git@host:bad/repo", "/local/path"):
            with self.assertRaises(AgentError, msg=url):
                github.ssh_target(url)

    def test_custom_ssh_port_is_passed_to_ssh(self):
        reply = subprocess.CompletedProcess([], 0, b'{"href": "https://h/lfs", "header": {}}', b"")
        real, commands = github.run, []

        def fake(args, **kwargs):
            if args[0] != "ssh":
                return real(args, **kwargs)
            commands.append(args)
            return reply

        self.git("remote", "set-url", "origin", "ssh://git@ghe.example.com:2222/org/repo")
        with mock.patch.object(github, "run", fake):
            self.assertEqual(self.base(), "https://h/lfs")
        self.assertEqual(commands, [["ssh", "-p", "2222", "git@ghe.example.com",
                                     "git-lfs-authenticate", "org/repo", "download"]])

    def test_git_proxy_is_used(self):
        Answer.seen = []
        self.git("config", "http.proxy", f"127.0.0.1:{self.serve()}")
        with github._open("http://localhost:1/through-proxy") as response:
            self.assertEqual(response.read(), b"ok")
        self.assertEqual(Answer.seen, ["http://localhost:1/through-proxy"])
        self.git("config", "http.proxy", "socks5://127.0.0.1:1")
        with self.assertRaises(AgentError):
            github._open("http://localhost:1/")

    @unittest.skipUnless(shutil.which("openssl"), "openssl is needed to make a certificate")
    def test_git_certificate_is_trusted(self):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-keyout", "key.pem", "-out", "cert.pem", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
                       check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain("cert.pem", "key.pem")
        url = f"https://127.0.0.1:{self.serve(context)}/"
        with self.assertRaises(AgentError):
            github._open(url)
        self.git("config", "http.sslCAInfo", os.path.abspath("cert.pem"))
        with github._open(url) as response:
            self.assertEqual(response.read(), b"ok")


if __name__ == "__main__":
    unittest.main()
