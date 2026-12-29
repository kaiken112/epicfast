"""Baseline: Legendary's real DLManager (the engine Heroic/Legendary use), against a mock CDN.

Faithful to how Legendary behaves: one base url (the first CDN), N worker
processes each fetching one chunk at a time, and a single sequential file writer.
"""
import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests.dataset import load_plan  # noqa: E402


def manifest_from_plan(plan):
    from legendary.models.manifest import CDL, FML, ChunkInfo, ChunkPart, FileManifest, Manifest

    def tup(g):
        return ((g >> 96) & 0xFFFFFFFF, (g >> 64) & 0xFFFFFFFF, (g >> 32) & 0xFFFFFFFF, g & 0xFFFFFFFF)

    m = Manifest()
    m.chunk_data_list, m.file_manifest_list = CDL(), FML()
    for g, c in plan.chunks.items():
        ci = ChunkInfo()
        ci.guid = tup(g)
        name = c.path.rsplit("/", 1)[1]
        ci.hash = int(name.split("_")[0], 16)
        _ = ci.guid_num                      # getter quirk: must be read before group_num sticks
        ci.group_num = int(c.path.split("/")[-2])
        ci.window_size = 1024 * 1024
        ci.file_size = 1024 * 1024
        ci.sha_hash = b"\0" * 20
        assert ci.path == c.path, (ci.path, c.path)          # same URL layout as the mock CDN
        m.chunk_data_list.elements.append(ci)
    for f in plan.files:
        fm = FileManifest()
        fm.filename, fm.hash, fm.file_size = f.name, f.sha1, f.size
        fm.chunk_parts = [ChunkPart(tup(p.guid), p.chunk_offset, p.size, p.file_offset) for p in f.parts]
        m.file_manifest_list.elements.append(fm)
    return m


def main():
    root, base_url, out, workers = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    plan = load_plan(os.path.join(root, "plan.json"))
    m = manifest_from_plan(plan)

    from legendary.downloader.mp.manager import DLManager
    dlm = DLManager(out, base_url, {}, max_workers=workers, dl_timeout=30,
                    max_shared_memory=int(os.environ.get("LGD_SHM", 192 * 1024 * 1024)))
    dlm.run_analysis(m, None, patch=False, resume=False)
    t0 = time.time()
    dlm.start()
    dlm.join()
    elapsed = time.time() - t0
    print(json.dumps({"tool": "legendary", "elapsed": elapsed, "exitcode": dlm.exitcode}))


if __name__ == "__main__":
    main()
