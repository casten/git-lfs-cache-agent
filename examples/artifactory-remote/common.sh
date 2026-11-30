# Shared by setup.sh and test.sh; not run on its own. Builds on the Artifactory example.
here=$(cd "$(dirname "$0")" && pwd)
. "$here/../artifactory/common.sh"
remote_repo=lfs-example-remote
# Where Artifactory, inside the cluster, finds the repository's LFS objects.
remote_url=http://gitea.$namespace.svc:3000/$user/$repo.git/info/lfs/objects

# curl with the Artifactory login, which it reads from stdin rather than its arguments.
art_curl() { art_password | sed 's/.*/user = "admin:&"/' | curl -s -K - "$@"; }
