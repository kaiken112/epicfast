"""Download plan: which chunks to fetch and where every byte of them ends up."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from typing import Dict, Iterable, List, Optional, Tuple


@dataclass(frozen=True)
class ChunkSpec:
    guid: int            # numeric GUID (unique chunk id)
    path: str            # path relative to a CDN base url, e.g. ChunksV4/12/ABCD_EF01.chunk
    size: int = 0        # uncompressed window size (informational)


@dataclass(frozen=True)
class Part:
    """A slice of one chunk that belongs at `file_offset` in a file."""
    guid: int
    chunk_offset: int
    size: int
    file_offset: int
    keep: bool = False       # already correct on disk (unchanged since the installed version): don't write
    src_file: str = ""       # chunk-level reuse: copy these bytes from the OLD build's file ...
    src_offset: int = 0      # ... at this offset, instead of downloading the chunk

    @property
    def local(self) -> bool:
        """Comes from disk (kept in place or copied from the old build), not from the CDN."""
        return self.keep or bool(self.src_file)


@dataclass
class FileSpec:
    name: str                    # relative path inside the install dir (forward slashes ok)
    size: int
    parts: List[Part] = field(default_factory=list)
    sha1: bytes = b""            # SHA-1 of the whole finished file (b"" = unknown, skip verify)
    executable: bool = False
    staged: bool = False         # built as <name>.epicfast-new and swapped in at the end (chunk reuse)


@dataclass
class Plan:
    files: List[FileSpec]
    chunks: Dict[int, ChunkSpec]
    # chunk reuse: what each old-build file should look like ({name: (size, sha1)}), so the engine only copies
    # from files that really still hold the old build (an interrupted in-place update may have changed them)
    old_files: Dict[str, Tuple[int, bytes]] = field(default_factory=dict)

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)

    def ordered_chunk_guids(self, files: Optional[Iterable[FileSpec]] = None) -> List[int]:
        """Chunks in first-use order (so early files complete early and verify early)."""
        seen = set()
        out: List[int] = []
        for f in (self.files if files is None else files):
            for p in f.parts:
                if p.guid not in seen:
                    seen.add(p.guid)
                    out.append(p.guid)
        return out

    def consumers(self, files: Optional[Iterable[FileSpec]] = None
                  ) -> Dict[int, List[Tuple[int, Part]]]:
        """chunk guid -> [(file index in self.files, part), ...]"""
        index = {id(f): i for i, f in enumerate(self.files)}
        out: Dict[int, List[Tuple[int, Part]]] = {}
        for f in (self.files if files is None else files):
            fi = index[id(f)]
            for p in f.parts:
                out.setdefault(p.guid, []).append((fi, p))
        return out

    def validate(self) -> None:
        if os.name == "nt":                       # NTFS/Windows are case-insensitive: such names collide
            seen = {}
            for f in self.files:
                key = f.name.lower()
                if key in seen and seen[key] != f.name:
                    raise ValueError(f"file names differ only by case and would collide on Windows: "
                                     f"{seen[key]!r} / {f.name!r}")
                seen[key] = f.name
        for f in self.files:
            covered = 0
            for p in f.parts:
                if p.guid not in self.chunks:
                    raise ValueError(f"{f.name}: part references unknown chunk {p.guid:032x}")
                if p.file_offset + p.size > f.size:
                    raise ValueError(f"{f.name}: part runs past end of file")
                covered += p.size
            if covered != f.size:
                raise ValueError(f"{f.name}: parts cover {covered} bytes but file is {f.size}")


@dataclass
class DeltaInfo:
    kept_bytes: int = 0          # bytes already in place from the installed version
    write_bytes: int = 0         # bytes that must be downloaded and written
    files_changed: int = 0
    files_new: int = 0
    obsolete: List[str] = field(default_factory=list)   # in the old build, gone from the new one
    reuse: Optional["ReuseInfo"] = None                 # chunk-level reuse (apply_reuse), if used


def apply_delta(new: Plan, old: Plan, new_names: Optional[Iterable[str]] = None):
    """Mark parts of `new` that are identical to the installed `old` build as keep=True.

    A part is unchanged when the same chunk supplies the same bytes at the same file offset;
    Epic chunks are content-addressed, so equal GUID means equal bytes. Changed parts keep=False.
    Safe by construction: every finished file is still SHA-1 verified, and a mismatch re-fetches
    that whole file. `new_names` = every file name in the new manifest *before* tag filtering, so
    files merely deselected by tags are never reported obsolete.
    """
    old_files = {f.name: f for f in old.files}
    names = set(new_names) if new_names is not None else {f.name for f in new.files}
    info = DeltaInfo()
    files: List[FileSpec] = []
    for f in new.files:
        of = old_files.get(f.name)
        if of is None:
            files.append(f)
            info.files_new += 1
            info.write_bytes += f.size
            continue
        have = {(p.guid, p.chunk_offset, p.size, p.file_offset) for p in of.parts}
        parts = []
        for p in f.parts:
            keep = (p.guid, p.chunk_offset, p.size, p.file_offset) in have
            parts.append(replace(p, keep=keep))
            if keep:
                info.kept_bytes += p.size
            else:
                info.write_bytes += p.size
        if any(not p.keep for p in parts):
            info.files_changed += 1
        files.append(replace(f, parts=parts))
    info.obsolete = sorted(n for n in old_files if n not in names)
    return Plan(files, new.chunks, dict(new.old_files)), info


@dataclass
class ReuseInfo:
    copied_bytes: int = 0        # part bytes copied from the old build instead of downloaded
    chunks_saved: int = 0        # chunks that no longer need downloading at all
    staged_files: int = 0
    staged_bytes: int = 0        # extra disk space needed while the staged copies exist


def apply_reuse(new: Plan, old: Plan) -> ReuseInfo:
    """Chunk-level reuse for updates: take data that only MOVED from the old build's files instead of the CDN.

    Run after apply_delta. A part that isn't kept gets src_file/src_offset when the same chunk slice sits inside
    some part of the old build (any file, any offset); Epic chunks are content-addressed, so the bytes are equal.
    Only chunks that can be skipped entirely are worth it (a chunk downloaded anyway is written to all its parts),
    so reuse is dropped again for parts of chunks that still have to come from the CDN.

    Safety: a file that reads from old files, or whose old version is read by another file and changes, is built
    as a staged copy (<name>.epicfast-new) and only swapped in once everything is written and SHA-1 verified, so
    no old data is overwritten before it has been copied. A copy that turns out wrong (damaged old file) fails
    verification and that file is re-downloaded, as before.
    """
    new.old_files = {of.name: (of.size, of.sha1) for of in old.files}
    index: Dict[int, List[Tuple[str, Part]]] = {}
    for of in old.files:
        for p in of.parts:
            index.setdefault(p.guid, []).append((of.name, p))

    def find(p: Part) -> Optional[Tuple[str, int]]:
        for name, op in index.get(p.guid, ()):
            if op.chunk_offset <= p.chunk_offset and p.chunk_offset + p.size <= op.chunk_offset + op.size:
                return name, op.file_offset + (p.chunk_offset - op.chunk_offset)
        return None

    info = ReuseInfo()
    for f in new.files:
        parts = []
        for p in f.parts:
            hit = None if p.keep else find(p)
            parts.append(replace(p, src_file=hit[0], src_offset=hit[1]) if hit else p)
        f.parts = parts

    # chunks still needed from the CDN anyway: write all their parts from the download, no copying
    needed = {p.guid for f in new.files for p in f.parts if not p.local}
    for f in new.files:
        f.parts = [replace(p, src_file="", src_offset=0) if p.src_file and p.guid in needed else p
                   for p in f.parts]

    sources = {p.src_file for f in new.files for p in f.parts if p.src_file}
    saved = set()
    for f in new.files:
        reads = any(p.src_file for p in f.parts)
        changes = any(not p.keep for p in f.parts)
        if reads or (f.name in sources and changes):
            f.staged = True
            # the staged copy is a new file: the 'kept' parts must be copied over from the old one too
            f.parts = [replace(p, keep=False, src_file=f.name, src_offset=p.file_offset) if p.keep else p
                       for p in f.parts]
            info.staged_files += 1
            info.staged_bytes += f.size
        for p in f.parts:
            if p.src_file and p.src_file != f.name or (p.src_file == f.name and p.src_offset != p.file_offset):
                info.copied_bytes += p.size
                saved.add(p.guid)
    info.chunks_saved = len(saved - needed)
    return info


def unstage(plan: Plan) -> None:
    """Undo apply_reuse (e.g. not enough disk space): copied parts are downloaded again, in-place update."""
    for f in plan.files:
        if not f.staged and not any(p.src_file for p in f.parts):
            continue
        f.parts = [replace(p, keep=True, src_file="", src_offset=0)
                   if p.src_file == f.name and p.src_offset == p.file_offset
                   else replace(p, src_file="", src_offset=0) for p in f.parts]
        f.staged = False


def tag_summary(manifest) -> Dict[str, Tuple[int, int]]:
    """{tag: (file_count, bytes)}; the key '' is files with no install tag (the base game)."""
    out: Dict[str, Tuple[int, int]] = {}
    for fm in manifest.file_manifest_list.elements:
        if fm.symlink_target:
            continue
        size = fm.file_size or sum(cp.size for cp in fm.chunk_parts)
        tags = list(fm.install_tags or [])
        for tag in ([""] if (not tags or "" in tags) else tags):      # '' among the tags = base content
            n, b = out.get(tag, (0, 0))
            out[tag] = (n + 1, b + size)
    return out


def plan_from_manifest(manifest, install_tags: Optional[Iterable[str]] = None) -> Plan:
    """Build a Plan from a `legendary.models.manifest.Manifest`.

    install_tags: if given, only files that have no tags or share a tag are included
    (same rule Legendary uses for optional DLC / language packs).
    """
    wanted = set(install_tags) if install_tags is not None else None
    files: List[FileSpec] = []
    used: set = set()

    for fm in manifest.file_manifest_list.elements:
        if fm.symlink_target:
            continue  # symlinks are not used on Windows builds
        # Same rule as Legendary: '' is always wanted, so a file with no tags, or with '' among its
        # tags (Fortnite's base files are ['', 'SomeTag']), is base content and always installed.
        ftags = set(fm.install_tags or [])
        if wanted is not None and ftags and "" not in ftags and not (wanted & ftags):
            continue
        parts = [Part(cp.guid_num, cp.offset, cp.size, cp.file_offset) for cp in fm.chunk_parts]
        size = fm.file_size or sum(p.size for p in parts)
        files.append(FileSpec(
            name=fm.filename.replace("\\", "/"),
            size=size,
            parts=parts,
            sha1=bytes(fm.hash or b""),
            executable=bool(fm.executable),
        ))
        used.update(p.guid for p in parts)

    chunks: Dict[int, ChunkSpec] = {}
    for ci in manifest.chunk_data_list.elements:
        if ci.guid_num in used:
            chunks[ci.guid_num] = ChunkSpec(ci.guid_num, ci.path, ci.window_size)

    plan = Plan(files=files, chunks=chunks)
    plan.validate()
    return plan
