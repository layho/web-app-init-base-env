"""Trusted credential entry for the protected maintenance service (W09-C).

The administrator runs this as their own macOS user; the protected service
authorizes the caller by peer uid from the policy. Secrets are read from
stdin only (never argv, never environment, never the web) and are redacted
from every output. The ordinary web app only ever sees slot metadata.

Usage:
    python3 trusted_entry.py status  --slot web_pat
    python3 trusted_entry.py store   --slot web_pat --source crontab --expected-generation 3
    python3 trusted_entry.py disable --slot web_pat --reason rotated

`store` reads the secret from stdin (a hidden prompt when run on a terminal).
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import stat
import sys
from pathlib import Path

SLOTS = ("web_pat", "forge_pat", "macci_pat")
SERVICE = "credentials"
HOST = "host-services"
SOCKET = Path("/private/var/run/base-maintenance.sock")


class EntryError(RuntimeError):
    pass


def _maintenance():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import maintenance
    return maintenance


def policy_version(module, socket_path):
    response = module.request("policy_status", HOST, socket_path=socket_path,
                              policy_version=0)
    if not response.get("accepted"):
        raise EntryError("policy status was refused")
    return int(response["result"]["policy_version"])


def read_secret():
    if sys.stdin.isatty():
        return getpass.getpass("Paste credential (hidden): ").strip()
    return sys.stdin.readline().strip()


def store(module, socket_path, slot, source, expected_generation):
    secret = read_secret()
    if not 20 <= len(secret) <= 300:
        raise EntryError("credential value has an invalid length")
    version = policy_version(module, socket_path)
    response = module.request(
        "credential_store", SERVICE, socket_path=socket_path, policy_version=version,
        fields={"slot": slot, "value": secret, "source": source,
                "expected_generation": expected_generation})
    del secret
    if not response.get("accepted"):
        raise EntryError(str(response.get("detail") or "store was refused"))
    result = response.get("result") or {}
    return {"slot": slot, "generation": result.get("generation"),
            "digest": result.get("digest"), "verified": result.get("verified")}


def status(module, socket_path, slot):
    version = policy_version(module, socket_path)
    response = module.request("credential_status", SERVICE, socket_path=socket_path,
                              policy_version=version, fields={"slot": slot})
    if not response.get("accepted"):
        raise EntryError(str(response.get("detail") or "status was refused"))
    return response.get("result") or {}


def disable(module, socket_path, slot, reason):
    version = policy_version(module, socket_path)
    response = module.request("credential_disable", SERVICE, socket_path=socket_path,
                              policy_version=version, fields={"slot": slot, "reason": reason})
    if not response.get("accepted"):
        raise EntryError(str(response.get("detail") or "disable was refused"))
    return response.get("result") or {}


def _publish_status():
    """Refresh the redacted, web-readable credential projection."""
    target = os.getenv("CREDENTIAL_STATUS_FILE", "/private/var/db/base-credential-status/status.json")
    try:
        credentials.write_public_status(target)
    except (OSError, ValueError, credentials.CredentialError):
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(prog="trusted-entry", add_help=True)
    parser.add_argument("command", choices=("status", "store", "disable"))
    parser.add_argument("--slot", required=True, choices=SLOTS)
    parser.add_argument("--source", default="trusted-entry")
    parser.add_argument("--expected-generation", type=int, default=None)
    parser.add_argument("--reason", default="")
    parser.add_argument("--socket", default=str(SOCKET))
    args = parser.parse_args(argv)
    if os.environ.get("MAINTENANCE_TEST"):
        # Tests inject a temporary socket through the environment only.
        args.socket = os.environ.get("MAINTENANCE_TEST_SOCKET", args.socket)
    module = _maintenance()
    socket_path = Path(args.socket)
    try:
        info = socket_path.lstat()
    except OSError as error:
        raise SystemExit(f"socket unavailable: {type(error).__name__}") from None
    if not stat.S_ISSOCK(info.st_mode):
        raise SystemExit("socket path is not a socket")
    try:
        if args.command == "status":
            _publish_status()
            print(json.dumps(status(module, socket_path, args.slot), sort_keys=True))
        elif args.command == "store":
            print(json.dumps(store(module, socket_path, args.slot, args.source,
                                   args.expected_generation), sort_keys=True))
        else:
            if not args.reason:
                raise EntryError("disable requires --reason")
            print(json.dumps(disable(module, socket_path, args.slot, args.reason), sort_keys=True))
    except (EntryError, OSError) as error:
        raise SystemExit(f"trusted entry failed: {error}") from None
    return 0


if __name__ == "__main__":
    sys.exit(main())
