#!/usr/bin/env python3
"""End-to-end test of the backends against a real GitHub repository and real caches.

Suites (choose with --suites; the default is transfer):
  transfer      push a new file on a test branch, pull it from the cache, from GitHub, and
                through the cache-miss fallback; over HTTPS, or SSH with --ssh
  unit          the unit tests
  large         100 MB push and pull through each cache
  concurrent    two uploads of the same file at once; adds one 1 MB object to GitHub LFS
  concurrent-download
                two downloads of the same file at once, cached and not cached
  same-clone    two pushes running at once from one clone
  optional-cache
                lfsagent.cacheOptional with a cache that cannot be used
  extra-header  http.extraHeader as the only GitHub login
  invalid       missing or wrong cache credentials
  expired       short-lived cache credentials, after they run out (about 17 minutes). This
                creates, then removes, a service account and role in the test namespace and
                a MinIO user.
  github        a GitHub login that is missing, or a rejected token
  storage-mode  uploadMode=storage: github.com is expected to refuse the push, other
                servers to accept it

    python3 tests/e2e.py --all                every suite and backend, HTTPS and SSH
    python3 tests/e2e.py                      transfer only, then remove what was created
    python3 tests/e2e.py --keep               leave the transfer files for inspection
    python3 tests/e2e.py --cleanup            remove what earlier runs left behind

The only thing written to the repository is branches named lfs-agent-test/*. GitHub keeps the
LFS objects of the transfer suite: they cannot be deleted one by one. Each run writes a report
and a record of what it created to e2e-results/.

The github suite uses the token in LFS_REVOKED_GITHUB_TOKEN if set, after checking that GitHub
rejects it, and otherwise a made-up one.

"minio" runs the s3 backend against a MinIO (or other S3-compatible) server that is already
running; it needs --backends minio or --all, and:
    export LFS_MINIO_ACCESS_KEY=... LFS_MINIO_SECRET_KEY=...
"""
import argparse
import glob
import json
import os
import shlex
import sys
import tempfile
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import e2e_checks as checks  # noqa: E402
from e2e_common import (BACKENDS, BRANCH_PREFIX, KEYS, OPTIONAL, REPO, RESULTS,  # noqa: E402
                        ROOT, attempt, check, leftovers, named, on_github_com, redact, remote_ref,
                        remove, save, web_branch_url,
                        scenario, sh, ssh_url, use_keys, web_url)

SUITES = ("unit", "transfer", "large", "concurrent",
          "concurrent-download", "same-clone", "optional-cache",
          "extra-header", "invalid", "expired", "github", "storage-mode")
DESCRIPTIONS = {
    "unit": "unit tests",
    "transfer": "push, cache pull, GitHub pull, cache-miss fallback",
    "large": "100 MB through the cache",
    "concurrent": "two uploads of the same file at once",
    "concurrent-download": "two downloads of the same file at once",
    "same-clone": "two pushes at once from one clone",
    "optional-cache": "cacheOptional with a broken cache",
    "extra-header": "http.extraHeader as the only GitHub login",
    "invalid": "missing or wrong cache credentials",
    "expired": "cache credentials after they expire",
    "github": "GitHub login missing or rejected",
    "storage-mode": "storage-only upload against GitHub",
}
CANNOT_VALIDATE = ["a credential that expires partway through a transfer",
                   "large files to or from GitHub (they would stay in its LFS storage)",
                   "transfers from several machines or users at once",
                   "http.extraHeader inside a real CI system"]


def inspect_commands(record):
    """(notes, commands) for looking at the cached object."""
    where, backend = record["location"], record["backend"]
    if backend == "artifactory":
        return ([f"In the Artifactory UI, browse to `{where['path']}`."],
                [f"jf rt search {where['path']} --server-id={where['server']}"])
    if backend == "k8s":
        context = f" --context {where['context']}" if where["context"] else ""
        return ([], [f"kubectl{context} -n {where['namespace']} exec {where['pod']} -- "
                     f"sha256sum {where['path']}"])
    key, secret = KEYS[backend]
    login = f'AWS_ACCESS_KEY_ID="${key}" AWS_SECRET_ACCESS_KEY="${secret}"'
    endpoint = f" --endpoint-url {where['endpoint']}" if where["endpoint"] else ""
    command = (f"{login} aws{endpoint} --region {where['region']} "
               f"s3 cp s3://{where['bucket']}/{where['key']} - | sha256sum")
    if backend == "s3":
        return ([f"[Open in the S3 console](https://{where['region']}.console.aws.amazon.com/s3/"
                 f"object/{where['bucket']}?region={where['region']}&prefix={where['key']})"],
                [command])
    commands = [command]
    if where["endpoint"] == "http://127.0.0.1:9000":  # the silo server in examples/silo.yaml
        secret_of = ("kubectl -n lfs-transfer-agent-test get secret silo-root "
                     "-o jsonpath='{{.data.{}}}' | base64 -d")
        commands = ["kubectl -n lfs-transfer-agent-test port-forward svc/silo 9000:9000 &",
                    f'export {key}="$({secret_of.format("MINIO_ROOT_USER")})"',
                    f'export {secret}="$({secret_of.format("MINIO_ROOT_PASSWORD")})"', command]
    return [], commands


def summarize(run):
    records = run["records"]
    web = web_url(run["repo"])

    def suite(r):
        return r.get("suite", "transfer")

    def transport(r):
        return r.get("transport", run.get("transport", "https")).upper()

    passed = sum(r["status"] == "PASS" for r in records)
    total = sum(len(r["checks"]) for r in records)
    good = sum(ok for r in records for _, ok in r["checks"])
    head_after = run.get("head_after") or "unknown"
    lines = [f"# LFS agent end-to-end test {run['id']}", "",
             f"**Overall: {'PASS' if passed == len(records) and records else 'FAIL'}** "
             f"({passed} of {len(records)} tests passed, {good} of {total} checks)", "",
             f"- Repository: {web}",
             f"- Run mode: {'keep transfer files for inspection' if run['mode'] == 'keep' else 'remove files after testing'}",
             f"- Writes to the repository: only branches named `{BRANCH_PREFIX}*`",
             f"- Default branch: `{run['head_before'][:7]}` before, `{head_after[:7]}` after",
             "", "## Summary", "",
             "| Suite | What it tests | Backend | Transport | Result | Checks |",
             "|---|---|---|---|---|---|"]
    for r in records:
        done = sum(ok for _, ok in r["checks"])
        lines.append(f"| {suite(r)} | {DESCRIPTIONS[suite(r)]} | {r.get('backend') or '-'} | "
                     f"{transport(r) if suite(r) != 'unit' else '-'} | {r['status']} | "
                     f"{done} of {len(r['checks'])} |")

    lines += ["", "## Not covered", "", "Cannot be validated here:", ""]
    lines += [f"- {item}" for item in CANNOT_VALIDATE]
    selected = run.get("selected")
    if selected:
        skipped = [f"suite `{name}`" for name in SUITES if name not in selected["suites"]]
        skipped += [f"backend {name}" for name in BACKENDS + OPTIONAL
                    if name not in selected["backends"]]
        skipped += [f"transfer over {name.upper()}" for name in ("https", "ssh")
                    if name not in selected["transports"]]
        if skipped:
            lines += ["", "Left out of this run:", ""] + [f"- {item}" for item in skipped]
    lines += ["", "SSH is only used by the transfer suite; the other suites use HTTPS."]

    lines += ["", "## Checks", ""]
    for r in records:
        name = ", ".join(filter(None, [suite(r), r.get("backend"),
                                       transport(r) if suite(r) == "transfer" else None]))
        lines += [f"### {name}: {r['status']}", ""]
        lines += [f"- {'ok' if ok else '**FAILED**'}: {what}" for what, ok in r["checks"]]
        lines += [f"- note: `{note}`" for note in r.get("notes", [])]
        if r.get("error"):
            lines += ["", "```", r["error"], "```"]
        lines.append("")

    transfers = [r for r in records if suite(r) == "transfer"]
    if transfers:
        lines += ["## New files on test branches", ""]
    for r in transfers:
        lines += [f"### {r['backend']} over {transport(r)}: `{r['file']}`", ""]
        if not r.get("commit"):
            lines += ["Nothing was created.", ""]
            continue
        lines += [f"- Branch: `{r['branch']}`", f"- SHA-256: `{r['oid']}`"]
        if r["branch_left"]:
            lines += [f"- On GitHub: [branch]({web_branch_url(r['repo'], r['branch'])}), "
                      f"[file]({web}/blob/{r['branch']}/{r['file']}), "
                      f"[commit]({web}/commit/{r['commit']})"]
        else:
            lines += ["- GitHub branch: removed"]
        if r.get("local_copy"):
            lines += [f"- Local copy: `{r['local_copy']}`"]
        if r["cache_left"]:
            notes, commands = inspect_commands(r)
            lines += ["- Cached object: left in place"] + [f"- {note}" for note in notes]
            lines += ["", "To inspect the cached object:", "", "```sh", *commands, "```"]
        else:
            lines += ["- Cached object: removed"]
        lines.append("")

    left = [r for r in records if leftovers(r)]
    lines += ["## Cleanup", ""]
    if left:
        names = ", ".join(f"{suite(r)}/{r.get('backend')}" for r in left)
        lines += [f"Something is still there for: {names}. To remove everything that earlier "
                  "runs left behind:", "", "```sh",
                  f"python3 {shlex.quote(os.path.join(ROOT, 'tests', 'e2e.py'))} --cleanup",
                  "```", ""]
        if any(r.get("backend") == "minio" for r in left):
            lines += ["For minio, first start the port-forward and export the login variables.", ""]
        branches = [r["branch"] for r in left if r.get("branch_left")]
        if branches:
            lines += ["To delete only the GitHub branches by hand:", "", "```sh",
                      f"git push {run['repo']} --delete " + " ".join(branches), "```", ""]
    else:
        lines += ["Nothing to clean up: test branches, cached test objects and temporary "
                  "credentials were removed.", ""]
    lines += ["Objects that suites push to GitHub stay in its LFS "
              "storage; they cannot be deleted one by one. Test servers and pods are left "
              "running.", ""]
    text = "\n".join(lines)
    text = named(text)
    path = os.path.join(RESULTS, f"{run['id']}.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path, text


class Runner:
    def __init__(self, args, work):
        self.args, self.work, self.environment = args, work, dict(os.environ)
        self.stamp = time.strftime("%Y%m%d-%H%M%S")
        self.run = {"id": self.stamp, "mode": "keep" if args.keep else "clean", "repo": args.repo,
                    "selected": {"suites": args.suites, "backends": list(args.backends),
                                 "transports": args.transports},
                    "head_before": remote_ref(args.repo, "HEAD") or "none", "records": []}

    def record(self, suite, backend=None, transport="https"):
        repo = ssh_url(self.args.repo) if transport == "ssh" else self.args.repo
        record = {"suite": suite, "backend": backend, "transport": transport, "repo": repo,
                  "context": self.args.context, "minio_endpoint": self.args.minio_endpoint,
                  "minio_bucket": self.args.minio_bucket, "checks": [], "notes": [], "oids": [],
                  "oid": None, "status": "FAIL", "branch_left": False, "cache_left": False}
        self.run["records"].append(record)
        return record

    def save(self):
        save(self.run)

    def directory(self, record):
        return os.path.join(self.work, f"{record['suite']}-{record['backend']}-{record['transport']}")

    def step(self, record, function, finish=True):
        """Run one test; record its result; remove what it made unless it is being kept."""
        use_keys(record["backend"], self.environment)
        print(f"\n== {record['suite']} {record['backend'] or ''} ({record['transport']})", flush=True)
        ok, result = False, None
        try:
            result = function()
            ok = True
        except Exception as error:
            record["error"] = redact(f"{error}")
            print(f"  FAILED: {record['error']}", flush=True)
        if finish or not ok:
            record["status"] = "PASS" if ok else "FAIL"
            keep = record["suite"] == "transfer" and self.args.keep
            if not keep and leftovers(record) and remove(record, self.work):
                record["status"] = "FAIL"
        else:
            record["status"] = "PENDING"
        self.save()
        return result

    def unit(self):
        record = self.record("unit")

        def function():
            result = attempt(sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
                             cwd=ROOT)
            summary = [line for line in result.stderr.splitlines() if line.startswith("Ran ")]
            record["notes"] += summary
            check(record, result.returncode == 0, "unit tests pass")

        self.step(record, function)

    def transfer(self):
        for transport in self.args.transports:
            for backend in self.args.backends:
                record = self.record("transfer", backend, transport)
                suffix = "-ssh" if transport == "ssh" else ""
                record["branch"] = f"{BRANCH_PREFIX}{backend}{suffix}-{self.stamp}"
                record["file"] = f"agent-test-{backend}{suffix}.bin"
                self.step(record, lambda: scenario(record, self.run, self.work))

    def per_backend(self, suite, function):
        for backend in self.args.backends:
            record = self.record(suite, backend)
            directory = self.directory(record)
            os.makedirs(directory)
            self.step(record, lambda: function(record, directory))

    def branch_suite(self, suite, backend, function):
        """A check that pushes a test branch of its own, removed afterwards."""
        record = self.record(suite, backend)
        record["branch"] = f"{BRANCH_PREFIX}{suite}-{backend}-{self.stamp}"
        directory = self.directory(record)
        os.makedirs(directory)
        self.step(record, lambda: function(record, directory, self.save))

    def github(self):
        backend = self.args.backends[0]
        # a revoked GitHub token must not be sent to some other server
        supplied = (self.environment.get(checks.REVOKED_VARIABLE)
                    if on_github_com(self.args.repo) else None)
        cases = [("missing", None, "no login"),
                 ("rejected", supplied or "ghp_" + "0" * 36,
                  "supplied revoked token" if supplied else "made-up token")]
        for case, token, label in cases:
            record = self.record("github", backend)
            record["notes"].append(f"login used: {label}")
            directory = self.directory(record) + case
            os.makedirs(directory)
            self.step(record, lambda: checks.github_login(record, directory, token, label))

    def storage_mode(self):
        record = self.record("storage-mode", self.args.backends[0])
        record["branch"] = f"{BRANCH_PREFIX}storage-mode-{self.stamp}"
        directory = self.directory(record)
        os.makedirs(directory)
        self.step(record, lambda: checks.storage_mode(record, directory, self.save))

    def expiry_start(self):
        pending = []
        for backend in self.args.backends:
            record = self.record("expired", backend)
            directory = self.directory(record)
            state = self.step(record, lambda: checks.expiry_start(record, directory, self.save),
                              finish=False)
            if state:
                pending.append((record, directory, state))
        return pending

    def expiry_finish(self, pending):
        if not pending:
            return
        until = max(state["expires"] for _, _, state in pending) + 120
        print(f"\n== waiting until {time.strftime('%H:%M:%S', time.localtime(until))} for the "
              "short-lived credentials to expire", flush=True)
        while time.time() < until:
            time.sleep(min(30, max(1, until - time.time())))
        for record, directory, state in pending:
            self.step(record, lambda: checks.expiry_finish(record, directory, state))

    def execute(self):
        suites = self.args.suites
        try:
            if "unit" in suites:
                self.unit()
            # Credentials are made first so that other suites run while they age.
            pending = self.expiry_start() if "expired" in suites else []
            if "transfer" in suites:
                self.transfer()
            if "large" in suites:
                self.per_backend("large", lambda r, d: checks.large(r, d, self.args.large_mb << 20))
            if "concurrent" in suites:  # the GitHub part is the same for every backend: once
                first = self.args.backends[0]
                self.per_backend("concurrent", lambda r, d: checks.concurrent(
                    r, d, r["backend"] == first))
            if "concurrent-download" in suites:
                self.per_backend("concurrent-download", lambda r, d: checks.concurrent_download(
                    r, d, self.stamp))
            if "same-clone" in suites:
                self.per_backend("same-clone", checks.same_clone)
            if "optional-cache" in suites:
                for backend in self.args.backends:
                    self.branch_suite("optional-cache", backend, checks.optional_cache)
            if "extra-header" in suites:  # independent of the cache: once
                self.branch_suite("extra-header", self.args.backends[0], checks.extra_header)
            if "invalid" in suites:
                self.per_backend("invalid", checks.invalid)
            if "github" in suites:
                self.github()
            if "storage-mode" in suites:
                self.storage_mode()
            self.expiry_finish(pending)
        finally:
            # Anything an interrupted run did not get to.
            for record in self.run["records"]:
                if record["status"] == "PENDING":
                    record["status"] = "FAIL"
                    use_keys(record["backend"], self.environment)
                    remove(record, self.work)
            use_keys(None, self.environment)
            self.run["head_after"] = remote_ref(self.args.repo, "HEAD") or "none"
            self.save()
            path, text = summarize(self.run)
            print(f"\n{text}\nReport saved to {path}")
        return all(r["status"] == "PASS" for r in self.run["records"])


def cleanup(work):
    environment = dict(os.environ)
    ok, found = True, False
    for path in sorted(glob.glob(os.path.join(RESULTS, "*.json"))):
        with open(path, encoding="utf-8") as handle:
            run = json.load(handle)
        pending = [r for r in run["records"] if leftovers(r)]
        for record in pending:
            found = True
            print(f"\n== run {run['id']}, {record.get('suite', 'transfer')} {record['backend']}")
            use_keys(record["backend"], environment)
            if remove(record, work):
                ok = False
            save(run)
        if pending:
            print(f"  updated report: {summarize(run)[0]}")
    use_keys(None, environment)
    if not found:
        print("Nothing recorded as left behind.")
    else:
        print("\nCleanup complete." if ok else "\nCleanup incomplete; see the messages above.")
    return ok


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--keep", action="store_true", help="leave transfer files for inspection")
    mode.add_argument("--cleanup", action="store_true", help="remove what earlier runs left behind")
    parser.add_argument("--all", action="store_true",
                        help="every suite and backend, transfer over HTTPS and SSH")
    parser.add_argument("--suites", nargs="+", choices=SUITES, default=["transfer"])
    parser.add_argument("--backends", nargs="+", choices=BACKENDS + OPTIONAL, default=BACKENDS)
    parser.add_argument("--ssh", action="store_true", help="transfer over SSH instead of HTTPS")
    parser.add_argument("--large-mb", type=int, default=100)
    parser.add_argument("--minio-endpoint", default="http://127.0.0.1:9000")
    parser.add_argument("--minio-bucket", default="lfs-cache")
    parser.add_argument("--repo", default=REPO)
    parser.add_argument("--context", help="kubectl context (default: the current one)")
    parser.add_argument("--server-name", help="what to call the Git server of --repo in "
                        "messages and the report, such as Gitea (default: GitHub)")
    args = parser.parse_args()
    server = args.server_name or ("GitHub" if on_github_com(args.repo) else "the Git server")
    os.environ["LFS_E2E_SERVER"] = server  # before the environment is saved for later suites
    args.transports = ["ssh"] if args.ssh else ["https"]
    if args.all:
        args.suites, args.backends = list(SUITES), BACKENDS + OPTIONAL
        args.transports = ["https", "ssh"]

    os.environ["PATH"] = ROOT + os.pathsep + os.environ["PATH"]  # the example configs rely on it
    os.environ.update(GIT_TERMINAL_PROMPT="0", PYTHONDONTWRITEBYTECODE="1", CI="true",
                      JFROG_CLI_REPORT_USAGE="false", JFROG_CLI_AVOID_NEW_VERSION_WARNING="true")
    with tempfile.TemporaryDirectory(prefix="lfs-e2e-") as work:
        if args.cleanup:
            ok = cleanup(work)
        else:
            if not args.context and ("k8s" in args.backends or "expired" in args.suites):
                args.context = sh("kubectl", "config", "current-context").strip()
            ok = Runner(args, work).execute()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
