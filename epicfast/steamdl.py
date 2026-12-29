"""Download a Steam game with DepotDownloader into a Steam library, then let Steam adopt the files.

DepotDownloader runs in its own console window, so its QR sign-in code and progress are shown as-is and
epicfast never sees a password.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Dict, List, Optional

from . import appinfo, steam

_jobs: Dict[int, dict] = {}
_lock = threading.Lock()
INSTALL_HINT = "winget install --exact --id SteamRE.DepotDownloader"


def downloader_exe() -> Optional[str]:
    """Where DepotDownloader is. winget's real folder is checked before its shortcut in WinGet\\Links: that
    shortcut is a symlink, which Windows can refuse to follow, and PATH is stale if epicfast was already open."""
    found = shutil.which("depotdownloader")
    if found and not os.path.islink(found):
        return found
    base = os.environ.get("LOCALAPPDATA")
    if base:
        winget = os.path.join(base, "Microsoft", "WinGet")
        pattern = os.path.join(glob.escape(os.path.join(winget, "Packages")),
                               "SteamRE.DepotDownloader*", "DepotDownloader.exe")
        for path in glob.glob(pattern) + [os.path.join(winget, "Links", "depotdownloader.exe")]:
            if os.path.isfile(path):
                return path
    return found


def libraries() -> List[dict]:
    root = steam.steam_root()
    return [{"path": d, "free": shutil.disk_usage(d).free} for d in (steam.library_folders(root) if root else [])]


def target_folder(root: str, appid: int, library: str) -> str:
    known = {os.path.normcase(d): d for d in steam.library_folders(root)}
    lib = known.get(os.path.normcase(os.path.normpath(library or "")))
    if not lib:
        raise OSError("that isn't one of your Steam library folders")
    name = appinfo.install_dir(os.path.join(root, "appcache", "appinfo.vdf"), appid)
    if not name:
        raise OSError("Steam hasn't cached this game's folder name yet: open its page in Steam once, then retry")
    if name in (".", "..") or re.search(r'[\\/:*?"<>|%]', name):
        raise OSError(f"unexpected folder name from Steam: {name!r}")
    return os.path.join(lib, "steamapps", "common", name)


def command_line(exe: str, appid: int, path: str, account: str, saved: bool, resume: bool) -> str:
    if any(c in s for s in (exe, path) for c in '"%'):
        raise OSError("that folder name can't be used on a command line")
    login = f"-username {account} -remember-password" if saved else "-qr -remember-password"
    check = " -validate" if resume else ""
    return (f'cmd /d /s /c ""{exe}" -app {int(appid)} {login} -max-downloads 64{check} -dir "{path}"'
            f' || (echo. & pause & exit 1)"')


def start(appid: int, library: str, steamid: str = "") -> str:
    appid = int(appid)
    if os.name != "nt":
        raise OSError("downloading Steam games is only supported on Windows")
    exe = downloader_exe()
    if not exe:
        raise OSError(f"DepotDownloader isn't installed. In a normal command window run: {INSTALL_HINT}")
    root = steam.steam_root()
    if not root:
        raise OSError("Steam not found")
    if any(g["appid"] == appid for g in steam.installed_games(root)):
        raise OSError("Steam already has this game installed")
    with _lock:
        if any(j["proc"].poll() is None for j in _jobs.values()):
            raise OSError("one Steam download is already running: wait for it, or close its window")
        path = target_folder(root, appid, library)
        person = next((a for a in steam.accounts(root) if a["id"] == steamid), None)
        if steamid and not person:
            raise OSError("that account isn't in the list")
        account = person["login"] if person else steam.account_name(root) or ""
        saved = bool(re.fullmatch(r"\w+", account)) and account in _remembered()
        resume = os.path.isdir(path) and bool(os.listdir(path))
        os.makedirs(path, exist_ok=True)
        proc = subprocess.Popen(command_line(exe, appid, path, account, saved, resume),
                                creationflags=subprocess.CREATE_NEW_CONSOLE)
        _jobs[appid] = {"proc": proc, "path": path, "account": account}
    return path


def _remembered() -> List[str]:
    """Sign-in names DepotDownloader has a saved login for."""
    config = steam.read_config()
    names = list(config.get("dd_accounts") or [])
    if config.get("dd_account"):                                    # saved by an older epicfast
        names.append(config["dd_account"])
    return names


def _remember(account: str, worked: bool) -> None:
    if not account:
        return
    names = [n for n in _remembered() if n != account]
    steam.save_config(dd_accounts=names + [account] if worked else names, dd_account="")


def status() -> Dict[str, str]:
    """{appid: "running" | "ready" | "failed"} for downloads started since epicfast opened."""
    out = {}
    with _lock:
        for appid, job in _jobs.items():
            code = job["proc"].poll()
            if code == 0 and not job.get("noted"):
                job["noted"] = True
                _remember(job["account"], True)                     # next time: no QR code
            elif code not in (None, 0) and not job.get("noted"):
                job["noted"] = True
                _remember(job["account"], False)                    # maybe an expired login: ask for QR again
            out[str(appid)] = "running" if code is None else "ready" if code == 0 else "failed"
    return out


def _steam_running() -> bool:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq steam.exe", "/NH"], capture_output=True, text=True,
                         creationflags=subprocess.CREATE_NO_WINDOW).stdout
    return "steam.exe" in out.lower()


def finish(appid: int) -> None:
    """Restart Steam and open its install window, so it checks the downloaded files and keeps them."""
    root = steam.steam_root()
    if os.name != "nt" or not root:
        raise OSError("Steam not found")
    if _steam_running():
        subprocess.Popen([os.path.join(root, "steam.exe"), "-shutdown"])
        for _ in range(60):
            time.sleep(1)
            if not _steam_running():
                break
        else:
            raise OSError("Steam didn't close. Exit it yourself (Steam > Exit), then try again")
    os.startfile(f"steam://install/{int(appid)}")            # noqa: S606 - an integer in a fixed URL
