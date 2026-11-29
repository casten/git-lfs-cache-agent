#!/bin/sh
# Deploy the test Gitea and the Kubernetes cache, then create a test user, token, private
# repository and fixture file. Safe to run again.
#   examples/gitea/setup.sh           set up
#   examples/gitea/setup.sh delete    remove Gitea and its login (the cache stays)
set -eu
. "$(dirname "$0")/common.sh"

if [ "${1-}" = delete ]; then
    k delete pod/gitea secret/gitea-test-login --ignore-not-found
    exit 0
fi

echo "Deploying to context $LFS_GITEA_CONTEXT, namespace $namespace"
kubectl --context "$LFS_GITEA_CONTEXT" apply -f "$here/gitea.yaml"
k apply -f "$root/k8s/lfs-storage.yaml"
k wait --for=condition=Ready pod/gitea pod/lfs-storage --timeout=300s
forward
use_login

# The API with the stored token, which curl reads from stdin rather than its arguments.
api() {
    "$here/credential.sh" get | sed -n 's/^password=\(.*\)/header = "Authorization: token \1"/p' |
        curl -s -K - -o /dev/null -w '%{http_code}' "$@"
}

if k get secret gitea-test-login >/dev/null 2>&1 && [ "$(api "$url/api/v1/user")" = 200 ]; then
    echo "The test login already works"
else
    if ! k exec gitea -- gitea admin user list | awk '{print $2}' | grep -qx "$user"; then
        # The random password is discarded: only the token is used.
        k exec gitea -- gitea admin user create --username "$user" --random-password \
            --email "$user@example.invalid" --must-change-password=false >/dev/null
    fi
    token=$(k exec gitea -- gitea admin user generate-access-token --username "$user" \
        --token-name "setup-$(date +%s)" --scopes write:repository,write:user --raw)
    printf 'username=%s\ntoken=%s\n' "$user" "$token" |
        k create secret generic gitea-test-login --from-env-file=/dev/stdin \
            --dry-run=client -o yaml | k apply -f - >/dev/null
    unset token
    echo "Created user $user and a token, stored in Secret gitea-test-login"
fi

case $(api "$url/api/v1/repos/$user/$repo") in
    200) echo "Repository $user/$repo exists" ;;
    *) status=$(api -H 'Content-Type: application/json' \
            -d "{\"name\":\"$repo\",\"private\":true,\"default_branch\":\"main\"}" \
            "$url/api/v1/user/repos")
        [ "$status" = 201 ] || { echo "creating the repository failed: HTTP $status" >&2; exit 1; }
        echo "Created private repository $user/$repo" ;;
esac

if [ -z "$(git ls-remote "$repo_url" refs/heads/main)" ]; then
    work=$(mktemp -d)
    git init -q -b main "$work"
    git -C "$work" lfs install --local >/dev/null
    git -C "$work" lfs track "$fixture" >/dev/null
    fixture_content >"$work/$fixture"
    git -C "$work" add .gitattributes "$fixture"
    git -C "$work" -c user.name="LFS agent test" -c user.email="$user@example.invalid" \
        commit -q -m "Add the test fixture"
    git -C "$work" push -q "$repo_url" main
    rm -rf "$work"
    echo "Pushed $fixture"
fi
echo "Ready. Repository: $repo_url   Next: $here/test.sh"
