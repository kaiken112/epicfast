"""The download engine.

Pipeline (all stages overlap):

    queue of chunk ids
        -> [adaptive # of async HTTP fetches, each from the best CDN, hedged at the tail]
        -> [thread pool: decode (decrypt/inflate) + positional writes of every part]
        -> [per-file completion -> SHA-1 verify in the pool -> done]

Design points
  * chunks are independent: no ordering, no staging copy, no single writer
  * concurrency is found at runtime (AdaptiveLimiter), not fixed
  * every CDN base url is used at once, weighted by measured speed (SourcePool)
  * the last few slow chunks are raced on a second CDN ("hedging")
  * a journal lets an interrupted download resume where it stopped
"""

from __future__ import annotations

import asyncio
import collections
import os
import shutil
import statistics
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Callable, Deque, Dict, List, Optional, Set

import aiohttp

from .chunkfmt import decode_chunk
from .journal import Journal
from .limiter import AdaptiveLimiter
from .plan import FileSpec, Plan, unstage
from .sources import Source, SourcePool
from .store import FileStore

STAGE_SUFFIX = ".epicfast-new"
_O_BINARY = getattr(os, "O_BINARY", 0)

DEFAULT_UA = "EpicGamesLauncher/11.0.1-14907503+++Portal+Release-Live Windows/10.0.19041.1.256.64bit"


class DownloadError(RuntimeError):
    pass


@dataclass
class EngineConfig:
    base_urls: List[str]
    install_dir: str
    secrets: Optional[Dict[str, str]] = None

    start_concurrency: int = 8
    min_concurrency: int = 2
    max_concurrency: int = 128
    fixed_concurrency: Optional[int] = None      # set to disable adaptation
    adapt_interval: float = 1.0

    decode_threads: int = field(default_factory=lambda: max(4, (os.cpu_count() or 4)))
    pipeline_depth: Optional[int] = None         # decoded-but-unwritten chunks held in RAM

    max_retries: int = 6
    connect_timeout: float = 8.0
    read_timeout: float = 20.0

    hedge: bool = True
    hedge_factor: float = 2.5
    max_hedges: int = 8

    check_space: bool = True
    space_margin: int = 64 * 1024 * 1024
    verify: bool = True
    verify_retries: int = 2
    reuse_existing: bool = True
    chunk_reuse: bool = True                     # copy data that only moved from the old build (plan.apply_reuse)
    copy_files: int = 4                          # staged files being filled from old files at once
    resume: bool = True
    max_open_files: int = 256
    user_agent: str = DEFAULT_UA

    progress: Optional[Callable[["Stats"], None]] = None
    progress_interval: float = 0.5


@dataclass
class Stats:
    total_bytes: int = 0
    written_bytes: int = 0
    wire_bytes: int = 0
    wasted_bytes: int = 0
    chunks_total: int = 0
    chunks_done: int = 0
    files_total: int = 0
    files_done: int = 0
    files_skipped: int = 0
    elapsed: float = 0.0
    speed: float = 0.0               # recent wire bytes/s
    concurrency: int = 0
    phase: str = ""
    retries: int = 0
    hedges: int = 0
    hedge_wins: int = 0
    copied_bytes: int = 0            # written from the old build's files instead of downloaded
    repairs: int = 0                 # files re-downloaded after failing verification
    note: str = ""
    sources: List[dict] = field(default_factory=list)


class DownloadEngine:
    def __init__(self, plan: Plan, cfg: EngineConfig):
        self.plan, self.cfg = plan, cfg
        self.store = FileStore(cfg.install_dir, cfg.max_open_files)
        self.pool = SourcePool(cfg.base_urls)
        self.stats = Stats()
        self._ok = self._bad = 0
        self._durations: Deque[float] = collections.deque(maxlen=64)
        self._hedges_active = 0
        self._decode_tries: Dict[int, int] = {}
        self._speed_hist: Deque[tuple] = collections.deque(maxlen=12)
        self._copy_lock = threading.Lock()
        self._copying: Set[int] = set()

    def _target(self, fi: int) -> str:
        """Where file fi is written: staged files are built beside the old one and swapped in at the end."""
        f = self.plan.files[fi]
        return f.name + STAGE_SUFFIX if f.staged else f.name

    # ------------------------------------------------------------------ run
    async def run(self) -> Stats:
        cfg, plan = self.cfg, self.plan
        plan.validate()
        if not cfg.chunk_reuse:
            unstage(plan)
        loop = asyncio.get_running_loop()
        self._loop = loop
        t0 = loop.time()
        self._executor = ThreadPoolExecutor(cfg.decode_threads, thread_name_prefix="epicfast")
        self._fatal: Optional[BaseException] = None
        self._done = asyncio.Event()
        self._tasks: Set[asyncio.Task] = set()

        journal = Journal(cfg.install_dir, plan)
        done_chunks = journal.load() if cfg.resume else set()
        self.stats.total_bytes = plan.total_bytes     # refined below once we know what is already done
        self.stats.files_total = len(plan.files)
        self._repair: Set[int] = set()
        self.stats.phase = "checking existing files"

        reporter = asyncio.create_task(self._report_loop(t0))
        workers: List[asyncio.Task] = []
        controller: Optional[asyncio.Task] = None
        try:
            todo = await self._select_files(done_chunks)
            self.stats.files_skipped = len(plan.files) - len(todo)
            self.stats.files_done = self.stats.files_skipped

            os.makedirs(cfg.install_dir, exist_ok=True)
            self._consumers = plan.consumers(todo)
            idx = {id(f): i for i, f in enumerate(plan.files)}
            todo_idx = [idx[id(f)] for f in todo]
            await self._check_disk_space(todo)
            # parts marked keep=True are already correct on disk (delta update): never fetched/written;
            # parts with src_file are copied from the old build (chunk reuse): written, but not fetched
            self._file_pending: Dict[int, Set[int]] = {
                fi: {p.guid for p in plan.files[fi].parts if not p.local} for fi in todo_idx}
            self._copying = {fi for fi in todo_idx if any(p.src_file for p in plan.files[fi].parts)}
            to_write = {g for s in self._file_pending.values() for g in s}
            order = [g for g in plan.ordered_chunk_guids(todo) if g in to_write]
            self.stats.total_bytes = sum(p.size for fi in todo_idx
                                         for p in plan.files[fi].parts if not p.keep)

            # bytes already written by a previous (interrupted) run count as written
            for g in done_chunks:
                for fi, p in self._consumers.get(g, []):
                    if p.local:
                        continue
                    self.stats.written_bytes += p.size
                    self._file_pending[fi].discard(g)
            need = [g for g in order if g not in done_chunks]
            self.stats.chunks_total = len(order)
            self.stats.chunks_done = len(order) - len(need)

            journal.open(done_chunks if cfg.resume else set())
            self._journal = journal

            self._outstanding = len(todo_idx)       # files are created lazily on first write
            if not self._outstanding:
                self._done.set()

            self._queue: asyncio.Queue = asyncio.Queue()
            for g in need:
                self._queue.put_nowait(g)

            depth = cfg.pipeline_depth or cfg.decode_threads * 2
            self._proc_sem = asyncio.Semaphore(depth)
            if cfg.fixed_concurrency:
                n = cfg.fixed_concurrency
                self.limiter = AdaptiveLimiter(start=n, minimum=n, maximum=n)
            else:
                self.limiter = AdaptiveLimiter(cfg.start_concurrency, cfg.min_concurrency,
                                               cfg.max_concurrency)

            conn = aiohttp.TCPConnector(limit=0, limit_per_host=0, ttl_dns_cache=300,
                                        enable_cleanup_closed=True, force_close=False)
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=cfg.connect_timeout,
                                            sock_read=cfg.read_timeout)
            self._session = aiohttp.ClientSession(
                connector=conn, timeout=timeout, headers={"User-Agent": cfg.user_agent},
                auto_decompress=False)

            self.stats.phase = "downloading"
            # files whose chunks were all journaled still need verification
            self._copy_sem = asyncio.Semaphore(max(1, cfg.copy_files))
            # copies get their own threads: on the shared pool they starved chunk decoding and the
            # adaptive limiter throttled downloads down to a handful of connections
            self._copy_executor = ThreadPoolExecutor(max(1, cfg.copy_files), thread_name_prefix="epicfast-copy")
            for fi in todo_idx:
                if fi in self._copying:
                    self._spawn(self._copy_file(fi))
                elif not self._file_pending[fi]:
                    self._spawn(self._file_complete(fi))

            # always start the full worker pool: files that fail verification are re-queued later
            # (repair), and a pool sized for an empty queue would re-download them on 1 connection
            workers = [asyncio.create_task(self._worker()) for _ in range(self.limiter.maximum)]
            if not cfg.fixed_concurrency:
                controller = asyncio.create_task(self.limiter.run(
                    lambda: (self.stats.wire_bytes, self._ok, self._bad), cfg.adapt_interval))

            await self._done.wait()

            for t in workers + ([controller] if controller else []):
                t.cancel()
            await asyncio.gather(*workers, *([controller] if controller else []),
                                 return_exceptions=True)
            if self._tasks:
                await asyncio.gather(*list(self._tasks), return_exceptions=True)
            if self._fatal:
                raise self._fatal
            self.stats.phase = "finishing"
            await self._loop.run_in_executor(self._executor, self._swap_staged, todo_idx)
            journal.close(remove=True)
            self.stats.phase = "complete"
        finally:
            # also runs when run() itself is cancelled (Ctrl+C): stop everything we started
            stragglers = workers + ([controller] if controller else []) + list(self._tasks) + [reporter]
            for t in stragglers:
                t.cancel()
            await asyncio.gather(*stragglers, return_exceptions=True)
            journal.close()
            self.store.close_all()
            if getattr(self, "_session", None):
                await self._session.close()
            self._executor.shutdown(wait=False, cancel_futures=True)
            if getattr(self, "_copy_executor", None):
                self._copy_executor.shutdown(wait=False, cancel_futures=True)
            self.stats.elapsed = loop.time() - t0
            self._refresh_stats()
            if cfg.progress:
                cfg.progress(self.stats)
        return self.stats

    # ------------------------------------------------------ pre-flight scan
    async def _select_files(self, done_chunks: Set[int]) -> List[FileSpec]:
        """Drop files already correct on disk (hash check, in parallel); fix up delta 'keep' marks."""
        cfg, plan = self.cfg, self.plan
        touched: Set[int] = set()
        if done_chunks:
            all_cons = plan.consumers()
            for g in done_chunks:
                touched.update(fi for fi, _ in all_cons.get(g, []))
        loop = asyncio.get_running_loop()
        pool = ThreadPoolExecutor(cfg.decode_threads, thread_name_prefix="epicfast-scan")

        digests: Dict[str, Optional[bytes]] = {}                 # each file is hashed at most once

        def digest(name: str, size: int) -> Optional[bytes]:
            if name not in digests:
                try:
                    ok = os.path.getsize(self.store.path(name)) == size
                except OSError:
                    ok = False
                digests[name] = self.store.sha1(name) if ok else None
            return digests[name]

        def source_ok(name: str) -> bool:
            """Chunk reuse may only copy from a file that still holds exactly the old build."""
            size, sha = plan.old_files.get(name, (None, b""))
            if size is None or not sha:
                return os.path.exists(self.store.path(name))
            return digest(name, size) == sha

        sources = sorted({p.src_file for f in plan.files for p in f.parts if p.src_file})

        def scan(i: int, f: FileSpec) -> bool:
            # a "kept" part needs the old file to exist; if it is gone we must fetch everything
            if any(p.keep for p in f.parts) and not os.path.exists(self.store.path(f.name)):
                f.parts = [replace(p, keep=False) for p in f.parts]
            if not cfg.reuse_existing or i in touched or not f.sha1 or f.size == 0:
                return False
            return digest(f.name, f.size) == f.sha1

        try:
            valid = await asyncio.gather(*(loop.run_in_executor(pool, source_ok, n) for n in sources))
            bad = {n for n, ok in zip(sources, valid) if not ok}
            if bad:                                               # changed/missing old file: download those parts
                for f in plan.files:
                    if any(p.src_file in bad for p in f.parts):
                        f.parts = [replace(p, src_file="", src_offset=0) if p.src_file in bad else p
                                   for p in f.parts]
            flags = await asyncio.gather(*(loop.run_in_executor(pool, scan, i, f)
                                           for i, f in enumerate(plan.files)))
        finally:
            pool.shutdown(wait=False)
        return [f for f, ok in zip(plan.files, flags) if not ok]

    async def _check_disk_space(self, todo: List[FileSpec]) -> None:
        if not self.cfg.check_space:
            return

        def measure() -> int:
            need = 0
            for f in todo:
                try:
                    have = os.path.getsize(self.store.path(f.name + STAGE_SUFFIX if f.staged else f.name))
                except OSError:
                    have = 0
                need += max(0, f.size - have)
            return need

        need = await self._loop.run_in_executor(self._executor, measure)
        free = shutil.disk_usage(self.cfg.install_dir).free
        if need + self.cfg.space_margin > free and any(f.staged for f in todo):
            # chunk reuse needs room for the staged copies; without it, update in place (downloads more)
            unstage(self.plan)
            self.stats.note = "not enough free space to reuse data from the old files: downloading it instead"
            need = await self._loop.run_in_executor(self._executor, measure)
        if need + self.cfg.space_margin > free:
            raise DownloadError(f"not enough disk space: need about {need / 1e9:.1f} GB more, "
                                f"only {free / 1e9:.1f} GB free on that drive")

    # --------------------------------------------------------------- workers
    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def _abort(self, exc: BaseException) -> None:
        if self._fatal is None:
            self._fatal = exc
        self._done.set()

    async def _worker(self) -> None:
        while True:
            await self.limiter.acquire()
            released = False
            guid = -1
            try:
                guid = await self._queue.get()
                spec = self.plan.chunks[guid]
                raw = await self._fetch(spec)
                await self._proc_sem.acquire()          # back-pressure from decode/write stage
                await self.limiter.release()
                released = True
                self._spawn(self._process(guid, raw))
            except asyncio.CancelledError:
                raise
            except Exception as e:                      # retries exhausted
                self._abort(DownloadError(f"chunk {guid:032x} failed: {e!r}"))
                return
            finally:
                if not released:
                    await asyncio.shield(self.limiter.release())

    async def _process(self, guid: int, raw: bytes) -> None:
        try:
            await self._loop.run_in_executor(self._executor, self._decode_and_write, guid, raw)
        except Exception as e:
            tries = self._decode_tries.get(guid, 0) + 1     # corrupt/truncated download: try again
            self._decode_tries[guid] = tries
            if tries <= 3:
                self.stats.retries += 1
                self._queue.put_nowait(guid)
            else:
                self._abort(DownloadError(f"chunk {guid:032x} decode/write failed: {e!r}"))
            return
        finally:
            self._proc_sem.release()
        self.stats.chunks_done += 1
        self._journal.add(guid)
        for fi, p in self._consumers[guid]:
            if not p.local or fi in self._repair:
                self.stats.written_bytes += p.size
        for fi in {fi for fi, _ in self._consumers[guid]}:
            pending = self._file_pending[fi]
            if guid in pending:                     # (a keep-only consumer has nothing pending)
                pending.discard(guid)
                if not pending and fi not in self._copying:
                    self._spawn(self._file_complete(fi))

    def _decode_and_write(self, guid: int, raw: bytes) -> int:
        data = decode_chunk(raw, self.cfg.secrets)
        mv = memoryview(data)
        for fi, p in self._consumers[guid]:
            if p.local and fi not in self._repair:
                continue
            if p.chunk_offset + p.size > len(mv):
                raise DownloadError(f"chunk shorter than manifest says ({len(mv)} bytes)")
            f = self.plan.files[fi]
            t = self._target(fi)
            self.store.ensure(t, f.size)
            self.store.write(t, p.file_offset, mv[p.chunk_offset:p.chunk_offset + p.size])
        return len(data)

    async def _file_complete(self, fi: int) -> None:
        f = self.plan.files[fi]
        t = self._target(fi)
        # unchanged / empty files may never have been written: make sure they exist at final size
        await self._loop.run_in_executor(self._executor, self.store.ensure, t, f.size)
        if self.cfg.verify and f.sha1 and f.size:
            self.store.close(t)
            got = await self._loop.run_in_executor(self._executor, self.store.sha1, t)
            if got != f.sha1:
                tries = getattr(self, "_verify_tries", {})
                self._verify_tries = tries
                tries[fi] = tries.get(fi, 0) + 1
                if tries[fi] > self.cfg.verify_retries:
                    self._abort(DownloadError(f"{f.name}: hash mismatch after {tries[fi]} attempts"))
                    return
                self._start_repair(fi)
                return
        if f.executable and os.name != "nt" and not f.staged:
            try:
                os.chmod(self.store.path(f.name), 0o755)
            except OSError:
                pass
        self.store.close(t)
        self.stats.files_done += 1
        self._outstanding -= 1
        if self._outstanding <= 0:
            self._done.set()

    def _start_repair(self, fi: int) -> None:
        """Re-download every part of file fi (bad hash, or its local copy failed)."""
        f = self.plan.files[fi]
        guids = {p.guid for p in f.parts}
        self.stats.repairs += 1
        self._repair.add(fi)                      # from now on also write the kept/copied parts
        self._file_pending[fi] = set(guids)       # re-fetch this file's chunks
        self.stats.total_bytes += f.size
        for g in guids:
            self._queue.put_nowait(g)
            self.stats.chunks_total += 1

    # ------------------------------------------------------- chunk reuse
    async def _copy_file(self, fi: int) -> None:
        """Fill the parts of staged file fi that come from the old build's files (local disk-to-disk copy)."""
        async with self._copy_sem:
            try:
                await self._loop.run_in_executor(self._copy_executor, self._copy_parts, fi)
            except Exception:                              # noqa: BLE001 - unreadable old file etc.: download it
                self._copying.discard(fi)
                self._start_repair(fi)
                return
        self._copying.discard(fi)
        if not self._file_pending[fi]:
            await self._file_complete(fi)

    def _copy_parts(self, fi: int) -> None:
        f = self.plan.files[fi]
        t = self._target(fi)
        self.store.ensure(t, f.size)
        by_src: Dict[str, list] = {}
        for p in f.parts:
            if p.src_file:
                by_src.setdefault(p.src_file, []).append(p)
        for src, parts in by_src.items():
            parts.sort(key=lambda q: q.src_offset)             # sequential reads of the old file
            fd = os.open(self.store.path(src), os.O_RDONLY | _O_BINARY)
            try:
                for p in parts:
                    if hasattr(os, "pread"):
                        data = os.pread(fd, p.size, p.src_offset)
                    else:
                        os.lseek(fd, p.src_offset, os.SEEK_SET)
                        data = os.read(fd, p.size)
                    if len(data) != p.size:
                        raise DownloadError(f"{src} is shorter than the old build says")
                    self.store.write(t, p.file_offset, data)
                    with self._copy_lock:
                        self.stats.written_bytes += p.size
                        self.stats.copied_bytes += p.size
            finally:
                os.close(fd)

    def _swap_staged(self, todo_idx: List[int]) -> None:
        """Every file is written and verified: put the staged copies in place of the old files."""
        for fi in todo_idx:
            f = self.plan.files[fi]
            if not f.staged:
                continue
            t = self._target(fi)
            self.store.close(t)
            self.store.close(f.name)
            os.replace(self.store.path(t), self.store.path(f.name))
            if f.executable and os.name != "nt":
                try:
                    os.chmod(self.store.path(f.name), 0o755)
                except OSError:
                    pass

    # ----------------------------------------------------------- networking
    def _tail(self) -> bool:
        return self._queue.empty()

    def _hedge_delay(self) -> float:
        if len(self._durations) < 8:
            return 2.0
        return max(0.4, self.cfg.hedge_factor * statistics.median(self._durations))

    async def _get(self, src: Source, spec) -> bytes:
        url = f"{src.base}/{spec.path}"
        self.pool.start(src)
        t0 = self._loop.time()
        try:
            async with self._session.get(url) as resp:
                if resp.status != 200:
                    raise aiohttp.ClientResponseError(resp.request_info, resp.history,
                                                      status=resp.status)
                parts = []
                async for blk in resp.content.iter_chunked(65536):
                    parts.append(blk)
                    self.stats.wire_bytes += len(blk)   # count as it arrives: smooth goodput signal
                data = b"".join(parts)
        except asyncio.CancelledError:
            self.pool.cancel(src)
            raise
        except Exception:
            self.pool.fail(src)
            self._bad += 1
            raise
        dt = self._loop.time() - t0
        self.pool.finish(src, len(data), dt)
        self._ok += 1
        self._durations.append(dt)
        return data

    async def _fetch(self, spec) -> bytes:
        cfg = self.cfg
        tried: List[Source] = []
        last: Optional[BaseException] = None
        for attempt in range(cfg.max_retries):
            if attempt:
                self.stats.retries += 1
                await asyncio.sleep(min(0.2 * 2 ** (attempt - 1), 3.0))
            if len(tried) >= len(self.pool.sources):
                tried = []
            src = self.pool.pick(exclude=tried) or self.pool.pick()
            tried.append(src)
            tasks: Dict[asyncio.Task, Source] = {asyncio.create_task(self._get(src, spec)): src}
            primary = next(iter(tasks))
            hedged = launched = False
            try:
                while tasks:
                    timeout = None
                    if cfg.hedge and not hedged and self._tail():
                        timeout = self._hedge_delay()
                    done, _ = await asyncio.wait(set(tasks), timeout=timeout,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if not done:                       # hedge timer fired: race a second CDN
                        hedged = True
                        if self._hedges_active < cfg.max_hedges:
                            alt = self.pool.pick(exclude=list(tasks.values())) or self.pool.pick()
                            tasks[asyncio.create_task(self._get(alt, spec))] = alt
                            self._hedges_active += 1
                            launched = True
                            self.stats.hedges += 1
                        continue
                    for t in done:
                        tasks.pop(t)
                        if t.exception() is None:
                            data = t.result()
                            if t is not primary:
                                self.stats.hedge_wins += 1
                            for o in tasks:                # loser: account the wasted transfer
                                o.cancel()
                            return data
                        last = t.exception()
            finally:
                for t in tasks:
                    t.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                if launched:
                    self._hedges_active -= 1
        raise DownloadError(f"{spec.path}: {last!r}")

    # ------------------------------------------------------------- progress
    def _refresh_stats(self) -> None:
        s = self.stats
        now = self._loop.time()
        self._speed_hist.append((now, s.wire_bytes))
        if len(self._speed_hist) >= 2:
            (ta, ba), (tb, bb) = self._speed_hist[0], self._speed_hist[-1]
            s.speed = (bb - ba) / (tb - ta) if tb > ta else 0.0
        s.concurrency = self.limiter.inflight if hasattr(self, "limiter") else 0
        s.sources = self.pool.snapshot()

    async def _report_loop(self, t0: float) -> None:
        while True:
            await asyncio.sleep(self.cfg.progress_interval)
            self.stats.elapsed = self._loop.time() - t0
            self._refresh_stats()
            if self.cfg.progress:
                self.cfg.progress(self.stats)
