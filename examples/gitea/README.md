# Try the agent with Gitea

This deploys a throwaway Gitea and a cache to a Kubernetes cluster, creates a test user and
repository, and runs the end-to-end tests against them. You need no GitHub or cloud account.

**For testing only.** Gitea speaks plain HTTP, uses SQLite, and loses everything when its pod
is deleted.

## Requirements

- A Kubernetes cluster you may create a namespace, pods, a Secret and a 10 GiB volume in,
  and `kubectl` logged in to it
- The cluster must be able to pull `docker.gitea.com/gitea:28.4.0-rootless` and `busybox:1.37`
- `git`, `git-lfs`, `curl`, Python 3.11 or later, and Linux
- Port 3300 free on your machine

## Set up and test

Run from the root of this repository. The current kubectl context is used unless you set
`LFS_GITEA_CONTEXT`.

```sh
examples/gitea/setup.sh      # deploy, then create the user, token, repository and test file
examples/gitea/test.sh       # run the end-to-end tests (a few minutes)
```

`setup.sh` is safe to run again. Both scripts make Gitea reachable at
`http://127.0.0.1:3300` while they run. Test reports are written to `e2e-results/`.

Arguments to `test.sh` are passed to `tests/e2e.py`, for example:

```sh
examples/gitea/test.sh --suites transfer          # one suite
examples/gitea/test.sh --suites transfer --keep   # leave the pushed files for inspection
```

`examples/gitea/test.sh --cleanup` removes what `--keep` or interrupted runs left behind. It handles
**every** such run recorded in `e2e-results/`, with this example's settings, so use it only
if all of them came from this example.

## Use it by hand

In one terminal, keep Gitea reachable:

```sh
python3 examples/gitea/forward.py    # set LFS_GITEA_CONTEXT to use another context
```

In another, from the root of this repository:

```sh
agent=$PWD
export PATH="$agent:$PATH"
GIT_LFS_SKIP_SMUDGE=1 git clone \
    -c credential.helper= -c credential.helper="!'$agent/examples/gitea/credential.sh'" \
    http://127.0.0.1:3300/lfs-test/lfs-example.git /tmp/gitea-demo
cd /tmp/gitea-demo
git config include.path "$agent/examples/gitea/gitea.gitconfig"
git lfs pull
```

Then commit and push as usual. To confirm the agent is in use, run a push or pull with
`GIT_TRACE=1` and look for `starting transfer adapter "cache-agent"`. Warnings are written to
`.git/lfs/cache-agent.log`.

The two `-c` options make this clone, and only this clone, log in with the test token.
The token is kept in the Kubernetes Secret `gitea-test-login`, not in a file.

## Remove it

```sh
examples/gitea/setup.sh delete                                   # Gitea and its login
kubectl -n lfs-transfer-agent-test delete -f k8s/lfs-storage.yaml  # the cache and its data
kubectl delete namespace lfs-transfer-agent-test                 # only if nothing else is in it
```

## Files

| File | Purpose |
|------|---------|
| `gitea.yaml` | Namespace and Gitea pod, with LFS turned on |
| `gitea.gitconfig` | Agent settings for a clone |
| `setup.sh` | Deploy and prepare |
| `test.sh` | Run the end-to-end tests |
| `forward.py` | Make Gitea reachable on `127.0.0.1:3300` |
| `credential.sh` | Git credential helper that reads the test login from the cluster |
| `common.sh` | Shared by the scripts |

The cache's volume and pod come from [`k8s/lfs-storage.yaml`](../../k8s/lfs-storage.yaml).

## What the tests do differently here

- Only the `k8s` backend is run, over plain HTTP. Reports label this `HTTPS`. SSH is turned off.
- `expired` is left out.
- `storage-mode` expects the push to succeed. Unlike github.com, Gitea 28.4.0 accepts a branch
  whose LFS object it never received, so clones without the agent cannot fetch such files.

`forward.py` is used instead of `kubectl port-forward`, which exits when Gitea resets a
connection. That happens, for example, when two clients upload the same object at once.

To use the agent with your own Gitea, none of this is needed:
[configure a clone](../../README.md#configure-a-clone) as for any other server.
