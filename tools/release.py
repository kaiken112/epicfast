"""Cut a release: bump the version, build the installer, write latest.json, optionally publish to GitHub.

    python tools/release.py 0.2.0 [--notes "what changed"] [--publish]

Run from the project folder on Windows with the venv active. Needs build_exe.bat to work, and for --publish the
GitHub CLI (`gh`, logged in) and REPO set in epicfast/version.py (a public repository that only holds releases).
People running the installed app see the new version on their next start and update with one click.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def sub(path, pattern, repl):
    p = os.path.join(ROOT, path)
    s = open(p, encoding="utf-8").read()
    new, n = re.subn(pattern, repl, s, count=1, flags=re.M)
    if not n:
        sys.exit(f"couldn't update the version in {path}")
    open(p, "w", encoding="utf-8").write(new)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("version")
    ap.add_argument("--notes", default="")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--skip-build", action="store_true", help="reuse the existing dist\\epicfast-setup.exe")
    a = ap.parse_args()
    if not re.fullmatch(r"\d+\.\d+\.\d+", a.version):
        sys.exit("version must look like 1.2.3")

    sub("epicfast/version.py", r'^__version__ = ".*"$', f'__version__ = "{a.version}"')
    sub("pyproject.toml", r'^version = ".*"$', f'version = "{a.version}"')
    sub("installer.iss", r"^AppVersion=.*$", f"AppVersion={a.version}")

    if not a.skip_build:
        if subprocess.call(["cmd", "/c", "build_exe.bat"], cwd=ROOT) != 0:
            sys.exit("build failed")
    setup = os.path.join(ROOT, "dist", "epicfast-setup.exe")
    if not os.path.isfile(setup):
        sys.exit("dist\\epicfast-setup.exe wasn't built (is Inno Setup installed?)")

    sys.path.insert(0, ROOT)
    from epicfast.version import REPO
    sha = hashlib.sha256(open(setup, "rb").read()).hexdigest()
    tag = f"v{a.version}"
    base = f"https://github.com/{REPO}/releases" if REPO else ""
    info = {"version": a.version, "sha256": sha, "notes": a.notes,
            "url": f"{base}/download/{tag}/epicfast-setup.exe" if base else "", "page": f"{base}/latest" if base else ""}
    latest = os.path.join(ROOT, "dist", "latest.json")
    json.dump(info, open(latest, "w", encoding="utf-8"), indent=2)
    print(f"wrote {latest}\nversion {a.version}  sha256 {sha}")

    if a.publish:
        if not REPO:
            sys.exit("set REPO in epicfast/version.py first (owner/name of the public releases repository)")
        r = subprocess.call(["gh", "release", "create", tag, setup, latest, "--repo", REPO, "--title", f"epicfast {a.version}",
                             "--notes", a.notes or f"epicfast {a.version}"])
        sys.exit(r)
    print("not published (add --publish to upload it to GitHub)")


if __name__ == "__main__":
    main()
