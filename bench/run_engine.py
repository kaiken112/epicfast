"""epicfast engine against the same mock CDN(s)."""
import asyncio
import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from epicfast import DownloadEngine, EngineConfig  # noqa: E402
from tests.dataset import load_plan  # noqa: E402


async def main():
    root, out = sys.argv[1], sys.argv[2]
    urls = sys.argv[3].split(",")
    extra = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {}
    shutil.rmtree(out, ignore_errors=True)
    plan = load_plan(os.path.join(root, "plan.json"))
    peak = {"c": 0}

    def progress(st):
        peak["c"] = max(peak["c"], st.concurrency)

    cfg = EngineConfig(base_urls=urls, install_dir=out, progress=progress,
                       progress_interval=0.25, **extra)
    t0 = time.time()
    eng = DownloadEngine(plan, cfg)
    st = await eng.run()
    elapsed = time.time() - t0
    print(json.dumps({
        "tool": "epicfast", "elapsed": elapsed, "peak_inflight": peak["c"],
        "final_limit": round(eng.limiter.limit, 1), "hedges": st.hedges,
        "hedge_wins": st.hedge_wins, "retries": st.retries,
        "sources": [{"name": s["name"], "MB": round(s["bytes"] / 1e6, 1)} for s in st.sources],
    }))


if __name__ == "__main__":
    asyncio.run(main())
