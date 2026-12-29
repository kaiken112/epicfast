"""Version and where updates are published.

Releases live in a GitHub repository (public, so anyone can download without an account); each release has
`epicfast-setup.exe` and `latest.json`. Set REPO to "owner/name" once that repository exists. The environment
variable EPICFAST_UPDATE_URL overrides the address of latest.json (for testing or other hosting).
"""

import os

__version__ = "0.2.0"
REPO = "kaiken112/epicfast"                                   # e.g. "EzTechMagik/epicfast-releases"


def update_url() -> str:
    env = os.environ.get("EPICFAST_UPDATE_URL")
    if env:
        return env
    return f"https://github.com/{REPO}/releases/latest/download/latest.json" if REPO else ""
