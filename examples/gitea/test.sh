#!/bin/sh
# Run the end-to-end tests against the test Gitea (after setup.sh). Extra arguments go to
# tests/e2e.py and override the defaults, for example:
#   examples/gitea/test.sh
#   examples/gitea/test.sh --suites transfer --keep
set -eu
. "$(dirname "$0")/common.sh"
forward
use_login
LFS_E2E_FIXTURE=$fixture
LFS_E2E_FIXTURE_OID=$(fixture_content | sha256sum | cut -d' ' -f1)
export LFS_E2E_FIXTURE LFS_E2E_FIXTURE_OID
python3 -B "$root/tests/e2e.py" --repo "$repo_url" --server-name Gitea \
    --context "$LFS_GITEA_CONTEXT" --backends k8s \
    --suites unit transfer large concurrent concurrent-download same-clone optional-cache \
    extra-header invalid github storage-mode "$@"
