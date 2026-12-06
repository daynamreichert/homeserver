#!/usr/bin/env python3
"""Headless login helper for the Verizon Fios CR1000B router."""

import argparse
import hashlib
import json
import pathlib
import subprocess
import sys
import urllib.parse

try:
    import keyring
except ImportError:
    print(
        "Missing 'keyring' package. Install it with: sudo apt install python3-keyring",
        file=sys.stderr,
    )
    sys.exit(1)

ROUTER = "https://192.168.1.1"
SERVICE_NAME = "fios-router"
USERNAME = "admin"
COOKIE_JAR = pathlib.Path("/home/dayna-reichert/.router_cookies.txt")


def arc_md5(value: str) -> str:
    """Compute SHA-512 of the lowercase MD5 hex digest."""
    md5_hex = hashlib.md5(value.encode()).hexdigest()
    return hashlib.sha512(md5_hex.encode()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="Log in to the Verizon CR1000B router.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify keyring entry and loginToken without posting to login.cgi.",
    )
    args = parser.parse_args()

    password = keyring.get_password(SERVICE_NAME, USERNAME)
    if not password:
        print(
            f"No password found in keyring. Store it with:\n"
            f"  keyring set {SERVICE_NAME} {USERNAME}",
            file=sys.stderr,
        )
        return 1

    status_raw = subprocess.check_output(
        ["curl", "-k", "-s", f"{ROUTER}/loginStatus.cgi"],
        text=True,
    )
    login_token = json.loads(status_raw)["loginToken"]

    payload = urllib.parse.urlencode(
        {
            "luci_username": arc_md5(USERNAME),
            "luci_password": hashlib.sha512(
                (login_token + arc_md5(password)).encode()
            ).hexdigest(),
            "luci_view": "Desktop",
            "luci_token": login_token,
            "luci_keep_login": "0",
        }
    )

    if args.dry_run:
        print(
            f"[dry-run] Keyring entry found for {USERNAME}; "
            f"fetched loginToken ({len(login_token)} chars). Skipping POST {ROUTER}/login.cgi."
        )
        return 0

    subprocess.check_call(
        [
            "curl",
            "-k",
            "-s",
            "-f",
            "-c",
            str(COOKIE_JAR),
            "-H",
            "Content-Type: application/x-www-form-urlencoded",
            "--data-raw",
            payload,
            f"{ROUTER}/login.cgi",
        ]
    )
    print(f"Logged in as {USERNAME}; cookies saved to {COOKIE_JAR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
