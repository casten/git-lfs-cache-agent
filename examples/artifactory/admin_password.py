"""Give a fresh Artifactory the admin password in $ADMIN_PASSWORD instead of its default.

    python3 admin_password.py URL

Does nothing if that password already works.
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT = "password"  # the login of every fresh install, published by JFrog


def status(url, password, data=None):
    login = base64.b64encode(f"admin:{password}".encode()).decode()
    request = urllib.request.Request(url, data=data, headers={
        "Authorization": f"Basic {login}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def main():
    base, password = sys.argv[1], os.environ["ADMIN_PASSWORD"]
    check = f"{base}/artifactory/api/repositories"
    if status(check, password) == 200:
        print("The admin password is already set")
        return
    time.sleep(10)  # Artifactory briefly blocks logins after a failed one
    change = json.dumps({"userName": "admin", "oldPassword": DEFAULT,
                         "newPassword1": password, "newPassword2": password}).encode()
    result = status(f"{base}/artifactory/api/security/users/authorization/changePassword",
                    DEFAULT, change)
    if result != 200 or status(check, password) != 200:
        sys.exit(f"could not set the admin password (HTTP {result}). If it was changed by "
                 "hand, run setup.sh delete and set up again.")
    print("Replaced the default admin password")


if __name__ == "__main__":
    main()
