"""Get the Anthropic key at runtime: ANTHROPIC_API_KEY, else the macOS Keychain. Never written anywhere."""
import os
import subprocess


def anthropic_key() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if key:
        return key
    item = os.environ.get("ANTHROPIC_KEYCHAIN_ITEM", "anthropic-api-key")
    try:
        key = subprocess.run(["security", "find-generic-password", "-s", item, "-w"],
                             capture_output=True, text=True, check=True).stdout.strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        key = ""
    if not key:
        raise SystemExit("No Anthropic key: set ANTHROPIC_API_KEY (or a macOS Keychain item, see README).")
    return key
