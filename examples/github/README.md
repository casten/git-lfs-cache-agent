# Try the agent with github.com

This creates a private test repository under your GitHub account, deploys a cache to a
Kubernetes cluster, and runs the end-to-end tests against them.

**What it leaves on GitHub.** The repository stays until you delete it. Every object the
tests upload stays in its LFS storage, counts against your account's LFS quota and cannot be
deleted one by one. Each full run adds a few MB.

## Requirements

- The [GitHub CLI](https://cli.github.com/) `gh`, logged in (`gh auth login`) with
  permission to create repositories
- A Kubernetes cluster you may create a namespace, a pod and a 10 GiB volume in, and
  `kubectl` logged in to it; it must be able to pull `busybox:1.37`
- `git`, `git-lfs` and Python 3.11 or later, on Linux

## Set up and test

Run from the root of this repository.

```sh
examples/github/setup.sh    # create the repository and test file, deploy the cache
examples/github/test.sh     # run the end-to-end tests (a few minutes)
```

The repository is `<your login>/lfs-agent-trial`. To use another name or an organization,
set `LFS_GITHUB_REPO=owner/name` for both scripts. They only use a repository that
`setup.sh` created, which they recognize by its description. The current kubectl context is
used unless you set `LFS_K8S_CONTEXT`.

`setup.sh` pushes one 1 MB file to `main`. The tests then push only to `lfs-agent-test/*`
branches and remove them afterwards. Git logs in with your `gh` login; no config file is
changed.

Arguments to `test.sh` are passed to `tests/e2e.py`:

```sh
examples/github/test.sh --suites transfer          # one suite
examples/github/test.sh --suites transfer --keep   # leave the pushed files for inspection
examples/github/test.sh --suites large             # 100 MB, left out by default
```

`examples/github/test.sh --cleanup` removes what `--keep` or interrupted runs left behind.
It handles **every** such run recorded in `e2e-results/`, with this example's settings, so
use it only if all of them came from this example.

## Use it by hand

From the root of this repository, replacing `OWNER`:

```sh
agent=$PWD
export PATH="$agent:$PATH"
GIT_LFS_SKIP_SMUDGE=1 gh repo clone OWNER/lfs-agent-trial /tmp/github-demo
cd /tmp/github-demo
git config include.path "$agent/examples/github/github.gitconfig"
git lfs pull
```

This assumes Git is already set up to log in to GitHub (`gh auth setup-git` does that). To
confirm the agent is in use, run a push or pull with `GIT_TRACE=1` and look for
`starting transfer adapter "cache-agent"`.

## Remove it

```sh
gh repo delete OWNER/lfs-agent-trial    # first: gh auth refresh -s delete_repo
kubectl -n lfs-transfer-agent-test delete -f k8s/lfs-storage.yaml    # the cache and its data
```

The cache pod and volume are shared with the other examples.

## What the tests leave out

Only the `k8s` backend is run, over HTTPS. `large` and `expired` are left out, and SSH is
not tried. Without a revoked token in `LFS_REVOKED_GITHUB_TOKEN`, the `github` suite does
not test one.
