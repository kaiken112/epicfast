"""Read-only probe: would chunk-level reuse (a local chunk store) save download size on an update?

It compares two builds of a game by their manifests only. Nothing is downloaded (apart from fetching the
new manifest in --app mode), nothing is written to the game folder.

A new-build part is "kept" today when the same chunk sits at the same offset of the same-named file
(epicfast.plan.apply_delta). This probe takes the parts that are NOT kept and asks: is that chunk slice already
present somewhere in the old build (another offset, another file)? If every part of a chunk is, the chunk
would not have to be downloaded at all.

Usage:
    python tools\\chunk_reuse_probe.py --old OLD.manifest --new NEW.manifest
    python tools\\chunk_reuse_probe.py --app Sugar --path "D:\\Games\\rocketleague" ^
        --config-dir "%APPDATA%\\heroic\\legendaryConfig\\legendary"
(--app mode: old = the manifest of the build installed in --path, new = the latest build from Epic.)
Optional: --tags a,b to restrict both builds to base + those tags (default: everything).
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from typing import Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from epicfast.plan import Plan, apply_delta, plan_from_manifest   # noqa: E402


def _fmt(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1000.0
    return f"{n:.1f} TB"


def _merge(iv: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _covered(iv: List[Tuple[int, int]], a: int, b: int) -> bool:
    return any(x <= a and b <= y for x, y in iv)


def analyse(old: Plan, new: Plan, chunk_size: Dict[int, int]) -> dict:
    """chunk_size: guid -> compressed download size of the chunk (for the new build)."""
    delta_plan, info = apply_delta(new, old)
    have: Dict[int, List[Tuple[int, int]]] = defaultdict(list)
    for f in old.files:
        for p in f.parts:
            have[p.guid].append((p.chunk_offset, p.chunk_offset + p.size))
    have = {g: _merge(v) for g, v in have.items()}

    need_parts: Dict[int, List[Tuple[int, int, str]]] = defaultdict(list)   # guid -> (a, b, file)
    for f in delta_plan.files:
        for p in f.parts:
            if not p.keep:
                need_parts[p.guid].append((p.chunk_offset, p.chunk_offset + p.size, f.name))

    base_dl = sum(chunk_size.get(g, 0) for g in need_parts)
    saved_dl = 0
    saved_chunks = 0
    part_bytes_total = 0
    part_bytes_reusable = 0
    per_file: Dict[str, int] = defaultdict(int)
    for g, parts in need_parts.items():
        ok = [(g in have and _covered(have[g], a, b)) for a, b, _ in parts]
        for (a, b, name), r in zip(parts, ok):
            part_bytes_total += b - a
            if r:
                part_bytes_reusable += b - a
        if all(ok):
            saved_chunks += 1
            saved_dl += chunk_size.get(g, 0)
            for a, b, name in parts:
                per_file[name] += chunk_size.get(g, 0) // max(len(parts), 1)
    return {
        "delta": info,
        "chunks_to_fetch": len(need_parts),
        "download_bytes": base_dl,
        "chunks_saved": saved_chunks,
        "download_saved": saved_dl,
        "part_bytes_total": part_bytes_total,
        "part_bytes_reusable": part_bytes_reusable,
        "per_file": sorted(per_file.items(), key=lambda kv: -kv[1])[:10],
    }


def report(r: dict) -> str:
    d = r["delta"]
    pct = (100.0 * r["download_saved"] / r["download_bytes"]) if r["download_bytes"] else 0.0
    lines = [
        f"already in place today (same chunk, same offset): {_fmt(d.kept_bytes)}",
        f"to download today: {_fmt(r['download_bytes'])} compressed, {r['chunks_to_fetch']} chunks "
        f"({d.files_changed} files changed, {d.files_new} new, {len(d.obsolete)} obsolete)",
        f"of the chunks to fetch, already somewhere in the old build: {r['chunks_saved']} chunks "
        f"= {_fmt(r['download_saved'])}  ->  {pct:.1f}% less download with chunk-level reuse",
        f"(by uncompressed part bytes: {_fmt(r['part_bytes_reusable'])} of {_fmt(r['part_bytes_total'])})",
    ]
    if r["per_file"]:
        lines.append("biggest savings by file:")
        lines += [f"  {_fmt(b):>10}  {n}" for n, b in r["per_file"]]
    return "\n".join(lines)


def _load_from_bytes(raw: bytes):
    from legendary.models.manifest import Manifest
    return Manifest.read_all(raw)


def _sizes(manifest) -> Dict[int, int]:
    return {ci.guid_num: int(getattr(ci, "file_size", 0) or 0) for ci in manifest.chunk_data_list.elements}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--old")
    ap.add_argument("--new")
    ap.add_argument("--app")
    ap.add_argument("--path")
    ap.add_argument("--config-dir")
    ap.add_argument("--platform", default="Windows")
    ap.add_argument("--tags")
    a = ap.parse_args()
    tags = [t.strip() for t in a.tags.split(",") if t.strip()] if a.tags is not None else None

    if a.old and a.new:
        with open(a.old, "rb") as fh:
            old_m = _load_from_bytes(fh.read())
        with open(a.new, "rb") as fh:
            new_m = _load_from_bytes(fh.read())
    elif a.app and a.path:
        from epicfast.cli import decrypt_manifest, find_old_manifest, load_epic_plan
        core, game, _mb, new_m, _urls, secrets = load_epic_plan(a.app, a.platform, a.config_dir)
        raw = find_old_manifest(a.path, game.app_name, core, a.platform)
        if not raw:
            sys.exit("couldn't find the installed build's manifest in that folder")
        old_m = core.load_manifest(raw)
        decrypt_manifest(old_m, secrets)
        print(f"{game.app_title}: comparing installed build against the latest")
    else:
        sys.exit("give --old and --new, or --app and --path")

    r = analyse(plan_from_manifest(old_m, tags), plan_from_manifest(new_m, tags), _sizes(new_m))
    print(report(r))


if __name__ == "__main__":
    main()
