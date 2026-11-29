#!/bin/sh
# A Git credential helper for the test Gitea. It reads the login that setup.sh stored in a
# Kubernetes Secret, so no token is kept in a file.
[ "${1-}" = get ] || exit 0
KUBECONFIG=${LFS_GITEA_KUBECONFIG:-${KUBECONFIG:-$HOME/.kube/config}}
export KUBECONFIG
context=${LFS_GITEA_CONTEXT:-$(kubectl config current-context)}
exec kubectl --context "$context" -n lfs-transfer-agent-test get secret gitea-test-login \
    -o go-template='username={{.data.username | base64decode}}{{"\n"}}password={{.data.token | base64decode}}{{"\n"}}'
