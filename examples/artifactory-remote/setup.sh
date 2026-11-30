#!/bin/sh
# Set up the Artifactory example, then add a Generic remote repository that reads LFS
# objects from the test Gitea. Safe to run again.
#   examples/artifactory-remote/setup.sh           set up
#   examples/artifactory-remote/setup.sh delete    remove the remote repository and the
#                                                  Gitea Service (the rest stays)
set -eu
. "$(dirname "$0")/common.sh"

if [ "${1-}" = delete ]; then
    art_forward
    ADMIN_PASSWORD=$(art_password) python3 -B "$here/remote_repo.py" delete "$art_url" "$remote_repo"
    k delete service/gitea --ignore-not-found
    exit 0
fi

"$root/examples/artifactory/setup.sh"
kubectl --context "$LFS_GITEA_CONTEXT" apply -f "$here/gitea-service.yaml"
art_forward

# A new read-only token each time, in case Gitea was replaced since the last run.
token=$(k exec gitea -- gitea admin user generate-access-token --username "$user" \
    --token-name "remote-$(date +%s)" --scopes read:repository --raw)
ADMIN_PASSWORD=$(art_password) GIT_TOKEN=$token python3 -B "$here/remote_repo.py" \
    create "$art_url" "$remote_repo" "$remote_url" "$user"
unset token

# Read the fixture through the new repository, to prove that Artifactory can reach Gitea.
oid=$(fixture_content | sha256sum | cut -d' ' -f1)
tries=0
until got=$(art_curl -f "$art_url/artifactory/$remote_repo/$oid" | sha256sum | cut -d' ' -f1) &&
    [ "$got" = "$oid" ]; do
    tries=$((tries + 1))
    [ "$tries" -lt 15 ] || { echo "$remote_repo does not return the fixture" >&2; exit 1; }
    sleep 2
done
echo "Ready. $remote_repo reads from Gitea   Next: $here/test.sh"
