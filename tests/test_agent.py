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
to=$(map "$4"); mkdir -p "$(dirname "$to")"; cp "$(map "$3")" "$to"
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


class FakeLFS(BaseHTTPRequestHandler):
    objects = {}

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
        self.objects[self.path.rsplit("/", 1)[1]] = self.rfile.read(int(self.headers["Content-Length"]))
        self.reply(b"")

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
