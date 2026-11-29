#!/bin/sh
# Create a private test repository on github.com with the file the tests read, and deploy
# the Kubernetes cache. Safe to run again.
set -eu
. "$(dirname "$0")/common.sh"

if GH_HOST=github.com gh repo view "$repo" >/dev/null 2>&1; then
    require_test_repo
    echo "Repository $repo exists"
else
    GH_HOST=github.com gh repo create "$repo" --private --description "$marker" >/dev/null
    echo "Created private repository $repo"
fi

echo "Deploying the cache to context $LFS_K8S_CONTEXT, namespace $namespace"
kubectl --context "$LFS_K8S_CONTEXT" get namespace "$namespace" >/dev/null 2>&1 ||
    kubectl --context "$LFS_K8S_CONTEXT" create namespace "$namespace"
k apply -f "$root/k8s/lfs-storage.yaml"
k wait --for=condition=Ready pod/lfs-storage --timeout=300s

heads=$(git ls-remote "$repo_url" refs/heads/main)
if [ -z "$heads" ]; then
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    git init -q -b main "$work"
    git -C "$work" lfs install --local >/dev/null
    git -C "$work" lfs track "$fixture" >/dev/null
    fixture_content >"$work/$fixture"
    git -C "$work" add .gitattributes "$fixture"
    git -C "$work" -c user.name="LFS agent test" -c user.email="lfs-test@example.invalid" \
        -c commit.gpgsign=false commit -q -m "Add the test fixture"
    git -C "$work" push -q "$repo_url" main
    echo "Pushed $fixture"
fi
echo "Ready. Repository: https://github.com/$repo   Next: $here/test.sh"
