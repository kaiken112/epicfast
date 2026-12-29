"""Sign in to Steam by QR code, to list an account's own and family-shared games without a Web API key.

The long-lived sign-in token can get into the account, so it is only ever stored encrypted for this Windows user
(DPAPI), is never sent to the interface, and never appears in an error message. These Steam endpoints are not
documented by Valve and could change.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional

_API = "https://api.steampowered.com/"
_pending: dict = {}
_access: Dict[str, str] = {}                      # short-lived tokens, memory only
_lock = threading.Lock()


class Expired(OSError):
    pass


def _call(method: str, params: dict, get: bool = False) -> dict:
    query = urllib.parse.urlencode(params)
    url = _API + method + "/v1/"
    request = urllib.request.Request(url + "?" + query) if get else urllib.request.Request(url, data=query.encode())
    try:
        with urllib.request.urlopen(request, timeout=30) as r:
            return json.load(r).get("response", {})
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise Expired("the Steam sign-in has expired: sign in with QR again") from None
        raise OSError(f"Steam answered with error {e.code}") from None
    except (OSError, ValueError, AttributeError):
        raise OSError("couldn't reach Steam") from None


def _dpapi(data: bytes, protect: bool) -> bytes:
    if os.name != "nt":
        raise OSError("saving a Steam sign-in is only supported on Windows")
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]

    buffer = ctypes.create_string_buffer(data, len(data))
    source, out = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("Windows couldn't protect the Steam sign-in")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        ctypes.windll.kernel32.LocalFree(out.data)


def _path() -> str:
    return os.path.join(os.path.expanduser("~"), ".epicfast", "steam_signins.json")


def _saved() -> dict:
    try:
        with open(_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(data: dict) -> None:
    os.makedirs(os.path.dirname(_path()), exist_ok=True)
    with open(_path(), "w", encoding="utf-8") as f:
        json.dump(data, f)


def signed_in() -> List[str]:
    return list(_saved())


def forget(steamid: str) -> None:
    data = _saved()
    _access.pop(steamid, None)
    if data.pop(steamid, None) is not None:
        _write(data)


def _svg(url: str) -> str:
    import qrcode
    code = qrcode.QRCode(border=2)
    code.add_data(url)
    code.make(fit=True)
    rows = code.get_matrix()
    path = "".join(f"M{x} {y}h1v1h-1z" for y, row in enumerate(rows) for x, dark in enumerate(row) if dark)
    size = len(rows)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" shape-rendering="crispEdges">'
            f'<rect width="{size}" height="{size}" fill="#fff"/><path d="{path}" fill="#000"/></svg>')


def begin() -> dict:
    start = _call("IAuthenticationService/BeginAuthSessionViaQR",
                  {"input_json": json.dumps({"device_friendly_name": "epicfast", "platform_type": 3})})
    if not (start.get("client_id") and start.get("request_id") and start.get("challenge_url")):
        raise OSError("Steam didn't start a QR sign-in")
    with _lock:
        _pending.clear()
        _pending.update(client_id=start["client_id"], request_id=start["request_id"], url=start["challenge_url"])
    return {"svg": _svg(start["challenge_url"])}


def poll() -> dict:
    """{"state": "waiting", "svg"} until the code is approved, then {"state": "done", "id", "login"}."""
    with _lock:
        session = dict(_pending)
    if not session:
        raise OSError("no QR sign-in is running")
    state = _call("IAuthenticationService/PollAuthSessionStatus",
                  {"input_json": json.dumps({"client_id": session["client_id"], "request_id": session["request_id"]})})
    refresh = state.get("refresh_token")
    if not refresh:
        with _lock:
            _pending["client_id"] = state.get("new_client_id") or session["client_id"]
            _pending["url"] = state.get("new_challenge_url") or session["url"]
            url = _pending["url"]
        return {"state": "waiting", "svg": _svg(url)}
    part = refresh.split(".")[1]
    steamid = str(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["sub"])
    data = _saved()
    data[steamid] = {"login": state.get("account_name", ""),
                     "refresh": base64.b64encode(_dpapi(refresh.encode(), True)).decode()}
    _write(data)
    if state.get("access_token"):
        _access[steamid] = state["access_token"]
    with _lock:
        _pending.clear()
    return {"state": "done", "id": steamid, "login": state.get("account_name", "")}


def cancel() -> None:
    with _lock:
        _pending.clear()


def _renew(steamid: str) -> str:
    entry = _saved().get(steamid)
    if not entry:
        raise OSError("not signed in with QR")
    refresh = _dpapi(base64.b64decode(entry["refresh"]), False).decode()
    token = _call("IAuthenticationService/GenerateAccessTokenForApp",
                  {"refresh_token": refresh, "steamid": steamid}).get("access_token")
    if not token:
        raise Expired("the Steam sign-in has expired: sign in with QR again")
    _access[steamid] = token
    return token


def library(steamid: str) -> dict:
    """{"owned": [{"appid", "title"}], "shared": [...]} for a QR-signed-in account."""
    def fetch(token: str) -> dict:
        auth = {"access_token": token, "steamid": steamid}
        owned = _call("IPlayerService/GetOwnedGames",
                      {**auth, "include_appinfo": 1, "include_played_free_games": 1, "include_free_sub": 1,
                       "skip_unvetted_apps": "false"}, get=True).get("games", [])
        group = _call("IFamilyGroupsService/GetFamilyGroupForUser", auth, get=True).get("family_groupid")
        shared = []
        if group:
            shared = _call("IFamilyGroupsService/GetSharedLibraryApps",
                           {**auth, "family_groupid": group, "include_own": "false", "include_excluded": "false"},
                           get=True).get("apps", [])
        return {"owned": [{"appid": int(g["appid"]), "title": g["name"]} for g in owned if g.get("name")],
                "shared": [{"appid": int(g["appid"]), "title": g["name"]} for g in shared
                           if g.get("name") and not g.get("exclude_reason")]}

    token = _access.get(steamid)
    if token:
        try:
            return fetch(token)
        except Expired:
            pass
    return fetch(_renew(steamid))
