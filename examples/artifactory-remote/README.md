# Try the read-only remote mode with Artifactory

In this mode Artifactory fills the cache itself. A Generic **remote** repository points at
the LFS objects of one Git repository, and fetches an object the first time somebody asks
for it. The agent only reads from Artifactory; pushes go to the Git server alone.

```
download:  agent -> Artifactory remote repository -> Git server (only if not cached yet)
upload:    agent -> Git server
```

Compare this with the [normal mode](../artifactory/README.md), where the agent stores
objects in a local repository:

| | `local` (default) | `remote` |
|---|---|---|
| Who fills the cache | The agent, on pushes and cache misses | Artifactory, on first download |
| Clients need write access to Artifactory | Yes | No, read is enough |
| Artifactory needs a Git credential | No | Yes, one that can read the repository |
| Artifactory must reach the Git server | No | Yes |
| One Artifactory repository can serve | Many Git repositories | One Git repository |

## Requirements

The Git server must return an object from a plain `GET` of a URL that ends in its id,
because that is all a remote repository can do. **Only Gitea has been tested.** Gitea
serves objects at `<server>/<owner>/<repo>.git/info/lfs/objects/<id>`. This is not part of
the Git LFS specification, and github.com is not known to offer such a URL, so use the
normal mode there.

Otherwise as for the [Artifactory example](../artifactory/README.md#requirements). The
`jf rt curl` command that the agent uses here also needs `curl` on the client.

## Set up and test

Run from the root of this repository.

```sh
examples/artifactory-remote/setup.sh   # the Artifactory example, plus the remote repository
examples/artifactory-remote/test.sh    # push and pull through it
```

`setup.sh` is safe to run again. After setting up the [Artifactory
example](../artifactory/README.md#set-up-and-test) it:

1. Adds a Service, so that Artifactory can reach Gitea inside the cluster.
2. Creates a read-only Gitea token and the remote repository `lfs-example-remote`, which
   stores that token. Each run adds a new token to the test Gitea.
3. Reads the test file through the remote repository.

`test.sh` pushes a temporary `lfs-agent-test/*` branch to the test Gitea, removes it
afterwards, and checks that:

- a push goes to Gitea and puts nothing in Artifactory
- pulls are served by Artifactory, which keeps the object
- a pull falls back to Gitea when Artifactory cannot be used
- `uploadMode=storage` is refused

To use it by hand, follow [the Artifactory
example](../artifactory/README.md#use-it-by-hand), but include
`examples/artifactory-remote/artifactory.gitconfig`. The cached objects are in
`lfs-example-remote-cache`.

If Artifactory does not become ready, see
[troubleshooting](../artifactory/README.md#troubleshooting).

## Use your own Artifactory

Create a Generic remote repository with:

| Setting | Value |
|---------|-------|
| URL | `https://<git server>/<owner>/<repo>.git/info/lfs/objects` |
| User name and password | A login or token that can only read that repository |
| Bypass HEAD requests | On. Gitea answers `HEAD` with 404, and Artifactory would give up |
| Missed retrieval cache period | 0, so that an object pushed just after a miss is found |

Then, in each clone:

```sh
~/git-lfs-cache-agent/setup-repo.sh <clone> artifactory <server-id> <remote repository> remote
```

Anyone who can read the remote repository can get that Git repository's LFS objects through
the stored credential, whatever their own access on the Git server. Set the Artifactory
permissions to match.

The example creates its repository by editing Artifactory's global configuration, because
Artifactory OSS has no REST API for that. On a server you care about, use the web interface.

## Remove it

```sh
examples/artifactory-remote/setup.sh delete   # the remote repository and the Service
examples/artifactory/setup.sh delete          # Artifactory
examples/gitea/setup.sh delete                # Gitea
```

## Files

| File | Purpose |
|------|---------|
| `gitea-service.yaml` | In-cluster name for the test Gitea |
| `artifactory.gitconfig` | Agent settings for a clone |
| `remote_repo.py` | Create or remove the remote repository |
| `setup.sh` | Deploy and prepare |
| `test.sh` | Push and pull checks |
| `common.sh` | Shared by the scripts |
