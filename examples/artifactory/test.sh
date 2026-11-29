#!/bin/sh
# Run the end-to-end tests with the test Artifactory as the cache and the test Gitea as the
# Git server (after setup.sh). Extra arguments go to tests/e2e.py and override the
# defaults, for example:
#   examples/artifactory/test.sh
#   examples/artifactory/test.sh --suites transfer --keep
set -eu
. "$(dirname "$0")/common.sh"
forward
art_forward
use_login
export JFROG_CLI_HOME_DIR="$art_jf_home"
export LFS_E2E_ARTIFACTORY_CONFIG="$here/artifactory.gitconfig"
LFS_E2E_FIXTURE=$fixture
LFS_E2E_FIXTURE_OID=$(fixture_content | sha256sum | cut -d' ' -f1)
export LFS_E2E_FIXTURE LFS_E2E_FIXTURE_OID
python3 -B "$root/tests/e2e.py" --repo "$repo_url" --server-name Gitea --backends artifactory \
    --suites unit transfer large concurrent concurrent-download same-clone optional-cache \
    extra-header invalid github storage-mode "$@"
