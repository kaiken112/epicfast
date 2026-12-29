"""Sign in to Epic without copy-paste.

Opens Epic's sign-in page in its own browser window (Edge/Chrome, own profile), waits for the page Epic shows
after a successful sign-in, reads the authorization code from it through the browser's local debugging
connection, and closes the window. The debugging port is random and loopback-only, and lives only until the
window closes.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
from typing import List, Optional

import aiohttp

from .appwindow import find_chromium
from .backend import BackendError

LOGIN_URL = "https://legendary.gl/epiclogin"
REDIRECT_MARK = "/id/api/redirect"          # Epic's page that prints {"authorizationCode": ...} after sign-in


def login_command(exe: str, url: str, profile: str, extra: Optional[List[str]] = None) -> List[str]:
    return [exe, f"--app={url}", f"--user-data-dir={profile}", "--remote-debugging-port=0",
            "--remote-allow-origins=*", "--disable-blink-features=AutomationControlled", "--test-type", "--window-size=520,760", "--no-first-run",
            "--no-default-browser-check", *(extra or [])]


def read_clipboard() -> str:
    """Text on the Windows clipboard ("" elsewhere or if it holds something else)."""
    if os.name != "nt":
        return ""
    import ctypes
    from ctypes import wintypes
    u, k = ctypes.windll.user32, ctypes.windll.kernel32
    u.GetClipboardData.restype = wintypes.HANDLE
    k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalLock.argtypes = [wintypes.HANDLE]
    k.GlobalUnlock.argtypes = [wintypes.HANDLE]
    if not u.OpenClipboard(None):
        return ""
    try:
        h = u.GetClipboardData(13)                     # CF_UNICODETEXT
        if not h:
            return ""
        ptr = k.GlobalLock(h)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            k.GlobalUnlock(h)
    finally:
        u.CloseClipboard()


_CODE_RE = re.compile(r'"authorizationCode"\s*:\s*"([A-Za-z0-9]{20,64})"')


def extract_code(text: str) -> Optional[str]:
    """The authorization code inside the page Epic shows after sign-in, however the browser wrapped it
    (Edge's JSON viewer adds a "Pretty-print" label before the JSON)."""
    m = _CODE_RE.search(text or "")
    return m.group(1) if m else None


def code_from_clipboard_text(text: str) -> Optional[str]:
    return extract_code(text)


async def watch_clipboard(timeout: float = 300, read=read_clipboard) -> str:
    """Wait for the person to copy Epic's post-sign-in page (Ctrl+A, Ctrl+C) in any browser."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        code = code_from_clipboard_text(await asyncio.get_running_loop().run_in_executor(None, read))
        if code:
            return code
        await asyncio.sleep(1)
    raise BackendError("Sign-in timed out. Try again.")


async def _read_port(profile: str, proc, timeout: float = 20) -> int:
    path = os.path.join(profile, "DevToolsActivePort")
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if proc.poll() is not None:
            raise BackendError("The sign-in window closed before it finished starting.")
        try:
            with open(path, encoding="utf-8") as f:
                return int(f.read().split()[0])
        except (OSError, ValueError, IndexError):
            await asyncio.sleep(0.2)
    raise BackendError("The sign-in window didn't start.")


async def _page_text(session: aiohttp.ClientSession, ws_url: str) -> str:
    async with session.ws_connect(ws_url, max_msg_size=0, timeout=aiohttp.ClientWSTimeout(ws_close=3)
                                  if hasattr(aiohttp, "ClientWSTimeout") else 3) as ws:
        await ws.send_json({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": "document.documentElement ? document.documentElement.textContent : ''",
                                       "returnByValue": True}})
        while True:
            msg = await ws.receive(timeout=5)
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise BackendError(f"debug connection closed ({msg.type.name})")
            data = json.loads(msg.data)
            if data.get("id") == 1:
                res = data.get("result") or {}
                if "exceptionDetails" in res or "error" in data:
                    raise BackendError("page script failed: " + json.dumps(data)[:200])
                return str((res.get("result") or {}).get("value") or "")


async def get_auth_code(profile: str, timeout: float = 300, exe: Optional[str] = None, url: str = LOGIN_URL,
                        mark: str = REDIRECT_MARK, extra: Optional[List[str]] = None,
                        give_up_after_seen: float = 15) -> str:
    """Returns the authorization code once the person has signed in. Raises BackendError if they close the
    window, the wait times out, or no suitable browser is installed."""
    exe = exe or find_chromium()
    if not exe:
        raise BackendError("No Edge or Chrome found for the sign-in window. Use the code option instead.")
    os.makedirs(profile, exist_ok=True)
    try:
        os.remove(os.path.join(profile, "DevToolsActivePort"))
    except OSError:
        pass
    proc = subprocess.Popen(login_command(exe, url, profile, extra), stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        port = await _read_port(profile, proc)
        t0 = time.monotonic()
        seen_at: Optional[float] = None
        last_problem = "no details"
        async with aiohttp.ClientSession() as session:
            while time.monotonic() - t0 < timeout:
                if proc.poll() is not None:
                    raise BackendError("Sign-in was cancelled.")
                try:
                    async with session.get(f"http://127.0.0.1:{port}/json",
                                           timeout=aiohttp.ClientTimeout(total=3)) as r:
                        targets = await r.json(content_type=None)
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                    targets = []
                    last_problem = f"/json failed: {e!r}"
                for t in targets:
                    if t.get("type") == "page" and mark in (t.get("url") or ""):
                        seen_at = seen_at or time.monotonic()
                        if not t.get("webSocketDebuggerUrl"):
                            last_problem = "the page has no debugging socket"
                            continue
                        try:
                            text = await _page_text(session, t["webSocketDebuggerUrl"])
                            code = extract_code(text)
                            last_problem = f"read {len(text)} characters but found no code"
                        except Exception as e:                       # noqa: BLE001
                            code, last_problem = None, f"reading the page failed: {e!r}"
                        if code:
                            return code
                if seen_at and time.monotonic() - seen_at > give_up_after_seen:
                    raise BackendError("Couldn't read the code from the sign-in window (" + last_problem +
                                       "). Use \"Use my normal browser\" or paste the code instead.")
                await asyncio.sleep(0.7)
        raise BackendError("Sign-in timed out. Try again.")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
