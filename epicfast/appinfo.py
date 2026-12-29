"""Just enough of Steam's appcache/appinfo.vdf (binary) to learn which folder a game installs into."""

from __future__ import annotations

import struct
from typing import Optional

_MAGIC = 0x07564429                      # current format: keys are numbers into a string table at the end
_ENTRY_HEADER = 60                       # state, updated, token, sha1, change number, sha1


def _cstring(data: bytes, pos: int):
    end = data.index(b"\0", pos)
    return data[pos:end].decode("utf-8", "replace"), end + 1


def _map(data: bytes, pos: int, keys: list):
    out = {}
    while True:
        kind = data[pos]
        pos += 1
        if kind == 8:
            return out, pos
        key = keys[struct.unpack_from("<I", data, pos)[0]]
        pos += 4
        if kind == 0:
            out[key], pos = _map(data, pos, keys)
        elif kind == 1:
            out[key], pos = _cstring(data, pos)
        elif kind in (2, 3, 4, 6):
            pos += 4
        elif kind in (7, 10):
            pos += 8
        else:
            raise ValueError(f"unknown value type {kind}")


def _read(path: str):
    """(data, keys) for a current-format file; ValueError otherwise."""
    with open(path, "rb") as f:
        data = f.read()
    magic, _universe, table = struct.unpack_from("<IIq", data, 0)
    if magic != _MAGIC:
        raise ValueError("unknown appinfo format")
    count, pos, keys = struct.unpack_from("<I", data, table)[0], table + 4, []
    for _ in range(count):
        key, pos = _cstring(data, pos)
        keys.append(key)
    return data, keys


def _entries(data: bytes):
    pos = 16
    while True:
        appid, size = struct.unpack_from("<II", data, pos)
        if appid == 0:
            return
        yield appid, pos + 8 + _ENTRY_HEADER
        pos += 8 + size


def install_dir(path: str, appid: int) -> Optional[str]:
    """The game's folder name under steamapps/common, or None if Steam hasn't cached it."""
    try:
        data, keys = _read(path)
        for found, start in _entries(data):
            if found == appid:
                tree, _ = _map(data, start, keys)
                return tree.get("appinfo", {}).get("config", {}).get("installdir") or None
    except (OSError, ValueError, IndexError, struct.error, AttributeError):
        pass
    return None


def game_names(path: str, appids: set) -> dict:
    """{appid: title} for those of `appids` that Steam describes as games (not DLC, tools, demos...)."""
    out = {}
    try:
        data, keys = _read(path)
        for appid, start in _entries(data):
            if appid not in appids:
                continue
            try:
                common = _map(data, start, keys)[0].get("appinfo", {}).get("common", {})
                if str(common.get("type", "")).lower() == "game" and common.get("name"):
                    out[appid] = common["name"]
            except (ValueError, IndexError, struct.error, AttributeError):
                continue
    except (OSError, ValueError, IndexError, struct.error):
        pass
    return out
