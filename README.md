# artifactory-gh-lfs-agent

A `git-lfs` custom transfer agent that keeps LFS objects in your own storage, in front of
GitHub's LFS storage.

- **Download:** read from storage; if the object is missing, fetch it from GitHub, verify
  it and save a copy to storage.
- **Upload:** by default, send to GitHub and storage. With
  `git config lfsagent.uploadMode storage`, send to storage only, which GitHub rejects
  (see [Limitations](#limitations)).

Objects are stored as `ab/cd/<sha256>`.

## Requirements

Python 3.11+, `git`, `git-lfs`, and the CLI for your backend, already configured:

| Backend       | CLI       | Where credentials live |
|---------------|-----------|------------------------|
| `artifactory` | `jf`      | `jf config add`        |
| `s3`          | `aws`     | AWS profile or environment |
| `k8s`         | `kubectl` | kubeconfig             |

GitHub credentials come from Git's credential helpers (HTTPS) or your SSH key.

## Setup

Run once per clone:

```sh
./setup-repo.sh path/to/clone artifactory local lfs-github-generic-local
./setup-repo.sh path/to/clone s3 my-bucket optional/prefix
./setup-repo.sh path/to/clone k8s my-namespace optional-context optional-pod
```

For a new clone, skip the automatic download first:

```sh
GIT_LFS_SKIP_SMUDGE=1 git clone <url> repo
./setup-repo.sh repo artifactory local lfs-github-generic-local
git -C repo lfs pull
```

Optional settings (`git config lfsagent.<name>`): `s3.endpointUrl` (MinIO and other
S3-compatible services), `s3.profile`, `s3.region`, `k8s.pod`, `k8s.path`,
`upstreamUrl` (full LFS endpoint, for example `https://host/org/repo.git/info/lfs`; it
overrides everything below).

The agent finds the Git server's LFS endpoint as `git-lfs` does: `lfs.url`, `lfs.pushurl`
or `remote.<name>.lfsurl` from Git config or `.lfsconfig`, else the remote's URL (HTTPS or
SSH, including a custom SSH port). For HTTPS it honors Git's `http.sslCAInfo`, `http.proxy`
(`http://` proxies only) and the usual proxy environment variables.

## GitHub Enterprise Server

Nothing in the agent is specific to github.com, but **it has only been tested with
github.com**. Git LFS must be enabled on the instance and the repository. A first check is a
clone, push and pull with the agent set up. `tests/e2e.py` assumes github.com.

For `k8s`, create the volume and helper pod first with `k8s/lfs-storage.yaml`.

To undo the setup:

```sh
git config --unset lfs.standalonetransferagent
```

## Example configs

Instead of `setup-repo.sh`, a clone can include one of the files in `examples/`:

```sh
git config include.path /absolute/path/to/examples/artifactory.gitconfig
```

`s3.gitconfig`, `k8s.gitconfig` (with `k8s-lfs-cache.yaml`) and `artifactory.gitconfig`
expect `git-lfs-storage-agent` on your `PATH`. To undo: `git config --unset include.path`.

## Troubleshooting

A broken cache does not stop downloads: they fall back to GitHub, and `git-lfs` does not
show the agent's warnings. They are recorded in the clone, so check:

```sh
cat "$(git rev-parse --git-dir)/lfs/storage-agent.log"
```

No file, or no new lines, means no problems were recorded.

## Limitations

- Caching happens only for clones that use the agent.
- `storage` upload mode does not work with github.com: it rejects the push (`GH008`)
  because it never received the file. Use it only for testing, or with a Git server that
  does not check for LFS objects; there, clones without the agent cannot fetch new files.
  GitHub Enterprise Server is untested, so assume it rejects these pushes too.
- Progress is reported once per file.
- File locking is not covered.

## Tests

```sh
python3 -m unittest discover -s tests
```

`tests/e2e.py` tests all three backends against the real `lfs-example` repository. It pushes
temporary branches, creates the Kubernetes namespace and pod if needed, and removes the
branches and cached objects afterwards. Each run leaves small objects in GitHub LFS storage.

```sh
python3 tests/e2e.py --all              # every suite and backend; one report
python3 tests/e2e.py                    # push/pull tests only, then remove what was created
python3 tests/e2e.py --keep             # leave the pushed files for inspection
python3 tests/e2e.py --cleanup          # remove what earlier runs left behind
```

Suites (`--suites`): `unit`, `transfer` (default), `large`, `invalid`, `expired`, `github`,
`storage-mode`. `--ssh` runs `transfer` over SSH, and `--backends artifactory s3 k8s minio`
chooses backends. `expired` takes about 17 minutes and creates, then removes, a service
account, a role and a MinIO user. Each run writes a report, with links and commands for new
files, to `e2e-results/`. See `python3 tests/e2e.py --help`.

To test against a running MinIO or other S3-compatible server instead of AWS:

```sh
export LFS_MINIO_ACCESS_KEY=... LFS_MINIO_SECRET_KEY=...
python3 tests/e2e.py --backends minio --minio-endpoint http://127.0.0.1:9000
```

The test creates the bucket (`lfs-cache` by default) if it is missing. The matching
config is `examples/minio.gitconfig`.

`examples/silo.yaml` runs such a server in the test namespace, using silo, a community
fork of MinIO. The comments at the top show how to create its login and reach it.
