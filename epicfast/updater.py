"""Update epicfast itself: look for a newer release, download its installer, run it silently, restart.

latest.json: {"version": "0.2.0", "url": "https://.../epicfast-setup.exe", "sha256": "...", "notes": "...",
              "page": "https://.../releases"}
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from typing import List, Optional

import aiohttp

from .version import __version__, update_url


class UpdateError(Exception):
    pass


def parse_version(v: str) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", (v or "").split("-")[0])[:4]]
    return tuple(nums + [0] * (4 - len(nums)))


def is_newer(candidate: str, current: str = __version__) -> bool:
    return parse_version(candidate) > parse_version(current)


def can_apply() -> bool:
    """Self-update runs the installer, so it only applies to the packaged Windows app."""
    return bool(getattr(sys, "frozen", False)) and os.name == "nt"


async def check(url: Optional[str] = None, current: str = __version__) -> dict:
    """{"configured", "current", "available", "version", "notes", "page", "can_apply"}. Never raises on network
    trouble: an unreachable update server just means "no update known"."""
    url = url if url is not None else update_url()
    out = {"configured": bool(url), "current": current, "available": False, "can_apply": can_apply()}
    if not url:
        return out
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async with s.get(url) as r:
                r.raise_for_status()
                info = await r.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        out["error"] = f"couldn't check for updates: {e}"
        return out
    ver = str(info.get("version", ""))
    if ver and is_newer(ver, current):
        out.update(available=True, version=ver, notes=info.get("notes", ""), page=info.get("page", ""),
                   _info=info)
    return out


async def download(info: dict, dest_dir: Optional[str] = None) -> str:
    """Download the installer named in latest.json and check its SHA-256. Returns the file path."""
    url, want = str(info.get("url", "")), str(info.get("sha256", "")).lower()
    if not url.startswith("https://"):
        raise UpdateError("the update isn't served over HTTPS, so it was not downloaded")
    if not re.fullmatch(r"[0-9a-f]{64}", want):
        raise UpdateError("the update has no checksum, so it was not downloaded")
    dest_dir = dest_dir or tempfile.mkdtemp(prefix="epicfast-update-")
    path = os.path.join(dest_dir, "epicfast-setup.exe")
    h = hashlib.sha256()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=900, sock_read=60)) as s:
            async with s.get(url) as r:
                r.raise_for_status()
                with open(path, "wb") as f:
                    async for chunk in r.content.iter_chunked(1 << 20):
                        h.update(chunk)
                        f.write(chunk)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        raise UpdateError(f"the update download failed: {e}") from e
    if h.hexdigest() != want:
        os.remove(path)
        raise UpdateError("the downloaded update didn't match its checksum, so it was not installed")
    return path


def installer_command(path: str) -> List[str]:
    return [path, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"]


def run_installer(path: str) -> None:
    """Start the installer detached, so it keeps going after epicfast exits."""
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP   # type: ignore[attr-defined]
    subprocess.Popen(installer_command(path), creationflags=flags, close_fds=True)
