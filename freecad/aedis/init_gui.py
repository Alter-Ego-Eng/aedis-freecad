# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""Registers the Aedis workbench. The commands are loaded when the workbench is first
activated; nothing is sent anywhere until the user runs a command."""

import FreeCADGui as Gui
from freecad.aedis import ICON


class AedisWorkbench(Gui.Workbench):
    MenuText = "Aedis"
    ToolTip = (
        "Structural checks of BIM frames and masonry buildings on the Aedis server (DRAFT results)"
    )
    Icon = ICON

    def Initialize(self) -> None:
        from freecad.aedis.gui import register_commands

        names = register_commands()
        self.appendToolbar("Aedis", names[:5])
        self.appendMenu("Aedis", names)

    def GetClassName(self) -> str:
        return "Gui::PythonWorkbench"


Gui.addWorkbench(AedisWorkbench())
