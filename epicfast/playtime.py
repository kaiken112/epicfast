"""`epicfast playtime` - read your playtime from Epic's servers (the same figure the launcher shows)."""
import os
import sys

HOST = "https://library-service.live.use1a.on.epicgames.com"
ROCKET_LEAGUE = "Sugar"          # Epic app name


def fmt(seconds: int) -> str:
    d, r = divmod(int(seconds), 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    return f"{d}d {h}h {m}m {s}s  ({seconds / 3600:.1f} hours)"


def fetch(core) -> dict:
    """Return {app_name: seconds} for the logged-in account."""
    acct = core.egs.user["account_id"]
    r = core.egs.session.get(f"{HOST}/library/api/public/playtime/account/{acct}/all", timeout=30)
    r.raise_for_status()
    data = r.json()
    if isinstance(data, dict):
        data = data.get("playtime") or data.get("data") or list(data.values())
    out = {}
    for e in data:
        name = e.get("artifactId") or e.get("appName") or e.get("namespace")
        secs = e.get("totalTime", e.get("playtime", 0))
        if name:
            out[name] = out.get(name, 0) + int(secs or 0)
    return out


def cmd_playtime(args) -> None:
    from .gui.backend import heroic_config_dir, own_config_dir
    cfg = args.config_dir or heroic_config_dir() or own_config_dir()
    os.environ["LEGENDARY_CONFIG_PATH"] = os.path.expandvars(cfg)
    from legendary.core import LegendaryCore
    core = LegendaryCore()
    if not core.login():
        sys.exit("Not logged in. Run `epicfast accounts add` (or use --config-dir / --account).")
    try:
        times = fetch(core)
    except Exception as e:                                   # noqa: BLE001
        sys.exit(f"Couldn't read playtime from Epic: {e}")
    if args.all:
        titles = {g.app_name: g.app_title for g in core.get_game_and_dlc_list(update_assets=False)[0]}
        for k, v in sorted(times.items(), key=lambda kv: -kv[1]):
            print(f"{titles.get(k, k):40s} {fmt(v)}")
        return
    app = args.app or ROCKET_LEAGUE
    if app not in times:
        sys.exit(f"No playtime for '{app}'. Epic returned {len(times)} games; run with --all to see them.")
    print(f"Rocket League: {fmt(times[app])}" if app == ROCKET_LEAGUE else f"{app}: {fmt(times[app])}")
