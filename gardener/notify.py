"""A desktop notification, best effort (the chat note or the log is always the record): macOS through `osascript`, Linux through
`notify-send` when it is installed, nothing elsewhere. The text is an argument, never part of a script or a shell line."""
from __future__ import annotations
import shutil, subprocess, sys


def send(title: str, text: str) -> bool:
    """True if a notification program was run."""
    try:
        if sys.platform == "darwin":
            cmd = ["osascript", "-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run", title, text]
        elif sys.platform.startswith("linux") and shutil.which("notify-send"):
            cmd = ["notify-send", "--app-name=Gardener", "--", title, text]
        else:
            return False
        subprocess.run(cmd, capture_output=True, timeout=10, check=False)
        return True
    except (OSError, subprocess.SubprocessError):
        return False
