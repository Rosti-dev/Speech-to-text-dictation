"""Simple script to set HuggingFace token."""

import os
import sys
import getpass
from pathlib import Path

# Set HF_HOME to match the application's override so the token is saved in
# the right place (the fixed project models/ folder -- never ~/.cache).
PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))
from src.model_cache import configure_model_cache  # noqa: E402

configure_model_cache()

print("=" * 60)
print("  HuggingFace Token Setup")
print("=" * 60)
print()
print("Get your token at: https://huggingface.co/settings/tokens")
print(f"Token will be saved to: {PROJECT_ROOT / 'models' / 'token'}")
print()

token = getpass.getpass("Paste your token (hf_...): ").strip()

if not token:
    print("No token provided. Exiting.")
    sys.exit(1)

if not token.startswith("hf_"):
    print("Warning: Token should start with 'hf_'.")
    confirm = input("Continue anyway? (y/n): ").strip().lower()
    if confirm != "y":
        print("Exiting.")
        sys.exit(1)

from huggingface_hub import login

try:
    login(token=token, add_to_git_credential=False)
    print()
    print("Token saved successfully!")
    print()

    from huggingface_hub import get_token

    saved = get_token()
    if saved:
        print(f"Verified: token is configured")
    else:
        print("Warning: Token was saved but verification failed.")
        print("Try restarting your terminal and running this again.")
except Exception as e:
    print(f"Error: {e}")
    sys.exit(1)
