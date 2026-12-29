"""epicfast - a fast, adaptive, multi-CDN downloader for Epic Games Store builds.

The engine is independent of any Epic-specific code: it consumes a `Plan`
(files -> chunk parts, chunk table) plus a list of CDN base URLs. Authentication
and manifest parsing are delegated to the `legendary` library (see cli.py).
"""

from .plan import ChunkSpec, FileSpec, Part, Plan, plan_from_manifest
from .engine import DownloadEngine, EngineConfig, Stats

__all__ = [
    "ChunkSpec", "FileSpec", "Part", "Plan", "plan_from_manifest",
    "DownloadEngine", "EngineConfig", "Stats",
]
__version__ = "0.1.0"
