"""Change the deployed function's settings (Lambda environment variables) without printing them.

  backend/.venv/bin/python deploy/lambda-settings.py list               names only, never values
  backend/.venv/bin/python deploy/lambda-settings.py set KEY [VALUE]    no VALUE = prompt, hidden
  backend/.venv/bin/python deploy/lambda-settings.py unset KEY

Load the settings file first (source ./3d_onboarding_clone-deploy.sh) so FN and AWS_PROFILE are set.
Every other setting is kept as it is; new running copies of the function pick the change up at once.
"""

from __future__ import annotations

import getpass
import os
import sys

import boto3


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in ("list", "set", "unset") or (argv[1] != "list" and len(argv) < 3):
        print(__doc__)
        return 2
    fn = os.environ.get("FN")
    if not fn:
        print("FN is not set: run `source ./3d_onboarding_clone-deploy.sh` first.")
        return 2
    lam = boto3.client("lambda")
    env = (lam.get_function_configuration(FunctionName=fn).get("Environment") or {}).get("Variables") or {}
    cmd = argv[1]
    if cmd == "list":
        print("\n".join(sorted(env)) or "(no settings)")
        return 0
    key = argv[2]
    if cmd == "unset":
        if key not in env:
            print(f"{key} is not set; nothing to do.")
            return 0
        del env[key]
    else:
        value = argv[3] if len(argv) > 3 else getpass.getpass(f"{key} (hidden): ")
        if not value:
            print("Empty value: nothing changed. Use `unset` to remove a setting.")
            return 1
        env[key] = value
    lam.update_function_configuration(FunctionName=fn, Environment={"Variables": env})
    lam.get_waiter("function_updated_v2").wait(FunctionName=fn)
    print(f"{'Removed' if cmd == 'unset' else 'Set'} {key}. Settings now: {', '.join(sorted(env))}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
