"""Run the GUI against a fake Epic library and throttled mock CDNs (no login, no real downloads).

    python tools/demo_gui.py [--mb 300] [--port 8765]

Used for developing/screenshotting the interface offline.
"""
import argparse
import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp import web  # noqa: E402

from epicfast.gui.backend import Backend, BackendError, Prepared  # noqa: E402
from epicfast.gui.server import create_app  # noqa: E402
from tests.dataset import build_dataset  # noqa: E402
from tests.mockcdn import CDNOptions, MockCDN  # noqa: E402

TITLES = ["Rocket League", "Fortnite", "Fall Guys", "Alan Wake 2", "Control", "Hades", "Celeste",
          "Cassette Beasts", "Bloons TD 6", "Chivalry 2", "Aven Colony", "Botany Manor", "Beyond Blue",
          "Caravan SandWitch", "Breathedge", "Among the Sleep", "Against All Odds", "Alone With You"]


class DemoBackend(Backend):
    def __init__(self, plan, urls):
        self.plan, self.urls = plan, urls
        self.games = [{"app_name": t.replace(" ", "")[:12], "title": t, "image": None,
                       "installed": i in (0, 6), "install_path": f"D:\\Games\\{t}" if i in (0, 6) else None,
                       "version": "1.0", "latest": "1.1" if i == 0 else "1.0", "update": i == 0, "install_tags": None, "external": False} for i, t in enumerate(TITLES)]

    logged_in = True

    def session(self):
        out = {"heroic_available": True, "source": "own"}
        if self.logged_in:
            return {**out, "logged_in": True, "account": "CryoByte112"}
        return {**out, "logged_in": False, "error": "Not signed in"}

    def login_code(self, raw):
        if raw.strip() != "good":
            raise BackendError("Epic didn't accept that code.")
        self.logged_in = True
        return self.session()

    def login_heroic(self):
        self.logged_in = True
        return self.session()

    def logout(self):
        self.logged_in = False

    def library(self, refresh=False):
        return self.games

    def play(self, app_name):
        self._game(app_name)
        return {"ok": True, "pid": 1}

    def _game(self, app):
        g = next((g for g in self.games if g["app_name"] == app), None)
        if not g:
            raise BackendError("not in your library")
        return g

    def describe(self, app_name):
        g = self._game(app_name)
        T = self.plan.total_bytes
        base = {"app_name": app_name, "title": g["title"], "image": None, "version": "++Fortnite+Release-40.10",
                "total_bytes": T * 160, "total_download_bytes": T * 142, "cdns": ["fastly", "akamai", "cloudfront"],
                "base_bytes": T * 3, "default_path": f"D:\\Games\\{g['title']}"}
        if g["title"] == "Fortnite":
            base.update(has_tags=True, components=[
                {"key": "core", "title": "Fortnite Core, Battle Royale, and Save the World", "bytes": T * 52, "tags": []},
                {"key": "epic_assets", "title": "Epic Quality Assets (Streamed by default)", "bytes": T * 32, "tags": []}],
                tags=[{"tag": "FortniteBROnDemand", "files": 77, "bytes": T * 79},
                      {"tag": "FortniteBR", "files": 8, "bytes": T * 14}, {"tag": "GFP_JunoRoot", "files": 7, "bytes": T * 9}])
        else:
            base.update(has_tags=False, components=[], tags=[], total_bytes=T, total_download_bytes=T * 0.7,
                        base_bytes=T)
        return base

    def prepare(self, app_name, selection, path, no_delta=False, register=False, prefer=None):
        g = self._game(app_name)
        return Prepared(app_name=app_name, title=g["title"], path=path, plan=self.plan, urls=self.urls,
                        secrets=None, install_bytes=self.plan.total_bytes,
                        download_bytes=int(self.plan.total_bytes * 0.7), finish=lambda: ["registered"])


async def main(mb, port, logged_out=False):
    root = tempfile.mkdtemp(prefix="efdemo")
    plan = build_dataset(root, total_bytes=mb * 1024 * 1024, n_files=40, seed=5)
    cdns = [await MockCDN(root, CDNOptions(aggregate=a * 1e6, latency=0.03)).start() for a in (6, 4, 2)]
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    be = DemoBackend(plan, [c.base_url for c in cdns])
    be.logged_in = not logged_out
    app = create_app(be, "demo", hosts,
                     settings_path=os.path.join(root, "gui.json"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    print(f"demo at http://127.0.0.1:{port}/?token=demo  (data in {root})", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mb", type=int, default=300)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--logged-out", action="store_true")
    a = ap.parse_args()
    asyncio.run(main(a.mb, a.port, a.logged_out))
