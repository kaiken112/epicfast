"""Open the GUI in its own app window (no tabs, no address bar) using Edge or Chrome's --app mode.

Windows 10/11 ships Edge, so this needs nothing extra. The window gets its own browser profile so
closing it really ends the process, which lets us quit the server with it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from typing import List, Optional


def find_chromium() -> Optional[str]:
    """Path of an installed Chromium-based browser (Edge first on Windows), or None."""
    if os.name == "nt":
        roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        rels = [r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe",
                r"BraveSoftware\Brave-Browser\Application\brave.exe"]
        for rel in rels:
            for root in filter(None, roots):
                p = os.path.join(root, rel)
                if os.path.isfile(p):
                    return p
        return None
    if sys.platform == "darwin":
        for p in ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"):
            if os.path.isfile(p):
                return p
    for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser", "brave-browser"):
        p = shutil.which(name)
        if p:
            return p
    return None


def window_command(exe: str, url: str, profile_dir: str, size=(1360, 880)) -> List[str]:
    return [exe, f"--app={url}", f"--user-data-dir={profile_dir}", f"--window-size={size[0]},{size[1]}",
            "--no-first-run", "--no-default-browser-check",
            # Low-memory flags: the spare renderer and background services only cost RAM here. (--disable-gpu was
            # tried and made it worse: the GPU process shrank but the page's renderer grew by more.) Only one --disable-features flag counts, so they share one.
            "--disable-features=Translate,SpareRendererForSitePerProcess",
            "--renderer-process-limit=1", "--disable-extensions",
            "--disable-background-networking", "--disable-component-update", "--disable-sync",
            "--disable-session-crashed-bubble"]


def run_window(url: str, profile_dir: str, quit_event: threading.Event, exe: Optional[str] = None) -> bool:
    """Show the app window and block until it is closed or `quit_event` is set.

    Returns False if no suitable browser exists (the caller then opens a normal tab).
    """
    exe = exe or find_chromium()
    if not exe:
        return False
    os.makedirs(profile_dir, exist_ok=True)
    proc = subprocess.Popen(window_command(exe, url, profile_dir))
    t0 = time.monotonic()
    handed_off = False
    while not quit_event.wait(0.5):
        if proc.poll() is not None:
            if time.monotonic() - t0 > 5:
                quit_event.set()               # the window was closed
                break
            handed_off = True                  # the browser passed us to an already-running process:
            break                              # the server notices the window closing by itself
    if handed_off:
        while not quit_event.wait(0.5):
            pass
    if proc.poll() is None:
        proc.terminate()
    return True
