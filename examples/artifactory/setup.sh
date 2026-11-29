#!/bin/sh
# Deploy the test Gitea (the Git server) and a test Artifactory (the cache), and give the
# JFrog CLI a configuration for it. Safe to run again.
#   examples/artifactory/setup.sh           set up
#   examples/artifactory/setup.sh delete    remove Artifactory, its secrets and that
#                                           configuration (Gitea stays)
set -eu
. "$(dirname "$0")/common.sh"

if [ "${1-}" = delete ]; then
    k delete pod/artifactory secret/artifactory-secrets --ignore-not-found
    rm -rf "$art_jf_home"
    exit 0
fi
command -v jf >/dev/null || { echo "the JFrog CLI (jf) is not installed" >&2; exit 1; }

"$gitea_dir/setup.sh"

if ! k get secret artifactory-secrets >/dev/null 2>&1; then
    random() { od -An -N24 -tx1 /dev/urandom | tr -d ' \n'; }
    # the prefix satisfies Artifactory's password rules
    printf 'admin-password=Aa1-%s\ndatabase-password=%s\n' "$(random)" "$(random)" |
        k create secret generic artifactory-secrets --from-env-file=/dev/stdin >/dev/null
    echo "Created random passwords, stored in Secret artifactory-secrets"
fi
kubectl --context "$LFS_GITEA_CONTEXT" apply -f "$here/artifactory.yaml"
echo "Waiting for Artifactory (on a first start the image, about 2 GB, is downloaded)"
k wait --for=condition=Ready pod/artifactory --timeout=900s
art_forward
ADMIN_PASSWORD=$(art_password) python3 -B "$here/admin_password.py" "$art_url"

mkdir -p "$art_jf_home"
chmod 700 "$art_jf_home"
art_password | JFROG_CLI_HOME_DIR=$art_jf_home JFROG_CLI_REPORT_USAGE=false \
    jf config add "$art_server" --url="$art_url" --user=admin --password-stdin \
    --interactive=false --overwrite
echo "Ready. Artifactory: $art_url   Next: $here/test.sh"
