"""Command line front-end: Epic login + manifest via Legendary, download via epicfast.

    epicfast list
    epicfast install Sugar --path "D:\\Games\\rocketleague" --dry-run
    epicfast install Sugar --path "D:\\Games\\rocketleague" --register

Login: run `legendary auth` once, or reuse Heroic's login with
    --config-dir "%APPDATA%\\heroic\\legendaryConfig\\legendary"
(that folder contains user.json).

Several Epic accounts:
    epicfast accounts                 list the saved accounts
    epicfast accounts add             sign in with another account (keeps the others)
    epicfast accounts remove NAME
    epicfast list --account NAME      use a saved account (its name or id) for any command

Unreal Engine:
    epicfast list --unreal
    epicfast install UE_5.6 --path "D:\\Epic\\UE_5.6" --list-tags     (then pick tags, like any game)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import List, Optional

from .engine import DownloadEngine, EngineConfig, Stats
from .install import add_present_files, finish_install, plan_with_delta
from .plan import Plan, plan_from_manifest, tag_summary


def _fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1000.0
    return f"{n:.1f} TB"


def _fmt_eta(seconds: float) -> str:
    if seconds != seconds or seconds > 86400 * 7:
        return "--:--"
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def format_progress(st: Stats, width: int = 110) -> str:
    pct = (st.written_bytes / st.total_bytes * 100) if st.total_bytes else 100.0
    remaining = max(st.total_bytes - st.written_bytes, 0)
    eta = remaining / st.speed if st.speed > 0 else float("nan")
    cdn = " ".join(f"{s['name'].split('.')[0][:14]}:{_fmt_size(s['bytes'])}" for s in st.sources)
    line = (f"{pct:5.1f}%  {_fmt_size(st.written_bytes)}/{_fmt_size(st.total_bytes)}  "
            f"{_fmt_size(st.speed)}/s  eta {_fmt_eta(eta)}  conn {st.concurrency}  "
            f"files {st.files_done}/{st.files_total}  [{cdn}]")
    return line[:width].ljust(width)


def cdn_manifest(core, game, platform):
    """(manifest_bytes, base_urls, secrets); works with old (2-tuple) and new (4-tuple) Legendary."""
    r = core.get_cdn_manifest(game, platform)
    return r[0], r[1], (r[3] if len(r) > 3 else None)


def decrypt_manifest(manifest, secrets):
    if hasattr(manifest, "decrypt"):               # only newer Legendary versions have this
        manifest.decrypt(secrets)


def load_epic_plan(app_name: str, platform: str, config_dir: Optional[str]):
    """Log in with Legendary and return (core, game, manifest_bytes, manifest, base_urls, secrets)."""
    if config_dir:
        os.environ["LEGENDARY_CONFIG_PATH"] = os.path.expandvars(config_dir)
    try:
        from legendary.core import LegendaryCore
    except ImportError:
        sys.exit("legendary-gl is required for Epic login:  pip install legendary-gl")
    core = LegendaryCore()
    if not core.login():
        sys.exit("Not logged in to Epic. Run `legendary auth` once, or point --config-dir at "
                 "Heroic's legendaryConfig\\legendary folder to reuse its login.")
    from .unreal import find_app
    game = find_app(core, app_name, platform)
    if not game:
        sys.exit(f"'{app_name}' not found in your library (use `epicfast list` to see app names, "
                 f"or `epicfast list --unreal` for Unreal Engine versions).")
    manifest_bytes, base_urls, secrets = cdn_manifest(core, game, platform)
    manifest = core.load_manifest(manifest_bytes)
    decrypt_manifest(manifest, secrets)
    return core, game, manifest_bytes, manifest, base_urls, secrets


def format_tags(summary) -> str:
    base_files, base_bytes = summary.get("", (0, 0))
    lines = [f"  base game (no tag): {base_files} files, {_fmt_size(base_bytes)}"]
    for tag, (n, b) in sorted(((t, v) for t, v in summary.items() if t), key=lambda kv: -kv[1][1]):
        lines.append(f"  {tag}: {n} files, {_fmt_size(b)}")
    return "\n".join(lines)


def sdl_components(core, app_name: str, platform: str = "Windows") -> dict:
    """Legendary's 'selective download' components for games that have them (Fortnite):
    {key: (title, [tags])}. '__required' is shown as 'core'. Empty dict if the game has none."""
    try:
        from legendary.utils.selective_dl import get_sdl_appname
        sdl_name = get_sdl_appname(app_name)
        data = core.get_sdl_data(sdl_name, platform=platform) if sdl_name else None
    except Exception:                                  # noqa: BLE001 - optional nicety, never fatal
        return {}
    out = {}
    for key, v in (data or {}).items():
        if isinstance(v, dict) and v.get("tags") is not None:
            out["core" if key == "__required" else key] = (v.get("name", key), list(v["tags"]))
    return out


def format_components(components: dict, summary: dict) -> str:
    if not components:
        return ""
    lines = ["", "components (use --components core,epic_assets ...):"]
    for key, (title, tags) in components.items():
        b = sum(summary.get(t, (0, 0))[1] for t in tags if t) + summary.get("", (0, 0))[1]
        lines.append(f"  {key}: {title}  (about {_fmt_size(b)} with the base game)")
    return "\n".join(lines)


def resolve_tags(summary, tags_arg: Optional[str], base_only: bool, all_tags: bool,
                 components_arg: Optional[str] = None, components: Optional[dict] = None):
    """Decide which optional install tags to download. Returns None (= everything) or a list.

    Games like Fortnite split optional content behind install tags; downloading all of it can be
    huge, so when tags exist we make the user choose instead of silently taking everything.
    """
    tagged = {t for t in summary if t}
    if not tagged or all_tags:
        return None
    if base_only:
        return []
    if components_arg is not None:
        keys = [k.strip() for k in components_arg.split(",") if k.strip()]
        components = components or {}
        unknown = [k for k in keys if k not in components]
        if unknown:
            sys.exit(f"unknown component(s): {', '.join(unknown)}\n"
                     f"available: {', '.join(components) or '(this game has none)'}")
        picked = []
        for k in keys:
            picked += [t for t in components[k][1] if t and t not in picked]
        return picked
    if tags_arg is not None:
        wanted = [t.strip() for t in tags_arg.split(",") if t.strip()]
        unknown = [t for t in wanted if t not in tagged]
        if unknown:
            sys.exit(f"unknown tag(s): {', '.join(unknown)}\navailable:\n{format_tags(summary)}")
        return wanted
    sys.exit("This game has optional install tags; choose what to download:\n"
             + format_tags(summary)
             + format_components(components or {}, summary)
             + "\n\nuse --components core (the game's normal install), --base-only, "
               "--tags a,b  (base + those tags), or --all-tags")


def find_old_manifest(path: str, app_name: str, core=None, platform: str = "Windows") -> Optional[bytes]:
    """Manifest of the build currently installed in `path` (for delta updates), if we can find it.

    Looks for the Epic launcher / epicfast marker (.egstore/*.mancpn -> *.manifest), then falls back
    to Legendary's own record of an install at the same path.
    """
    d = os.path.join(path, ".egstore")
    if os.path.isdir(d):
        # newest first: after an epicfast update the folder holds both the launcher's <GUID> manifest (maybe an
        # older build) and our <APPNAME> one; alphabetical order would pick the GUID one and diff the wrong build
        def _mtime(n: str) -> float:
            try:
                return os.path.getmtime(os.path.join(d, n[:-len(".mancpn")] + ".manifest"))
            except OSError:
                return 0.0
        for name in sorted((n for n in os.listdir(d) if n.endswith(".mancpn")), key=_mtime, reverse=True):
            if not name.endswith(".mancpn"):
                continue
            try:
                with open(os.path.join(d, name)) as fh:
                    meta = json.load(fh)
                if meta.get("AppName") != app_name:
                    continue
                mf = os.path.join(d, name[:-len(".mancpn")] + ".manifest")
                if os.path.isfile(mf):
                    with open(mf, "rb") as fh:
                        return fh.read()
            except (OSError, ValueError):
                continue
    if core is not None:
        try:
            ig = core.get_installed_game(app_name, skip_sync=True)
            if ig and os.path.normcase(os.path.abspath(ig.install_path)) == \
                    os.path.normcase(os.path.abspath(path)):
                return core.lgd.load_manifest(app_name, ig.version, ig.platform)
        except Exception:
            pass
    return None


def order_cdns(base_urls: List[str], prefer: Optional[str], exclude: Optional[str]) -> List[str]:
    urls = list(dict.fromkeys(base_urls))
    if exclude:
        kept = [u for u in urls if exclude.lower() not in u.lower()]
        urls = kept or urls
    if prefer:
        urls.sort(key=lambda u: prefer.lower() not in u.lower())
    return urls


def looks_foreign(path: str, plan: Plan, sample: int = 300) -> bool:
    """True if `path` has files in it but nothing that looks like an install of this game."""
    if not os.path.isdir(path):
        return False
    entries = [e for e in os.listdir(path) if e not in (".epicfast",)]
    if not entries:
        return False
    if ".egstore" in entries:
        return False
    for f in plan.files[:sample]:
        if os.path.exists(os.path.join(path, f.name)):
            return False
    return True


def write_egstore(path: str, game, manifest_bytes: bytes, manifest) -> None:
    """Leave the same markers the Epic launcher does, so Legendary/Heroic can import the folder."""
    d = os.path.join(path, ".egstore")
    os.makedirs(d, exist_ok=True)
    guid = (getattr(game, "app_name", "") or "app").upper()
    with open(os.path.join(d, f"{guid}.manifest"), "wb") as f:
        f.write(manifest_bytes)
    # the Epic launcher's own marker (<install GUID>.manifest) for this game would still describe the old build:
    # bring it up to date too, or anything reading it (epicfast's update check, Legendary, Epic) sees an old version
    for name in os.listdir(d):
        if not name.endswith(".mancpn") or name[:-len(".mancpn")] == guid:
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                if json.load(fh).get("AppName") != game.app_name:
                    continue
            with open(os.path.join(d, name[:-len(".mancpn")] + ".manifest"), "wb") as fh:
                fh.write(manifest_bytes)
        except (OSError, ValueError):
            continue
    with open(os.path.join(d, f"{guid}.mancpn"), "w") as f:
        json.dump({"FormatVersion": 0, "AppName": game.app_name,
                   "CatalogItemId": game.catalog_item_id if hasattr(game, "catalog_item_id") else "",
                   "CatalogNamespace": game.namespace if hasattr(game, "namespace") else ""}, f)


async def run_download(plan: Plan, base_urls: List[str], path: str, secrets=None,
                       quiet: bool = False, **engine_kw) -> Stats:
    last = {"t": 0.0}

    def progress(st: Stats) -> None:
        now = time.monotonic()
        if quiet or now - last["t"] < 0.5:
            return
        last["t"] = now
        sys.stdout.write("\r" + format_progress(st))
        sys.stdout.flush()

    cfg = EngineConfig(base_urls=base_urls, install_dir=path, secrets=secrets,
                       progress=progress, **engine_kw)
    try:
        st = await DownloadEngine(plan, cfg).run()
    finally:
        if not quiet:
            sys.stdout.write("\n")
    return st


def cmd_list(args) -> None:
    if args.config_dir:
        os.environ["LEGENDARY_CONFIG_PATH"] = os.path.expandvars(args.config_dir)
    from legendary.core import LegendaryCore
    core = LegendaryCore()
    if not core.login():
        sys.exit("Not logged in. Run `legendary auth` first (or use --config-dir).")
    games, _ = core.get_game_and_dlc_list(update_assets=True)
    for g in sorted(games, key=lambda g: g.app_title.lower()):
        print(f"{g.app_name:36s} {g.app_title}")
    if getattr(args, "unreal", False):
        from .unreal import list_lines
        print("\nUnreal Engine:")
        for line in list_lines(core):
            print(line)


def cmd_install(args) -> None:
    core, game, mbytes, manifest, base_urls, secrets = load_epic_plan(
        args.app_name, args.platform, args.config_dir)
    summary = tag_summary(manifest)
    components = sdl_components(core, game.app_name, args.platform)
    if args.list_tags:
        print(format_tags(summary) + format_components(components, summary))
        return
    tags = resolve_tags(summary, args.tags, args.base_only, args.all_tags,
                        args.components, components)
    plan = plan_from_manifest(manifest, tags)
    if tags is not None:
        print("installing: base game" + "".join(f" + {t}" for t in tags))
    urls = order_cdns(base_urls, args.prefer, args.exclude)
    plan, extra = add_present_files(manifest, plan, args.path)
    if extra:
        print(f"also updating {extra} installed files outside the chosen tags (so no old-build files are left)")

    plan, delta, note = plan_with_delta(core, game, manifest, secrets, plan, args.path,
                                        args.platform, args.no_delta, not args.no_chunk_reuse)
    if note:
        print(f"note: {note}")
    print(f"{game.app_title}: {len(plan.files)} files, {_fmt_size(plan.total_bytes)}, "
          f"{len(plan.chunks)} chunks")
    if delta:
        print(f"update: {_fmt_size(delta.kept_bytes)} already in place, "
              f"{_fmt_size(delta.write_bytes)} to download "
              f"({delta.files_changed} files changed, {delta.files_new} new, "
              f"{len(delta.obsolete)} obsolete)")
        r = delta.reuse
        if r and r.copied_bytes:
            from .install import download_bytes
            print(f"chunk reuse: {_fmt_size(r.copied_bytes)} copied from the old files instead of downloaded "
                  f"({r.chunks_saved} chunks); download is now about {_fmt_size(download_bytes(manifest, plan))}; "
                  f"needs up to {_fmt_size(r.staged_bytes)} extra free space while updating")
    print("CDNs: " + ", ".join(u.split('/')[2] for u in urls))
    if args.dry_run:
        return
    if looks_foreign(args.path, plan) and not args.yes:
        ans = input(f"'{args.path}' is not empty and doesn't look like an install of this game "
                    f"(could it be a settings/documents folder?). Download into it anyway? [y/N] ")
        if ans.strip().lower() not in ("y", "yes"):
            sys.exit("aborted - choose an empty folder or an existing install")

    kw = dict(max_concurrency=args.max_concurrency, verify=not args.no_verify,
              reuse_existing=not args.no_reuse, chunk_reuse=not args.no_chunk_reuse)
    if args.fixed:
        kw["fixed_concurrency"] = args.fixed
    t0 = time.time()
    st = asyncio.run(run_download(plan, urls, args.path, secrets, **kw))
    el = time.time() - t0
    if st.note:
        print(f"note: {st.note}")
    if st.copied_bytes:
        print(f"copied {_fmt_size(st.copied_bytes)} from the old files instead of downloading it")
    print(f"done in {_fmt_eta(el)}: {_fmt_size(st.wire_bytes)} downloaded "
          f"({_fmt_size(st.wire_bytes / el)}/s avg), {st.files_skipped} files already correct, "
          f"{st.retries} retries, {st.repairs} files re-downloaded after a bad hash, "
          f"{st.hedges} hedged ({st.hedge_wins} won)")

    for msg in finish_install(core, game, args.path, mbytes, manifest, delta,
                              args.keep_obsolete, args.register, args.platform, args.epic):
        print(msg)

    from .install import ensure_complete                        # verify after download: nothing may be missing

    def make_cfg(p):
        return EngineConfig(base_urls=urls, install_dir=args.path, secrets=secrets, **kw)
    msgs, still = asyncio.run(ensure_complete(manifest, args.path, plan, make_cfg))
    for msg in msgs:
        print(msg)
    if still:
        sys.exit(1)


def cmd_gui(args) -> None:
    from .gui.backend import EpicBackend
    from .gui.server import load_settings, save_settings, serve
    path = os.path.join(os.path.expanduser("~"), ".epicfast", "gui.json")
    settings = load_settings(path)
    backend = EpicBackend(args.config_dir or settings.get("config_dir"), args.platform)

    def remember(config_dir: str) -> None:                     # which login the GUI uses survives restarts
        settings["config_dir"] = config_dir
        save_settings(path, settings)

    backend.on_config = remember
    mode = "print" if args.no_browser else "browser" if args.browser else "app"
    serve(backend, port=args.port, mode=mode, settings_path=path, settings=settings)


def cmd_accounts(args) -> None:
    from .gui.backend import BackendError, EpicBackend
    b = EpicBackend()
    action = args.action or "list"
    try:
        if action == "add":
            code = args.code
            if not code:
                print("Sign in to Epic with the account you want to add (use a private window if your browser is "
                      "already signed in to another account):\n  https://legendary.gl/epiclogin\n"
                      "Then paste the code (or the whole page Epic shows) here.")
                code = input("code: ")
            b.add_account(code)
            print("account added")
        elif action == "remove":
            want = args.name.strip().lower()
            target = next((a for a in b.accounts() if want in (a["id"].lower(), a["name"].lower())), None)
            if not target:
                sys.exit(f"no saved account called '{args.name}' (see `epicfast accounts`)")
            b.remove_account(target["id"])
            print(f"removed {target['name']}")
    except BackendError as e:
        sys.exit(str(e))
    rows = b.accounts()
    if not rows:
        print("no accounts signed in yet: run `epicfast accounts add`")
    for a in rows:
        print(f"{a['id']:10s} {a['name']:30s} {'Heroic' if a['source'] == 'heroic' else 'epicfast'}")


def cmd_shortcut(args) -> None:
    from .gui.shortcut import create_shortcut
    print(f"created {create_shortcut(args.config_dir, where=args.where)}")


def cmd_check(args) -> None:
    """Library-wide compatibility scan: manifest -> plan -> (optionally) probe real chunks."""
    from .check import check_manifest, format_row
    if args.config_dir:
        os.environ["LEGENDARY_CONFIG_PATH"] = os.path.expandvars(args.config_dir)
    from legendary.core import LegendaryCore
    core = LegendaryCore()
    if not core.login():
        sys.exit("Not logged in. Run `legendary auth` first (or use --config-dir).")
    games, _ = core.get_game_and_dlc_list(update_assets=True, platform=args.platform)
    games = sorted((g for g in games if not g.is_dlc), key=lambda g: g.app_title.lower())
    if args.apps:
        wanted = {a.lower() for a in args.apps}
        games = [g for g in games if g.app_name.lower() in wanted or g.app_title.lower() in wanted]
        if not games:
            sys.exit("none of those apps are in your library (see `epicfast list`)")
    elif not args.all:
        games = games[:args.limit]
        print(f"checking the first {len(games)} games (use --all for the whole library)")

    report = []
    for g in games:
        rep: dict = {}
        if getattr(g, "third_party_store", None):
            rep["skipped"] = f"managed by {g.third_party_store}, not on Epic's CDN"
        else:
            try:
                mbytes, urls, secrets = cdn_manifest(core, g, args.platform)
                manifest = core.load_manifest(mbytes)
                decrypt_manifest(manifest, secrets)
                rep = asyncio.run(check_manifest(manifest, urls, secrets, args.probe, args.probe_count))
            except Exception as e:  # noqa: BLE001 - one bad game must not stop the scan
                rep = {"ok": False, "error": repr(e)}
        report.append({"app_name": g.app_name, "title": g.app_title, **rep})
        print(format_row(g.app_name, g.app_title, rep), flush=True)

    done = [r for r in report if not r.get("skipped")]
    good = [r for r in done if r["ok"]]
    print(f"\n{len(good)}/{len(done)} games passed ({len(report) - len(done)} skipped)")
    if args.report:
        with open(args.report, "w") as f:
            json.dump(report, f, indent=1, default=str)
        print(f"report written to {args.report} (game names/sizes/CDN results only; no login data)")


def _playtime(args) -> None:
    from .playtime import cmd_playtime
    cmd_playtime(args)


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(prog="epicfast", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config-dir", help="Legendary config folder (e.g. Heroic's legendaryConfig\\legendary)")
    common.add_argument("--account", help="use a saved Epic account, by name or id (see `epicfast accounts`)")

    ls = sub.add_parser("list", parents=[common], help="list games in your library")
    ls.add_argument("--unreal", action="store_true", help="also list Unreal Engine versions (install as UE_5.6)")

    c = sub.add_parser("check", parents=[common], help="test compatibility with your library (small downloads)")
    c.add_argument("apps", nargs="*", help="app names or titles to check (default: first --limit games)")
    c.add_argument("--platform", default="Windows")
    c.add_argument("--probe", action="store_true", help="also fetch + decode real chunks from every CDN")
    c.add_argument("--probe-count", type=int, default=2, help="chunks to fetch per CDN (default 2)")
    c.add_argument("--all", action="store_true", help="check every game in the library")
    c.add_argument("--limit", type=int, default=25)
    c.add_argument("--report", help="write a JSON report to this file")

    i = sub.add_parser("install", parents=[common], help="download and verify a game")
    i.add_argument("app_name", help="Epic app name, e.g. Sugar (Rocket League), or UE_5.6 / 5.6 for Unreal Engine")
    i.add_argument("--path", required=True, help="install folder (an existing correct install is reused)")
    i.add_argument("--platform", default="Windows")
    i.add_argument("--max-concurrency", type=int, default=128)
    i.add_argument("--fixed", type=int, help="use a fixed number of connections instead of adapting")
    i.add_argument("--prefer", help="put CDNs whose url contains this first (akamai/fastly/cloudfront)")
    i.add_argument("--exclude", help="skip CDNs whose url contains this")
    i.add_argument("--no-verify", action="store_true", help="skip per-file SHA-1 verification")
    i.add_argument("--no-reuse", action="store_true", help="do not reuse files already on disk")
    i.add_argument("--register", action="store_true", help="register the install with Legendary/Heroic")
    i.add_argument("--epic", action="store_true", help="also add the install to the Epic Games Launcher (Windows)")
    i.add_argument("--list-tags", action="store_true", help="show optional install tags and sizes, then exit")
    i.add_argument("--base-only", action="store_true", help="skip all optional tagged content")
    i.add_argument("--components", help="named components for games that define them (Fortnite): "
                   "e.g. core  or  core,epic_assets  (see --list-tags)")
    i.add_argument("--tags", help="comma-separated optional tags to include (plus the base game)")
    i.add_argument("--all-tags", action="store_true", help="include every optional tag")
    i.add_argument("--no-delta", action="store_true", help="don't use the installed manifest to skip unchanged data")
    i.add_argument("--no-chunk-reuse", action="store_true",
                   help="don't copy moved data from the old files (in-place update, needs no extra space)")
    i.add_argument("--keep-obsolete", action="store_true", help="don't delete files the new build no longer has")
    i.add_argument("--yes", action="store_true", help="don't ask before using a non-empty folder")
    i.add_argument("--dry-run", action="store_true", help="log in and show the plan, download nothing")

    g = sub.add_parser("gui", parents=[common], help="open the graphical interface in your browser")
    g.add_argument("--platform", default="Windows")
    g.add_argument("--port", type=int, default=0, help="local port (default: any free port)")
    g.add_argument("--browser", action="store_true", help="use a normal browser tab instead of an app window")
    g.add_argument("--no-browser", action="store_true", help="just print the link")

    ac = sub.add_parser("accounts", help="list, add or remove saved Epic accounts")
    asub = ac.add_subparsers(dest="action")
    asub.add_parser("list", help="show the saved accounts (default)")
    ad = asub.add_parser("add", help="sign in with another Epic account, keeping the others")
    ad.add_argument("--code", help="the authorization code (otherwise you are asked for it)")
    rm = asub.add_parser("remove", help="sign out of a saved account")
    rm.add_argument("name", help="the account's name or id")

    pt = sub.add_parser("playtime", parents=[common], help="show your playtime from Epic (default: Rocket League)")
    pt.add_argument("--all", action="store_true", help="list playtime for every game")
    pt.add_argument("--app", help="Epic app name to show instead of Rocket League (Sugar)")

    sc = sub.add_parser("shortcut", parents=[common], help="put an epicfast icon on your desktop (Windows)")
    sc.add_argument("--where", choices=["desktop", "startmenu", "both"], default="both")

    args = ap.parse_args(argv)
    if getattr(args, "account", None):
        from . import accounts as acc
        from .gui.backend import heroic_config_dir, own_config_dir
        found = acc.resolve(args.account, own_config_dir(), heroic_config_dir())
        if not found:
            sys.exit(f"no saved account called '{args.account}' (see `epicfast accounts`)")
        args.config_dir = found
    try:
        {"list": cmd_list, "install": cmd_install, "check": cmd_check, "gui": cmd_gui, "shortcut": cmd_shortcut,
         "accounts": cmd_accounts, "playtime": _playtime}[args.cmd](args)
    except KeyboardInterrupt:
        sys.exit("\ninterrupted - run the same command again to resume")


if __name__ == "__main__":
    main()
