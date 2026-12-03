#!/usr/bin/env python3
"""Generate an AetherMind API key and the hash to configure on the server.

The plaintext key is printed ONCE — give it to the customer and store it in
their secret manager. The server only ever needs the SHA-256 hash, which is
safe to keep in environment configuration:

    AETHERMIND_API_KEY_HASHES=<hash>[,<hash>...]

Usage:
    python scripts/generate_api_key.py [--label customer-name]

Pure standard library; no project imports, so it runs anywhere.
"""

from __future__ import annotations

import argparse
import hashlib
import secrets


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--label",
        default="customer",
        help="Human label for the key's owner (used in the key prefix only).",
    )
    args = parser.parse_args()

    label = "".join(ch for ch in args.label if ch.isalnum() or ch in "-_") or "customer"
    key = f"am_{label}_{secrets.token_urlsafe(32)}"
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()

    print("API key (shown once — store it in the customer's secret manager):")
    print(f"  {key}")
    print()
    print("Server configuration (hash only — safe for env files / dashboards):")
    print(f"  AETHERMIND_API_KEY_HASHES={key_hash}")
    print()
    print("Multiple keys: comma-separate their hashes in the same variable.")
    print("Revoke a key by removing its hash and restarting the service.")


if __name__ == "__main__":
    main()
