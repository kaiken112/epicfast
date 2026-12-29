"""Install-flow pieces shared by the CLI and the GUI (no printing, no sys.exit)."""

from __future__ import annotations

import os
import re
from typing import List, Optional, Tuple

from .plan import DeltaInfo, Plan, apply_delta, apply_reuse, plan_from_manifest


def safe_dirname(title: str) -> str:
    """A folder name that is valid on Windows."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", title).strip(" .")
    return name or "Game"


def selection_to_tags(summary: dict, components: dict, sel: Optional[dict]) -> Optional[List[str]]:
    """Turn a UI/API selection into the tag list plan_from_manifest wants (None = everything).

    sel: {"mode": "all"} | {"mode": "base"} | {"mode": "components", "keys": [...]}
         | {"mode": "tags", "tags": [...]}.  Games without optional tags need no selection.
    Raises ValueError for unknown names or a missing choice on a tagged game.
    """
    tagged = {t for t in summary if t}
    if not tagged:
        return None
    mode = (sel or {}).get("mode")
    if mode == "all":
        return None
    if mode == "base":
        return []
    if mode == "components":
        picked: List[str] = []
        for k in sel.get("keys", []):
            if k not in components:
                raise ValueError(f"unknown component: {k}")
            picked += [t for t in components[k][1] if t and t not in picked]
        return picked
    if mode == "tags":
        wanted = list(sel.get("tags", []))
        unknown = [t for t in wanted if t not in tagged]
        if unknown:
            raise ValueError(f"unknown tag(s): {', '.join(unknown)}")
        return wanted
    raise ValueError("this game has optional install tags: choose components, base only, specific tags or all")


def download_bytes(manifest, plan: Plan) -> int:
    """Compressed bytes that have to come over the wire for `plan` (what Heroic calls download size)."""
    need = {p.guid for f in plan.files for p in f.parts if not p.local}    # kept/copied parts need no download
    return sum(int(getattr(ci, "file_size", 0) or 0)
               for ci in manifest.chunk_data_list.elements if ci.guid_num in need)


def plan_with_delta(core, game, manifest, secrets, plan: Plan, path: str, platform: str = "Windows",
                    no_delta: bool = False, chunk_reuse: bool = True
                    ) -> Tuple[Plan, Optional[DeltaInfo], Optional[str]]:
    """Make `plan` delta-aware if an older build is installed at `path`. Returns (plan, delta, note)."""
    from .cli import decrypt_manifest, find_old_manifest
    if no_delta:
        return plan, None, None
    old_bytes = find_old_manifest(path, game.app_name, core, platform)
    if not old_bytes:
        return plan, None, None
    try:
        old_manifest = core.load_manifest(old_bytes)
        decrypt_manifest(old_manifest, secrets)
        every_name = {fm.filename.replace("\\", "/")
                      for fm in manifest.file_manifest_list.elements if not fm.symlink_target}
        old_plan = plan_from_manifest(old_manifest)
        new_plan, delta = apply_delta(plan, old_plan, every_name)
        if chunk_reuse:
            delta.reuse = apply_reuse(new_plan, old_plan)
        return new_plan, delta, None
    except Exception as e:                                       # noqa: BLE001
        return plan, None, (f"couldn't use the installed manifest for a delta update ({e!r}); "
                            f"will verify files instead")


CONTAINER_EXT = (".pak", ".utoc", ".ucas", ".sig")


def installed_tags(manifest, path: str) -> List[str]:
    """Optional install tags this folder has, judged by which tagged files are on disk.

    A file with one tag proves that tag is installed. A file with several tags is installed when ANY of them
    is, so it proves nothing on its own - unless none of its tags is otherwise known, then all of them count
    (rare; better to fetch a little extra than to leave a file of an installed tag missing).
    """
    present = []
    for fm in manifest.file_manifest_list.elements:
        ftags = set(fm.install_tags or [])
        if not ftags or "" in ftags or fm.symlink_target:
            continue
        if os.path.exists(os.path.join(path, fm.filename.replace("\\", "/"))):
            present.append(ftags)
    tags = set().union(*[t for t in present if len(t) == 1]) if present else set()
    for t in present:
        if len(t) > 1 and not (t & tags):
            tags |= t
    return sorted(tags)


def add_present_files(manifest, plan: Plan, path: str) -> Tuple[Plan, int]:
    """Also update the optional content that is installed, even if it wasn't selected.

    Fortnite (and other tagged games) split optional content across install tags. If the Epic launcher
    installed more tags than we were asked for, those files would stay at the OLD build next to the new
    ones - "SignatureError (Pak is invalid)" at launch - and files the new build ADDS to those tags would
    be missing - "IoStore NotFound (utoc not found)". So every tag that has files in the folder is treated
    as installed: its files are updated and its new files downloaded (correct files are only hash-checked).
    """
    tags = installed_tags(manifest, path)
    full = plan_from_manifest(manifest, None)
    wanted = {f.name.lower() for f in plan_from_manifest(manifest, tags).files} if tags else set()
    have = {f.name.lower() for f in plan.files}
    extra = [f for f in full.files if f.name.lower() not in have
             and (f.name.lower() in wanted or os.path.exists(os.path.join(path, f.name)))]
    if not extra:
        return plan, 0
    chunks = dict(plan.chunks)
    for f in extra:
        for p in f.parts:
            chunks[p.guid] = full.chunks[p.guid]
    new = Plan(plan.files + extra, chunks)
    new.validate()
    return new, len(extra)


def missing_files(manifest, path: str, also: Optional[Plan] = None) -> List[str]:
    """Files the install needs that aren't on disk at the right size: base game + every optional tag that has
    files in the folder (+ everything in `also`, the plan just downloaded). Only stat()s: fast enough to run
    after every download and on every library refresh. Content was already SHA-1 checked by the engine."""
    tags = installed_tags(manifest, path)
    need = {f.name: f.size for f in plan_from_manifest(manifest, tags).files}
    if also is not None:
        need.update({f.name: f.size for f in also.files})
    out = []
    for name, size in need.items():
        try:
            if os.path.getsize(os.path.join(path, name)) == size:
                continue
        except OSError:
            pass
        out.append(name)
    return sorted(out)


def plan_for(manifest, names: List[str]) -> Plan:
    """A plan that (re)downloads just these files."""
    full = plan_from_manifest(manifest, None)
    want = {n.lower() for n in names}
    files = [f for f in full.files if f.name.lower() in want]
    used = {p.guid for f in files for p in f.parts}
    return Plan(files, {g: c for g, c in full.chunks.items() if g in used})


async def ensure_complete(manifest, path: str, plan: Plan, make_config) -> Tuple[List[str], List[str]]:
    """Verify after download: anything the install needs that is missing gets downloaded now.

    make_config(plan) -> EngineConfig. Returns (messages, still_missing)."""
    from .engine import DownloadEngine
    import asyncio
    loop = asyncio.get_running_loop()
    missing = await loop.run_in_executor(None, missing_files, manifest, path, plan)
    if not missing:
        return ["verified: every file of the installed content is present"], []
    msgs = [f"{len(missing)} files were missing after the download (e.g. {missing[0]}): downloading them now"]
    fix = plan_for(manifest, missing)
    await DownloadEngine(fix, make_config(fix)).run()
    still = await loop.run_in_executor(None, missing_files, manifest, path, plan)
    msgs.append("verified: every file of the installed content is present" if not still
                else f"{len(still)} files are still missing (e.g. {still[0]}) - run the install again")
    return msgs, still


def folder_status(path: str, app_name: str) -> Optional[int]:
    """Number of missing files in an installed game folder, judged by its own .egstore manifest; None = unknown."""
    from . import epic_local
    mbytes = epic_local.egstore_manifest(path, app_name)
    if not mbytes:
        return None
    try:
        key = (path, len(mbytes), hash(mbytes[:4096]), hash(mbytes[-4096:]))
        manifest = _MANIFESTS.get(key)
        if manifest is None:
            from legendary.models.manifest import Manifest
            manifest = Manifest.read_all(mbytes)
            _MANIFESTS.clear()                                  # keep only the latest few in memory
            _MANIFESTS[key] = manifest
        return len(missing_files(manifest, path))
    except Exception:                                           # noqa: BLE001 - never break the library view
        return None


_MANIFESTS: dict = {}


def stray_containers(path: str, manifest) -> List[str]:
    """Engine pak/IoStore files in a Paks folder that the new build doesn't have (leftovers of an old build).

    Only the engine's own chunk containers (pakchunk*, global.*) are considered, and folders with 'mod'
    in their name (~mods, LogicMods) are never touched, so user mods survive.
    """
    try:
        names = {fm.filename.replace("\\", "/").lower() for fm in manifest.file_manifest_list.elements}
    except AttributeError:                      # no usable file list: never guess what to move
        return []
    if not names:
        return []
    out: List[str] = []
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if "mod" not in d.lower() and d.lower() not in (".egstore", ".epicfast-stale")]
        rel_root = os.path.relpath(root, path).replace("\\", "/")
        if "paks" not in rel_root.lower().split("/"):
            continue
        for fn in files:
            low = fn.lower()
            if not low.endswith(CONTAINER_EXT) or not (low.startswith("pakchunk") or low.startswith("global.")):
                continue
            rel = fn if rel_root == "." else f"{rel_root}/{fn}"
            if rel.lower() not in names:
                out.append(rel)
    return sorted(out)


def quarantine(path: str, names: List[str]) -> int:
    """Move files into <path>/.epicfast-stale/ (same drive, instant, undoable) instead of deleting them."""
    dest_root = os.path.join(path, ".epicfast-stale")
    moved = 0
    for n in names:
        src = os.path.join(path, n)
        dst = os.path.join(dest_root, n)
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.replace(src, dst)
            moved += 1
        except OSError:
            pass
    return moved


def finish_install(core, game, path: str, manifest_bytes: bytes, manifest, delta: Optional[DeltaInfo],
                   keep_obsolete: bool = False, register: bool = False,
                   platform: str = "Windows", epic: bool = False,
                   install_tags: Optional[List[str]] = None) -> List[str]:
    """Post-download steps; returns human-readable messages."""
    from .cli import write_egstore
    from .store import FileStore
    msgs: List[str] = []
    if delta and delta.obsolete and not keep_obsolete:
        n = FileStore(path).remove_files(delta.obsolete)
        msgs.append(f"removed {n} files that are no longer part of the game")
    if not keep_obsolete:
        stray = stray_containers(path, manifest)          # catches leftovers even without the old manifest
        if stray:
            n = quarantine(path, stray)
            msgs.append(f"moved {n} leftover pak files from an older build to .epicfast-stale "
                        f"(they would fail Unreal's signature check)")
    write_egstore(path, game, manifest_bytes, manifest)
    try:                                                  # remember where it went, whatever Epic/Heroic list
        from . import installs
        installs.record(game.app_name, path, getattr(manifest.meta, "build_version", None), install_tags,
                        getattr(game, "app_title", None))
    except OSError as e:
        msgs.append(f"couldn't save where this game was installed ({e})")
    if not register:
        refresh_legendary_record(core, game, path, manifest, platform)
    if register:
        _, igame = core.import_game(game, path, platform=platform)
        igame.needs_verification = False            # every file was SHA-1 verified by the engine
        core.install_game(igame)
        msgs.append("registered with Legendary (shows as installed in Legendary/Heroic using this config)")
    if epic:
        from . import epic_local
        try:
            msgs.append(epic_local.register(core, game, path, manifest_bytes, platform, install_tags))
        except Exception as e:                                   # noqa: BLE001 - the download itself succeeded
            msgs.append(f"couldn't add it to the Epic Games Launcher ({e})")
    return msgs


def refresh_legendary_record(core, game, path: str, manifest, platform: str = "Windows") -> bool:
    """After an update, bring Legendary's own record of this install (installed.json) up to the new build.

    The GUI registers finished installs with the Epic launcher, not Legendary, so a game Legendary/Heroic already
    knows about kept its old version there and epicfast kept showing UPDATE for a game that was up to date.
    Only touches a record for the same folder; keeps its tags and other fields. Never raises.
    """
    try:
        ig = core.get_installed_game(game.app_name, skip_sync=True)
        if not ig or os.path.normcase(os.path.abspath(ig.install_path)) != os.path.normcase(os.path.abspath(path)):
            return False
        version = manifest.meta.build_version
        if not version or ig.version == version:
            return False
        plat = getattr(ig, "platform", None) or platform
        core.lgd.save_manifest(game.app_name, manifest, version=version, platform=plat)
        ig.version = version
        ig.executable = manifest.meta.launch_exe or ig.executable
        ig.launch_parameters = manifest.meta.launch_command or ig.launch_parameters
        ig.install_size = sum(fm.file_size for fm in manifest.file_manifest_list.elements)
        ig.needs_verification = False               # every file was SHA-1 verified by the engine
        core.lgd.set_installed_game(game.app_name, ig)
        return True
    except Exception:                                # noqa: BLE001 - the update itself succeeded
        return False


def free_space(path: str) -> Tuple[int, int]:
    """(free, total) bytes of the volume `path` is on (walks up to the nearest existing folder)."""
    import shutil
    p = os.path.abspath(path)
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    u = shutil.disk_usage(p)
    return u.free, u.total
