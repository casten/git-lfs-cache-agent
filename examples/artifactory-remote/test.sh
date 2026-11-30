#!/bin/sh
# Push and pull through the read-only remote mode (after setup.sh). It pushes a temporary
# lfs-agent-test/* branch to the test Gitea and removes it afterwards.
set -eu
. "$(dirname "$0")/common.sh"
forward
art_forward
use_login
export JFROG_CLI_HOME_DIR="$art_jf_home"

work=$(mktemp -d)
branch=lfs-agent-test/remote-$(date +%Y%m%d-%H%M%S)-$$
pushed=
cleanup() {
    [ -z "$pushed" ] || git -C "$work/push" push -q origin --delete "$branch" ||
        echo "could not delete the branch $branch" >&2
    rm -rf "$work"
    kill ${art_pid-} ${forward_pid-} 2>/dev/null || true
}
trap cleanup EXIT

pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1" >&2; exit 1; }

clone() { # directory, then arguments for git clone
    directory=$work/$1
    shift
    GIT_LFS_SKIP_SMUDGE=1 git clone -q "$@" "$repo_url" "$directory"
    git -C "$directory" lfs install --local >/dev/null
    "$root/setup-repo.sh" "$directory" artifactory "$art_server" "$remote_repo" remote >/dev/null
}
cached() { # is the object in Artifactory's cache of the remote repository?
    [ "$(art_curl -o /dev/null -w '%{http_code}' \
        "$art_url/artifactory/api/storage/$remote_repo-cache/$oid")" = 200 ]
}
warnings() { cat "$work/$1/.git/lfs/cache-agent.log" 2>/dev/null || true; }
pulled() { [ "$(sha256sum <"$work/$1/remote.bin" | cut -d' ' -f1)" = "$oid" ]; }

clone push
git -C "$work/push" checkout -q -b "$branch"
git -C "$work/push" lfs track remote.bin >/dev/null
head -c 1048576 /dev/urandom >"$work/push/remote.bin"
oid=$(sha256sum <"$work/push/remote.bin" | cut -d' ' -f1)
git -C "$work/push" add .gitattributes remote.bin
git -C "$work/push" -c user.name="LFS agent test" -c user.email="$user@example.invalid" \
    commit -q -m "Add a file for the remote mode test"
git -C "$work/push" push -q origin "$branch"
pushed=yes
[ -z "$(warnings push)" ] || fail "the push logged: $(warnings push)"
! cached || fail "the push put the object in Artifactory"
pass "push goes to the Git server only"

for name in first second; do
    clone "$name" --branch "$branch"
    git -C "$work/$name" lfs pull
    pulled "$name" || fail "$name pull: wrong content"
    [ -z "$(warnings "$name")" ] || fail "$name pull did not use Artifactory: $(warnings "$name")"
    cached || fail "$name pull: Artifactory did not keep the object"
    pass "$name pull is served by Artifactory"
done

clone broken --branch "$branch"
git -C "$work/broken" config lfsagent.artifactory.server no-such-server
git -C "$work/broken" lfs pull
pulled broken || fail "pull without Artifactory: wrong content"
warnings broken | grep -q "storage read failed" || fail "the failed read was not logged"
pass "pull falls back to the Git server when Artifactory cannot be used"

git -C "$work/push" config lfsagent.uploadMode storage
head -c 1024 /dev/urandom >"$work/push/remote.bin"
git -C "$work/push" -c user.name="LFS agent test" -c user.email="$user@example.invalid" \
    commit -q -a -m "A change that must not be pushed"
! git -C "$work/push" push -q origin "$branch" 2>"$work/storage.err" ||
    fail "uploadMode=storage was accepted"
grep -q "can be written to" "$work/push/.git/lfs/cache-agent.log" ||
    fail "uploadMode=storage failed for another reason: $(cat "$work/storage.err")"
pass "uploadMode=storage is refused"
echo "All checks passed"
