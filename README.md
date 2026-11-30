# git-lfs-cache-agent

![A hermit crab with an S3 shell, beside spare Kubernetes and Artifactory shells. Any storage will do.](docs/logo/banner.svg)

A `git-lfs` custom transfer agent that keeps LFS objects in storage you control, in front of
your Git server's LFS storage.

## Contents

1. [Purpose and benefits](#purpose-and-benefits)
2. [Supported Git providers and storage backends](#supported-git-providers-and-storage-backends)
3. [How it works](#how-it-works)
   - [Overview](#overview)
   - [Download](#download)
   - [Upload](#upload)
4. [Installation and configuration](#installation-and-configuration)
   - [Requirements](#requirements)
   - [Install](#install)
   - [Prepare a backend](#prepare-a-backend)
   - [Configure a clone](#configure-a-clone)
   - [Example config files](#example-config-files)
   - [Settings](#settings)
   - [Troubleshooting](#troubleshooting)
   - [Uninstall](#uninstall)
5. [Testing](#testing)
   - [Unit tests](#unit-tests)
   - [End-to-end tests](#end-to-end-tests)
   - [Adapting the tests to your systems](#adapting-the-tests-to-your-systems)
6. [Known issues and caveats](#known-issues-and-caveats)

## Purpose and benefits

Git LFS normally sends every large file transfer to the LFS storage of your Git server. With
this agent, a clone reads LFS objects from your own cache first and goes to the Git server
only when the cache does not have them. Git history, LFS pointer files and the everyday
`git` commands stay the same.

- **Offloads LFS download traffic from critical infrastructure** such as GitHub Enterprise
  Server, Gitea, Forgejo and GitLab CE. A download served by the cache sends no LFS transfer
  request to the Git server. This helps most where the same objects are fetched repeatedly,
  for example by CI runners and teams sharing large assets. Uploads still go to the Git
  server, as do the first download of an uncached object and all traffic from clones without
  the agent. Only github.com and Gitea have been tested so far
  (see [support](#supported-git-providers-and-storage-backends)).
- **Saves internet bandwidth and can speed up downloads.** With a cache on storage local to
  your clients, objects served from it do not cross your internet connection, and where your
  local network is faster than that connection, LFS downloads can finish sooner. The first
  download of an uncached object still comes from the Git server, and uploads still go there.
- **Mirrors objects into Artifactory**, where your organization's access control, retention
  and auditing for that repository apply to them.
  - **JFrog Xray** can scan artifacts in indexed repositories. Xray is only available with
    [commercial JFrog subscriptions](https://jfrog.com/xray/) (Pro X, Enterprise X or
    Enterprise+). Xray scanning of this cache has not been tested, and objects are stored
    under their hashes with no file extension, which may limit what it recognizes. An Xray
    download block does not stop a clone from getting the object: the agent treats it as a
    cache error and downloads from the Git server.
- **Redirectable backends.** You can easily change what type of service your cache uses:
  Artifactory, S3 (or an S3-compatible service) or a Kubernetes volume. It is a Git setting
  in each clone, so the repository and its history do not change. A new, empty cache fills
  itself as objects are requested.
- **Safe fallback for downloads.** Every download is checked against its SHA-256 object ID.
  If the cache is unreachable or holds a damaged object, the agent downloads from the Git
  server instead.

## Supported Git providers and storage backends

### Git providers

The agent talks to the Git server through the Git LFS batch API with the `basic` transfer,
over HTTPS or SSH (`git-lfs-authenticate`).

| Provider                 | Status |
|--------------------------|--------|
| github.com               | Tested, over HTTPS and SSH |
| GitHub Enterprise Server | **Not tested** |
| Gitea                    | Tested with 28.4.0, over HTTP with the Kubernetes cache ([try it](examples/gitea/README.md)); also with [Artifactory](examples/artifactory/README.md) |
| Forgejo                  | Not tested |
| GitLab CE                | Not tested |

The untested servers implement the same API, so they are expected to work, but treat that as
unconfirmed until you have tried a clone, push and pull. Git LFS must be enabled on the
server and the repository.

### Storage backends

| Backend       | Stores objects in | Accessed with | Credentials live in |
|---------------|-------------------|---------------|---------------------|
| `artifactory` | An Artifactory Generic repository | `jf` | `jf config add` |
| `s3`          | An AWS S3 bucket, or an S3-compatible service | `aws` | AWS profile or environment |
| `k8s`         | A PersistentVolumeClaim mounted in a helper pod | `kubectl exec` | kubeconfig |

For S3-compatible services, the tests use silo, a community fork of
MinIO. Other services, including MinIO itself, may work but are not covered here.

Every backend stores an object as `ab/cd/<sha256>`, under the configured prefix or path.

**Read-only Artifactory remote repository.** With `lfsagent.artifactory.mode = remote`, the
repository is a Generic *remote* one that fetches objects from the Git server itself. The
agent only reads from it, by `<sha256>` alone, and sends uploads to the Git server only.
This needs a Git server that serves each object by a plain `GET`; only Gitea has been
tested ([how it works, and an example](examples/artifactory-remote/README.md)).

## How it works

### Overview

`git-lfs` starts the agent and exchanges one JSON message per line with it. Because the agent
is configured as the *standalone* transfer agent, `git-lfs` hands it the transfers directly
instead of first asking the server where to move each object.

```mermaid
flowchart LR
    subgraph machine["Developer machine or CI runner"]
        git["git / git-lfs"] <-->|"JSON on stdin and stdout"| agent["git-lfs-cache-agent"]
    end

    agent <-->|"first choice"| cache
    agent <-->|"cache miss and uploads"| server["Git server LFS API<br/>(github.com, ...)"]

    subgraph cache["One storage backend per clone"]
        direction TB
        art["Artifactory<br/>via jf"]
        s3["S3 or compatible<br/>via aws"]
        k8s["Kubernetes volume<br/>via kubectl"]
    end

    git <-->|"commits and LFS pointers"| repo["Git repository on the server"]
```

### Download

```mermaid
sequenceDiagram
    participant L as git-lfs
    participant A as Agent
    participant C as Cache
    participant S as Git server

    L->>A: download (oid, size)
    A->>C: is the object there?
    alt cache hit with correct SHA-256
        C-->>A: object
    else miss, cache error or damaged object
        A->>S: batch request, then download
        S-->>A: object
        A->>A: verify SHA-256
        A->>C: save a copy (a failure is only logged)
    end
    A-->>L: path to the verified file
```

### Upload

```mermaid
sequenceDiagram
    participant L as git-lfs
    participant A as Agent
    participant S as Git server
    participant C as Cache

    L->>A: upload (oid, size, path)
    A->>A: verify SHA-256 of the local file
    opt uploadMode = both (default)
        A->>S: batch request, then upload if the server needs it
    end
    A->>C: is the object there?
    opt not in the cache
        A->>C: store it
    end
    A-->>L: complete, or an error for this object
```

With `uploadMode = storage`, objects go to the cache only. github.com rejects such pushes
(see [Known issues](#known-issues-and-caveats)).

### Finding the Git server

The agent finds the server's LFS endpoint as `git-lfs` does: `lfs.url`, `lfs.pushurl` (for
uploads) or `remote.<name>.lfsurl` from Git config or `.lfsconfig`, else the remote's URL
(HTTPS or SSH, including a custom SSH port). `lfsagent.upstreamUrl` overrides all of these.

For HTTPS, credentials come from Git's `http.extraHeader` settings (as set by many CI
checkout steps) or else Git's credential helpers. The agent also honors Git's
`http.sslCAInfo`, `http.proxy` (`http://` proxies only) and the usual proxy environment
variables. For SSH, it uses your SSH key.

## Installation and configuration

### Requirements

- Python 3.11 or later (no third-party packages)
- `git` and `git-lfs`
- The CLI for your backend (`jf`, `aws` or `kubectl`), already logged in
- Credentials that let you use the Git repository
- A POSIX system. It has only been run on Linux.

### Install

Clone this repository to a permanent location. There is nothing to build.

```sh
git clone https://github.com/casten/git-lfs-cache-agent ~/git-lfs-cache-agent
git lfs install
```

`setup-repo.sh` records the absolute path of the agent, so rerun it if you move the
directory. The [example config files](#example-config-files) expect the agent on your `PATH`:

```sh
export PATH="$HOME/git-lfs-cache-agent:$PATH"
```

### Prepare a backend

- **Artifactory:** create a Generic repository and run `jf config add <server-id>`. For the
  read-only mode, create a
  [remote repository](examples/artifactory-remote/README.md#use-your-own-artifactory) instead.
- **S3:** create a bucket and configure an AWS profile or environment credentials that can
  read and write it.
- **Kubernetes:** create the volume and helper pod, in an existing namespace:

  ```sh
  kubectl -n <namespace> apply -f k8s/lfs-storage.yaml
  ```

  This requests a 10 GiB volume and names the pod `lfs-storage`.

### Configure a clone

Run once per clone:

```sh
./setup-repo.sh <clone> artifactory <server-id> <repository> [local|remote]
./setup-repo.sh <clone> s3 <bucket> [prefix]
./setup-repo.sh <clone> k8s <namespace> [context] [pod]
```

For `k8s`, pass a context so that changing your current context cannot redirect the cache.

For a new clone, skip the automatic download so that the first download uses the agent:

```sh
GIT_LFS_SKIP_SMUDGE=1 git clone <url> repo
~/git-lfs-cache-agent/setup-repo.sh repo artifactory <server-id> <repository>
git -C repo lfs pull
```

To switch backends later, run `setup-repo.sh` again with the new one.

### Example config files

Instead of `setup-repo.sh`, a clone can include one of the files in `examples/`. Copy it
first and replace the server, bucket, namespace and profile values, which are specific to
the test setup.

```sh
git config include.path /absolute/path/to/my-cache.gitconfig
```

| File | Backend |
|------|---------|
| [`artifactory.gitconfig`](examples/artifactory.gitconfig) | Artifactory |
| [`s3.gitconfig`](examples/s3.gitconfig) | AWS S3 |
| [`minio.gitconfig`](examples/minio.gitconfig) | S3-compatible server |
| [`k8s.gitconfig`](examples/k8s.gitconfig) | Kubernetes, with [`lfs-storage.yaml`](k8s/lfs-storage.yaml) |
| [`github/`](examples/github/README.md) | A trial setup that creates a test repository on github.com, with a Kubernetes cache. Needs `gh` and a cluster |
| [`gitea/`](examples/gitea/README.md) | A complete trial setup: Gitea, a Kubernetes cache, scripts and tests. Needs only a cluster |
| [`artifactory/`](examples/artifactory/README.md) | A complete trial setup: Artifactory OSS as the cache, with that Gitea. Needs a cluster and `jf` |
| [`artifactory-remote/`](examples/artifactory-remote/README.md) | The same with a read-only remote repository, which fetches from Gitea itself |

### Settings

All are read with `git config lfsagent.<name>`.

| Name | Required | Default | Meaning |
|------|----------|---------|---------|
| `backend` | yes | | `artifactory`, `s3` or `k8s` |
| `uploadMode` | | `both` | `both` or `storage` |
| `cacheOptional` | | `false` | When `true`, a push succeeds even if the cache cannot store the object. The failure is logged. Applies to `both` upload mode only |
| `upstreamUrl` | | from the remote | Full LFS endpoint, such as `https://host/org/repo.git/info/lfs` |
| `artifactory.server` | for Artifactory | | `jf` server ID |
| `artifactory.repo` | for Artifactory | | Repository, optionally with a path |
| `artifactory.mode` | | `local` | `local`: the agent stores objects. `remote`: read-only, from a [remote repository](examples/artifactory-remote/README.md). `uploadMode=storage` is then refused |
| `s3.bucket` | for S3 | | Bucket name |
| `s3.prefix` | | none | Key prefix |
| `s3.endpointUrl` | | AWS | Endpoint of an S3-compatible service |
| `s3.profile` | | AWS CLI default | AWS CLI profile |
| `s3.region` | | AWS CLI default | Region |
| `k8s.namespace` | for Kubernetes | | Namespace of the storage pod |
| `k8s.context` | | current context | kubectl context |
| `k8s.pod` | | `lfs-storage` | Storage pod |
| `k8s.path` | | `/data` | Directory in the pod |

`setup-repo.sh` also sets `lfs.standalonetransferagent` and
`lfs.customtransfer.cache-agent.path`, which tell `git-lfs` to use the agent.

### Troubleshooting

A broken cache does not stop downloads: they fall back to the Git server. It does fail pushes,
unless the cache is [optional](#settings). `git-lfs` does not show the agent's warnings. They are recorded in the clone, so check:

```sh
cat "$(git rev-parse --git-dir)/lfs/cache-agent.log"
```

No file, or no new lines, means no problems were recorded.

### Uninstall

For a clone configured with `setup-repo.sh`:

```sh
git config --unset lfs.standalonetransferagent
```

For a clone that includes a config file:

```sh
git config --unset include.path
```

## Testing

### Unit tests

These need no accounts or services: the cloud CLIs and the LFS server are stand-ins.

```sh
python3 -m unittest discover -s tests
```

### End-to-end tests

[The GitHub example](examples/github/README.md) runs them against a new test repository on
github.com. To try them without accounts of your own, [the Gitea](examples/gitea/README.md) and
[Artifactory](examples/artifactory/README.md) examples deploy a throwaway server and cache to
a Kubernetes cluster and run the tests there.

`tests/e2e.py` runs against a real Git repository and real caches. **As shipped it points at
the author's systems, so [adapt it](#adapting-the-tests-to-your-systems) before running it.**
It pushes temporary `lfs-agent-test/*` branches, creates the Kubernetes namespace and pod if
needed, and removes the branches and cached objects afterwards. Objects sent to the Git
server's LFS storage stay there.

```sh
python3 tests/e2e.py                      # push/pull tests, then remove what was created
python3 tests/e2e.py --all                # every suite and backend, HTTPS and SSH
python3 tests/e2e.py --keep               # leave the pushed files for inspection
python3 tests/e2e.py --cleanup            # remove what earlier runs left behind
python3 tests/e2e.py --backends s3 --suites transfer invalid
```

| Suite (`--suites`) | What it checks |
|--------------------|----------------|
| `unit` | The unit tests |
| `transfer` (default) | Push, pull from the cache, pull from the server, cache-miss fallback |
| `large` | 100 MB push and pull through each cache (`--large-mb`) |
| `concurrent` | Simultaneous uploads of the same file |
| `concurrent-download` | Simultaneous downloads of the same file, cached and not cached |
| `same-clone` | Two pushes running at once from one clone |
| `optional-cache` | `cacheOptional` with a cache that cannot be used |
| `extra-header` | `http.extraHeader` as the only GitHub login |
| `invalid` | Missing or wrong cache credentials |
| `expired` | Expired cache credentials. Takes about 17 minutes, and creates then removes a service account, a role and a MinIO user |
| `github` | Missing or rejected GitHub login |
| `storage-mode` | `uploadMode=storage`, which github.com is expected to refuse and other servers to accept |

`--backends` chooses from `artifactory`, `s3` and `k8s` (the default) plus `minio`. `--ssh`
runs `transfer` over SSH. Each run writes a report to `e2e-results/`. See
`python3 tests/e2e.py --help`.

To test against a running S3-compatible server:

```sh
export LFS_MINIO_ACCESS_KEY=... LFS_MINIO_SECRET_KEY=...
python3 tests/e2e.py --backends minio --minio-endpoint http://127.0.0.1:9000
```

The test creates the bucket (`lfs-cache` by default, or `--minio-bucket`) if it is missing.
[`examples/silo.yaml`](examples/silo.yaml) runs such a server in the test namespace; the
comments at the top show how to create its login and reach it.

### Adapting the tests to your systems

**1. Use your own repository.** You need permission to push branches to it.

```sh
python3 tests/e2e.py --repo https://git.example.com/me/lfs-test.git --backends s3
```

Several suites also read a file that must already be on the default branch. Set
`LFS_E2E_FIXTURE` (its name) and `LFS_E2E_FIXTURE_OID` (its SHA-256) to an LFS file in your
repository. Add `--server-name` to name a server other than GitHub in the output.

**2. Point the backends at your caches.** The tests include `examples/<backend>.gitconfig`
and apply `k8s/lfs-storage.yaml`, so edit those files. To use another config file without
editing, name it in `LFS_E2E_<BACKEND>_CONFIG`, such as `LFS_E2E_ARTIFACTORY_CONFIG`.

| Backend | Change |
|---------|--------|
| `artifactory` | `server` and `repo` in `artifactory.gitconfig` |
| `s3` | `bucket`, `region`, `profile` and `prefix` in `s3.gitconfig`. Alternatively to the profile, export `LFS_TRANSFER_AGENT_ACCOUNT_KEY` and `LFS_TRANSFER_AGENT_ACCOUNT_SECRET` |
| `k8s` | `k8s.gitconfig` and `k8s/lfs-storage.yaml`; choose the cluster with `--context` |
| `minio` | `--minio-endpoint` and `--minio-bucket` |

**3. Update values written into the test code**, as far as the suites you run need them:

| Value | Where | Used by |
|-------|-------|---------|
| Namespace `lfs-transfer-agent-test` | `NAMESPACE` and `prepare()` in `tests/e2e_common.py` | `k8s`, `expired` |
| Pod `lfs-storage` | `prepare()` in `e2e_common.py`, `short_lived()` in `e2e_checks.py` | `k8s`, `expired` |
| Artifactory server `local` at `http://127.0.0.1:8082` | `short_lived()` | `expired` |
| Profile `lfs-transfer-agent`, region `us-east-2` | `short_lived()` | `expired` with `s3` |

**4. On a Git server other than github.com:**

- Gitea has been tested; [the example](examples/gitea/test.sh) shows the options used.
- Start with `--suites unit transfer large invalid`.
- The SSH URL is derived automatically for github.com only. Elsewhere, pass the SSH URL as
  `--repo` together with `--ssh`, and do not use `--all`.
- The `github` suite checks that a bad login is rejected using GitHub's or Gitea's API. On
  github.com it can use a revoked token from `LFS_REVOKED_GITHUB_TOKEN`.
- The `storage-mode` suite expects the `GH008` error on github.com and a successful push
  elsewhere.
- Report links assume GitHub's or Gitea's web URLs.

## Known issues and caveats

**Testing coverage**

- **GitHub Enterprise Server has not been tested.** Nor have Forgejo or GitLab.
- Gitea has been tested only as in the [Gitea](examples/gitea/README.md) and
  [Artifactory](examples/artifactory/README.md) examples: version 28.4.0 with SQLite, over
  plain HTTP on one Kubernetes cluster, with the `k8s` and `artifactory` caches. HTTPS, SSH,
  other databases and the other backends have not been tried with it.
- Not covered by the tests: credentials that expire partway through a transfer, large files
  to or from GitHub, and transfers from several machines or users at once.
- Windows and macOS have not been tested.

**Behavior**

- **By default, a broken cache fails pushes.** Downloads fall back to the Git server, but an
  upload is reported as failed if the object cannot be stored in the cache, even if the server
  already received it. To log the failure and let the push succeed instead, run
  `git config lfsagent.cacheOptional true`. The object is then cached the next time a clone
  using the agent downloads it.
- `storage` upload mode does not work with github.com: it rejects the push (`GH008`) because
  it never received the file. Use it only for testing, or with a Git server that does not
  check for LFS objects, such as Gitea 28.4.0; there, clones without the agent cannot fetch
  new files. Assume untested servers reject these pushes.
- Only clones configured to use the agent benefit from, or fill, the cache.
- Gitea 28.4.0 can answer HTTP 500 to one of two simultaneous uploads of the same new object.
  The agent then asks again, and reports success if Gitea has the object.
- Progress is reported once per file.
- File locking is not handled by the agent.
- The agent does not remove old objects. Manage retention and capacity in the backend.
- Each cache operation starts a `jf`, `aws` or `kubectl` process, which adds overhead for
  many small files.
- The `k8s` backend depends on a single helper pod and the Kubernetes API server for all
  data. It suits small teams or testing better than heavy traffic.

**Security**

- **Cache access bypasses the Git server's permissions.** Anyone who can read the cache can
  read the objects in it. Restrict it at least as tightly as the repositories it serves.
  An authentication proxy and cache could be added in front of the storage to enforce Git
  permissions; this project does not include one. Because objects are stored by hash alone,
  such a proxy would also need a way to know which repository a request is for.
- SHA-256 verification detects altered objects on download, but anyone with write access can
  delete them or fill the storage.

**Connectivity and authentication**

- Of Git's `http.*` settings, only `http.extraHeader`, `http.sslCAInfo` and `http.proxy` are
  applied. Others, such as client certificates, are not.
- `http.extraHeader` support is covered by unit tests, but has not been tried in a CI system.
- HTTPS credentials must come from `http.extraHeader` or a Git credential helper; the agent
  does not prompt.
- Plain `http://` Git LFS endpoints are refused, except on localhost.

## License

[MIT](LICENSE). The license does not cover the Git logo in the artwork under `docs/logo/`.

<sub>The banner includes an adaptation of the [Git logo](https://git-scm.com/community/logos) by
Jason Long, licensed [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/). This project is
not affiliated with or endorsed by the Git project or any storage vendor.</sub>
