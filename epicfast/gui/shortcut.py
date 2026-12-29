"""Create a Windows shortcut (.lnk) that starts the GUI without a console window."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
ICON = os.path.join(HERE, "static", "epicfast.ico")


def _ps(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def shortcut_script(link: str, target: str, arguments: str, workdir: str, icon: str) -> str:
    return (f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut({_ps(link)});"
            f"$s.TargetPath={_ps(target)};$s.Arguments={_ps(arguments)};$s.WorkingDirectory={_ps(workdir)};"
            f"$s.IconLocation={_ps(icon)};$s.Description='epicfast: fast Epic Games downloader';$s.Save()")


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))              # running as the packaged epicfast.exe (no Python needed)


def gui_target() -> str:
    """pythonw.exe next to the running interpreter (no console window), else the interpreter itself."""
    exe = sys.executable
    if frozen():
        return exe
    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return w if os.path.isfile(w) else exe


def locations(where: str) -> List[str]:
    appdata = os.environ.get("APPDATA", "")
    out = []
    if where in ("desktop", "both"):
        out.append(os.path.join(os.path.expanduser("~"), "Desktop", "epicfast.lnk"))
    if where in ("startmenu", "both") and appdata:
        out.append(os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "epicfast.lnk"))
    return out


def create_shortcut(config_dir: Optional[str] = None, where: str = "both") -> str:
    if os.name != "nt":
        raise SystemExit("shortcuts are only created on Windows")
    if frozen():
        args = f'gui --config-dir "{config_dir}"' if config_dir else ""
        workdir = os.path.dirname(sys.executable)
    else:
        args = "-m epicfast gui" + (f' --config-dir "{config_dir}"' if config_dir else "")
        workdir = os.path.dirname(os.path.dirname(HERE))       # the folder that contains the epicfast package
    made = []
    for link in locations(where):
        os.makedirs(os.path.dirname(link), exist_ok=True)
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        shortcut_script(link, gui_target(), args, workdir, ICON)], check=True)
        made.append(link)
    return ", ".join(made)
