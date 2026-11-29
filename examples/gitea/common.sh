# Shared by setup.sh and test.sh; not run on its own.
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
gitea_dir=$root/examples/gitea # $here differs when another example sources this
namespace=lfs-transfer-agent-test
url=http://127.0.0.1:3300
user=lfs-test
repo=lfs-example
repo_url=$url/$user/$repo.git
fixture=fixture.bin

# Which cluster: $LFS_GITEA_CONTEXT, otherwise the current kubectl context.
LFS_GITEA_CONTEXT=${LFS_GITEA_CONTEXT:-$(kubectl config current-context)}
# Remembered so that the login helper still works when a test overrides KUBECONFIG.
LFS_GITEA_KUBECONFIG=${LFS_GITEA_KUBECONFIG:-${KUBECONFIG:-$HOME/.kube/config}}
export LFS_GITEA_CONTEXT LFS_GITEA_KUBECONFIG

k() { kubectl --context "$LFS_GITEA_CONTEXT" -n "$namespace" "$@"; }

# The contents of the fixture file: fixed, so its checksum is known without downloading it.
fixture_content() { yes "git-lfs-cache-agent fixture" | head -c 1048576; }

# Make Git, in this script and everything it starts, log in to the test Gitea with the
# helper. Nothing is written to any config file.
use_login() {
    export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=2 \
        GIT_CONFIG_KEY_0="credential.$url.helper" GIT_CONFIG_VALUE_0= \
        GIT_CONFIG_KEY_1="credential.$url.helper" GIT_CONFIG_VALUE_1="!'$gitea_dir/credential.sh'"
}

# Make Gitea reachable for as long as the script runs, unless something already answers.
forward() {
    if curl -fs -o /dev/null "$url/api/healthz"; then
        echo "Using what already answers at $url"
        return
    fi
    forward_log=${TMPDIR:-/tmp}/lfs-gitea-forward.log
    python3 -B "$gitea_dir/forward.py" >"$forward_log" 2>&1 &
    forward_pid=$!
    trap 'kill "$forward_pid" 2>/dev/null || true' EXIT
    trap 'exit 130' INT TERM
    tries=0
    until curl -fs -o /dev/null "$url/api/healthz"; do
        tries=$((tries + 1))
        [ "$tries" -lt 30 ] || { echo "Gitea did not answer at $url; see $forward_log" >&2; exit 1; }
        sleep 1
    done
}
