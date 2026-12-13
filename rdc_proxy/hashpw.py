"""Print a password hash for the dashboard's `web_auth.password_hash` setting.

    python -m rdc_proxy.hashpw

The password is read without echo and is never written anywhere.
"""

import getpass
import sys

from werkzeug.security import generate_password_hash


def main():
    pw = getpass.getpass("Dashboard password: ")
    if not pw or pw != getpass.getpass("Again: "):
        print("Passwords empty or different; nothing generated.", file=sys.stderr)
        return 1
    print(generate_password_hash(pw))
    return 0


if __name__ == "__main__":
    sys.exit(main())
