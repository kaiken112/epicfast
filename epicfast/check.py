"""Compatibility checker: does epicfast understand this game's manifest and CDN layout?

For one manifest it (1) builds and validates the download plan, (2) summarises what is
unusual about it (install tags, encryption, manifest version), and optionally (3) fetches a
couple of real chunks from every CDN, decodes them, and compares against the manifest's hash.
Downloads a few MB per game instead of the whole thing.
"""

from __future__ import annotations

import hashlib
import time
from typing import Dict, List, Optional
from urllib.parse import urlparse

import aiohttp

from .chunkfmt import decode_chunk
from .engine import DEFAULT_UA
from .plan import Plan, plan_from_manifest, tag_summary


async def probe_chunks(manifest, plan: Plan, urls: List[str], secrets: Optional[Dict[str, str]],
                       count: int = 2, timeout: float = 25.0) -> List[dict]:
    """Fetch the first `count` chunks from every CDN, decode them, compare to the manifest hash."""
    guids = plan.ordered_chunk_guids()[:count]
    out: List[dict] = []
    tmo = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=tmo, headers={"User-Agent": DEFAULT_UA}) as session:
        for url in urls:
            host = urlparse(url).netloc or url
            for g in guids:
                spec = plan.chunks[g]
                r: dict = {"cdn": host, "chunk": spec.path, "ok": False}
                try:
                    t0 = time.monotonic()
                    async with session.get(f"{url.rstrip('/')}/{spec.path}") as resp:
                        r["status"] = resp.status
                        body = await resp.read()
                    r["ms"] = round((time.monotonic() - t0) * 1000)
                    r["bytes"] = len(body)
                    if r["status"] != 200:
                        r["error"] = f"HTTP {r['status']}"
                    else:
                        data = decode_chunk(body, secrets)
                        r["decoded"] = len(data)
                        r["ok"] = True
                        want = bytes(getattr(manifest.chunk_data_list.get_chunk_by_guid(g), "sha_hash", b"") or b"")
                        if want:
                            r["sha1_full"] = hashlib.sha1(data).digest() == want
                            r["sha1_window"] = hashlib.sha1(data[:spec.size or len(data)]).digest() == want
                except Exception as e:                   # noqa: BLE001 - report, never crash a library scan
                    r["error"] = repr(e)
                out.append(r)
    return out


async def check_manifest(manifest, urls: List[str], secrets: Optional[Dict[str, str]] = None,
                         probe: bool = False, probe_count: int = 2) -> dict:
    """Summarise one manifest; never raises."""
    rep: dict = {"ok": False}
    try:
        meta = getattr(manifest, "meta", None)
        rep["build"] = getattr(meta, "build_version", "") if meta else ""
        rep["feature_level"] = getattr(meta, "feature_level", None) if meta else None
        summary = tag_summary(manifest)
        rep["tags"] = {t: {"files": n, "bytes": b} for t, (n, b) in summary.items() if t}
        plan = plan_from_manifest(manifest)               # validates parts/chunks/sizes
        rep.update(files=len(plan.files), bytes=plan.total_bytes, chunks=len(plan.chunks))
        rep["encrypted"] = any(
            getattr(ci, "secret_guid", None) not in (None, (0, 0, 0, 0))
            for ci in manifest.chunk_data_list.elements)
        rep["chunk_dirs"] = sorted({c.path.split("/")[0] for c in plan.chunks.values()})
        rep["cdns"] = [urlparse(u).netloc for u in urls]
        rep["ok"] = True
        if probe and plan.chunks and urls:
            rep["probe"] = await probe_chunks(manifest, plan, urls, secrets, probe_count)
            rep["ok"] = all(p["ok"] for p in rep["probe"])
    except Exception as e:                                # noqa: BLE001
        rep["error"] = repr(e)
    return rep


def format_row(app_name: str, title: str, rep: dict) -> str:
    def size(n: float) -> str:
        for u in ("B", "KB", "MB", "GB", "TB"):
            if n < 1000 or u == "TB":
                return f"{n:.1f}{u}" if u != "B" else f"{int(n)}B"
            n /= 1000
        return ""
    if rep.get("skipped"):
        return f"{app_name[:22]:22s} {title[:26]:26s} SKIP  {rep['skipped']}"
    if "files" not in rep:
        return f"{app_name[:22]:22s} {title[:26]:26s} FAIL  {rep.get('error', '?')[:70]}"
    flags = []
    if rep.get("tags"):
        flags.append(f"{len(rep['tags'])} tags")
    if rep.get("encrypted"):
        flags.append("encrypted")
    pr = rep.get("probe")
    if pr is not None:
        bad = [p for p in pr if not p["ok"]]
        flags.append("probe ok" if not bad else f"probe FAILED on {len({p['cdn'] for p in bad})} cdn")
    status = "OK  " if rep["ok"] else "FAIL"
    return (f"{app_name[:22]:22s} {title[:26]:26s} {status}  {rep['files']:>6} files {size(rep['bytes']):>9} "
            f"v{rep.get('feature_level')} {' '.join(flags)}")
