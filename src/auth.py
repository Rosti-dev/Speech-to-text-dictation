"""HuggingFace authentication for gated models.

Provides token management and a tkinter dialog for in-app authentication.
"""

import logging
import threading
from typing import Optional

logger = logging.getLogger(__name__)


def has_token() -> bool:
    """Check whether a HuggingFace token is configured."""
    try:
        import huggingface_hub

        return huggingface_hub.get_token() is not None
    except Exception:
        return False


def save_token(token: str) -> None:
    """Save and activate a HuggingFace token."""
    import huggingface_hub

    huggingface_hub.login(token=token, add_to_git_credential=False)
    logger.info("HuggingFace token saved")


def clear_token() -> None:
    """Remove the saved HuggingFace token."""
    try:
        from huggingface_hub import HfFolder

        HfFolder.delete_token()
        logger.info("HuggingFace token cleared")
    except Exception:
        pass


def prompt_for_token() -> Optional[str]:
    """Show a tkinter dialog to enter a HuggingFace token.

    Returns the token string, or None if the user cancels.
    This must be called from the main thread.
    """
    import tkinter as tk
    from tkinter import ttk

    result = {"token": None}

    root = tk.Tk()
    root.title("HuggingFace Authentication")
    root.geometry("520x280")
    root.resizable(False, False)
    root.attributes("-topmost", True)

    # Center the window
    root.update_idletasks()

    frame = ttk.Frame(root, padding=20)
    frame.pack(fill=tk.BOTH, expand=True)

    # Explanation
    ttk.Label(
        frame,
        text="This model requires a HuggingFace account.",
        font=("", 10, "bold"),
    ).pack(anchor=tk.W, pady=(0, 5))

    ttk.Label(
        frame,
        text="1. Go to https://huggingface.co/settings/tokens",
    ).pack(anchor=tk.W)

    ttk.Label(
        frame,
        text="2. Create a token (read access is sufficient)",
    ).pack(anchor=tk.W)

    ttk.Label(
        frame,
        text="3. Paste it below:",
    ).pack(anchor=tk.W, pady=(0, 10))

    # Token entry
    entry_frame = ttk.Frame(frame)
    entry_frame.pack(fill=tk.X, pady=(0, 15))

    ttk.Label(entry_frame, text="Token:").pack(side=tk.LEFT)
    token_var = tk.StringVar()
    token_entry = ttk.Entry(entry_frame, textvariable=token_var, show="*", width=50)
    token_entry.pack(side=tk.LEFT, padx=(5, 0), fill=tk.X, expand=True)
    token_entry.focus_set()

    # Buttons
    btn_frame = ttk.Frame(frame)
    btn_frame.pack(fill=tk.X)

    def on_ok():
        t = token_var.get().strip()
        if t:
            result["token"] = t
            root.destroy()

    def on_cancel():
        root.destroy()

    ttk.Button(btn_frame, text="OK", command=on_ok, width=10).pack(
        side=tk.RIGHT, padx=(5, 0)
    )
    ttk.Button(btn_frame, text="Cancel", command=on_cancel, width=10).pack(
        side=tk.RIGHT
    )

    # Enter key submits
    root.bind("<Return>", lambda e: on_ok())
    root.bind("<Escape>", lambda e: on_cancel())

    root.mainloop()
    return result["token"]


def prompt_and_save_token() -> bool:
    """Show the token dialog and save if the user provides one.

    Returns True if a token was saved, False if cancelled.
    Must be called from the main thread.
    """
    token = prompt_for_token()
    if token:
        save_token(token)
        return True
    return False


class AuthPrompt:
    """Thread-safe coordinator for prompting auth from a background thread.

    Usage:
        1. Background thread calls: auth_prompt.request()
        2. Main thread periodically calls: auth_prompt.check_and_prompt()
        3. Background thread waits: if auth_prompt.wait(timeout=60): proceed
    """

    def __init__(self) -> None:
        self._request_event = threading.Event()
        self._done_event = threading.Event()
        self._success = False

    def request(self) -> None:
        """Signal the main thread to show the auth dialog."""
        self._done_event.clear()
        self._request_event.set()

    def check_and_prompt(self) -> bool:
        """Check if auth was requested. If so, show dialog on main thread.

        Returns True if a prompt was shown (caller should check has_token()).
        """
        if not self._request_event.is_set():
            return False

        self._request_event.clear()
        self._success = prompt_and_save_token()
        self._done_event.set()
        return True

    def wait(self, timeout: float = 120) -> bool:
        """Wait for the auth dialog to complete.

        Returns True if a token was saved.
        """
        self._done_event.wait(timeout=timeout)
        return self._success
