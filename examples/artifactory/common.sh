# Shared by setup.sh and test.sh; not run on its own. Builds on the Gitea example, which
# provides the Git server.
here=$(cd "$(dirname "$0")" && pwd)
. "$here/../gitea/common.sh"
art_url=http://127.0.0.1:8182
art_server=lfs-example
# A JFrog CLI configuration of its own, so that yours is left alone.
art_jf_home=${LFS_ARTIFACTORY_JF_HOME:-${XDG_CONFIG_HOME:-$HOME/.config}/git-lfs-cache-agent/jf-example}

art_up() { curl -fs -o /dev/null "$art_url/artifactory/api/system/ping"; }

# Make Artifactory reachable for as long as the script runs, unless something already
# answers. Call after the Gitea example's forward.
art_forward() {
    if art_up; then
        echo "Using what already answers at $art_url"
        return
    fi
    art_log=${TMPDIR:-/tmp}/lfs-artifactory-forward.log
    # kubectl itself, not the k function, so that $! is the process to stop
    kubectl --context "$LFS_GITEA_CONTEXT" -n "$namespace" port-forward --address 127.0.0.1 \
        pod/artifactory 8182:8082 >"$art_log" 2>&1 &
    art_pid=$!
    trap 'kill "$art_pid" ${forward_pid-} 2>/dev/null || true' EXIT
    trap 'exit 130' INT TERM
    tries=0
    until art_up; do
        tries=$((tries + 1))
        [ "$tries" -lt 60 ] || { echo "Artifactory did not answer at $art_url; see $art_log" >&2; exit 1; }
        sleep 2
    done
}

art_password() { k get secret artifactory-secrets -o 'jsonpath={.data.admin-password}' | base64 -d; }
