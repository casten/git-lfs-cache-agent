# Try the agent with Artifactory

This deploys a throwaway Artifactory OSS to a Kubernetes cluster as the cache, next to the
[test Gitea](../gitea/README.md) as the Git server, and runs the end-to-end tests against
them. You need no GitHub, cloud or JFrog account, and no Artifactory license key.

**For testing only.** It is a single node (not a high-availability cluster), speaks plain
HTTP, logs in as `admin`, and loses everything when its pod is deleted.

Here the agent stores objects in Artifactory itself. To have Artifactory fetch them from the
Git server instead, see the [read-only remote mode](../artifactory-remote/README.md).

## Requirements

- Everything the [Gitea example requires](../gitea/README.md#requirements)
- The JFrog CLI, `jf` (tested with 2.134.0)
- Room in the cluster for Artifactory: the pod requests 2 GiB of memory and is limited to
  6 GiB (it used about 4.5 GiB when tested)
- The cluster must be able to pull
  `releases-docker.jfrog.io/jfrog/artifactory-oss:7.161.26` (about 2 GB to download) and
  `postgres:17-alpine`
- Port 8182 free on your machine, as well as Gitea's 3300

Artifactory is JFrog's software, used under JFrog's license terms. The scripts accept no
agreement on your behalf.

## Set up and test

Run from the root of this repository. The current kubectl context is used unless you set
`LFS_GITEA_CONTEXT`.

```sh
examples/artifactory/setup.sh    # deploy Gitea and Artifactory, and configure them
examples/artifactory/test.sh     # run the end-to-end tests (a few minutes)
```

`setup.sh` is safe to run again. It needs no steps in either web interface:

1. Sets up the Gitea example.
2. Stores random passwords in the Secret `artifactory-secrets` and deploys Artifactory with
   PostgreSQL.
3. Replaces Artifactory's default admin password with the random one. Until this step the
   new instance has the default login, reachable from inside the cluster.
4. Writes a JFrog CLI configuration with the server id `lfs-example`, in
   `~/.config/git-lfs-cache-agent/jf-example` (or `LFS_ARTIFACTORY_JF_HOME`). It holds the
   admin password. Your own `jf` configuration is not touched.

Objects are cached in `example-repo-local`, a Generic repository that a new Artifactory
already has.

Arguments to `test.sh` are passed to `tests/e2e.py`:

```sh
examples/artifactory/test.sh --suites transfer          # one suite
examples/artifactory/test.sh --suites transfer --keep   # leave the pushed files for inspection
```

`examples/artifactory/test.sh --cleanup` removes what `--keep` or interrupted runs left behind. It handles
**every** such run recorded in `e2e-results/`, with this example's settings, so use it only
if all of them came from this example.

## Use it by hand

In two terminals, from the root of this repository, keep both servers reachable. If you do
not use the current context, set `LFS_GITEA_CONTEXT` for the first and add `--context` to
the second:

```sh
python3 examples/gitea/forward.py
```

```sh
kubectl -n lfs-transfer-agent-test port-forward --address 127.0.0.1 pod/artifactory 8182:8082
```

In a third:

```sh
agent=$PWD
export PATH="$agent:$PATH"
export JFROG_CLI_HOME_DIR="$HOME/.config/git-lfs-cache-agent/jf-example"
GIT_LFS_SKIP_SMUDGE=1 git clone \
    -c credential.helper= -c credential.helper="!'$agent/examples/gitea/credential.sh'" \
    http://127.0.0.1:3300/lfs-test/lfs-example.git /tmp/artifactory-demo
cd /tmp/artifactory-demo
git config include.path "$agent/examples/artifactory/artifactory.gitconfig"
git lfs pull
jf rt search 'example-repo-local/*' --server-id=lfs-example   # the cached object
```

`JFROG_CLI_HOME_DIR` must be set wherever this clone pushes or pulls. To use the web
interface at <http://127.0.0.1:8182>, log in as `admin` with the password in the Secret.

## Troubleshooting

### The pod stays at 1/2 on Ubuntu 26.04

Artifactory repeats `Cluster join: Retry`, and PostgreSQL logs `Permission denied` when it
tries to signal its own processes. Check the host's kernel log:

```sh
sudo journalctl -k | grep 'apparmor="DENIED" operation="signal"'
```

Entries with `peer="cri-containerd.apparmor.d//&unconfined"` mean that you have hit
[containerd issue 14485](https://github.com/containerd/containerd/issues/14485). It affects
other containers on the host too, not only this example. It was seen here with k3s
v1.37.2+k3s1 on kernel 7.0.0-44.

The [fix](https://github.com/containerd/containerd/pull/14487) was merged in November 2026,
but was in no containerd or k3s release when this was written. Upgrade if one has it by
now. Until then, what worked here was loading a host copy of containerd's
[default profile](https://github.com/containerd/containerd/blob/release/2.3/contrib/apparmor/template.go),
filled in under the name `cri-containerd.apparmor.d`, that includes these two rules:

```
signal (send,receive) peer=cri-containerd.apparmor.d//&unconfined,
ptrace (trace,tracedby,read,readby) peer=cri-containerd.apparmor.d//&unconfined,
```

Save it as `/etc/apparmor.d/cri-containerd.apparmor.d`, load it with
`sudo apparmor_parser -r`, then delete the Artifactory pod and run `setup.sh` again.
containerd leaves an already loaded profile alone, so **remove the file and reboot once
your containerd has the fix**, or its later profile changes will not apply.

## Remove it

```sh
examples/artifactory/setup.sh delete   # Artifactory, its passwords and the jf configuration
examples/gitea/setup.sh delete         # Gitea
```

The [Gitea example](../gitea/README.md#remove-it) explains how to remove the rest.

## Files

| File | Purpose |
|------|---------|
| `artifactory.yaml` | Pod running Artifactory OSS and PostgreSQL |
| `artifactory.gitconfig` | Agent settings for a clone |
| `setup.sh` | Deploy and prepare |
| `test.sh` | Run the end-to-end tests |
| `admin_password.py` | Replace the default admin password |
| `common.sh` | Shared by the scripts |

## What the tests do differently here

As in the [Gitea example](../gitea/README.md#what-the-tests-do-differently-here), except
that the `artifactory` backend is run. `expired` is left out: it is written for another
Artifactory setup, and has not been tried with this one.

`artifactory-secrets` and the database are only as protected as your cluster. To use your
own Artifactory instead, none of this is needed: see
[prepare a backend](../../README.md#prepare-a-backend).
