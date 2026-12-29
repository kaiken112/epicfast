"""What the GUI server needs from "Epic": a small interface plus the real Legendary-backed one.

The server only talks to a Backend, so tests can swap in a fake one that serves a mock CDN.
All methods are blocking (they do network I/O through Legendary) and are called from threads.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from .. import accounts as acc
from ..install import folder_status
from ..install import (add_present_files, download_bytes, finish_install, plan_with_delta, safe_dirname,
                       selection_to_tags)
from ..plan import Plan, plan_from_manifest, tag_summary


class BackendError(Exception):
    """A problem to show the user (not logged in, unknown game, bad selection ...)."""


@dataclass
class Prepared:
    app_name: str
    title: str
    path: str
    plan: Plan
    urls: List[str]
    secrets: Optional[Dict[str, str]]
    install_bytes: int                 # what ends up on disk (whole selection)
    download_bytes: int                # compressed bytes that still have to come over the wire
    kept_bytes: int = 0                # already in place (delta update)
    note: Optional[str] = None
    is_update: bool = False
    image: Optional[str] = None
    finish: Callable[[], List[str]] = lambda: []
    manifest: object = None            # the build being installed (for the after-download completeness check)


class Backend:
    def session(self) -> dict: raise NotImplementedError
    def login_code(self, raw: str) -> dict: raise NotImplementedError
    def login_heroic(self) -> dict: raise NotImplementedError
    def logout(self) -> None: raise NotImplementedError
    def accounts(self) -> List[dict]: raise NotImplementedError
    def switch_account(self, account_id: str) -> dict: raise NotImplementedError
    def add_account(self, raw: str) -> dict: raise NotImplementedError
    def remove_account(self, account_id: str) -> dict: raise NotImplementedError
    def library(self, refresh: bool = False) -> List[dict]: raise NotImplementedError
    def describe(self, app_name: str) -> dict: raise NotImplementedError
    def take_notes(self) -> List[str]: return []
    def find_installs(self) -> List[dict]: return []
    def add_to_epic(self, app_name: str, path: str) -> str: raise NotImplementedError
    def restart_epic(self) -> str: raise NotImplementedError
    def prepare(self, app_name: str, selection: Optional[dict], path: str, no_delta: bool = False,
                register: bool = False, prefer: Optional[str] = None) -> Prepared: raise NotImplementedError
    def play(self, app_name: str) -> dict: raise NotImplementedError


_IMG_PREFERENCE = ("DieselGameBoxTall", "OfferImageTall", "DieselGameBox", "Thumbnail", "OfferImageWide")


def pick_image(metadata: dict) -> Optional[str]:
    imgs = {i.get("type"): i.get("url") for i in (metadata or {}).get("keyImages", []) if i.get("url")}
    for t in _IMG_PREFERENCE:
        if t in imgs:
            return imgs[t]
    return next(iter(imgs.values()), None)


def component_sizes(manifest, summary, components) -> List[dict]:
    """Exact on-disk size of each component (base game + its tags), files counted once."""
    out = []
    for key, (title, tags) in components.items():
        plan = plan_from_manifest(manifest, [t for t in tags if t])
        out.append({"key": key, "title": title, "bytes": plan.total_bytes, "tags": [t for t in tags if t]})
    return out


def own_config_dir() -> str:
    """epicfast's own Epic login lives here (separate from Heroic's)."""
    return os.path.join(os.path.expanduser("~"), ".epicfast", "legendary")


def heroic_config_dir() -> Optional[str]:
    """Heroic's Legendary config folder, if it has a saved login."""
    home = os.path.expanduser("~")
    cands = []
    if os.environ.get("APPDATA"):
        cands.append(os.path.join(os.environ["APPDATA"], "heroic", "legendaryConfig", "legendary"))
    cands += [os.path.join(home, ".config", "heroic", "legendaryConfig", "legendary"),
              os.path.join(home, "Library", "Application Support", "heroic", "legendaryConfig", "legendary")]
    return next((c for c in cands if os.path.isfile(os.path.join(c, "user.json"))), None)


def parse_auth_code(raw: str) -> str:
    """Accepts the bare code, a quoted code, or the whole JSON Epic shows after login."""
    raw = (raw or "").strip()
    if raw.startswith("{"):
        try:
            raw = str(json.loads(raw).get("authorizationCode") or "")
        except ValueError:
            raw = ""
    raw = raw.strip().strip('"').strip("'").strip()
    if not re.fullmatch(r"[A-Za-z0-9]{20,64}", raw):
        raise BackendError("That doesn't look like an Epic code. Copy the value after \"authorizationCode\" "
                           "(32 letters and numbers) from the page Epic shows after you sign in.")
    return raw


class EpicBackend(Backend):
    def __init__(self, config_dir: Optional[str] = None, platform: str = "Windows"):
        self.library_dir: Optional[str] = None            # set by the server: where epicfast installs by default
        self.config_dir = os.path.expandvars(config_dir) if config_dir else own_config_dir()
        self.platform = platform
        self.on_config: Optional[Callable[[str], None]] = None     # told when the login source changes
        self._lock = threading.RLock()            # Legendary's core is not thread-safe
        self._core = None
        self._games: Optional[list] = None
        self._manifest_cache: dict = {}               # app_name -> (time, _load result); see _load
        self.scan_info: dict = {}
        self._notes: List[str] = []                   # things done for the user, shown once by the page

    # -- login
    def _new_core(self, config_dir: Optional[str] = None):
        d = config_dir or self.config_dir
        os.makedirs(d, exist_ok=True)
        os.environ["LEGENDARY_CONFIG_PATH"] = d
        try:
            from legendary.core import LegendaryCore
        except ImportError as e:
            raise BackendError("legendary-gl is not installed (pip install legendary-gl)") from e
        return LegendaryCore()

    def _login(self):
        with self._lock:
            if self._core is not None:
                return self._core
            core = self._new_core()
            try:
                ok = core.login()
            except Exception as e:                   # noqa: BLE001 - no/expired saved login
                if type(e).__name__ not in ("ValueError", "InvalidCredentialsError"):
                    raise
                ok = False
            if not ok:
                raise BackendError("Sign in to your Epic account to continue.")
            self._core = core
            return core

    def _reset(self):
        self._core, self._games = None, None
        self._manifest_cache.clear()

    def _source(self) -> str:
        h = heroic_config_dir()
        return "heroic" if h and os.path.normcase(os.path.abspath(self.config_dir)) == os.path.normcase(os.path.abspath(h)) else "epicfast"

    def session(self) -> dict:
        out = {"heroic_available": bool(heroic_config_dir()), "source": self._source(), "accounts": self.accounts()}
        try:
            core = self._login()
            return {**out, "logged_in": True, "account": getattr(core.lgd, "userdata", {}).get("displayName")}
        except BackendError as e:
            return {**out, "logged_in": False, "error": str(e)}

    def _switch(self, config_dir: str):
        self.config_dir = config_dir
        self._reset()
        if self.on_config:
            self.on_config(config_dir)

    def login_code(self, raw: str) -> dict:
        code = parse_auth_code(raw)
        with self._lock:
            if self._source() == "heroic":
                self._switch(own_config_dir())       # never overwrite Heroic's session with a different account
            self._reset()
            core = self._new_core()
            if not core.auth_code(code):
                raise BackendError("Epic didn't accept that code. Codes expire after a few minutes and work "
                                   "once, so sign in again and copy the new one.")
            self._core = None
            return self.session()

    def login_heroic(self) -> dict:
        d = heroic_config_dir()
        if not d:
            raise BackendError("Couldn't find a saved Heroic login on this computer.")
        with self._lock:
            self._switch(d)
            s = self.session()
        if not s["logged_in"]:
            self._switch(own_config_dir())
            raise BackendError("Heroic's saved login has expired. Open Heroic and sign in again, or sign in here.")
        return s

    def logout(self) -> None:
        """Sign out of the account in use (Heroic's is only set aside); another saved account takes over."""
        with self._lock:
            cur = self._current()
            if cur is None:                          # a config folder epicfast doesn't manage (--config-dir)
                try:
                    self._login().lgd.invalidate_userdata()
                except BackendError:
                    pass
                self._reset()
                return
            self.remove_account(cur["id"])

    # -- several accounts
    def _entries(self) -> List[dict]:
        return acc.list_accounts(own_config_dir(), heroic_config_dir())

    def _current(self, entries: Optional[List[dict]] = None) -> Optional[dict]:
        here = acc.norm(self.config_dir)
        return next((e for e in (entries if entries is not None else self._entries())
                     if acc.norm(e["config_dir"]) == here), None)

    def accounts(self) -> List[dict]:
        entries = self._entries()
        cur = self._current(entries)
        return [{"id": e["id"], "name": e["name"] or "Epic account", "source": e["source"], "active": e is cur}
                for e in entries]

    def switch_account(self, account_id: str) -> dict:
        with self._lock:
            target = next((e for e in self._entries() if e["id"] == account_id), None)
            if target is None:
                raise BackendError("That account isn't available any more.")
            prev = self.config_dir
            self._switch(target["config_dir"])
            s = self.session()
            if not s["logged_in"]:
                self._switch(prev)
                raise BackendError("That account's sign-in has expired. Remove it and add it again.")
            return s

    def add_account(self, raw: str) -> dict:
        """Sign in with another Epic account without touching the one in use, then switch to it."""
        code = parse_auth_code(raw)
        with self._lock:
            entries = self._entries()
            new_id = acc.new_id()
            d = acc.config_dir_for(new_id)
            try:
                core = self._new_core(d)
                ok = core.auth_code(code)
            except BaseException:
                shutil.rmtree(os.path.dirname(d), ignore_errors=True)
                raise
            if not ok:
                shutil.rmtree(os.path.dirname(d), ignore_errors=True)
                raise BackendError("Epic didn't accept that code. Codes expire after a few minutes and work "
                                   "once, so sign in again and copy the new one.")
            epic_id = acc.read_info(d)["account_id"] or (getattr(core.lgd, "userdata", None) or {}).get("account_id")
            same = acc.same_account(entries, epic_id)
            if same:                                  # already added: just refresh its saved sign-in
                shutil.copy2(os.path.join(d, "user.json"), os.path.join(same["config_dir"], "user.json"))
                shutil.rmtree(os.path.dirname(d), ignore_errors=True)
                target = same["config_dir"]
            else:
                acc.register(new_id)
                target = d
            self._switch(target)
            return self.session()

    def remove_account(self, account_id: str) -> dict:
        """Forget an account. Heroic's login is never touched; if the account was in use, another one takes over."""
        with self._lock:
            entries = self._entries()
            target = next((e for e in entries if e["id"] == account_id), None)
            if target is None:
                raise BackendError("That account isn't signed in here.")
            was_active = acc.norm(target["config_dir"]) == acc.norm(self.config_dir)
            if target["id"] == acc.MAIN:
                try:
                    os.remove(os.path.join(target["config_dir"], "user.json"))
                except OSError:
                    pass
            elif target["source"] == "epicfast":
                acc.unregister(target["id"])
            if was_active:
                rest = [e for e in entries if e is not target and e["source"] == "epicfast"]
                self._switch(rest[0]["config_dir"] if rest else own_config_dir())
            return self.session()

    # -- library
    def library(self, refresh: bool = False) -> List[dict]:
        with self._lock:
            core = self._login()
            if self._games is None or refresh:
                self._manifest_cache.clear()
                games, _ = core.get_game_and_dlc_list(update_assets=True, platform=self.platform)
                self._games = [g for g in games if not g.is_dlc]
                try:                                           # Unreal Engine versions; never break the library
                    from ..unreal import engines
                    self._games += engines(core, self.platform, update=False)
                except Exception:                              # noqa: BLE001
                    pass
            installed = {ig.app_name: ig for ig in core.get_installed_list()}
            from .. import epic_local
            self._sync_launcher(core)
            local = epic_local.installed_games([self.library_dir] if self.library_dir else [])
            latest = self._latest_builds(core, force=refresh)
            out = []
            for g in sorted(self._games, key=lambda g: g.app_title.lower()):
                ig = installed.get(g.app_name)
                loc = local.get(g.app_name)
                version = (getattr(ig, "version", None) if ig else None) or (loc or {}).get("version")
                newest = latest.get(g.app_name)
                is_installed = ig is not None or loc is not None
                where = (getattr(ig, "install_path", None) if ig else None) or (loc or {}).get("path")
                missing = folder_status(where, g.app_name) if is_installed and where and os.path.isdir(where) else None
                out.append({"app_name": g.app_name, "title": g.app_title,
                            "image": pick_image(g.metadata),
                            "installed": is_installed,
                            "install_path": (getattr(ig, "install_path", None) if ig else None) or (loc or {}).get("path"),
                            "version": version, "latest": newest,
                            "update": bool(is_installed and ((version and newest and version != newest) or missing)),
                            "repair": bool(missing), "missing": missing or 0,
                            "install_tags": _tags_of(ig, loc),
                            "external": bool(getattr(g, "third_party_store", None))})
            owned = {g.app_name for g in self._games}
            for app_name, loc in sorted(local.items(), key=lambda kv: (kv[1].get("title") or kv[0]).lower()):
                if app_name in owned or not loc.get("title"):
                    continue                                       # not an Epic game we can name
                if not os.path.isdir(loc.get("path") or ""):
                    continue                                       # the folder is gone
                out.append({"app_name": app_name, "title": loc["title"], "image": None, "installed": True,
                            "install_path": loc["path"], "version": loc.get("version"), "latest": None,
                            "update": False, "install_tags": loc.get("tags"), "external": False,
                            "not_owned": True})                    # on this PC, but not in the signed-in account
            return out

    def _latest_builds(self, core, force: bool = False) -> Dict[str, str]:
        """Newest build per game. Asked of Epic afresh (at most once a minute): the cached list goes stale and
        would hide updates that Epic itself already shows."""
        import time
        now = time.time()
        cached = getattr(self, "_builds", None)
        if cached and not force and now - cached[0] < 60:
            return cached[1]
        for fresh in (True, False):                                # fall back to the cache when offline
            try:
                latest = {a.app_name: a.build_version for a in core.get_assets(fresh, self.platform)}
            except Exception:                                      # noqa: BLE001
                continue
            self._builds = (now, latest)
            return latest
        return {}

    def add_to_epic(self, app_name: str, path: str) -> str:
        """List a game that is already installed in `path` in the Epic Games Launcher, without re-checking it:
        the launcher is told to validate the files itself the first time it sees the game."""
        from .. import epic_local
        from ..cli import cdn_manifest
        if not os.path.isdir(path or ""):
            raise BackendError("That folder doesn't exist.")
        if not epic_local.manifests_dir() and not epic_local.eos_dir():
            raise BackendError("The Epic Games Launcher isn't installed on this PC.")
        with self._lock:
            core = self._login()
            from ..unreal import find_app
            game = find_app(core, app_name, self.platform, update_meta=True)
            if not game:
                raise BackendError(f"'{app_name}' is not in your library")
            if getattr(game, "third_party_store", None):
                raise BackendError(f"{game.app_title} is managed by {game.third_party_store}, not Epic")
            data = epic_local.egstore_manifest(path)
            if data is None:
                try:
                    data = cdn_manifest(core, game, self.platform)[0]
                except Exception as e:                           # noqa: BLE001
                    raise BackendError(f"couldn't fetch the manifest for {game.app_title}: {e}") from e
                epic_local.write_markers(path, game, data)
            try:
                return epic_local.register(core, game, path, data, self.platform, install_tags=[], verify=True)
            except epic_local.LauncherRunning as e:
                raise BackendError(str(e)) from e
            except Exception as e:                               # noqa: BLE001
                raise BackendError(f"couldn't add {game.app_title} to the Epic Games Launcher: {e}") from e

    def restart_epic(self) -> str:
        from .. import epic_local
        try:
            return epic_local.restart_launcher()
        except Exception as e:                                   # noqa: BLE001
            raise BackendError(f"couldn't restart the Epic Games Launcher: {e}") from e

    def find_installs(self) -> List[dict]:
        """Games that are installed on this PC (found by folder name) but that neither epicfast nor the Epic
        launcher has a finished record for: [{"app_name", "title", "path", "tags"}]."""
        from .. import epic_local
        with self._lock:
            if self._games is None:
                self.library()
            core = self._login()
            listed = epic_local.launcher_apps() | {i.app_name for i in core.get_installed_list()}
            wanted: Dict[str, set] = {}
            titles: Dict[str, str] = {}
            for g in self._games or []:
                if g.app_name in listed or getattr(g, "third_party_store", None):
                    continue
                folder = ((g.metadata or {}).get("customAttributes", {}).get("FolderName", {}) or {}).get("value")
                names = {epic_local._norm(g.app_title), epic_local._norm(folder)} - {""}
                wanted[g.app_name], titles[g.app_name] = names, g.app_title
            found: Dict[str, str] = {}
            pend = epic_local.pending_installs()
            for app_name, it in pend.items():                       # the launcher already knows where it started
                if app_name in wanted:
                    found[app_name] = it["InstallLocation"]
            rest = {a: n for a, n in wanted.items() if a not in found}
            roots = epic_local.search_roots(self.library_dir)
            found.update(epic_local.find_installs(rest, roots))
            self.scan_info = {"games": len(wanted), "listed": len(listed), "roots": roots}
            return [{"app_name": a, "title": titles[a], "path": p,
                     "tags": list((pend.get(a) or {}).get("InstallTags") or []) or None}
                    for a, p in sorted(found.items(), key=lambda kv: titles[kv[0]].lower())]

    def take_notes(self) -> List[str]:
        with self._lock:
            notes, self._notes = self._notes, []
            return notes

    def _sync_launcher(self, core) -> None:
        """Add games epicfast installed to the Epic Games Launcher if it doesn't list them yet."""
        from .. import epic_local
        if not epic_local.manifests_dir() and not epic_local.eos_dir():
            return
        try:
            todo = self._launcher_todo(core, epic_local)
        except Exception:                                          # noqa: BLE001 - a nicety, never fatal
            return
        by_name = {g.app_name: g for g in (self._games or [])}
        added = []
        for app_name, (path, data) in todo.items():
            game = by_name.get(app_name)
            if game is None or getattr(game, "third_party_store", None):
                continue                                           # not ours to add (another account's game, etc.)
            try:
                if epic_local.egstore_manifest(path) is None:
                    epic_local.write_markers(path, game, data)
                epic_local.register(core, game, path, data, self.platform, install_tags=[])
            except Exception:                                      # noqa: BLE001 - leave it for the next refresh
                continue
            added.append(game.app_title)
        if added:
            self._notes.append("Added to the Epic Games Launcher: " + ", ".join(added)
                               + ". Restart the launcher if it is open to see them.")

    def _launcher_todo(self, core, epic_local) -> Dict[str, tuple]:
        """{app_name: (folder, manifest_bytes)} for finished installs the launcher doesn't list."""
        igames = list(core.get_installed_list())
        dirs = ([self.library_dir] if self.library_dir else []) + [ig.install_path for ig in igames]
        dirs += [v["path"] for v in epic_local._heroic_installed().values() if v.get("path")]
        todo: Dict[str, tuple] = {}
        for app_name, loc in epic_local.unregistered_installs(dirs).items():
            data = epic_local.egstore_manifest(loc["path"])
            if data:
                todo[app_name] = (loc["path"], data)
        known = epic_local.launcher_apps()
        for ig in igames:                                          # installs with no marker yet (older epicfast)
            if ig.app_name in known or ig.app_name in todo or getattr(ig, "needs_verification", True):
                continue
            if not os.path.isdir(ig.install_path or ""):
                continue
            data = core.lgd.load_manifest(ig.app_name, ig.version, getattr(ig, "platform", self.platform))
            if data:
                todo[ig.app_name] = (ig.install_path, data)
        return todo

    def _installed_tags(self, app_name: str, path: Optional[str] = None) -> Optional[List[str]]:
        from .. import epic_local
        with self._lock:
            core = self._login()
            ig = next((i for i in core.get_installed_list() if i.app_name == app_name), None)
        extra = [os.path.dirname(path)] if path else []
        loc = epic_local.installed_games(([self.library_dir] if self.library_dir else []) + extra).get(app_name)
        return _tags_of(ig, loc)

    # -- play
    def play(self, app_name: str) -> dict:
        """Start an installed game with this Epic login (so online games work), like Heroic's Play."""
        import shlex
        import subprocess
        from .. import epic_local
        with self._lock:
            core = self._login()
            from ..unreal import find_app
            game = find_app(core, app_name, self.platform, update_meta=False)
            if not game:
                raise BackendError(f"'{app_name}' is not in your library")
            ig = core.lgd.get_installed_game(app_name)
            if ig is None:
                loc = epic_local.installed_games([self.library_dir] if self.library_dir else []).get(app_name)
                if not loc:
                    raise BackendError(f"{game.app_title} isn't installed")
                try:
                    _, ig = core.import_game(game, loc["path"], platform=self.platform)
                except Exception as e:                           # noqa: BLE001
                    raise BackendError(f"couldn't read the install in {loc['path']}: {e}") from e
            exe = os.path.join(ig.install_path, ig.executable.replace("\\", "/").lstrip("/"))
            if not os.path.isfile(exe):
                raise BackendError(f"{os.path.basename(exe)} is missing from {ig.install_path}. "
                                   f"Reinstall or verify the game.")
            try:
                token = core.egs.get_game_token()["code"]
            except Exception as e:                               # noqa: BLE001
                raise BackendError(f"Epic wouldn't give a launch token ({e}). Try signing in again.") from e
            args = [exe]
            for extra in (getattr(ig, "launch_parameters", "") or "", getattr(game, "additional_command_line", "") or ""):
                try:
                    args += shlex.split(extra.strip(), posix=False)
                except ValueError:
                    pass
            args += ["-AUTH_LOGIN=unused", f"-AUTH_PASSWORD={token}", "-AUTH_TYPE=exchangecode",
                     f"-epicapp={app_name}", "-epicenv=Prod"]
            # Ownership token: games like GTA V Enhanced (Rockstar launcher) use it to tie the session to the
            # Epic-linked account. Same as Legendary's get_launch_parameters / Epic's own launcher.
            extras = set((os.environ.get("EPICFAST_PLAY_EXTRAS", "ovt,sandbox,deployment")).split(","))
            if "ovt" in extras and getattr(ig, "requires_ot", False):
                try:
                    import tempfile
                    ovt = core.egs.get_ownership_token(game.namespace, game.catalog_item_id)
                    ovt_path = os.path.join(tempfile.gettempdir(), f"{game.namespace}{game.catalog_item_id}.ovt")
                    with open(ovt_path, "wb") as f:
                        f.write(ovt)
                    args.append(f"-epicovt={ovt_path}")
                except Exception as e:                           # noqa: BLE001 - still try to start the game
                    import logging
                    logging.getLogger("epicfast").warning("couldn't get an ownership token for %s: %s", app_name, e)
            args.append("-EpicPortal")
            userdata = getattr(core.lgd, "userdata", {}) or {}
            if userdata.get("account_id"):
                args += [f"-epicusername={userdata.get('displayName', '')}", f"-epicuserid={userdata['account_id']}",
                         "-epiclocale=en"]
            if "sandbox" in extras and getattr(game, "namespace", None):
                args.append(f"-epicsandboxid={game.namespace}")
            sidecar = getattr(game, "sidecar", None)
            dep = sidecar.config.get("deploymentId") if sidecar else None
            if "deployment" in extras and dep:
                args.append(f"-epicdeploymentid={dep}")
            try:                                                   # what we launched, token hidden, for debugging
                import logging
                logging.getLogger("epicfast").info("play: %s", " ".join(
                    "-AUTH_PASSWORD=***" if a.startswith("-AUTH_PASSWORD=") else a for a in args))
                with open(os.path.join(os.path.expanduser("~"), ".epicfast", "play.log"), "a", encoding="utf-8") as lf:
                    lf.write(" ".join("-AUTH_PASSWORD=***" if a.startswith("-AUTH_PASSWORD=") else a for a in args) + "\n")
            except Exception:                                      # noqa: BLE001
                pass
            try:
                proc = subprocess.Popen(args, cwd=os.path.dirname(exe))
            except OSError as e:
                raise BackendError(f"couldn't start {os.path.basename(exe)}: {e}") from e
            return {"ok": True, "pid": proc.pid}

    # -- one game
    MANIFEST_TTL = 300.0       # seconds a fetched manifest is reused

    def _load(self, app_name: str):
        """Manifest + CDN list for a game. One install click used to fetch and parse it up to three times
        (open dialog, each size estimate, the install itself); now the result is reused for a few minutes."""
        import time
        with self._lock:
            hit = self._manifest_cache.get(app_name)
            if hit and time.monotonic() - hit[0] < self.MANIFEST_TTL:
                return hit[1]
            result = self._load_uncached(app_name)
            self._manifest_cache[app_name] = (time.monotonic(), result)
            return result

    def _load_uncached(self, app_name: str):
        from ..cli import cdn_manifest, decrypt_manifest, sdl_components
        with self._lock:
            core = self._login()
            # update_meta=True re-downloads the whole library's asset list and entitlements on every call.
            # The library page just did that, and the manifest itself always comes from Epic's live API, so the
            # cached game record (name, namespace, catalog id) is enough. Refresh only if it isn't there.
            from ..unreal import find_app
            game = (find_app(core, app_name, self.platform, update_meta=False)
                    or find_app(core, app_name, self.platform, update_meta=True))
            if not game:
                raise BackendError(f"'{app_name}' is not in your library")
            if getattr(game, "third_party_store", None):
                raise BackendError(f"{game.app_title} is managed by {game.third_party_store}, "
                                   f"not Epic's CDN")
            try:
                mbytes, urls, secrets = cdn_manifest(core, game, self.platform)
                manifest = core.load_manifest(mbytes)
                decrypt_manifest(manifest, secrets)
            except BackendError:
                raise
            except Exception as e:                       # noqa: BLE001
                raise BackendError(f"couldn't fetch the manifest for {game.app_title}: {e}") from e
            comps = sdl_components(core, game.app_name, self.platform)
            return core, game, mbytes, manifest, urls, secrets, comps

    def describe(self, app_name: str) -> dict:
        core, game, mbytes, manifest, urls, secrets, comps = self._load(app_name)
        summary = tag_summary(manifest)
        everything = plan_from_manifest(manifest)
        tags = [{"tag": t, "files": n, "bytes": b}
                for t, (n, b) in sorted(((t, v) for t, v in summary.items() if t), key=lambda kv: -kv[1][1])
                if not t.endswith("Optional") or b > 1000]
        return {"app_name": game.app_name, "title": game.app_title, "image": pick_image(game.metadata),
                "version": getattr(manifest.meta, "build_version", ""),
                "has_tags": bool(tags), "tags": tags,
                "components": component_sizes(manifest, summary, comps),
                "base_bytes": plan_from_manifest(manifest, []).total_bytes if tags else everything.total_bytes,
                "total_bytes": everything.total_bytes,
                "total_download_bytes": download_bytes(manifest, everything),
                "cdns": [u.split("/")[2] for u in urls]}

    def prepare(self, app_name, selection, path, no_delta=False, register=False, prefer=None) -> Prepared:
        from ..cli import order_cdns
        core, game, mbytes, manifest, urls, secrets, comps = self._load(app_name)
        summary = tag_summary(manifest)
        if (selection or {}).get("mode") == "keep":                  # update: same parts as the installed build
            known = self._installed_tags(app_name, path)
            tagged = {t for t in summary if t}
            if tagged and known is None:
                raise BackendError(f"{game.app_title} has optional parts and epicfast doesn't know which you "
                                   f"installed. Open the game and choose what to update.")
            selection = {"mode": "tags", "tags": [t for t in (known or []) if t in tagged]} if tagged else None
        try:
            tags = selection_to_tags(summary, comps, selection)
        except ValueError as e:
            raise BackendError(str(e)) from e
        plan = plan_from_manifest(manifest, tags)
        plan, _extra = add_present_files(manifest, plan, path)
        install_bytes = plan.total_bytes
        plan, delta, note = plan_with_delta(core, game, manifest, secrets, plan, path, self.platform, no_delta)
        dl = download_bytes(manifest, plan)
        return Prepared(
            app_name=game.app_name, title=game.app_title, path=path, plan=plan,
            urls=order_cdns(urls, prefer, None), secrets=secrets,
            install_bytes=install_bytes, download_bytes=dl,
            kept_bytes=delta.kept_bytes if delta else 0, note=note, is_update=bool(delta),
            image=pick_image(game.metadata), manifest=manifest,
            finish=lambda: finish_install(core, game, path, mbytes, manifest, delta,
                                          register=register, platform=self.platform, epic=True,
                                          install_tags=tags))


def _tags_of(igame, local) -> Optional[List[str]]:
    """Install tags chosen for an installed game (None when nothing recorded them)."""
    t = getattr(igame, "install_tags", None) if igame else None
    if t:
        return list(t)
    t = (local or {}).get("tags")
    return list(t) if t else None


def default_library_dir() -> str:
    home = os.path.expanduser("~")
    return os.path.join(home, "Games", "epicfast")


def default_install_path(library_dir: str, title: str) -> str:
    return os.path.join(library_dir, safe_dirname(title))
