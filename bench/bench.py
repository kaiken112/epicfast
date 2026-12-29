"""Benchmark: epicfast vs Legendary's real downloader, on simulated CDNs.

    python bench/bench.py [--mb 200] [--scenario A,B,C]

Mock CDNs run in their own processes. Rates are scaled down so a run takes tens of
seconds; the *ratios* (per-connection cap vs pipe size vs worker count) are what
matter, and they mirror a high-bandwidth line with slow single streams.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

from tests.dataset import build_dataset, load_plan  # noqa: E402

MB = 1e6
# name -> (description, [cdn definitions: per_conn B/s, aggregate B/s, latency s, fail_rate])
SCENARIOS = {
    "A": ("one CDN: 0.5 MB/s per stream, 15 MB/s pipe (needs ~30 streams)",
          [(0.5 * MB, 15 * MB, 0.05, 0.0)]),
    "B": ("three uneven CDNs, Legendary only uses the first",
          [(0.6 * MB, 8 * MB, 0.05, 0.0), (0.8 * MB, 10 * MB, 0.08, 0.0), (0.3 * MB, 14 * MB, 0.03, 0.0)]),
    "C": ("first CDN flaky (8% 503s) + throttled; two healthy alternatives",
          [(0.5 * MB, 6 * MB, 0.05, 0.08), (0.7 * MB, 9 * MB, 0.05, 0.0), (0.7 * MB, 9 * MB, 0.05, 0.0)]),
}
PY = sys.executable


def verify(plan, out):
    for f in plan.files:
        h = hashlib.sha1()
        with open(os.path.join(out, f.name), "rb") as fh:
            for blk in iter(lambda: fh.read(1 << 20), b""):
                h.update(blk)
        if h.digest() != f.sha1:
            return False
    return True


def run_scenario(key, root, plan, workers, base_port):
    desc, cdns = SCENARIOS[key]
    procs, urls = [], []
    for i, (pc, agg, lat, fr) in enumerate(cdns):
        port = base_port + i
        procs.append(subprocess.Popen(
            [PY, os.path.join(ROOT, "tests", "mockcdn.py"), root, "--port", str(port),
             "--per-conn", str(pc), "--aggregate", str(agg), "--latency", str(lat),
             "--fail-rate", str(fr)], stdout=subprocess.DEVNULL))
        urls.append(f"http://127.0.0.1:{port}/cdn")
    time.sleep(1.5)
    results = {}
    try:
        out = os.path.join(HERE, "out_lgd")
        r = subprocess.run([PY, os.path.join(HERE, "run_legendary.py"), root, urls[0], out, str(workers)],
                           capture_output=True, text=True, timeout=900)
        line = [l for l in r.stdout.splitlines() if l.startswith("{")]
        results["legendary"] = json.loads(line[-1]) if line else {"error": r.stderr[-500:]}
        results["legendary"]["ok"] = verify(plan, out) if line else False

        out = os.path.join(HERE, "out_epicfast")
        r = subprocess.run([PY, os.path.join(HERE, "run_engine.py"), root, out, ",".join(urls)],
                           capture_output=True, text=True, timeout=900)
        line = [l for l in r.stdout.splitlines() if l.startswith("{")]
        results["epicfast"] = json.loads(line[-1]) if line else {"error": r.stderr[-800:]}
        results["epicfast"]["ok"] = verify(plan, out) if line else False
    finally:
        for p in procs:
            p.kill()
    return desc, results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mb", type=int, default=200)
    ap.add_argument("--scenario", default="A,B,C")
    ap.add_argument("--workers", type=int, default=16, help="Legendary worker count (its max is 16)")
    a = ap.parse_args()

    root = os.path.join(HERE, f"data_{a.mb}mb")
    if not os.path.exists(os.path.join(root, "plan.json")):
        print(f"building {a.mb} MB dataset (real Epic chunk format)...", flush=True)
        build_dataset(root, a.mb * 1024 * 1024, n_files=300, seed=11)
    plan = load_plan(os.path.join(root, "plan.json"))
    total = plan.total_bytes / MB
    print(f"dataset: {len(plan.files)} files, {len(plan.chunks)} chunks, {total:.0f} MB installed\n")

    rows = []
    for n, key in enumerate(a.scenario.split(",")):
        print(f"--- scenario {key}: {SCENARIOS[key][0]}", flush=True)
        desc, res = run_scenario(key, root, plan, a.workers, 9100 + n * 10)
        for tool in ("legendary", "epicfast"):
            r = res[tool]
            if "elapsed" in r:
                mbps = total / r["elapsed"]
                print(f"  {tool:10s} {r['elapsed']:6.1f}s  {mbps:6.1f} MB/s  verified={r['ok']}  "
                      + (f"peak_inflight={r.get('peak_inflight')} sources={r.get('sources')} "
                         f"hedges={r.get('hedges')}/{r.get('hedge_wins')} retries={r.get('retries')}"
                         if tool == "epicfast" else ""), flush=True)
            else:
                print(f"  {tool:10s} FAILED: {r}", flush=True)
        if "elapsed" in res["legendary"] and "elapsed" in res["epicfast"]:
            rows.append((key, res["legendary"]["elapsed"], res["epicfast"]["elapsed"]))
        print()
    print("summary (speed-up of epicfast over Legendary's real downloader):")
    for key, l, e in rows:
        print(f"  scenario {key}: {l:.1f}s -> {e:.1f}s   x{l / e:.2f}")


if __name__ == "__main__":
    main()
