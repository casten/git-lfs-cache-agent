#!/bin/sh
# Point one clone at the agent. Usage:
#   setup-repo.sh <clone> artifactory <server-id> <repo> [local|remote]
#   setup-repo.sh <clone> s3 <bucket> [prefix]
#   setup-repo.sh <clone> k8s <namespace> [context] [pod]   (context may be "")
set -eu
usage() { sed -n '2,5p' "$0" >&2; exit 2; }
[ $# -ge 3 ] || usage
agent="$(cd "$(dirname "$0")" && pwd)/git-lfs-cache-agent"
clone=$1 backend=$2
shift 2
set_() { git -C "$clone" config --local "$@"; }
git -C "$clone" rev-parse --git-dir >/dev/null
case $backend in
    artifactory) [ $# -eq 2 ] || [ $# -eq 3 ] || usage
        case ${3-local} in local|remote) ;; *) usage ;; esac
        set_ lfsagent.artifactory.server "$1"; set_ lfsagent.artifactory.repo "$2"
        set_ lfsagent.artifactory.mode "${3-local}" ;;
    s3) set_ lfsagent.s3.bucket "$1"
        if [ $# -ge 2 ]; then set_ lfsagent.s3.prefix "$2"; fi ;;
    k8s) set_ lfsagent.k8s.namespace "$1"
        if [ -n "${2-}" ]; then set_ lfsagent.k8s.context "$2"; fi
        if [ -n "${3-}" ]; then set_ lfsagent.k8s.pod "$3"; fi ;;
    *) usage ;;
esac
set_ lfsagent.backend "$backend"
set_ lfs.customtransfer.cache-agent.path "$agent"
set_ lfs.standalonetransferagent cache-agent
echo "Configured $clone to use the $backend backend."
