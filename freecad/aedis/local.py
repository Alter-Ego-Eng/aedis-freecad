# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""Local mode: the same Aedis tools, run on this computer, for PCs without internet.

It works only where the Aedis library is installed in FreeCAD's Python (licensed
in-house installations; the library is not part of this add-on). Nothing is sent
anywhere and no sign-in is needed. The files go to a folder on this computer:
``<document folder>/<document name>_aedis/``, or FreeCAD's user data folder for a
document that has not been saved yet.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
from pathlib import Path
from typing import Any

from freecad.aedis.client import CloudError


def _add_offline_folder() -> None:
    """The offline installer puts the library in ``<FreeCAD user data>/AedisLib``; it is
    added after FreeCAD's own packages, so these always win."""
    import sys

    try:
        import FreeCAD as App

        folder = str(Path(App.getUserAppDataDir()) / "AedisLib")
    except (ImportError, AttributeError):
        return
    if Path(folder).is_dir() and folder not in sys.path:
        sys.path.append(folder)
        importlib.invalidate_caches()


def available() -> bool:
    """True when the Aedis library and its MCP tools can be imported here."""
    _add_offline_folder()
    try:
        return importlib.util.find_spec("aedis.mcp_server.server") is not None
    except (ImportError, ValueError):
        return False


class LocalAedis:
    """Same methods as :class:`freecad.aedis.client.AedisCloud`, run in this process."""

    signed_in = True

    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace)
        self.workspace.mkdir(parents=True, exist_ok=True)

    def call(self, tool: str, arguments: dict[str, Any], timeout: float = 0.0) -> Any:
        import asyncio

        server = importlib.import_module("aedis.mcp_server.server")
        token = server.WORKSPACE.set(self.workspace)
        try:
            r = asyncio.run(server.mcp.call_tool(tool, arguments))
        except Exception as exc:  # noqa: BLE001 (the tool's message is shown to the user)
            raise CloudError(str(exc)[:2000]) from None
        finally:
            server.WORKSPACE.reset(token)
        if isinstance(r, tuple):  # some MCP SDK versions return (content, structured)
            r = r[0]
        blocks = r if isinstance(r, list) else r.content
        return json.loads(blocks[0].text)

    def upload(self, text: str, name: str) -> None:
        self.call("workspace_write", {"path": name, "content": text, "overwrite": True})

    def read(self, name: str) -> str:
        return str(self.call("workspace_read", {"path": name})["result"]["content"])
