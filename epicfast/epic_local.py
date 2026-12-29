"""Talk to the Epic Games Launcher's own files: find games it (or epicfast) installed, and register new installs.

The launcher keeps one `<guid>.item` JSON file per install in
%PROGRAMDATA%\\Epic\\EpicGamesLauncher\\Data\\Manifests, and each install folder holds `.egstore\\<guid>.manifest`
(+ `.mancpn`). Registering an install = writing those, which is what Legendary's own EGL sync does.
"""

from __future__ import annotations

import json
import os
import re
import string
import subprocess
import time
import uuid
from typing import Dict, Iterable, List, Optional

from . import installs


def manifests_dir() -> Optional[str]:
    base = os.environ.get("PROGRAMDATA")
    if not base:
        return None
    d = os.path.join(base, "Epic", "EpicGamesLauncher", "Data", "Manifests")
    return d if os.path.isdir(d) else None


def eos_dir() -> Optional[str]:
    """Where the Epic Online Services helper keeps its list of installed games (one .egi per install).
    Current launchers treat this list as the truth and delete any .item file that isn't in it."""
    base = os.environ.get("PROGRAMDATA")
    if not base:
        return None
    d = os.path.join(base, "Epic", "EpicOnlineServicesShared", "InstallHelper", "InstalledItems")
    return d if os.path.isdir(d) else None


def egi_installs() -> List[dict]:
    """The helper's records: [{guid, app, dir, state}]."""
    d = eos_dir()
    out: List[dict] = []
    if not d:
        return out
    for n in sorted(os.listdir(d)):
        if not n.lower().endswith(".egi"):
            continue
        try:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                v = json.load(f).get("v4") or {}
        except (OSError, ValueError):
            continue
        if v.get("artifactId"):
            out.append({"guid": v.get("installationId") or n[:-4], "app": v["artifactId"],
                        "dir": v.get("dir", ""), "state": v.get("state", ""),
                        "version": (v.get("manifestData") or {}).get("version") or None,
                        "tags": list(v.get("tags") or [])})
    return out


def _atomic_write(path: str, text: str) -> None:
    tmp = path + ".epicfast.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def write_egi(guid: str, game, path: str, manifest_bytes: bytes, tags: Optional[List[str]] = None) -> Optional[str]:
    """Record the install in the helper's list, the way the launcher itself would. Returns the .egi path
    (None when this launcher has no helper)."""
    d = eos_dir()
    if not d:
        return None
    version, exe, command, size = "", "", "", 0
    try:
        from legendary.models.manifest import Manifest
        m = Manifest.read_all(manifest_bytes)
        version, exe, command = m.meta.build_version or "", m.meta.launch_exe or "", m.meta.launch_command or ""
        size = sum(f.file_size for f in m.file_manifest_list.elements)
    except Exception:
        pass                                                      # bare/odd manifest: the record is still valid
    try:
        with open(os.path.join(d, "Revision.json"), encoding="utf-8") as f:
            number = int(json.load(f).get("number", 0)) + 1
    except (OSError, ValueError, AttributeError):
        number = 1
    ticks = int(time.time() * 10_000_000) + 621355968000000000      # .NET ticks, like the launcher writes
    root = os.path.normpath(path)
    meta = os.path.join(root, ".egstore")
    record = {"v4": {
        "installationId": guid, "state": "Installed", "revision": f"{ticks:016X}{number:016X}",
        "dir": root, "metaDir": meta, "manifestPath": os.path.join(meta, f"{guid}.manifest"),
        "pendingManifestPath": os.path.join(meta, "Pending", f"{guid}.manifest"), "platform": "Windows",
        "sandboxId": getattr(game, "namespace", "") or "", "itemId": getattr(game, "catalog_item_id", "") or "",
        "artifactId": game.app_name, "tags": list(tags or []), "pendingTags": [], "stagedVersion": "",
        "manifestData": {"version": version, "launchCommand": command, "launchExe": exe,
                         "prereqSHA1Hash": "", "buildSize": size},
        "pendingManifestData": {"version": "", "launchCommand": "", "launchExe": "", "prereqSHA1Hash": "",
                                "buildSize": 0},
        "manifestUris": []}}
    out = os.path.join(d, f"{guid}.egi")
    _atomic_write(out, json.dumps(record, separators=(",", ":")))
    _atomic_write(os.path.join(d, "Revision.json"), json.dumps({"timestamp": ticks, "number": number},
                                                              separators=(",", ":")))
    return out


def _read_items(d: str, sub: str = "") -> List[dict]:
    out = []
    folder = os.path.join(d, sub) if sub else d
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for n in names:
        if n.endswith(".item"):
            try:
                with open(os.path.join(folder, n), encoding="utf-8") as f:
                    out.append(json.load(f))
            except (OSError, ValueError):
                pass
    return out


def _complete_egstore(folder: str) -> Optional[dict]:
    """{"AppName": ..} if `folder` holds a finished install's .egstore marker (a top-level manifest)."""
    es = os.path.join(folder, ".egstore")
    try:
        names = os.listdir(es)
    except OSError:
        return None
    manifests = [n for n in names if n.endswith(".manifest")]
    if not manifests:
        return None

    def mtime(n: str) -> float:
        try:
            return os.path.getmtime(os.path.join(es, n[:-len(".mancpn")] + ".manifest"))
        except OSError:
            return 0.0
    # newest first: after an epicfast update the launcher's older <GUID> marker may sit next to ours
    for n in sorted((n for n in names if n.endswith(".mancpn")), key=mtime, reverse=True):
        if n.endswith(".mancpn"):
            try:
                with open(os.path.join(es, n), encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            if d.get("AppName"):
                guid = n[:-len(".mancpn")]
                mf = guid + ".manifest" if guid + ".manifest" in manifests else manifests[0]
                d["version"] = _manifest_version(os.path.join(es, mf))
                return d
    return None


_VERSION_CACHE: Dict[tuple, Optional[str]] = {}


def _manifest_version(path: str) -> Optional[str]:
    """Build version recorded in a game's .egstore manifest (None if it can't be read). Cached per file+mtime."""
    try:
        key = (path, os.path.getmtime(path))
    except OSError:
        return None
    if key not in _VERSION_CACHE:
        _VERSION_CACHE[key] = _read_manifest_version(path)
    return _VERSION_CACHE[key]


def _read_manifest_version(path: str) -> Optional[str]:
    try:
        from legendary.models.manifest import Manifest
        with open(path, "rb") as f:
            return Manifest.read_all(f.read()).meta.build_version
    except Exception:                                            # noqa: BLE001
        return None


def _launcher_installed_dat() -> Dict[str, dict]:
    """Epic keeps a plain list of every installed game in ProgramData\\Epic\\UnrealEngineLauncher."""
    base = os.environ.get("PROGRAMDATA")
    out: Dict[str, dict] = {}
    if not base:
        return out
    try:
        with open(os.path.join(base, "Epic", "UnrealEngineLauncher", "LauncherInstalled.dat"), encoding="utf-8") as f:
            for it in json.load(f).get("InstallationList", []):
                name = it.get("AppName") or it.get("ArtifactId")
                if name and it.get("InstallLocation"):
                    out[name] = {"path": it["InstallLocation"], "version": it.get("AppVersion")}
    except (OSError, ValueError, AttributeError):
        pass
    return out


def _heroic_installed() -> Dict[str, dict]:
    """Games installed through Heroic (its own Legendary config), whichever login epicfast is using."""
    from .gui.backend import heroic_config_dir
    out: Dict[str, dict] = {}
    d = heroic_config_dir()
    if not d:
        return out
    try:
        with open(os.path.join(d, "installed.json"), encoding="utf-8") as f:
            for name, it in json.load(f).items():
                if isinstance(it, dict) and it.get("install_path"):
                    out[name] = {"path": it["install_path"], "version": it.get("version"),
                                 "tags": it.get("install_tags") if isinstance(it.get("install_tags"), list) else None}
    except (OSError, ValueError):
        pass
    return out


def installed_games(extra_dirs: Iterable[str] = ()) -> Dict[str, dict]:
    """{app_name: {"path", "version"}} for games installed through the Epic launcher or epicfast.

    Sources: the launcher's finished .item files; and any folder (the launcher's pending install folders,
    the epicfast library folder, the usual Epic Games folders, plus `extra_dirs`) whose .egstore holds a
    completed manifest.
    """
    out: Dict[str, dict] = {}
    out.update(_launcher_installed_dat())
    out.update({k: v for k, v in _heroic_installed().items() if k not in out})
    d = manifests_dir()
    scan: List[str] = []
    titles: Dict[str, str] = {}
    for e in egi_installs():                                      # the helper's list: where current Epic keeps installs
        if e["state"] == "Installed" and e["dir"]:
            out[e["app"]] = {"path": e["dir"], "version": e["version"], "tags": e["tags"]}
    if d:
        for it in _read_items(d):
            if not it.get("bIsIncompleteInstall") and it.get("AppName") and it.get("InstallLocation"):
                out[it["AppName"]] = {"path": it["InstallLocation"], "version": it.get("AppVersionString"),
                                      "tags": list(it.get("InstallTags") or []),
                                      **({"title": it["DisplayName"]} if it.get("DisplayName") else {})}
        for it in _read_items(d, "Pending"):                      # the folder may have been finished by epicfast
            if it.get("InstallLocation"):
                scan.append(it["InstallLocation"])
                if it.get("AppName") and it.get("DisplayName"):
                    titles[it["AppName"]] = it["DisplayName"]
    for app, it in installs.load().items():                       # epicfast's own record: any drive or folder
        current = out.get(app)
        if current and os.path.isdir(current.get("path") or ""):
            continue
        m = _complete_egstore(it["path"])
        if m and m["AppName"] == app:                             # skip if moved, deleted or drive unplugged
            out[app] = {"path": it["path"], "version": m.get("version") or it.get("version"),
                        "tags": it.get("tags"), **({"title": it["title"]} if it.get("title") else {})}
    roots = list(extra_dirs)
    for pf in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if pf:
            roots.append(os.path.join(pf, "Epic Games"))
    for root in roots:
        try:
            scan.extend(os.path.join(root, n) for n in os.listdir(root))
        except OSError:
            pass
    for folder in scan:
        m = _complete_egstore(folder)
        if m and m["AppName"] not in out:
            out[m["AppName"]] = {"path": folder, "version": m.get("version"), "tags": None,
                                 **({"title": titles[m["AppName"]]} if m["AppName"] in titles else {})}
    # the folder itself is the truth about what is installed: the launcher's lists (LauncherInstalled.dat and
    # co.) are not updated when epicfast updates a game, and kept showing the old version -> a permanent UPDATE
    for app, it in out.items():
        m = _complete_egstore(it.get("path") or "")
        if m and m.get("AppName") == app and m.get("version"):
            it["version"] = m["version"]
    return out


class LauncherRunning(Exception):
    """The Epic Games Launcher is open; it keeps its install list in memory and wipes what we write."""


def launcher_running() -> bool:
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq EpicGamesLauncher.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "epicgameslauncher.exe" in out.lower()


def register(core, game, path: str, manifest_bytes: bytes, platform: str = "Windows",
             install_tags: Optional[List[str]] = None, verify: bool = False) -> str:
    """Make the Epic Games Launcher list this folder as installed. Returns a message for the user."""
    from legendary.models.egl import EGLManifest

    helper = eos_dir()                                            # current launchers: the helper's list is the truth
    if not helper and launcher_running():
        raise LauncherRunning("The Epic Games Launcher is open. Quit it completely (right-click its tray icon, "
                              "then Exit), then try again.")

    d = manifests_dir()
    if not d and not helper:
        return "Epic Games Launcher not found on this PC, so the game wasn't added to it"
    existing = half = None
    if d:
        core.egl.programdata_path = d
        existing = next((it for it in _read_items(d) if it.get("AppName") == game.app_name), None)
        half = _pending_item_for(d, game.app_name, path)
    known = next((e["guid"] for e in egi_installs() if e["app"] == game.app_name), None)
    guid = (known or (existing or {}).get("InstallationGuid") or (half or {}).get("InstallationGuid")
            or uuid.uuid4().hex.upper())
    es = os.path.join(path, ".egstore")
    os.makedirs(es, exist_ok=True)
    if not helper:
        _, igame = core.import_game(game, path, platform=platform)
        igame.egl_guid = guid
        igame.needs_verification = verify                         # False: all files SHA-1 verified; True: Epic checks
        igame.install_tags = list(install_tags or [])
    with open(os.path.join(es, f"{guid}.manifest"), "wb") as f:
        f.write(manifest_bytes)
    with open(os.path.join(es, f"{guid}.mancpn"), "w", encoding="utf-8") as f:
        json.dump({"FormatVersion": 0, "AppName": game.app_name, "CatalogItemId": game.catalog_item_id,
                   "CatalogNamespace": game.namespace}, f, indent=4, sort_keys=True)
    if not helper:                                                # the helper-era launcher deletes .item files
        core.egl.set_manifest(EGLManifest.from_lgd_game(game, igame))
    for ext in (".manifest", ".mancpn"):                         # drop the app-name markers write_egstore left
        stale = os.path.join(es, game.app_name.upper() + ext)
        if os.path.basename(stale) != guid + ext and os.path.isfile(stale):
            os.remove(stale)
    if half:
        _drop_pending(d, half)
    try:
        write_egi(guid, game, path, manifest_bytes, install_tags)
    except OSError as e:
        raise RuntimeError(f"couldn't write Epic's install list ({e}); the game won't show as installed") from e
    return "added to the Epic Games Launcher (open it to see it)"


def _same_folder(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a or "")) == os.path.normcase(os.path.abspath(b or ""))


def _pending_item_for(d: str, app_name: str, path: str) -> Optional[dict]:
    """The launcher's half-finished install record for this game in this very folder, if there is one."""
    for it in _read_items(d, "Pending"):
        if it.get("AppName") == app_name and _same_folder(it.get("InstallLocation", ""), path):
            return it
    return None


def _drop_pending(d: str, item: dict) -> None:
    """Remove the launcher's 'unfinished install' record (and its leftover staging manifest) now that the
    folder holds a complete, verified install that we have registered instead."""
    guid = item.get("InstallationGuid")
    if not guid:
        return
    try:
        os.remove(os.path.join(d, "Pending", f"{guid}.item"))
    except OSError:
        pass
    loc = item.get("InstallLocation")
    if loc:
        try:
            os.remove(os.path.join(loc, ".egstore", "Pending", f"{guid}.manifest"))
        except OSError:
            pass


def launcher_apps() -> set:
    """App names the Epic launcher has a finished install record for."""
    d = manifests_dir()
    names = {e["app"] for e in egi_installs() if e["state"] == "Installed"}
    if d:
        names |= {it["AppName"] for it in _read_items(d) if it.get("AppName") and not it.get("bIsIncompleteInstall")}
    return names


def write_markers(folder: str, game, manifest_bytes: bytes) -> None:
    """Leave the .egstore markers the launcher (and Legendary) read, for an install that has none."""
    es = os.path.join(folder, ".egstore")
    os.makedirs(es, exist_ok=True)
    name = game.app_name.upper()
    with open(os.path.join(es, name + ".manifest"), "wb") as f:
        f.write(manifest_bytes)
    with open(os.path.join(es, name + ".mancpn"), "w", encoding="utf-8") as f:
        json.dump({"FormatVersion": 0, "AppName": game.app_name,
                   "CatalogItemId": getattr(game, "catalog_item_id", ""),
                   "CatalogNamespace": getattr(game, "namespace", "")}, f)


def egstore_manifest(folder: str, app_name: Optional[str] = None) -> Optional[bytes]:
    """Bytes of the top-level build manifest in a finished install's .egstore (None if there isn't one).
    Newest marker first (an epicfast update leaves the launcher's older one beside it); app_name filters."""
    es = os.path.join(folder, ".egstore")
    try:
        names = os.listdir(es)
    except OSError:
        return None

    def mtime(n: str) -> float:
        try:
            return os.path.getmtime(os.path.join(es, n[:-len(".mancpn")] + ".manifest"))
        except OSError:
            return 0.0
    for n in sorted((n for n in names if n.endswith(".mancpn")), key=mtime, reverse=True):
        if app_name:
            try:
                with open(os.path.join(es, n), encoding="utf-8") as f:
                    if json.load(f).get("AppName") != app_name:
                        continue
            except (OSError, ValueError):
                continue
        if True:
            mf = n[:-len(".mancpn")] + ".manifest"
            if mf in names:
                try:
                    with open(os.path.join(es, mf), "rb") as f:
                        return f.read()
                except OSError:
                    return None
    return None


def unregistered_installs(extra_dirs: Iterable[str] = ()) -> Dict[str, dict]:
    """Finished installs (a complete .egstore marker) that the Epic launcher has no finished record for:
    {app_name: {"path", "version"}}. These are the games epicfast installed that Epic doesn't list yet."""
    d = manifests_dir()
    if not d and not eos_dir():
        return {}
    known = launcher_apps()
    scan: List[str] = list(extra_dirs)
    for it in (_read_items(d, "Pending") if d else []):
        if it.get("InstallLocation"):
            scan.append(it["InstallLocation"])
    for pf in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if pf:
            scan.append(os.path.join(pf, "Epic Games"))
    folders: List[str] = []
    for root in scan:
        if _complete_egstore(root):
            folders.append(root)
        try:
            folders.extend(os.path.join(root, n) for n in os.listdir(root))
        except OSError:
            pass
    out: Dict[str, dict] = {}
    for folder in folders:
        m = _complete_egstore(folder)
        if m and m["AppName"] not in known and m["AppName"] not in out:
            out[m["AppName"]] = {"path": folder, "version": m.get("version")}
    return out


# ------------------------------------------------------------------ finding installs nothing recorded
_SKIP_DIRS = {"windows", "$recycle.bin", "system volume information", "program files", "program files (x86)",
              "programdata", "users", "appdata", "perflogs", "recovery", "msdownld.tmp", "wudownloadcache",
              "windowsapps", "xboxgames", "wpsystem", "steamlibrary", "node_modules", "temp"}


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _subdirs(path: str) -> List[str]:
    try:
        return [e.path for e in os.scandir(path)
                if e.is_dir(follow_symlinks=False) and e.name.lower() not in _SKIP_DIRS
                and not e.name.startswith(("$", "."))]
    except OSError:
        return []


def search_roots(library_dir: Optional[str] = None) -> List[str]:
    roots: List[str] = [library_dir] if library_dir else []
    for pf in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if pf:
            roots.append(os.path.join(pf, "Epic Games"))
    if os.name == "nt":
        roots += [f"{c}:\\" for c in string.ascii_uppercase if os.path.isdir(f"{c}:\\")]
    else:
        roots.append(os.path.expanduser("~"))
    return [r for r in dict.fromkeys(roots) if r and os.path.isdir(r)]


def find_installs(wanted: Dict[str, set], roots: Iterable[str]) -> Dict[str, str]:
    """Look for game folders by name. `wanted` is {app_name: {normalised folder or title names}}; every root's
    folders and their sub-folders are checked (so `D:\\rocketleague\\rocketleague` is found even though
    `D:\\rocketleague` only wraps it). Returns {app_name: folder} for the fullest match of each game."""
    cands: List[str] = []
    for root in roots:
        for c1 in _subdirs(root):
            cands.append(c1)
            cands.extend(_subdirs(c1))
    best: Dict[str, tuple] = {}
    for c in cands:
        n = _norm(os.path.basename(c))
        hit = [a for a, names in wanted.items() if n and n in names]
        if not hit:
            continue
        try:
            entries = os.listdir(c)
        except OSError:
            continue
        if not [e for e in entries if e not in (".epicfast",)]:
            continue                                               # empty
        visible = [e for e in entries if not e.startswith(".")]
        if len(visible) == 1 and os.path.isdir(os.path.join(c, visible[0])) and _norm(visible[0]) == n:
            continue                                               # just a wrapper around the real folder
        for a in hit:
            if a not in best or len(entries) > best[a][0]:
                best[a] = (len(entries), c)
    return {a: v[1] for a, v in best.items()}


def pending_installs() -> Dict[str, dict]:
    """The launcher's unfinished-install records whose folder holds the game's program: {app_name: item}."""
    d = manifests_dir()
    out: Dict[str, dict] = {}
    for it in (_read_items(d, "Pending") if d else []):
        loc, exe = it.get("InstallLocation"), (it.get("LaunchExecutable") or "").replace("\\", "/")
        if it.get("AppName") and loc and exe and os.path.isfile(os.path.join(loc, exe)):
            out[it["AppName"]] = it
    return out


def launcher_exe() -> Optional[str]:
    for pf in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if not pf:
            continue
        for sub in ("Win64", "Win32"):
            p = os.path.join(pf, "Epic Games", "Launcher", "Portal", "Binaries", sub, "EpicGamesLauncher.exe")
            if os.path.isfile(p):
                return p
    return None


def restart_launcher() -> str:
    """Close the Epic Games Launcher and open it again so it re-reads its install list."""
    exe = launcher_exe()
    if not exe:
        raise RuntimeError("couldn't find the Epic Games Launcher to start it again")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(["taskkill", "/IM", "EpicGamesLauncher.exe"], capture_output=True, timeout=15, creationflags=flags)
    for _ in range(20):                                           # let it exit on its own first
        if not launcher_running():
            break
        time.sleep(0.5)
    else:
        subprocess.run(["taskkill", "/F", "/IM", "EpicGamesLauncher.exe"], capture_output=True, timeout=15,
                       creationflags=flags)
        time.sleep(1)
    subprocess.Popen([exe], close_fds=True, creationflags=flags)
    return "restarted the Epic Games Launcher"
