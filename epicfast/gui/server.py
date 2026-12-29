"""aiohttp server behind `epicfast gui`: JSON API + server-sent progress events + one static page.

Security model (the server can write files and list folders, so a random web page must not be able
to drive it): bind to 127.0.0.1 only; every /api call needs the per-run token, handed to the
browser in a SameSite=Strict HttpOnly cookie when you open the printed URL; the Host header must be
the loopback address (DNS-rebinding guard) and state-changing calls must come from our own origin.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hmac
import itertools
import json
import os
import secrets as pysecrets
import socket
import string
import sys
import threading
import time
from typing import Dict, List, Optional

from aiohttp import web

from .. import steam, steamdl, steamqr
from ..engine import DownloadEngine, EngineConfig, Stats
from ..install import free_space, safe_dirname
from .backend import Backend, BackendError, Prepared, default_install_path, default_library_dir

STATIC = os.path.join(os.path.dirname(__file__), "static")
COOKIE = "ef_token"
HUB_KEY = web.AppKey("hub", object)
WATCHER_KEY = web.AppKey("watcher", object)

QUEUED, RUNNING, PAUSED, DONE, ERROR, CANCELLED = "queued", "running", "paused", "done", "error", "cancelled"


# ------------------------------------------------------------------------------- jobs
class Job:
    _ids = itertools.count(1)

    def __init__(self, prep: Prepared, opts: dict):
        self.id = next(Job._ids)
        self.prep, self.opts = prep, opts
        self.state = QUEUED
        self.error: Optional[str] = None
        self.messages: List[str] = []
        self.stats: dict = {}
        self.added = time.time()
        self.started = self.finished = None
        self.task: Optional[asyncio.Task] = None
        self.stop_reason: Optional[str] = None       # "pause" | "cancel" when we cancel the task ourselves

    def public(self) -> dict:
        p = self.prep
        return {"id": self.id, "app_name": p.app_name, "title": p.title, "path": p.path,
                "state": self.state, "error": self.error, "messages": self.messages,
                "install_bytes": p.install_bytes, "download_bytes": p.download_bytes,
                "is_update": p.is_update, "image": p.image, "stats": self.stats, "added": self.added,
                "started": self.started, "finished": self.finished}


class Hub:
    """Job queue (one download at a time) and fan-out of progress to every open browser tab."""

    def __init__(self, backend: Backend):
        self.backend = backend
        self.jobs: Dict[int, Job] = {}
        self.subscribers: set = set()
        self._wake = asyncio.Event()
        self._runner: Optional[asyncio.Task] = None
        self._last_push = 0.0
        self.ever_connected = False

    def start(self):
        self._runner = asyncio.get_running_loop().create_task(self._run_queue())

    async def close(self):
        for j in self.jobs.values():
            if j.task and not j.task.done():
                j.stop_reason = "pause"
                j.task.cancel()
        if self._runner:
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)

    # -- pub/sub
    def push(self, force: bool = False):
        now = time.monotonic()
        if not force and now - self._last_push < 0.4:
            return
        self._last_push = now
        payload = json.dumps([j.public() for j in self.jobs.values()])
        for q in list(self.subscribers):
            if q.qsize() > 4:                      # slow tab: drop old snapshots, keep the newest
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(payload)

    # -- control
    def add(self, prep: Prepared, opts: dict) -> Job:
        job = Job(prep, opts)
        self.jobs[job.id] = job
        self._wake.set()
        self.push(True)
        return job

    def pause(self, job: Job):
        if job.state == RUNNING and job.task:
            job.stop_reason = "pause"
            job.task.cancel()
        elif job.state == QUEUED:
            job.state = PAUSED
            self.push(True)

    def cancel(self, job: Job):
        if job.state == RUNNING and job.task:
            job.stop_reason = "cancel"
            job.task.cancel()
        elif job.state in (QUEUED, PAUSED):
            job.state = CANCELLED
            self.push(True)

    def resume(self, job: Job):
        if job.state in (PAUSED, ERROR, CANCELLED):
            job.state, job.error = QUEUED, None
            self._wake.set()
            self.push(True)

    def remove(self, job: Job):
        if job.state not in (RUNNING,):
            self.jobs.pop(job.id, None)
            self.push(True)

    # -- the runner
    async def _run_queue(self):
        while True:
            nxt = next((j for j in self.jobs.values() if j.state == QUEUED), None)
            if nxt is None:
                self._wake.clear()
                await self._wake.wait()
                continue
            await self._run_job(nxt)

    async def _run_job(self, job: Job):
        loop = asyncio.get_running_loop()
        job.state, job.stop_reason = RUNNING, None
        job.started = job.started or time.time()
        job.task = loop.create_task(self._execute(job))
        self.push(True)
        try:
            await asyncio.wait({job.task})                 # does not raise if the job task is cancelled
        except asyncio.CancelledError:                     # the whole server is shutting down
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
            job.state = PAUSED
            raise
        if job.task.cancelled():
            job.state = CANCELLED if job.stop_reason == "cancel" else PAUSED
        job.task = None
        self.push(True)

    async def _execute(self, job: Job):
        loop = asyncio.get_running_loop()

        def progress(st: Stats):
            job.stats = dataclasses.asdict(st)
            self.push()

        try:
            prep = job.prep
            cfg = EngineConfig(base_urls=prep.urls, install_dir=prep.path, secrets=prep.secrets,
                               progress=progress, **job.opts.get("engine", {}))
            st = await DownloadEngine(prep.plan, cfg).run()
            job.stats = dataclasses.asdict(st)
            job.messages = await loop.run_in_executor(None, prep.finish)
            if prep.manifest is not None:                  # verify after download: fetch anything missing
                from ..install import ensure_complete
                job.stats = dict(job.stats or {}, phase="verifying")
                self.push()
                more, still = await ensure_complete(
                    prep.manifest, prep.path, prep.plan,
                    lambda p: EngineConfig(base_urls=prep.urls, install_dir=prep.path, secrets=prep.secrets,
                                           progress=progress, **job.opts.get("engine", {})))
                job.messages = list(job.messages or []) + more
                if still:
                    raise RuntimeError(more[-1])
            job.state, job.finished = DONE, time.time()
        except asyncio.CancelledError:
            raise
        except Exception as e:                             # noqa: BLE001
            job.state, job.error, job.finished = ERROR, str(e) or repr(e), time.time()


# ------------------------------------------------------------------------ middleware
def make_security(token: str, allowed_hosts: set):
    @web.middleware
    async def security(request: web.Request, handler):
        if request.host not in allowed_hosts:                       # DNS-rebinding guard
            raise web.HTTPForbidden(text="bad host")
        if request.path == "/":
            q = request.query.get("token")
            if q is not None:
                if not hmac.compare_digest(q, token):
                    raise web.HTTPForbidden(text="bad token")
                resp = web.HTTPFound("/")
                resp.set_cookie(COOKIE, token, httponly=True, samesite="Strict", path="/")
                raise resp
        elif request.path.startswith("/api/"):
            got = request.cookies.get(COOKIE, "")
            if not hmac.compare_digest(got, token):
                raise web.HTTPUnauthorized(text="open the URL printed by `epicfast gui`")
            if request.method not in ("GET", "HEAD"):
                origin = request.headers.get("Origin")
                if origin and origin not in {f"http://{h}" for h in allowed_hosts}:
                    raise web.HTTPForbidden(text="bad origin")
                if request.headers.get("X-Epicfast") != "1":
                    raise web.HTTPForbidden(text="missing header")
        return await handler(request)
    return security


def jerr(msg: str, status: int = 400):
    return web.json_response({"error": msg}, status=status)


# --------------------------------------------------------------------------- app
def load_settings(path: Optional[str]) -> dict:
    out = {"library_dir": default_library_dir()}
    if path and os.path.isfile(path):
        try:
            with open(path) as f:
                out.update(json.load(f))
        except (OSError, ValueError):
            pass
    return out


def save_settings(path: Optional[str], settings: dict) -> None:
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(settings, f)
    except OSError:
        pass


def create_app(backend: Backend, token: str, allowed_hosts: set, settings_path: Optional[str] = None,
               on_quit=None, auto_quit: float = 0, settings: Optional[dict] = None) -> web.Application:
    app = web.Application(middlewares=[make_security(token, allowed_hosts)])
    hub = Hub(backend)
    app[HUB_KEY] = hub
    settings = settings if settings is not None else load_settings(settings_path)
    backend.library_dir = settings.get("library_dir")             # where epicfast installs; also scanned for installed games

    async def blocking(fn, *a, **kw):
        return await asyncio.get_running_loop().run_in_executor(None, lambda: fn(*a, **kw))

    async def index(request):
        return web.FileResponse(os.path.join(STATIC, "index.html"),
                                headers={"Cache-Control": "no-store"})

    async def api_session(request):
        s = await blocking(backend.session)
        s["settings"] = settings
        return web.json_response(s)

    async def api_library(request):
        try:
            games = await blocking(backend.library, request.query.get("refresh") == "1")
        except BackendError as e:
            return jerr(str(e), 401)
        return web.json_response({"games": games, "notes": backend.take_notes()})

    async def api_epic_add(request):
        body = await request.json()
        try:
            msg = await blocking(backend.add_to_epic, body.get("app_name", ""), (body.get("path") or "").strip())
        except BackendError as e:
            return jerr(str(e))
        from .. import epic_local
        return web.json_response({"ok": True, "message": msg, "restart": epic_local.launcher_running()})

    async def api_epic_restart(request):
        try:
            return web.json_response({"ok": True, "message": await blocking(backend.restart_epic)})
        except BackendError as e:
            return jerr(str(e))

    async def api_found(request):
        try:
            found = await blocking(backend.find_installs)
            return web.json_response({"found": found, "scan": getattr(backend, "scan_info", {})})
        except BackendError as e:
            return jerr(str(e), 401)
        except Exception as e:                                   # noqa: BLE001 - say what went wrong, don't hide it
            return jerr(f"scan failed: {type(e).__name__}: {e}", 500)

    async def api_game(request):
        app_name = request.match_info["app"]
        try:
            d = await blocking(backend.describe, app_name)
        except BackendError as e:
            return jerr(str(e), 404)
        d["default_path"] = default_install_path(settings["library_dir"], d["title"])
        return web.json_response(d)

    def parse_install(body: dict):
        app_name = body.get("app_name")
        path = (body.get("path") or "").strip()
        if not app_name or not path:
            raise BackendError("choose a game and an install folder")
        if not os.path.isabs(path):
            raise BackendError("the install folder must be a full path (like D:\\Games\\Fortnite)")
        return app_name, os.path.normpath(path), body.get("selection")

    async def prepare_from(body: dict) -> Prepared:
        app_name, path, selection = parse_install(body)
        return await blocking(backend.prepare, app_name, selection, path,
                              bool(body.get("no_delta")), bool(body.get("register", True)),
                              body.get("prefer"))

    async def api_estimate(request):
        body = await request.json()
        try:
            prep = await prepare_from(body)
        except BackendError as e:
            return jerr(str(e))
        free, total = free_space(prep.path)
        from ..cli import looks_foreign
        need = prep.download_bytes if prep.is_update else prep.install_bytes
        return web.json_response({
            "install_bytes": prep.install_bytes, "download_bytes": prep.download_bytes,
            "kept_bytes": prep.kept_bytes, "is_update": prep.is_update, "files": len(prep.plan.files),
            "free": free, "total": total, "enough_space": free >= need + 64 * 1024 * 1024,
            "foreign": looks_foreign(prep.path, prep.plan), "note": prep.note})

    async def api_install(request):
        body = await request.json()
        try:
            prep = await prepare_from(body)
        except BackendError as e:
            return jerr(str(e))
        from ..cli import looks_foreign
        if looks_foreign(prep.path, prep.plan) and not body.get("force"):
            return jerr("that folder isn't empty and doesn't look like this game; tick \"install anyway\" "
                        "or choose another folder", 409)
        free, _ = free_space(prep.path)
        need = prep.download_bytes if prep.is_update else prep.install_bytes
        if free < need + 64 * 1024 * 1024:
            return jerr("not enough free disk space on that drive", 409)
        engine = {}
        if body.get("max_concurrency"):
            engine["max_concurrency"] = max(2, min(256, int(body["max_concurrency"])))
        if body.get("verify") is False:
            engine["verify"] = False
        job = hub.add(prep, {"engine": engine})
        return web.json_response({"job": job.public()})

    def job_of(request) -> Job:
        try:
            return hub.jobs[int(request.match_info["id"])]
        except (KeyError, ValueError):
            raise web.HTTPNotFound(text="no such download")

    async def api_job_action(request):
        job, action = job_of(request), request.match_info["action"]
        fn = {"pause": hub.pause, "cancel": hub.cancel, "resume": hub.resume, "remove": hub.remove}.get(action)
        if fn is None:
            raise web.HTTPBadRequest(text="bad action")
        fn(job)
        await asyncio.sleep(0)
        return web.json_response({"ok": True})

    async def api_login(request):
        body = await request.json()
        try:
            if body.get("heroic"):
                sess = await blocking(backend.login_heroic)
            else:
                sess = await blocking(backend.login_code, body.get("code", ""))
        except BackendError as e:
            return jerr(str(e))
        sess["settings"] = settings
        return web.json_response(sess)

    login_task = {"t": None}

    async def auto_code(body: dict, fresh: bool = False) -> str:
        """Get a sign-in code without typing it: read it from Epic's sign-in window, or (browser=true) from the
        clipboard after the person signs in with their own browser and copies the page Epic shows.
        `fresh` uses a throwaway window profile, so Epic doesn't just sign them back into the same account."""
        import shutil
        import webbrowser
        from . import autologin
        if login_task["t"] and not login_task["t"].done():
            login_task["t"].cancel()
        profile = os.path.join(os.path.expanduser("~"), ".epicfast", "login-window-add" if fresh else "login-window")
        if body.get("browser"):
            webbrowser.open(autologin.LOGIN_URL)
            work = asyncio.ensure_future(autologin.watch_clipboard())
        else:
            if fresh:
                shutil.rmtree(profile, ignore_errors=True)
            window = asyncio.ensure_future(autologin.get_auth_code(profile))
            clip = asyncio.ensure_future(autologin.watch_clipboard())          # copying the page works too

            async def first():
                try:
                    done, _ = await asyncio.wait({window, clip}, return_when=asyncio.FIRST_COMPLETED)
                    return done.pop().result()
                finally:
                    for t in (window, clip):
                        t.cancel()
            work = asyncio.ensure_future(first())
        login_task["t"] = work
        try:
            return await work
        finally:
            if fresh and not body.get("browser"):
                shutil.rmtree(profile, ignore_errors=True)

    async def api_login_auto(request):
        body = await request.json() if request.can_read_body else {}
        try:
            code = await auto_code(body)
            sess = await blocking(backend.login_code, code)
        except asyncio.CancelledError:
            return jerr("Sign-in cancelled.")
        except BackendError as e:
            return jerr(str(e))
        sess["settings"] = settings
        return web.json_response(sess)

    # -- several accounts
    async def account_call(fn, *a):
        try:
            sess = await blocking(fn, *a)
        except BackendError as e:
            return jerr(str(e))
        sess["settings"] = settings
        return web.json_response(sess)

    async def api_accounts(request):
        return web.json_response({"accounts": await blocking(backend.accounts)})

    async def api_account_switch(request):
        body = await request.json()
        return await account_call(backend.switch_account, body.get("id", ""))

    async def api_account_remove(request):
        body = await request.json()
        return await account_call(backend.remove_account, body.get("id", ""))

    async def api_account_add(request):
        body = await request.json()
        return await account_call(backend.add_account, body.get("code", ""))

    async def api_account_add_auto(request):
        body = await request.json() if request.can_read_body else {}
        try:
            code = await auto_code(body, fresh=True)
        except asyncio.CancelledError:
            return jerr("Sign-in cancelled.")
        except BackendError as e:
            return jerr(str(e))
        return await account_call(backend.add_account, code)

    async def api_login_cancel(request):
        if login_task["t"] and not login_task["t"].done():
            login_task["t"].cancel()
        return web.json_response({"ok": True})

    async def api_logout(request):
        await blocking(backend.logout)
        return web.json_response({"ok": True})

    async def api_quit(request):
        if on_quit:
            asyncio.get_running_loop().call_later(0.2, on_quit)
        return web.json_response({"ok": True})

    async def api_open(request):
        job = job_of(request)
        if not os.path.isdir(job.prep.path):
            return jerr("that folder doesn't exist yet")
        try:
            if os.name == "nt":
                os.startfile(job.prep.path)                      # noqa: S606 - a path we created, not user text
            else:
                import subprocess
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", job.prep.path])
        except OSError as e:
            return jerr(f"couldn't open the folder: {e}")
        return web.json_response({"ok": True})

    async def api_jobs(request):
        return web.json_response({"jobs": [j.public() for j in hub.jobs.values()]})

    async def api_events(request):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(request)
        q: asyncio.Queue = asyncio.Queue()
        hub.subscribers.add(q)
        hub.ever_connected = True
        q.put_nowait(json.dumps([j.public() for j in hub.jobs.values()]))
        try:
            while True:
                try:
                    data = await asyncio.wait_for(q.get(), 15)
                    await resp.write(f"data: {data}\n\n".encode())
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            hub.subscribers.discard(q)
        return resp

    # -- folders
    def list_dir(path: str) -> dict:
        if not path:
            if os.name == "nt":
                roots = [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
                items = []
                for r in roots:
                    try:
                        free, total = free_space(r)
                    except OSError:
                        free = total = 0
                    items.append({"name": r, "path": r, "free": free, "total": total})
                return {"path": "", "parent": None, "dirs": items}
            path = os.path.expanduser("~")
        path = os.path.abspath(path)
        while not os.path.isdir(path):                  # a new game's folder doesn't exist yet: start higher up
            parent = os.path.dirname(path)
            if parent == path:
                return list_dir("") if os.name == "nt" else list_dir(os.path.expanduser("~"))
            path = parent
        dirs = []
        try:
            for e in sorted(os.scandir(path), key=lambda e: e.name.lower()):
                if e.is_dir(follow_symlinks=False) and not e.name.startswith((".", "$")):
                    dirs.append({"name": e.name, "path": e.path})
        except PermissionError:
            pass
        parent = os.path.dirname(path)
        free, total = free_space(path)
        return {"path": path, "parent": parent if parent != path else "", "dirs": dirs,
                "free": free, "total": total}

    async def api_fs(request):
        try:
            return web.json_response(await blocking(list_dir, request.query.get("path", "")))
        except BackendError as e:
            return jerr(str(e))

    update_state = {"info": None, "at": 0.0, "busy": False}

    async def api_update(request):
        from .. import updater
        if time.time() - update_state["at"] > 600 or request.query.get("force") == "1":
            update_state["info"] = await updater.check()
            update_state["at"] = time.time()
        info = dict(update_state["info"])
        info.pop("_info", None)
        return web.json_response(info)

    async def api_update_apply(request):
        """Download the new installer, start it, and quit so it can replace the app."""
        from .. import updater
        if update_state["busy"]:
            return jerr("an update is already in progress")
        if not updater.can_apply():
            return jerr("this copy of epicfast can't update itself; download the new version instead", 501)
        update_state["busy"] = True
        try:
            res = await updater.check()
            if not res.get("available"):
                return jerr("epicfast is already up to date")
            path = await updater.download(res["_info"])
            updater.run_installer(path)
        except updater.UpdateError as e:
            update_state["busy"] = False
            return jerr(str(e))
        if on_quit:
            asyncio.get_running_loop().call_later(0.5, on_quit)
        return web.json_response({"ok": True, "version": res["version"]})

    async def api_play(request):
        body = await request.json()
        try:
            return web.json_response(await blocking(backend.play, body.get("app_name", "")))
        except BackendError as e:
            return jerr(str(e))

    async def api_pickfolder(request):
        body = await request.json()
        try:
            path = await blocking(native_folder_dialog, body.get("start", ""), body.get("title", "Choose a folder"))
        except BackendError as e:
            return jerr(str(e), 501)
        return web.json_response({"path": path})

    async def api_mkdir(request):
        body = await request.json()
        parent, name = body.get("parent", ""), safe_dirname(body.get("name", ""))
        if not os.path.isdir(parent):
            return jerr("parent folder doesn't exist")
        target = os.path.join(parent, name)
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            return jerr(f"couldn't create the folder: {e}")
        return web.json_response({"path": target})

    async def api_settings(request):
        body = await request.json()
        lib = (body.get("library_dir") or "").strip()
        if lib:
            if not os.path.isabs(lib):
                return jerr("library folder must be a full path")
            settings["library_dir"] = os.path.normpath(lib)
            backend.library_dir = settings["library_dir"]
        save_settings(settings_path, settings)
        return web.json_response(settings)

    async def icon(request):
        name = "epicfast.ico" if request.path.endswith(".ico") else "icon.png"
        return web.FileResponse(os.path.join(STATIC, name), headers={"Cache-Control": "max-age=86400"})

    async def api_steam_games(request):
        return web.json_response(await blocking(steam.library))

    async def api_steam_key(request):
        body = await request.json()
        try:
            picked = await blocking(steam.viewed)
            key = str(body.get("key") or "").strip()
            if picked and key:
                await blocking(steam.add_account, picked, "", key)
            else:
                await blocking(steam.set_api_key, key)
        except (ValueError, OSError) as e:
            return jerr(str(e))
        return web.json_response({"ok": True})

    async def api_steam_account(request):
        body = await request.json()
        action, steamid = body.get("action"), str(body.get("id") or "")
        try:
            if action == "add":
                await blocking(steam.add_account, str(body.get("profile") or ""), str(body.get("login") or ""),
                               str(body.get("key") or ""))
            elif action == "remove":
                await blocking(steam.remove_account, steamid)
            elif action == "view":
                await blocking(steam.set_view, steamid)
            else:
                return jerr("unknown action")
        except (ValueError, OSError) as e:
            return jerr(str(e))
        return web.json_response({"ok": True})

    async def api_steam_qr(request):
        action = (await request.json()).get("action")
        try:
            if action == "start":
                return web.json_response(await blocking(steamqr.begin))
            if action == "poll":
                result = await blocking(steamqr.poll)
                if result["state"] == "done":
                    await blocking(steam.add_signed_in, result["id"], result["login"])
                return web.json_response(result)
            if action == "cancel":
                await blocking(steamqr.cancel)
                return web.json_response({"ok": True})
            return jerr("unknown action")
        except ImportError:
            return jerr("the QR code package is missing from this build")
        except OSError as e:
            return jerr(str(e))

    async def api_steam_play(request):
        body = await request.json()
        try:
            await blocking(steam.install if body.get("install") else steam.play, int(body.get("appid")))
        except (TypeError, ValueError):
            return jerr("bad game id")
        except OSError as e:
            return jerr(f"couldn't start Steam: {e}")
        return web.json_response({"ok": True})

    async def api_steam_dl(request):
        return web.json_response({"jobs": await blocking(steamdl.status),
                                  "libraries": await blocking(steamdl.libraries)})

    async def api_steam_download(request):
        body = await request.json()
        try:
            path = await blocking(steamdl.start, int(body.get("appid")), str(body.get("library") or ""),
                                  str(body.get("account") or ""))
        except (TypeError, ValueError):
            return jerr("bad game id")
        except OSError as e:
            return jerr(str(e))
        return web.json_response({"path": path})

    async def api_steam_finish(request):
        body = await request.json()
        try:
            await blocking(steamdl.finish, int(body.get("appid")))
        except (TypeError, ValueError):
            return jerr("bad game id")
        except OSError as e:
            return jerr(str(e))
        return web.json_response({"ok": True})

    app.router.add_get("/api/steam/dl", api_steam_dl)
    app.router.add_post("/api/steam/download", api_steam_download)
    app.router.add_post("/api/steam/finish", api_steam_finish)
    app.router.add_get("/api/steam/games", api_steam_games)
    app.router.add_post("/api/steam/play", api_steam_play)
    app.router.add_post("/api/steam/key", api_steam_key)
    app.router.add_post("/api/steam/account", api_steam_account)
    app.router.add_post("/api/steam/qr", api_steam_qr)
    app.router.add_get("/", index)
    app.router.add_get("/favicon.ico", icon)
    app.router.add_get("/icon.png", icon)
    app.router.add_get("/api/session", api_session)
    app.router.add_get("/api/library", api_library)
    app.router.add_post("/api/epic/add", api_epic_add)
    app.router.add_post("/api/epic/restart", api_epic_restart)
    app.router.add_get("/api/installs/found", api_found)
    app.router.add_get("/api/game/{app}", api_game)
    app.router.add_post("/api/estimate", api_estimate)
    app.router.add_post("/api/install", api_install)
    app.router.add_get("/api/jobs", api_jobs)
    app.router.add_post("/api/login", api_login)
    app.router.add_post("/api/login/auto", api_login_auto)
    app.router.add_post("/api/login/cancel", api_login_cancel)
    app.router.add_post("/api/logout", api_logout)
    app.router.add_get("/api/accounts", api_accounts)
    app.router.add_post("/api/accounts/switch", api_account_switch)
    app.router.add_post("/api/accounts/remove", api_account_remove)
    app.router.add_post("/api/accounts/add", api_account_add)
    app.router.add_post("/api/accounts/add/auto", api_account_add_auto)
    app.router.add_post("/api/quit", api_quit)
    app.router.add_post("/api/jobs/{id}/open", api_open)
    app.router.add_post("/api/jobs/{id}/{action}", api_job_action)
    app.router.add_get("/api/events", api_events)
    app.router.add_get("/api/fs", api_fs)
    app.router.add_post("/api/mkdir", api_mkdir)
    app.router.add_post("/api/pickfolder", api_pickfolder)
    app.router.add_post("/api/play", api_play)
    app.router.add_get("/api/update", api_update)
    app.router.add_post("/api/update/apply", api_update_apply)
    app.router.add_post("/api/settings", api_settings)

    async def watch_window():
        gone = 0.0
        while True:
            await asyncio.sleep(1)
            if hub.ever_connected and not hub.subscribers:
                gone += 1
                if gone >= auto_quit and on_quit:
                    on_quit()
                    return
            else:
                gone = 0.0

    async def on_start(app_):
        hub.start()
        if auto_quit:
            app_[WATCHER_KEY] = asyncio.get_running_loop().create_task(watch_window())

    async def on_stop(app_):
        w = app_.get(WATCHER_KEY)
        if w:
            w.cancel()
        await hub.close()

    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    return app


def native_folder_dialog(start: str, title: str) -> str:
    """The operating system's own folder picker (File Explorer's on Windows). "" = cancelled."""
    result: Dict[str, object] = {}

    def run():
        try:
            import tkinter
            from tkinter import filedialog
            root = tkinter.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            try:
                initial = start if start and os.path.isdir(start) else os.path.expanduser("~")
                result["path"] = filedialog.askdirectory(parent=root, initialdir=initial, title=title,
                                                         mustexist=False) or ""
            finally:
                root.destroy()
        except Exception as e:                                   # noqa: BLE001 - no tkinter / no display
            result["error"] = str(e)

    t = threading.Thread(target=run, name="folder-dialog")
    t.start()
    t.join()
    if "error" in result:
        raise BackendError("the system folder picker isn't available: " + str(result["error"]))
    path = str(result.get("path") or "")
    return os.path.normpath(path) if path else ""


class ServerThread(threading.Thread):
    """Runs the aiohttp app on its own event loop so the main thread can own the window."""

    def __init__(self, backend: Backend, token: str, port: int, settings: dict,
                 settings_path: Optional[str], auto_quit: float):
        super().__init__(daemon=True, name="epicfast-gui")
        self.backend, self.token, self.settings, self.settings_path = backend, token, settings, settings_path
        self.auto_quit = auto_quit
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", port))
        self.port = self.sock.getsockname()[1]
        self.ready = threading.Event()
        self.quit_event = threading.Event()          # set when the user quits / closes the window
        self.error: Optional[BaseException] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_evt: Optional[asyncio.Event] = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.token}"

    def request_quit(self):
        self.quit_event.set()

    def stop(self):
        if self._loop and self._stop_evt:
            self._loop.call_soon_threadsafe(self._stop_evt.set)

    def run(self):
        try:
            asyncio.run(self._main())
        except BaseException as e:                   # noqa: BLE001
            self.error = e
            self.ready.set()

    async def _main(self):
        self._loop, self._stop_evt = asyncio.get_running_loop(), asyncio.Event()
        hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        app = create_app(self.backend, self.token, hosts, self.settings_path, on_quit=self.request_quit,
                         auto_quit=self.auto_quit, settings=self.settings)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.SockSite(runner, self.sock).start()
        self.ready.set()
        await self._stop_evt.wait()
        await runner.cleanup()


def serve(backend: Backend, port: int = 0, mode: str = "app", settings_path: Optional[str] = None,
          settings: Optional[dict] = None):
    """mode: "app" (own window), "browser" (normal tab) or "print" (just show the link)."""
    import webbrowser

    settings = settings if settings is not None else load_settings(settings_path)
    thread = ServerThread(backend, pysecrets.token_urlsafe(24), port, settings, settings_path,
                          auto_quit=15 if mode == "app" else 0)
    thread.start()
    thread.ready.wait(15)
    if thread.error:
        raise thread.error
    print(f"epicfast is running. Link (valid for this run only): {thread.url}")
    try:
        if mode == "app":
            from .appwindow import run_window
            profile = os.path.join(os.path.expanduser("~"), ".epicfast", "window")
            if not run_window(thread.url, profile, thread.quit_event):
                print("no Edge/Chrome found for an app window; opening your browser instead")
                webbrowser.open(thread.url)
                while not thread.quit_event.wait(0.5):
                    pass
        else:
            if mode == "browser":
                webbrowser.open(thread.url)
            print("press Ctrl+C here to stop")
            while not thread.quit_event.wait(0.5):
                pass
    except KeyboardInterrupt:
        pass
    finally:
        thread.stop()
        thread.join(8)
