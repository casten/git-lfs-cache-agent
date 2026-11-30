"""Create or remove the Generic remote repository of this example.

    python3 remote_repo.py create ARTIFACTORY_URL KEY OBJECTS_URL GIT_USER
    python3 remote_repo.py delete ARTIFACTORY_URL KEY

The admin password is read from $ADMIN_PASSWORD, and the Git token from $GIT_TOKEN.
Artifactory OSS has no REST API for creating repositories, so this edits its global
configuration.
"""
import base64
import json
import os
import sys
import urllib.error
import urllib.request


def main():
    action, base, key = sys.argv[1:4]
    repository = None  # null removes it
    if action == "create":
        url, user = sys.argv[4:6]
        repository = {
            "type": "generic", "url": url, "repoLayoutRef": "simple-default",
            "username": user, "password": os.environ["GIT_TOKEN"],
            # Gitea answers HEAD with 404 for objects that GET returns.
            "bypassHeadRequests": True,
            # Do not remember a miss: the object may be pushed a moment later.
            "missedRetrievalCachePeriodSecs": 0,
        }
    login = base64.b64encode(f"admin:{os.environ['ADMIN_PASSWORD']}".encode()).decode()
    # JSON is also YAML, which is what this API takes.
    request = urllib.request.Request(
        f"{base}/artifactory/api/system/configuration", method="PATCH",
        data=json.dumps({"remoteRepositories": {key: repository}}).encode(),
        headers={"Authorization": f"Basic {login}", "Content-Type": "application/yaml"})
    try:
        with urllib.request.urlopen(request, timeout=120):
            pass
    except urllib.error.HTTPError as error:
        sys.exit(f"could not {action} {key}: HTTP {error.code} "
                 f"{error.read().decode(errors='replace')[:300]}")
    print(f"{action.title()}d the remote repository {key}")


if __name__ == "__main__":
    main()
