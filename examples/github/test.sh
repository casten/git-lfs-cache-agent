#!/bin/sh
# Run the end-to-end tests against the test repository on github.com (after setup.sh).
# Extra arguments go to tests/e2e.py and override the defaults, for example:
#   examples/github/test.sh
#   examples/github/test.sh --suites transfer --keep
set -eu
. "$(dirname "$0")/common.sh"
require_test_repo
LFS_E2E_FIXTURE=$fixture
LFS_E2E_FIXTURE_OID=$(fixture_content | sha256sum | cut -d' ' -f1)
export LFS_E2E_FIXTURE LFS_E2E_FIXTURE_OID
# "large" is left out: its 100 MB objects would stay in the repository's LFS storage.
python3 -B "$root/tests/e2e.py" --repo "$repo_url" --context "$LFS_K8S_CONTEXT" --backends k8s \
    --suites unit transfer concurrent concurrent-download same-clone optional-cache \
    extra-header invalid github storage-mode "$@"
