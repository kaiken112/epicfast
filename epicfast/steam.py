"""Read Steam's own files to list installed games, and launch them through Steam. Nothing here writes."""

from __future__ import annotations

import glob
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from . import appinfo, steamqr
from typing import Dict, List, Optional

_PAIR = re.compile(r'"((?:\\.|[^"\\])*)"[ \t]+"((?:\\.|[^"\\])*)"')
_NOT_GAMES = re.compile(r"^(Steamworks Common Redistributables|Steam Linux Runtime|Proton\b|SteamVR$|Ubisoft Connect Services$|.* Dedicated Server$)", re.I)


def steam_root() -> Optional[str]:
    found: List[str] = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            found.append(winreg.QueryValueEx(key, "SteamPath")[0])
    except (ImportError, OSError):
        pass
    for var in ("ProgramFiles(x86)", "ProgramFiles"):
        if os.environ.get(var):
            found.append(os.path.join(os.environ[var], "Steam"))
    return next((os.path.normpath(p) for p in found if os.path.isdir(os.path.join(p, "steamapps"))), None)


def _pairs(path: str) -> List[tuple]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return []
    return [(k.lower(), v.replace("\\\\", "\\").replace('\\"', '"')) for k, v in _PAIR.findall(text)]


def library_folders(root: str) -> List[str]:
    dirs = [root] + [v for k, v in _pairs(os.path.join(root, "steamapps", "libraryfolders.vdf")) if k == "path"]
    unique = {os.path.normcase(os.path.normpath(d)): os.path.normpath(d) for d in dirs}
    return [d for d in unique.values() if os.path.isdir(os.path.join(d, "steamapps"))]


def installed_games(root: Optional[str] = None) -> List[dict]:
    """[{"appid", "title", "path", "size"}] for fully installed games, sorted by title."""
    root = root or steam_root()
    if not root:
        return []
    games: Dict[int, dict] = {}
    for lib in library_folders(root):
        apps = os.path.join(lib, "steamapps")
        for acf in glob.glob(os.path.join(glob.escape(apps), "appmanifest_*.acf")):
            info: Dict[str, str] = {}
            for k, v in _pairs(acf):
                info.setdefault(k, v)
            try:
                appid, state = int(info["appid"]), int(info.get("stateflags", "0"))
                size = int(info.get("sizeondisk", "0"))
            except (KeyError, ValueError):
                continue
            title = info.get("name", "")
            path = os.path.join(apps, "common", info.get("installdir", ""))
            if state & 4 and title and not _NOT_GAMES.match(title) and os.path.isdir(path):
                games[appid] = {"appid": appid, "title": title, "path": path, "size": size}
    return sorted(games.values(), key=lambda g: g["title"].lower())


# ------------------------------------------------------------------ everything the account owns
# Steam keeps no dependable list of owned games on disk, so this asks Steam's Web API with the user's own key.
_OWNED_URL = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/?"


def key_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".epicfast", "steam.json")


def read_config() -> dict:
    try:
        with open(key_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(**changes) -> None:
    data = {**read_config(), **changes}
    os.makedirs(os.path.dirname(key_path()), exist_ok=True)
    with open(key_path(), "w", encoding="utf-8") as f:
        json.dump(data, f)


def api_key() -> str:
    return str(read_config().get("key") or "")


def set_api_key(key: str) -> None:
    key = (key or "").strip()
    if key and not re.fullmatch(r"[0-9A-Fa-f]{32}", key):
        raise ValueError("That isn't a Steam Web API key: it should be 32 letters and numbers.")
    save_config(key=key)


def account_name(root: str) -> Optional[str]:
    """Login name of the account last signed in to Steam on this PC."""
    steamid = account_id(root)
    for k, body in _users(root):
        if k == steamid:
            found = re.search(r'"accountname"\s+"([^"]*)"', body, re.I)
            return found.group(1) if found else None
    return None


def _users(root: str) -> List[tuple]:
    try:
        with open(os.path.join(root, "config", "loginusers.vdf"), encoding="utf-8", errors="replace") as f:
            return re.findall(r'"(7656119\d{10})"\s*\{([^}]*)\}', f.read())
    except OSError:
        return []


def account_id(root: Optional[str] = None) -> Optional[str]:
    """SteamID64 of the account last signed in to Steam on this PC."""
    root = root or steam_root()
    if not root:
        return None
    users = _users(root)
    recent = [i for i, body in users if re.search(r'"mostrecent"\s+"1"', body, re.I)]
    return (recent or [i for i, _ in users] or [None])[0]


# ------------------------------------------------------------------ several Steam accounts
# Accounts that have signed in to Steam on this PC are found by themselves; others can be added by hand.
# steam.json keeps: "added" {steamid: {"login", "name"}}, "keys" {steamid: key}, "view" (steamid, "" = all).
_VANITY_URL = "https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/?"


def _field(body: str, name: str) -> str:
    found = re.search(rf'"{name}"\s+"([^"]*)"', body, re.I)
    return found.group(1) if found else ""


def accounts(root: Optional[str] = None) -> List[dict]:
    """[{"id", "login", "name", "current", "local", "added", "has_key"}], the signed-in one first."""
    root = root or steam_root()
    config = read_config()
    added, keys = config.get("added") or {}, config.get("keys") or {}
    local = dict(_users(root)) if root else {}
    current = account_id(root) if root else None
    out, qr = [], set(steamqr.signed_in())
    for steamid in [*local, *(i for i in added if i not in local)]:
        body, extra = local.get(steamid, ""), added.get(steamid) or {}
        login = _field(body, "accountname") or extra.get("login", "")
        name = extra.get("name") or _field(body, "personaname") or login or steamid
        out.append({"id": steamid, "login": login, "name": name, "current": steamid == current,
                    "local": steamid in local, "added": steamid in added,
                    "has_key": bool(keys.get(steamid) or (steamid == current and config.get("key"))),
                    "qr": steamid in qr})
    return sorted(out, key=lambda a: not a["current"])


def viewed() -> str:
    """SteamID64 of the account picked in epicfast, or "" for all of them."""
    view = str(read_config().get("view") or "")
    return view if any(a["id"] == view for a in accounts()) else ""


def set_view(steamid: str) -> None:
    if steamid and not any(a["id"] == steamid for a in accounts()):
        raise ValueError("that account isn't in the list")
    save_config(view=steamid)


def _steamid_from(profile: str, key: str) -> str:
    """A SteamID64 from the number itself, a /profiles/ link, or a custom /id/ link."""
    text = (profile or "").strip().rstrip("/")
    number = re.fullmatch(r"(?:.*steamcommunity\.com/profiles/)?(7656119\d{10})", text)
    if number:
        return number.group(1)
    vanity = re.fullmatch(r".*steamcommunity\.com/id/([\w-]+)", text)
    if not vanity:
        raise ValueError("Paste the account's profile link (steamcommunity.com/...) or its 17-digit SteamID64.")
    if not key:
        raise ValueError("A custom profile link needs a Web API key. Add one, or use the 17-digit SteamID64.")
    try:
        with urllib.request.urlopen(_VANITY_URL + urllib.parse.urlencode({"key": key, "vanityurl": vanity.group(1)}),
                                    timeout=20) as r:
            found = json.load(r).get("response", {}).get("steamid")
    except (OSError, ValueError, AttributeError):
        raise OSError("couldn't look that profile up (check the key and your connection)") from None
    if not found:
        raise ValueError("Steam has no profile with that link.")
    return str(found)


def add_account(profile: str, login: str = "", key: str = "") -> str:
    """Add (or update) an account. Returns its SteamID64."""
    login, key = (login or "").strip(), (key or "").strip()
    if login and not re.fullmatch(r"\w+", login):
        raise ValueError("A Steam sign-in name is only letters, numbers and underscores.")
    if key and not re.fullmatch(r"[0-9A-Fa-f]{32}", key):
        raise ValueError("That isn't a Steam Web API key: it should be 32 letters and numbers.")
    steamid = _steamid_from(profile, key or api_key())
    config = read_config()
    added, keys = dict(config.get("added") or {}), dict(config.get("keys") or {})
    added[steamid] = {"login": login or added.get(steamid, {}).get("login", "")}
    added[steamid]["name"] = added[steamid]["login"]
    if key:
        keys[steamid] = key
    save_config(added=added, keys=keys, view=steamid)
    return steamid


def add_signed_in(steamid: str, login: str) -> None:
    """Remember an account that just signed in by QR, and switch to it."""
    added = dict(read_config().get("added") or {})
    added[steamid] = {"login": login, "name": login}
    if steamid in dict(_users(steam_root() or "")):
        added[steamid]["name"] = ""                                     # keep its Steam display name
    save_config(added=added, view=steamid)


def remove_account(steamid: str) -> None:
    """Forget what epicfast saved for an account. One that signed in to Steam here stays listed."""
    config = read_config()
    added, keys = dict(config.get("added") or {}), dict(config.get("keys") or {})
    added.pop(steamid, None)
    keys.pop(steamid, None)
    steamqr.forget(steamid)
    save_config(added=added, keys=keys, view="")


def owned_games(key: str, steamid: str) -> List[dict]:
    """[{"appid", "title"}]. Raises OSError with a readable message (never one containing the key)."""
    query = urllib.parse.urlencode({"key": key, "steamid": steamid, "include_appinfo": 1,
                                    "include_played_free_games": 1, "include_free_sub": 1,
                                    "skip_unvetted_apps": "false", "format": "json"})
    try:
        with urllib.request.urlopen(_OWNED_URL + query, timeout=20) as r:
            games = json.load(r).get("response", {}).get("games")
    except urllib.error.HTTPError as e:
        why = "Steam rejected the key" if e.code in (401, 403) else f"Steam answered with error {e.code}"
        raise OSError(why) from None
    except (OSError, ValueError, AttributeError):
        raise OSError("couldn't reach Steam") from None
    if games is None:
        raise OSError("Steam returned no games. Add that account's own key, or make its game details public")
    return [{"appid": int(g["appid"]), "title": g["name"]} for g in games if g.get("name")]


_SEEN: dict = {}


def client_library(root: str) -> List[dict]:
    """What the Steam client on this PC shows: every game it holds library art for. That covers family-shared
    games, unplayed free games and other accounts used here, which the Web API leaves out."""
    info = os.path.join(root, "appcache", "appinfo.vdf")
    try:
        ids = {int(m.group()) for m in map(re.compile(r"\d+").match, os.listdir(os.path.join(root, "appcache", "librarycache")))
               if m}
        stamp = (root, os.path.getmtime(info), len(ids))
    except OSError:
        return []
    if _SEEN.get("stamp") != stamp:
        names = appinfo.game_names(info, ids)
        _SEEN.update(stamp=stamp, games=[{"appid": i, "title": t} for i, t in names.items()])
    return _SEEN["games"]


def library(root: Optional[str] = None) -> dict:
    """Installed games plus everything else owned: by the account picked, or by every account known."""
    root = root or steam_root()
    games = {g["appid"]: dict(g, installed=True) for g in installed_games(root)} if root else {}
    config, error, listed = read_config(), None, False
    people = accounts(root) if root else []
    view = str(config.get("view") or "")
    picked = next((a for a in people if a["id"] == view), None)
    keys, main = config.get("keys") or {}, str(config.get("key") or "")

    owned_ids, shared_ids = set(), set()

    def add(found):
        for g in found:
            if not _NOT_GAMES.match(g["title"]):
                games.setdefault(g["appid"], dict(g, installed=False, path=None, size=0))

    def fetch(person):
        if person["qr"]:
            got = steamqr.library(person["id"])
            owned_ids.update(g["appid"] for g in got["owned"])
            shared_ids.update(g["appid"] for g in got["shared"])
            return got["owned"] + got["shared"]
        key = keys.get(person["id"]) or main
        if not key:
            raise OSError("add a Steam Web API key first")
        return owned_games(key, person["id"])

    if picked:
        try:
            found = fetch(picked)
            mine = {g["appid"] for g in found}
            games = {i: g for i, g in games.items() if i in mine}
            add(found)
            listed = True
        except OSError as e:
            error = f"Couldn't list {picked['name']}'s games: {e}."
            if picked["current"]:           # Steam's online list can be empty: show what its app here shows
                add(client_library(root))
                error = f"Steam gave no online list for {picked['name']}, so this is what the Steam app on this PC has."
    elif root:
        add(client_library(root))
        # the signed-in account, plus any added or given a key of its own
        wanted = [a for a in people
                  if (a["current"] and (main or a["id"] in keys)) or a["added"] or a["id"] in keys or a["qr"]]
        failed = []
        for person in wanted:
            try:
                add(fetch(person))
                listed = True
            except OSError as e:
                # the signed-in account's games are already listed from the Steam app, so no list isn't a problem
                if not (person["current"] and "returned no games" in str(e)):
                    failed.append(f"{person['name']} ({e})")
        if failed:
            error = f"Couldn't list the games of: {', '.join(failed)}."
        elif main and not people:
            error = "Couldn't list your whole Steam library: sign in to Steam on this PC first."
    for appid in shared_ids - owned_ids:
        if appid in games:
            games[appid]["shared"] = True
    return {"games": sorted(games.values(), key=lambda g: (not g["installed"], g["title"].lower())),
            "found": root is not None, "has_key": bool(main or keys), "listed": listed, "error": error,
            "accounts": people, "view": picked["id"] if picked else ""}


def install(appid: int) -> None:
    """Open Steam's own install window for a game."""
    if os.name != "nt":
        raise OSError("installing Steam games is only supported on Windows")
    os.startfile(f"steam://install/{int(appid)}")            # noqa: S606 - an integer in a fixed URL


def play(appid: int) -> None:
    if os.name != "nt":
        raise OSError("launching Steam games is only supported on Windows")
    os.startfile(f"steam://rungameid/{int(appid)}")          # noqa: S606 - an integer in a fixed URL
