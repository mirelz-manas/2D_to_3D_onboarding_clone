"""Manage Atelier logins.

  python manage_users.py add <username>      create a user with a random password
  python manage_users.py reset <username>    give a user a new random password (signs them out)
  python manage_users.py remove <username>   delete a user (signs them out)
  python manage_users.py list

A new password is written to backend/secrets/<username>.password.txt (readable only by you)
and is never printed; against AWS (TABLE and DATA_BUCKET set) to <username>.aws.password.txt,
so the local and deployed passwords never overwrite each other. Hand it over through a
password manager, then delete that file.
"""

from __future__ import annotations

import os
import re
import secrets
import sys
from pathlib import Path

import auth

SECRETS = Path(__file__).resolve().parent / "secrets"
# no look-alike characters (0/O, 1/l/I) so it can be typed from a screen
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def new_password() -> str:
    """Four groups of five: about 117 bits of randomness, e.g. Ab3xK-…"""
    return "-".join("".join(secrets.choice(ALPHABET) for _ in range(5)) for _ in range(4))


def write_secret(username: str, password: str) -> Path:
    SECRETS.mkdir(mode=0o700, exist_ok=True)
    on_aws = os.environ.get("TABLE") and os.environ.get("DATA_BUCKET")
    p = SECRETS / f"{username}{'.aws' if on_aws else ''}.password.txt"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"username: {username}\npassword: {password}\n")
    os.chmod(p, 0o600)
    return p


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in ("add", "reset", "remove", "list"):
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "list":
        print("\n".join(auth.list_users()) or "(no users)")
        return 0
    if len(argv) != 3 or not re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", argv[2]):
        print("Give one username: 3-64 letters, digits, '.', '_' or '-'.")
        return 2
    name = argv[2]
    exists = name in auth.list_users()
    if cmd == "remove":
        print(f"Removed {name}." if auth.remove_user(name) else f"No user {name}.")
        return 0
    if cmd == "add" and exists:
        print(f"{name} already exists; use 'reset' for a new password.")
        return 1
    if cmd == "reset" and not exists:
        print(f"No user {name}; use 'add'.")
        return 1
    password = new_password()
    auth.set_user(name, password)
    path = write_secret(name, password)
    print(f"{'Created' if cmd == 'add' else 'Reset'} {name}. Password written to {path} (not printed).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
