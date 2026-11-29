"""Minimal client for the Git LFS batch API, as served by GitHub and GitHub Enterprise Server."""
import base64
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

from .util import AgentError, failure, git_config, run

MEDIA_TYPE = "application/vnd.git-lfs+json"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
SCP_RE = re.compile(r"(?P<host>[\w.-]+@[\w.-]+)[:/](?P<path>.+)")  # user@host:path
HOST_RE = re.compile(r"(?:[\w.-]+@)?[\w.-]+")


def ssh_target(url):
    """Split an SSH remote into (host, port or None, path)."""
    if url.startswith("ssh://"):
        parts = urllib.parse.urlsplit(url)
        host, path = parts.netloc.rsplit(":", 1)[0], parts.path.lstrip("/")
        try:
            port = parts.port
        except ValueError:
            host, port = "", None
    else:
        match = SCP_RE.fullmatch(url)
        host, port, path = (match["host"], None, match["path"]) if match else ("", None, "")
    if not HOST_RE.fullmatch(host) or host.startswith("-") or not path:
        raise AgentError("unsupported remote URL; set lfsagent.upstreamUrl")
    return host, port, path


def lfs_setting(key):
    """A setting from Git's configuration, else from the repository's .lfsconfig."""
    value = git_config(key)
    if value:
        return value
    top = run(["git", "rev-parse", "--show-toplevel"])
    sources = []
    if top.returncode == 0:
        path = os.path.join(top.stdout.decode().strip(), ".lfsconfig")
        if os.path.isfile(path):
            sources.append(["--file", path])
    # not checked out (yet): use the copy in the index, then in the last commit
    sources = sources or [["--blob", ":.lfsconfig"], ["--blob", "HEAD:.lfsconfig"]]
    for source in sources:
        result = run(["git", "config", *source, "--get", key])
        if result.returncode == 0:
            return result.stdout.decode().strip() or None
    return None


def url_setting(name, url, *options):
    """A Git `http.*` setting as it applies to this URL, or None."""
    result = run(["git", "config", *options, "--get-urlmatch", name, url])
    return result.stdout.decode().rstrip("\n") if result.returncode == 0 else None


def extra_headers(url):
    """The headers that Git's `http.extraHeader` settings add for this URL.

    As in git-lfs, the most specific `http.<url>.extraHeader` section wins over
    `http.extraHeader`. CI checkout steps often pass their token this way.
    """
    names = run(["git", "config", "--null", "--name-only", "--get-regexp",
                 r"^http\..+\.extraheader$"])
    sections = list(dict.fromkeys(
        name[len("http."):-len(".extraheader")]
        for name in names.stdout.decode().split("\0") if name))
    key = "http.extraheader"
    if sections:
        # Let Git do the URL matching: ask which section's marker applies to this URL.
        markers = []
        for index, section in enumerate(sections):
            markers += ["-c", f"http.{section}.lfsagentmatch={index}"]
        match = run(["git", *markers, "config", "--get-urlmatch", "http.lfsagentmatch", url])
        if match.returncode == 0:
            key = f"http.{sections[int(match.stdout)]}.extraheader"
    result = run(["git", "config", "--null", "--get-all", key])
    values = []
    for value in result.stdout.decode().split("\0")[:-1]:
        values = [*values, value] if value else []  # an empty value clears the list
    headers = {}
    for value in values:
        name, colon, content = value.partition(":")
        if colon and name.strip():
            headers[name.strip().title()] = content.strip()
    return headers


def action_headers(action, base, auth):
    """Headers for an action URL. Our login is only ever sent back to the host it is for."""
    headers = dict(action.get("header", {}))
    target, origin = urllib.parse.urlsplit(action["href"]), urllib.parse.urlsplit(base)
    has_auth = any(name.lower() == "authorization" for name in headers)
    if not has_auth and (target.scheme, target.netloc) == (origin.scheme, origin.netloc) \
            and "?" not in action["href"]:  # signed URLs reject a second credential
        headers.update(auth)
    return headers


def check_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOCAL_HOSTS):
        return url
    raise AgentError(f"refusing non-HTTPS URL for host {parts.hostname!r}")


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            # never send credentials to another host
            for name in ["Authorization", *extra_headers(req.full_url)]:
                new.remove_header(name.capitalize())  # urllib's spelling of header names
        return new


def opener_for(url):
    """Honor Git's certificate and proxy settings; the system's apply otherwise."""
    handlers = [_Redirects]
    cafile = os.environ.get("GIT_SSL_CAINFO") or url_setting("http.sslCAInfo", url, "--type=path")
    if cafile:
        context = ssl.create_default_context()  # keeps the system's certificates too
        try:
            context.load_verify_locations(cafile=cafile)
        except OSError as error:
            raise AgentError(f"cannot load http.sslCAInfo {cafile}: {error}") from None
        handlers.append(urllib.request.HTTPSHandler(context=context))
    proxy = url_setting("http.proxy", url)
    if proxy is not None:  # empty means "no proxy"
        if proxy and "://" not in proxy:
            proxy = "http://" + proxy
        if proxy and not proxy.startswith("http://"):  # the value may hold a password
            raise AgentError("only http:// proxies are supported in http.proxy")
        scheme = urllib.parse.urlsplit(url).scheme
        handlers.append(urllib.request.ProxyHandler({scheme: proxy} if proxy else {}))
    return urllib.request.build_opener(*handlers)


def _open(url, method="GET", headers=None, data=None):
    request = urllib.request.Request(check_url(url), data=data, method=method,
                                     headers=headers or {})
    try:
        return opener_for(url).open(request, timeout=120)
    except urllib.error.HTTPError as error:
        host = urllib.parse.urlsplit(url).hostname  # the full URL may carry a signature
        raise AgentError(f"{method} on {host} returned HTTP {error.code}") from None
    except urllib.error.URLError as error:
        raise AgentError(f"cannot reach {urllib.parse.urlsplit(url).hostname}: {error.reason}") from None


class GitHubLFS:
    def __init__(self, remote):
        """`remote` is the remote name or URL that git-lfs reports."""
        self.override = git_config("lfsagent.upstreamUrl")
        self.remote = remote

    def _address(self, operation):
        """Return (URL, whether it is already an LFS URL), in git-lfs's order of preference."""
        upload = operation == "upload"
        known = run(["git", "remote", "get-url", *(["--push"] if upload else []), "--", self.remote])
        keys = ["lfs.pushurl"] if upload else []
        keys.append("lfs.url")
        if known.returncode == 0:  # a named remote
            if upload:
                keys.append(f"remote.{self.remote}.lfspushurl")
            keys.append(f"remote.{self.remote}.lfsurl")
        for key in keys:
            url = lfs_setting(key)
            if url:
                return url, True
        return (known.stdout.decode().strip() if known.returncode == 0 else self.remote), False

    def _endpoint(self, operation):
        """Return (LFS base URL, authentication headers)."""
        url, is_lfs = (self.override, True) if self.override else self._address(operation)
        if url.startswith(("https://", "http://")):
            base = url.rstrip("/")
            if not is_lfs:
                base = base.removesuffix(".git") + ".git/info/lfs"
            extra = extra_headers(check_url(base))
            if "Authorization" in extra:  # as with Git, no credential helper is needed
                return base, extra
            return base, {**self._basic_auth(base), **extra}
        host, port, path = ssh_target(url)
        command = ["ssh", *(["-p", str(port)] if port else []), host,
                   "git-lfs-authenticate", path, operation]
        result = run(command)
        if result.returncode != 0:
            raise failure(command, result)
        reply = json.loads(result.stdout)
        return reply["href"].rstrip("/"), reply.get("header", {})

    def _basic_auth(self, url):
        """Ask Git's credential helpers (for example `gh`) for a login."""
        parts = urllib.parse.urlsplit(check_url(url))
        query = f"protocol={parts.scheme}\nhost={parts.netloc.rpartition('@')[2]}\n\n"
        result = run(["git", "credential", "fill"], input=query.encode(),
                     env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        if result.returncode != 0:
            return {}
        fields = dict(line.split("=", 1) for line in result.stdout.decode().splitlines() if "=" in line)
        if "password" not in fields:
            return {}
        token = f"{fields.get('username', '')}:{fields['password']}".encode()
        return {"Authorization": "Basic " + base64.b64encode(token).decode()}

    def _batch(self, operation, oid, size):
        base, auth = self._endpoint(operation)
        body = json.dumps({"operation": operation, "transfers": ["basic"],
                           "objects": [{"oid": oid, "size": size}]}).encode()
        headers = {"Accept": MEDIA_TYPE, "Content-Type": MEDIA_TYPE, **auth}
        with _open(f"{base}/objects/batch", "POST", headers, body) as response:
            result = json.load(response)["objects"][0]
        if "error" in result:
            raise AgentError(f"GitHub LFS: {result['error'].get('message', 'error')}")
        # "authenticated": true means the action needs no credentials of ours.
        return result.get("actions", {}), base, {} if result.get("authenticated") else auth

    def download(self, oid, size, destination):
        actions, base, auth = self._batch("download", oid, size)
        if "download" not in actions:
            raise AgentError("GitHub LFS offered no download for this object")
        action = actions["download"]
        with _open(action["href"], headers=action_headers(action, base, auth)) as response, \
                open(destination, "wb") as handle:
            while chunk := response.read(1 << 20):
                handle.write(chunk)

    def upload(self, oid, size, source):
        actions, base, auth = self._batch("upload", oid, size)
        if "upload" not in actions:
            return  # GitHub already has it
        try:
            action = actions["upload"]
            headers = {"Content-Type": "application/octet-stream",
                       **action_headers(action, base, auth), "Content-Length": str(size)}
            headers.pop("Transfer-Encoding", None)
            with open(source, "rb") as handle:
                _open(action["href"], "PUT", headers, handle).close()
            if "verify" in actions:
                verify = actions["verify"]
                headers = {"Accept": MEDIA_TYPE, "Content-Type": MEDIA_TYPE,
                           **action_headers(verify, base, auth)}
                body = json.dumps({"oid": oid, "size": size}).encode()
                _open(verify["href"], "POST", headers, body).close()
        except AgentError:
            # When two clients upload one object at once, a server may fail one of them
            # (Gitea answers HTTP 500) although it now has the object.
            if not self._has(oid, size):
                raise

    def _has(self, oid, size):
        try:
            return "upload" not in self._batch("upload", oid, size)[0]
        except AgentError:
            return False
