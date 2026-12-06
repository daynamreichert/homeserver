#!/usr/bin/env python3
"""Trigger a Wi-Fi channel scan on the Verizon Fios CR1000B router."""

import argparse
import json
import pathlib
import re
import subprocess
import sys
import urllib.parse

import router_login

ROUTER = router_login.ROUTER
COOKIE_JAR = router_login.COOKIE_JAR

# Matches performScanChecked() in the router UI (chunk 2925)
SCAN_SETTINGS = {
    "wireless_channel24G": "0",
    "wireless_bandwith24G": "2",
    "wireless_channel5G": "0",
    "wireless_bandwith5G": "2",
    "wireless_channel5G_H": "0",
    "wireless_bandwith5G_H": "2",
    "wireless_channel6G": "0",
    "wireless_bandwith6G": "5",
}


def curl_get(path: str) -> str:
    return subprocess.check_output(
        ["curl", "-k", "-s", "-b", str(COOKIE_JAR), f"{ROUTER}{path}"],
        text=True,
    )


def ensure_authenticated() -> dict:
    status = json.loads(curl_get("/loginStatus.cgi"))
    if status.get("islogin") == "1" and status.get("token"):
        return status
    if router_login.main() != 0:
        raise RuntimeError("Router authentication failed.")
    status = json.loads(curl_get("/loginStatus.cgi"))
    if status.get("islogin") != "1" or not status.get("token"):
        raise RuntimeError("Authenticated session token not available.")
    return status


def extract_cfg_ids(cfg_js: str) -> dict[str, str]:
    ids: dict[str, str] = {}
    for key in SCAN_SETTINGS:
        match = re.search(rf'addCfg\("{re.escape(key)}",\s*"([^"]+)",\s*"[^"]*"\)', cfg_js)
        if match:
            ids[key] = match.group(1)
    return ids


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run Wi-Fi channel scan (ui_wireless_newscan) on the CR1000B."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Authenticate and resolve field IDs without triggering the scan.",
    )
    args = parser.parse_args()

    if args.dry_run:
        # Verify keyring/loginStatus without creating a session if not logged in
        status = json.loads(
            subprocess.check_output(
                ["curl", "-k", "-s", "-b", str(COOKIE_JAR), f"{ROUTER}/loginStatus.cgi"],
                text=True,
            )
        )
        if status.get("islogin") != "1":
            sys.argv = ["router_login.py", "--dry-run"]
            return router_login.main()
        cfg_ids = extract_cfg_ids(curl_get("/cgi/cgi_wifi_channel_settings.js"))
        print(
            f"[dry-run] Authenticated; resolved {len(cfg_ids)} channel/width fields. "
            f"Skipping POST {ROUTER}/apply_abstract.cgi (action=ui_wireless_newscan)."
        )
        return 0

    status = ensure_authenticated()
    cfg_ids = extract_cfg_ids(curl_get("/cgi/cgi_wifi_channel_settings.js"))
    if not cfg_ids:
        print("Could not extract channel configuration IDs.", file=sys.stderr)
        return 1

    form = {"token": status["token"], "action": "ui_wireless_newscan"}
    for key, field_id in cfg_ids.items():
        form[field_id] = SCAN_SETTINGS[key]

    print("Triggering Wi-Fi channel scan (Wi-Fi may disconnect for up to 90s)...")
    http_code = subprocess.check_output(
        [
            "curl",
            "-k",
            "-s",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "-b",
            str(COOKIE_JAR),
            "-H",
            "Content-Type: application/x-www-form-urlencoded",
            "-H",
            f"Origin: {ROUTER}",
            "-H",
            f"Referer: {ROUTER}/",
            "--data-raw",
            urllib.parse.urlencode(form),
            f"{ROUTER}/apply_abstract.cgi",
        ],
        text=True,
    ).strip()

    print(f"apply_abstract.cgi returned HTTP {http_code}")
    return 0 if http_code == "200" else 1


if __name__ == "__main__":
    raise SystemExit(main())
