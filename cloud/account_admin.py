"""Provision a browser account on the cloud host / 在云平台主机上配置网页账号。"""

import argparse
from getpass import GetPassWarning, getpass
import json
from pathlib import Path
import warnings

from app.browser_accounts import initialize_accounts, set_account
from app.config import Settings
from app.database import initialize


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        description="Create or replace a local browser account. Replacement signs out this account on all devices."
    )
    parser.add_argument("username", help="Account name (case insensitive)")
    parser.add_argument("--role", choices=["admin", "operator", "viewer"], required=True)
    parser.add_argument("--grants", type=Path,
                        help="UTF-8 JSON array of node/point grants, required for viewer and operator")
    args = parser.parse_args(argv)
    if (args.role != "admin") != (args.grants is not None):
        parser.error("Supply --grants for a viewer/operator, and omit it for an admin.")
    try:
        grants = json.loads(args.grants.read_text(encoding="utf-8")) if args.grants else []
        if not isinstance(grants, list):
            parser.error("The grants file must contain a JSON array.")
        path = Settings.from_env().database_path
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("New account password (12–256 characters): ")
            if password != getpass("Confirm password: "):
                parser.error("Passwords do not match.")
        initialize(path)
        initialize_accounts(path)
        set_account(path, args.username, password, args.role, grants)
    except GetPassWarning:
        parser.error("Use an interactive terminal so the password can be entered privately.")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(f"Saved {args.role} account '{args.username.lower()}'. Previous sessions have ended.")


if __name__ == "__main__":
    main()
