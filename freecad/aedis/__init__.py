# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""Aedis for FreeCAD: structural checks of BIM frames on the Aedis server.

Importing this package does nothing else: no network, no heavy work.
"""

import os

ICON = os.path.join(os.path.dirname(__file__), "resources", "icons", "aedis.svg")
PREFS = "User parameter:BaseApp/Preferences/Mod/Aedis"
__version__ = "0.1.0"
