# Shared by setup.sh and test.sh; not run on its own.
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
namespace=lfs-transfer-agent-test
fixture=fixture.bin
# Written as the description of repositories setup.sh creates, and required to reuse one.
marker="git-lfs-cache-agent test repository (disposable)"

command -v gh >/dev/null || { echo "the GitHub CLI (gh) is not installed" >&2; exit 1; }
gh auth status --hostname github.com >/dev/null 2>&1 ||
    { echo "log in first: gh auth login" >&2; exit 1; }

# owner/name of the test repository: $LFS_GITHUB_REPO, otherwise under your own account
repo=${LFS_GITHUB_REPO:-$(gh api --hostname github.com user --jq .login)/lfs-agent-trial}
repo_url=https://github.com/$repo.git

LFS_K8S_CONTEXT=${LFS_K8S_CONTEXT:-$(kubectl config current-context)}
k() { kubectl --context "$LFS_K8S_CONTEXT" -n "$namespace" "$@"; }

# The contents of the fixture file: fixed, so its checksum is known without downloading it.
fixture_content() { yes "git-lfs-cache-agent fixture" | head -c 1048576; }

# Make Git, in this script and everything it starts, log in to github.com with gh's login.
# Nothing is written to any config file.
export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=2 \
    GIT_CONFIG_KEY_0=credential.https://github.com.helper GIT_CONFIG_VALUE_0= \
    GIT_CONFIG_KEY_1=credential.https://github.com.helper \
    GIT_CONFIG_VALUE_1='!gh auth git-credential'

# Stop unless the repository is one set aside for these tests.
require_test_repo() {
    description=$(GH_HOST=github.com gh repo view "$repo" --json description --jq .description)
    [ "$description" = "$marker" ] || {
        echo "$repo was not created by setup.sh, so it is left alone." >&2
        echo "Choose a new name with LFS_GITHUB_REPO=owner/name." >&2
        exit 1
    }
}
