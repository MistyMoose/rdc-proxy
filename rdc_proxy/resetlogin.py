"""Remove the dashboard account so a new one can be set up.

    python -m rdc_proxy.resetlogin
    systemctl restart rdc-proxy        # prints a new setup code to the log

Run on the machine itself (it edits <config_dir>/web-auth.json). Every
existing session is signed out.
"""

import os
import sys

from rdc_proxy.auth import AuthStore, auth_path


def main():
    config_dir = os.environ.get("RDC_PROXY_CONFIG_DIR", "/etc/rdc-proxy")
    path = auth_path(config_dir)
    if not os.path.exists(path):
        print(f"No account file at {path}; nothing to reset.")
        return 0
    AuthStore(path).clear_user()
    print("Dashboard account removed. Restart the service, then read the new")
    print("setup code with:  journalctl -u rdc-proxy | grep 'setup code'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
