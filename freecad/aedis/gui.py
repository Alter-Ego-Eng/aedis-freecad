# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""Aedis workbench: commands, the consent dialog and the loads dialog.

Nothing is sent to the Aedis server before the user has signed in, agreed to what is sent,
and started a check. The network work runs in a background thread so FreeCAD stays
responsive; the FreeCAD objects are changed only in the GUI thread.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import FreeCAD as App
import FreeCADGui as Gui
from freecad.aedis import ICON, PREFS, local, masonry
from freecad.aedis.client import DEFAULT_URL, AedisCloud, CloudError
from freecad.aedis.members import read_members
from freecad.aedis.results import annotate, clear_results, draw_footings
from freecad.aedis.workflow import LOAD_DEFAULTS, WIND_TERRAINS, run, run_ifc
from PySide import QtCore, QtGui, QtWidgets

CONSENT_VERSION = 6  # 2: steel profiles, walls and slabs; 3: openings and soil data;
# 4: the changes to the analysis model kept in the document; 5: masonry walls; 6: the
# cleaned IFC copy of "Check from IFC file"
TERMS_URL = "https://mcp.aego.ai/terms"
PRIVACY_URL = "https://mcp.aego.ai/privacy"
DRAFT_NOTE = (
    "Every result is a DRAFT. The responsible engineer reviews it and signs it; "
    "Aedis never signs for you."
)
CONSENT_TEXT = f"""<p><b>What the Aedis add-on sends to the Aedis server</b>
(<a href="{DEFAULT_URL}">{DEFAULT_URL}</a>), only when you run a check:</p>
<ul>
<li>for each beam and column: its two end points, its width and depth (for steel: the
profile name and the direction of its web), the concrete class or steel grade found in its
material name (e.g. C30/37, S355), its internal FreeCAD name and its IFC GlobalId;</li>
<li>for each concrete wall and slab: the four corners of its middle surface, its
thickness, two opposite corners of each opening, the concrete class, its internal FreeCAD
name and its IFC GlobalId;</li>
<li>for the masonry check, each masonry wall: its plan line, base and top elevations,
thickness, the place of each door and window, its internal FreeCAD name, and the masonry
values you give for its material (not the material name);</li>
<li>the supports, loads, soil data, earthquake data and country you type in the Aedis
dialogs;</li>
<li>the changes to the analysis model kept in this document (loads, supports, hinges,
sections… made on your Aedis workspace), to apply them again;</li>
<li>for "Check from IFC file" only: a copy of the IFC file you pick, made on this
computer without personal data (no address but the country code, no people or
organisations, no site coordinates, no names or descriptions of objects, no free-text
properties but exposure class, strength class and fire rating). You see what was removed
and where the copy is, and confirm before it is sent.</li>
</ul>
<p>Not sent: object labels, the document name, other objects, your other files.</p>
<p>The server builds the analysis model, runs the checks and keeps the files in your
private Aedis workspace, in the EU (Google Cloud, Belgium). They are deleted 90 days after
they were last changed. They are never used to train AI models. Signing in uses your
e-mail address.</p>
<p>See the <a href="{PRIVACY_URL}">privacy notice</a> and the
<a href="{TERMS_URL}">terms of use</a>. You can withdraw your agreement at any time with
"Aedis &gt; Privacy".</p>
<p>{DRAFT_NOTE}</p>"""


def _prefs() -> Any:
    return App.ParamGet(PREFS)


def _main_window() -> Any:
    return Gui.getMainWindow()


def _cloud() -> AedisCloud:
    return AedisCloud(DEFAULT_URL)


def mode() -> str:
    """ "local" (this computer, needs the Aedis library installed) or "cloud" (the Aedis
    server). Default: local where the library is installed, since nothing leaves the PC."""
    has_local = local.available()
    chosen = _prefs().GetString("Mode", "local" if has_local else "cloud")
    return "local" if chosen == "local" and has_local else "cloud"


def _local_folder(doc: Any) -> Path:
    if doc.FileName:
        p = Path(doc.FileName)
        return p.with_name(f"{p.stem}_aedis")
    return Path(App.getUserAppDataDir()) / "Aedis" / f"{doc.Name}_aedis"


def _backend(doc: Any) -> Any:
    return local.LocalAedis(_local_folder(doc)) if mode() == "local" else _cloud()


def _consented() -> bool:
    return _prefs().GetInt("ConsentVersion", 0) >= CONSENT_VERSION


def ask_consent() -> bool:
    """Show what is sent; remember the answer. True when the user agrees."""
    box = QtWidgets.QMessageBox(_main_window())
    box.setWindowTitle("Aedis: data sent to the server")
    box.setTextFormat(QtCore.Qt.RichText)
    box.setText(CONSENT_TEXT)
    agree = box.addButton("I agree", QtWidgets.QMessageBox.AcceptRole)
    box.addButton("Cancel", QtWidgets.QMessageBox.RejectRole)
    box.exec()
    ok = box.clickedButton() is agree
    _prefs().SetInt("ConsentVersion", CONSENT_VERSION if ok else 0)
    return ok


class LoadsDialog(QtWidgets.QDialog):
    """Supports, floor loads and the country, remembered between runs."""

    CATEGORIES = [
        ("A", "A: homes"),
        ("B", "B: offices"),
        ("C", "C: gathering areas"),
        ("D", "D: shops"),
        ("E", "E: storage"),
        ("F", "F: light vehicles"),
        ("G", "G: medium vehicles"),
        ("H", "H: roofs"),
    ]

    def __init__(self, parent: Any = None, hints: dict[str, Any] | None = None) -> None:
        """``hints``: the member list read from the document; its site country and
        elevation pre-fill the fields (the engineer confirms them) and the use categories
        its spaces suggest are shown, not chosen."""
        super().__init__(parent)
        self.setWindowTitle("Aedis: supports and loads")
        p = _prefs()
        site = (hints or {}).get("site") or {}
        form = QtWidgets.QFormLayout(self)
        intro = QtWidgets.QLabel(
            "The model has the beams and columns. Give what it does not have. Floor loads "
            "go to the beams that carry the slab (one-way slabs, spanning the shorter way). "
            "Wind and earthquake are added only if you fill them in below."
        )
        intro.setWordWrap(True)
        form.addRow(intro)
        self.country = QtWidgets.QLineEdit(p.GetString("Country", ""))
        self.country.setMaxLength(2)
        self.country.setPlaceholderText("e.g. IT, FR, DE")
        if site.get("country"):
            self.country.setText(site["country"])
            self.country.setToolTip("Read from the BIM site of the model: check it.")
        form.addRow("Country (ISO code; it picks the design code)", self.country)
        self.supports = QtWidgets.QComboBox()
        self.supports.addItems(["fixed", "pinned"])
        self.supports.setCurrentText(p.GetString("Supports", "fixed"))
        form.addRow("Supports at the lowest level", self.supports)
        self.values: dict[str, Any] = {}
        for key, text, hi in [
            ("slab_g1_kN_m2", "Slab self-weight [kN/m²]", 50.0),
            ("g2_kN_m2", "Finishes and partitions [kN/m²]", 50.0),
            ("q_kN_m2", "Imposed load on the floors [kN/m²]", 50.0),
            ("roof_g2_kN_m2", "Roof finishes [kN/m²]", 50.0),
            ("roof_q_kN_m2", "Imposed load on the roof [kN/m²]", 50.0),
            ("snow_kN_m2", "Snow on the roof [kN/m²]", 50.0),
            ("altitude_m", "Site altitude [m above sea level]", 5000.0),
        ]:
            box = QtWidgets.QDoubleSpinBox()
            box.setRange(0.0, hi)
            box.setDecimals(2)
            box.setValue(p.GetFloat(key, 0.0))
            if key == "altitude_m" and site.get("elevation_m") is not None:
                box.setValue(max(0.0, float(site["elevation_m"])))
                box.setToolTip("Read from the elevation of the BIM site: check it.")
            self.values[key] = box
            form.addRow(text, box)
        self.category = QtWidgets.QComboBox()
        for code, text in self.CATEGORIES:
            self.category.addItem(text, code)
        self.category.setCurrentIndex(
            max(0, [c for c, _ in self.CATEGORIES].index(p.GetString("UseCategory", "A")))
        )
        form.addRow("Use of the floors", self.category)
        sugg = (hints or {}).get("use_categories") or []
        roofs = sum(1 for s_ in (hints or {}).get("surfaces") or [] if s_.get("roof"))
        notes = []
        if sugg:
            names = dict(self.CATEGORIES)
            notes.append("The spaces of the model suggest: "
                         + ", ".join(names.get(c, c) for c in sugg) + " (your choice).")  # fmt: skip
        if roofs:
            notes.append(f"{roofs} roof slab{'s' if roofs > 1 else ''} in the model get the "
                         "roof loads and snow.")  # fmt: skip
        if notes:
            hint = QtWidgets.QLabel(" ".join(notes))
            hint.setWordWrap(True)
            form.addRow(hint)
        self.span = QtWidgets.QComboBox()
        self.span.addItem("the shorter way (automatic)", "auto")
        self.span.addItem("along X", "x")
        self.span.addItem("along Y", "y")
        self.span.setCurrentIndex(max(0, ["auto", "x", "y"].index(p.GetString("SlabSpan", "auto"))))
        form.addRow("Slabs span", self.span)
        # wind (EN 1991-1-4): basic wind velocity of the site and terrain category
        self.wind = QtWidgets.QGroupBox("Wind (EN 1991-1-4)")
        self.wind.setCheckable(True)
        self.wind.setChecked(p.GetBool("Wind", False))
        wf = QtWidgets.QFormLayout(self.wind)
        self.v_b0 = QtWidgets.QDoubleSpinBox()
        self.v_b0.setRange(10.0, 60.0)
        self.v_b0.setDecimals(1)
        self.v_b0.setValue(p.GetFloat("WindVb0", 25.0))
        wf.addRow("Basic wind velocity v_b,0 [m/s] (national wind map)", self.v_b0)
        self.terrain = QtWidgets.QComboBox()
        wf.addRow("Terrain category", self.terrain)
        self._terrain_saved = p.GetString("WindTerrain", "II")
        self.country.textChanged.connect(self._terrains)
        self._terrains()
        form.addRow(self.wind)
        # earthquake (EN 1998-1 response spectrum, run by the member check)
        self.quake = QtWidgets.QGroupBox("Earthquake (EN 1998-1)")
        self.quake.setCheckable(True)
        self.quake.setChecked(p.GetBool("Quake", False))
        qf = QtWidgets.QFormLayout(self.quake)
        self.a_gR = QtWidgets.QDoubleSpinBox()
        self.a_gR.setRange(0.01, 1.0)
        self.a_gR.setDecimals(3)
        self.a_gR.setSingleStep(0.01)
        self.a_gR.setValue(p.GetFloat("QuakeAgR", 0.1))
        qf.addRow("Reference ground acceleration a_gR [g] (national map)", self.a_gR)
        self.ground = QtWidgets.QComboBox()
        self.ground.addItems(["A", "B", "C", "D", "E"])
        self.ground.setCurrentText(p.GetString("QuakeGround", "B"))
        qf.addRow("Ground type (A rock … E)", self.ground)
        self.importance = QtWidgets.QComboBox()
        self.importance.addItems(["I", "II", "III", "IV"])
        self.importance.setCurrentText(p.GetString("QuakeImportance", "II"))
        qf.addRow("Importance class (II: ordinary buildings)", self.importance)
        self.q = QtWidgets.QDoubleSpinBox()
        self.q.setRange(1.0, 8.0)
        self.q.setDecimals(2)
        self.q.setValue(p.GetFloat("QuakeQ", 1.5))
        qf.addRow("Behaviour factor q (1.5: no special detailing)", self.q)
        form.addRow(self.quake)
        # footings (EN 1997-1), sized from the support forces after the member check
        self.found = QtWidgets.QGroupBox("Footings (EN 1997-1)")
        self.found.setCheckable(True)
        self.found.setChecked(p.GetBool("Footings", False))
        ff = QtWidgets.QFormLayout(self.found)
        self.soil = QtWidgets.QComboBox()
        self.soil.addItem("Sand or gravel (drained: friction angle)", "drained")
        self.soil.addItem("Clay (undrained: shear strength)", "undrained")
        self.soil.setCurrentIndex(max(0, self.soil.findData(p.GetString("Soil", "drained"))))
        ff.addRow("Soil", self.soil)
        self.soil_values: dict[str, QtWidgets.QDoubleSpinBox] = {}
        for key, label, lo, hi, dft in (
            ("phi_k_deg", "Friction angle φ'k [°] (sand or gravel)", 15.0, 45.0, 30.0),
            ("c_k_kPa", "Cohesion c'k [kPa] (sand or gravel)", 0.0, 200.0, 0.0),
            ("cu_k_kPa", "Undrained shear strength cu,k [kPa] (clay)", 5.0, 500.0, 50.0),
            ("gamma_soil_kN_m3", "Soil unit weight γ [kN/m³]", 5.0, 25.0, 18.0),
            ("depth_m", "Footing base below the supports [m]", 0.3, 10.0, 1.0),
        ):
            box = QtWidgets.QDoubleSpinBox()
            box.setRange(lo, hi)
            box.setDecimals(2)
            box.setValue(p.GetFloat(f"Soil_{key}", dft))
            ff.addRow(label, box)
            self.soil_values[key] = box
        form.addRow(self.found)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _terrains(self) -> None:
        """Terrain categories of the national annex the country picks."""
        cc = self.country.text().strip().upper()
        names = WIND_TERRAINS.get(cc, WIND_TERRAINS[""])
        current = self.terrain.currentText() or self._terrain_saved
        self.terrain.clear()
        self.terrain.addItems(names)
        if current in names:
            self.terrain.setCurrentText(current)

    def _accept(self) -> None:
        if len(self.country.text().strip()) != 2:
            QtWidgets.QMessageBox.warning(
                self, "Aedis", "Give the country as two letters, e.g. IT for Italy."
            )
            return
        self.accept()

    def loads(self) -> dict[str, Any]:
        out = dict(LOAD_DEFAULTS)
        out["country"] = self.country.text().strip().upper()
        out["supports"] = self.supports.currentText()
        out["use_category"] = self.category.currentData()
        out["slab_span"] = self.span.currentData()
        for key, box in self.values.items():
            out[key] = float(box.value())
        if self.wind.isChecked():
            out["wind_v_b0_m_s"] = float(self.v_b0.value())
            out["wind_terrain"] = self.terrain.currentText()
        if self.quake.isChecked():
            out["seismic"] = {
                "a_gR": float(self.a_gR.value()),
                "ground": self.ground.currentText(),
                "importance": self.importance.currentText(),
                "q": float(self.q.value()),
            }
        if self.found.isChecked():
            kind = self.soil.currentData()
            keep = ("phi_k_deg", "c_k_kPa") if kind == "drained" else ("cu_k_kPa",)
            out["foundations"] = {k: float(b.value()) for k, b in self.soil_values.items()
                                  if k in keep or k in ("gamma_soil_kN_m3", "depth_m")}  # fmt: skip
        p = _prefs()
        p.SetBool("Footings", self.found.isChecked())
        p.SetString("Soil", self.soil.currentData())
        for k, b in self.soil_values.items():
            p.SetFloat(f"Soil_{k}", float(b.value()))
        p.SetBool("Wind", self.wind.isChecked())
        p.SetFloat("WindVb0", float(self.v_b0.value()))
        p.SetString("WindTerrain", self.terrain.currentText())
        p.SetBool("Quake", self.quake.isChecked())
        p.SetFloat("QuakeAgR", float(self.a_gR.value()))
        p.SetString("QuakeGround", self.ground.currentText())
        p.SetString("QuakeImportance", self.importance.currentText())
        p.SetFloat("QuakeQ", float(self.q.value()))
        p.SetString("Country", out["country"])
        p.SetString("Supports", out["supports"])
        p.SetString("UseCategory", out["use_category"])
        p.SetString("SlabSpan", out["slab_span"])
        for key in self.values:
            p.SetFloat(key, out[key])
        return out


class _Command:
    menu = ""
    tip = ""

    def GetResources(self) -> dict[str, str]:
        return {"Pixmap": ICON, "MenuText": self.menu, "ToolTip": self.tip}

    def IsActive(self) -> bool:
        return App.ActiveDocument is not None


class Mode(_Command):
    menu = "Where checks run"
    tip = "On this computer (Aedis installed here, no internet needed) or on the Aedis server."

    def IsActive(self) -> bool:
        return True

    def Activated(self) -> None:
        has_local = local.available()
        here = "On this computer (nothing is sent)"
        if not has_local:
            here += ": the Aedis library is not installed here"
        server = f"On the Aedis server ({DEFAULT_URL}, needs internet and a sign-in)"
        choices = [here, server]
        current = 0 if mode() == "local" else 1
        choice, ok = QtWidgets.QInputDialog.getItem(
            _main_window(), "Aedis", "Where should the checks run?", choices, current, False
        )
        if not ok:
            return
        if choice == here and not has_local:
            QtWidgets.QMessageBox.warning(
                _main_window(),
                "Aedis",
                "The Aedis library is not installed in this FreeCAD. Ask your Aedis "
                "administrator for the in-house installation.",
            )
            return
        _prefs().SetString("Mode", "local" if choice == here else "cloud")


class SignIn(_Command):
    menu = "Sign in to Aedis"
    tip = "Sign in with your e-mail address (opens your browser)."

    def IsActive(self) -> bool:
        return mode() == "cloud"

    def Activated(self) -> None:
        cloud = _cloud()
        if cloud.signed_in:
            QtWidgets.QMessageBox.information(_main_window(), "Aedis", "You are signed in.")
            return
        QtWidgets.QMessageBox.information(
            _main_window(),
            "Aedis",
            "Your browser will open the Aedis sign-in page. Come "
            "back to FreeCAD when it says you are signed in.",
        )
        _background(
            cloud.sign_in,
            lambda _r: QtWidgets.QMessageBox.information(
                _main_window(), "Aedis", "Signed in to Aedis."
            ),
            "Waiting for the sign-in…",
        )


class SignOut(_Command):
    menu = "Sign out"
    tip = "Forget the Aedis sign-in on this computer."

    def IsActive(self) -> bool:
        return mode() == "cloud"

    def Activated(self) -> None:
        _cloud().sign_out()
        QtWidgets.QMessageBox.information(_main_window(), "Aedis", "Signed out.")


class Privacy(_Command):
    menu = "Privacy"
    tip = "What the add-on sends to the Aedis server; give or withdraw your agreement."

    def IsActive(self) -> bool:
        return True

    def Activated(self) -> None:
        ask_consent()


class Verify(_Command):
    menu = "Check the structure (DRAFT)"
    tip = (
        "Check every beam and column against the design code, with the supports and loads "
        "you give, and show the utilisation on the model."
    )

    def Activated(self) -> None:
        doc = App.ActiveDocument
        mw = _main_window()
        here = mode() == "local"
        cloud = _backend(doc)
        if not here and not cloud.signed_in:
            QtWidgets.QMessageBox.information(
                mw, "Aedis", "Please sign in first (Aedis > Sign in to Aedis)."
            )
            return
        if not here and not _consented() and not ask_consent():
            return
        members, skipped = read_members(doc)
        if not members["members"] and not members["surfaces"]:
            QtWidgets.QMessageBox.warning(
                mw,
                "Aedis",
                "Nothing to check. Aedis reads BIM Structure objects with IFC type Beam, "
                "Column or Member (a rectangular section or a steel profile), and concrete "
                "walls and slabs."
                + ("\n\nSkipped:\n" + "\n".join(skipped[:20]) if skipped else ""),
            )
            return
        dlg = LoadsDialog(mw, hints=members)
        if dlg.exec() != QtWidgets.QDialog.Accepted:
            return
        loads = dlg.loads()
        edits = kept_edits(doc)
        _background(
            lambda progress: run(cloud, members, loads, progress, edits),
            lambda out: _show_results(doc, out, skipped, members),
            "Checking on this computer…" if here else "Checking with Aedis…",
            with_progress=True,
        )


def _ifc_file_of(doc: Any) -> str:
    """The IFC file a NativeIFC document was opened from, or ""."""
    for obj in getattr(doc, "Objects", ()) if doc else ():
        p = getattr(obj, "IfcFilePath", "") or ""
        if p and os.path.isfile(p):
            return str(p)
    return ""


class VerifyIfc(_Command):
    menu = "Check from IFC file (DRAFT)"
    tip = (
        "Check the structure of an IFC file (the open NativeIFC model or a file you pick). "
        "A copy without personal data is made on this computer and sent; you can look at "
        "it first."
    )

    def Activated(self) -> None:
        try:
            import ifcopenshell  # noqa: F401  (FreeCAD's BIM workbench installs it)
            from freecad.aedis.ifc_privacy import hints, sanitize
        except ImportError:
            QtWidgets.QMessageBox.warning(
                _main_window(), "Aedis", "Reading IFC files needs IfcOpenShell: open the BIM "
                "workbench once and let it install IfcOpenShell, then try again.")  # fmt: skip
            return
        doc = App.ActiveDocument
        mw = _main_window()
        here = mode() == "local"
        cloud = _backend(doc)
        if not here and not cloud.signed_in:
            QtWidgets.QMessageBox.information(
                mw, "Aedis", "Please sign in first (Aedis > Sign in to Aedis)."
            )
            return
        src, _ = QtWidgets.QFileDialog.getOpenFileName(
            mw, "IFC file to check", _ifc_file_of(doc), "IFC files (*.ifc)"
        )
        if not src:
            return
        send = src
        if not here:  # only on the server: nothing leaves this computer in local mode
            if not _consented() and not ask_consent():
                return
            send = str(Path(src).with_suffix("")) + ".aedis-clean.ifc"
            try:
                count = sanitize(src, send)
            except Exception as exc:
                QtWidgets.QMessageBox.warning(mw, "Aedis", f"Could not read the IFC file: {exc}")
                return
            size = os.path.getsize(send)
            if size > IFC_MAX_BYTES:
                QtWidgets.QMessageBox.warning(
                    mw, "Aedis", f"The IFC file is {size / 1e6:.0f} MB; Aedis takes up to "
                    f"{IFC_MAX_BYTES / 1e6:.0f} MB. Export only the structure (beams, columns, "
                    "slabs, walls) and try again.")  # fmt: skip
                return
            removed = "\n".join(f"  {k}: {v}" for k, v in count.items() if v) or "  nothing"
            ok = QtWidgets.QMessageBox.question(
                mw, "Aedis: send this copy?",
                "A copy of the IFC file without personal data was written to\n"
                f"{send}\n\nRemoved:\n{removed}\n\nKept: the geometry, materials, "
                "profiles, the country code, the site elevation, the structural properties "
                "and the use category of the spaces.\n\nSend this copy to Aedis?",
            )  # fmt: skip
            if ok != QtWidgets.QMessageBox.Yes:
                return
        dlg = LoadsDialog(mw, hints=hints(send))
        if dlg.exec() != QtWidgets.QDialog.Accepted:
            return
        loads = dlg.loads()
        text = Path(send).read_text(encoding="utf-8", errors="replace")
        _background(
            lambda progress: run_ifc(cloud, text, loads, progress),
            lambda out: _show_results(doc, out, []),
            "Checking on this computer…" if here else "Checking with Aedis…",
            with_progress=True,
        )


#: workspace_write limit of the server (25 MB)
IFC_MAX_BYTES = 25 * 1024 * 1024


class MasonryDialog(QtWidgets.QDialog):
    """The engineer's values for a masonry building: the masonry of each FreeCAD
    material, the floors, the loads and the earthquake (remembered between runs, except
    the masonry values)."""

    def __init__(self, materials: list[str], parent: Any = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Aedis: masonry building")
        p = _prefs()
        outer = QtWidgets.QVBoxLayout(self)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        body = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(body)
        scroll.setWidget(body)
        outer.addWidget(scroll)
        self.resize(640, 760)
        intro = QtWidgets.QLabel(
            "Aedis read the masonry walls. Give what the drawing does not say: the masonry "
            "of each material, the floors, the loads and the earthquake. Nothing is "
            "assumed for you. The check is a pushover of the walls (equivalent frame): "
            "capacity curves, N2 verification and the safety index ζ_E."
        )
        intro.setWordWrap(True)
        form.addRow(intro)
        self.country = QtWidgets.QLineEdit(p.GetString("Country", ""))
        self.country.setMaxLength(2)
        self.country.setPlaceholderText("e.g. IT, FR, DE")
        form.addRow("Country (ISO code; it picks the design code)", self.country)
        self.mats: dict[str, dict[str, Any]] = {}
        for name in materials:
            box = QtWidgets.QGroupBox(f"Masonry of the material '{name}'")
            mf = QtWidgets.QFormLayout(box)
            how = QtWidgets.QComboBox()
            how.addItem("Existing Italian masonry: Circolare 2019 Tab. C8.5.I", "circolare")
            how.addItem("My values (from tests or the design)", "own")
            mf.addRow("Values from", how)
            ctype = QtWidgets.QComboBox()
            for code, text in masonry.CIRCOLARE_TYPES:
                ctype.addItem(text, code)
            mf.addRow("Masonry type", ctype)
            lc = QtWidgets.QComboBox()
            lc.addItems(["LC1", "LC2"])
            mf.addRow("Knowledge level", lc)
            ctx = QtWidgets.QComboBox()
            ctx.addItems(["existing", "new"])
            mf.addRow("Masonry is", ctx)
            vals: dict[str, QtWidgets.QDoubleSpinBox] = {}
            for key, text, hi, dec in (
                ("f_MPa", "Compressive strength f [MPa] (new: f_k; existing: f_m)", 30.0, 2),
                ("E_MPa", "Young's modulus E [MPa]", 20000.0, 0),
                ("G_MPa", "Shear modulus G [MPa]", 8000.0, 0),
                ("fv0_MPa", "Shear strength f_v0 [MPa] (regular masonry; 0: not given)", 2.0, 3),
                ("tau0_MPa", "Shear strength τ0 [MPa] (irregular masonry; 0: not given)", 2.0, 3),
                ("unit_weight_kN_m3", "Unit weight [kN/m³]", 30.0, 1),
                ("FC", "Confidence factor FC (existing; 1: none)", 2.0, 2),
            ):
                b = QtWidgets.QDoubleSpinBox()
                b.setRange(0.0, hi)
                b.setDecimals(dec)
                if key == "FC":
                    b.setRange(1.0, 2.0)
                    b.setValue(1.0)
                vals[key] = b
                mf.addRow(text, b)
            self.mats[name] = {"how": how, "type": ctype, "lc": lc, "context": ctx,
                               "values": vals}  # fmt: skip
            form.addRow(box)
        floors = QtWidgets.QGroupBox("Floors and roof")
        ff = QtWidgets.QFormLayout(floors)
        self.floor_type = QtWidgets.QComboBox()
        for code, text in masonry.FLOOR_TYPES:
            self.floor_type.addItem(text, code)
        self.floor_type.setCurrentIndex(
            max(0, self.floor_type.findData(p.GetString("MasonryFloor", "rigid")))
        )
        ff.addRow("Floor type (all levels)", self.floor_type)
        self.E1 = QtWidgets.QDoubleSpinBox()
        self.E2 = QtWidgets.QDoubleSpinBox()
        for b, text in ((self.E1, "E1 [MPa] (timber floors: your value)"),
                        (self.E2, "E2 [MPa] (timber floors: your value)")):  # fmt: skip
            b.setRange(0.0, 100000.0)
            b.setDecimals(0)
            ff.addRow(text, b)
        self.loads: dict[str, QtWidgets.QDoubleSpinBox] = {}
        for key, text in (
            ("floor_g1_kN_m2", "Floor self-weight [kN/m²]"),
            ("floor_g2_kN_m2", "Floor finishes and partitions [kN/m²]"),
            ("floor_q_kN_m2", "Imposed load on the floors [kN/m²]"),
            ("roof_g1_kN_m2", "Roof self-weight [kN/m²]"),
            ("roof_g2_kN_m2", "Roof finishes [kN/m²]"),
            ("roof_q_kN_m2", "Imposed load on the roof [kN/m²]"),
        ):
            b = QtWidgets.QDoubleSpinBox()
            b.setRange(0.0, 50.0)
            b.setDecimals(2)
            b.setValue(p.GetFloat(f"Masonry_{key}", 0.0))
            self.loads[key] = b
            ff.addRow(text, b)
        self.category = QtWidgets.QComboBox()
        for code, text in LoadsDialog.CATEGORIES[:-1]:
            self.category.addItem(text, code)
        self.category.setCurrentIndex(
            max(0, self.category.findData(p.GetString("UseCategory", "A")))
        )
        ff.addRow("Use of the floors", self.category)
        form.addRow(floors)
        # earthquake at the life-safety state: NTC 2018 in Italy, EN 1998-1 elsewhere
        self.ntc = QtWidgets.QGroupBox("Earthquake, Italy (NTC 2018, SLV)")
        nf = QtWidgets.QFormLayout(self.ntc)
        self.ntc_values: dict[str, QtWidgets.QDoubleSpinBox] = {}
        for key, text, lo, hi, dft in (("a_g", "a_g [g] (hazard of the site at SLV)", 0.01, 1.0, 0.15),
                                       ("F_0", "F_0", 1.5, 4.0, 2.5),
                                       ("T_C_star", "T_C* [s]", 0.1, 1.0, 0.3)):  # fmt: skip
            b = QtWidgets.QDoubleSpinBox()
            b.setRange(lo, hi)
            b.setDecimals(3)
            b.setValue(p.GetFloat(f"Ntc_{key}", dft))
            self.ntc_values[key] = b
            nf.addRow(text, b)
        self.soil = QtWidgets.QComboBox()
        self.soil.addItems(["A", "B", "C", "D", "E"])
        self.soil.setCurrentText(p.GetString("NtcSoil", "B"))
        nf.addRow("Soil category", self.soil)
        self.topo = QtWidgets.QComboBox()
        self.topo.addItems(["T1", "T2", "T3", "T4"])
        self.topo.setCurrentText(p.GetString("NtcTopography", "T1"))
        nf.addRow("Topography", self.topo)
        form.addRow(self.ntc)
        self.en = QtWidgets.QGroupBox("Earthquake (EN 1998-1)")
        ef = QtWidgets.QFormLayout(self.en)
        self.a_gR = QtWidgets.QDoubleSpinBox()
        self.a_gR.setRange(0.01, 1.0)
        self.a_gR.setDecimals(3)
        self.a_gR.setValue(p.GetFloat("QuakeAgR", 0.1))
        ef.addRow("Reference ground acceleration a_gR [g] (national map)", self.a_gR)
        self.ground = QtWidgets.QComboBox()
        self.ground.addItems(["A", "B", "C", "D", "E"])
        self.ground.setCurrentText(p.GetString("QuakeGround", "B"))
        ef.addRow("Ground type", self.ground)
        self.importance = QtWidgets.QComboBox()
        self.importance.addItems(["I", "II", "III", "IV"])
        self.importance.setCurrentText(p.GetString("QuakeImportance", "II"))
        ef.addRow("Importance class", self.importance)
        self.gamma_M = QtWidgets.QDoubleSpinBox()
        self.gamma_M.setRange(0.0, 5.0)
        self.gamma_M.setDecimals(2)
        ef.addRow("γ_M of EN 1998-1 9.6 (existing masonry; national annex; 0: not given)",
                  self.gamma_M)  # fmt: skip
        form.addRow(self.en)
        self.main_only = QtWidgets.QCheckBox("Main cases only (8 curves instead of 24: faster)")
        self.main_only.setChecked(p.GetBool("MasonryMainOnly", False))
        form.addRow(self.main_only)
        self.country.textChanged.connect(self._quake)
        self._quake()
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    def _quake(self) -> None:
        it = self.country.text().strip().upper() == "IT"
        self.ntc.setVisible(it)
        self.en.setVisible(not it)

    def _accept(self) -> None:
        if len(self.country.text().strip()) != 2:
            QtWidgets.QMessageBox.warning(
                self, "Aedis", "Give the country as two letters, e.g. IT for Italy."
            )
            return
        if self.floor_type.currentData() != "rigid" and not (self.E1.value() and self.E2.value()):
            QtWidgets.QMessageBox.warning(
                self, "Aedis", "Timber floors need your E1 and E2 values."
            )
            return
        self.accept()

    def values(self) -> dict[str, Any]:
        out: dict[str, Any] = {"country": self.country.text().strip().upper(),
                               "floor_type": self.floor_type.currentData(),
                               "use_category": self.category.currentData(),
                               "main_only": self.main_only.isChecked()}  # fmt: skip
        if out["floor_type"] != "rigid":
            out["E1_MPa"], out["E2_MPa"] = float(self.E1.value()), float(self.E2.value())
        for key, b in self.loads.items():
            out[key] = float(b.value())
        mats: dict[str, dict[str, Any]] = {}
        for name, w in self.mats.items():
            if w["how"].currentData() == "circolare":
                mats[name] = {"circolare_type": w["type"].currentData(),
                              "knowledge_level": w["lc"].currentText()}  # fmt: skip
            else:
                v = {k: float(b.value()) for k, b in w["values"].items() if b.value() > 0}
                mats[name] = {"context": w["context"].currentText(), **v}
        out["materials"] = mats
        if out["country"] == "IT":
            out["seismic"] = {**{k: float(b.value()) for k, b in self.ntc_values.items()},
                              "soil": self.soil.currentText(),
                              "topography": self.topo.currentText()}  # fmt: skip
        else:
            out["seismic"] = {"a_gR": float(self.a_gR.value()),
                              "ground": self.ground.currentText(),
                              "importance": self.importance.currentText()}  # fmt: skip
            if self.gamma_M.value() >= 1.0:
                out["gamma_M"] = float(self.gamma_M.value())
        p = _prefs()
        p.SetString("Country", out["country"])
        p.SetString("MasonryFloor", out["floor_type"])
        p.SetString("UseCategory", out["use_category"])
        p.SetBool("MasonryMainOnly", out["main_only"])
        for key, b in self.loads.items():
            p.SetFloat(f"Masonry_{key}", float(b.value()))
        for key, b in self.ntc_values.items():
            p.SetFloat(f"Ntc_{key}", float(b.value()))
        p.SetString("NtcSoil", self.soil.currentText())
        p.SetString("NtcTopography", self.topo.currentText())
        p.SetFloat("QuakeAgR", float(self.a_gR.value()))
        p.SetString("QuakeGround", self.ground.currentText())
        p.SetString("QuakeImportance", self.importance.currentText())
        return out


class VerifyMasonry(_Command):
    menu = "Check the masonry building (DRAFT)"
    tip = (
        "Pushover of the masonry walls (equivalent frame) with the masonry values, floors, "
        "loads and earthquake you give: capacity curves, N2 verification, safety index."
    )

    def Activated(self) -> None:
        doc = App.ActiveDocument
        mw = _main_window()
        here = mode() == "local"
        cloud = _backend(doc)
        if not here and not cloud.signed_in:
            QtWidgets.QMessageBox.information(
                mw, "Aedis", "Please sign in first (Aedis > Sign in to Aedis)."
            )
            return
        if not here and not _consented() and not ask_consent():
            return
        walls, skipped = masonry.read_masonry(doc)
        if not walls:
            QtWidgets.QMessageBox.warning(
                mw, "Aedis",
                "No masonry walls. Aedis reads BIM walls whose material name says masonry, "
                "brick, block or stone (or muratura, maçonnerie, Mauerwerk…)."
                + ("\n\nSkipped:\n" + "\n".join(skipped[:20]) if skipped else ""),
            )  # fmt: skip
            return
        dlg = MasonryDialog(sorted({w["material"] for w in walls}), mw)
        if dlg.exec() != QtWidgets.QDialog.Accepted:
            return
        values = dlg.values()
        _, _, problems = masonry.masonry_edits(walls, values)
        if problems:
            QtWidgets.QMessageBox.warning(
                mw, "Aedis", "The masonry model cannot be built:\n" + "\n".join(problems)
            )
            return
        _background(
            lambda progress: masonry.run(cloud, walls, values, progress),
            lambda out: _show_masonry(doc, out, skipped),
            "Checking on this computer…" if here else "Checking with Aedis…",
            with_progress=True,
        )


def _show_masonry(doc: Any, out: dict[str, Any], skipped: list[str]) -> None:
    res = out["verification"]
    path = _report_file(doc).with_name(_report_file(doc).stem.replace("_report", "_masonry")
                                       + ".md")  # fmt: skip
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(out["report"], encoding="utf-8")
    meta = dict(doc.Meta)
    meta["AedisReport"] = str(path)
    doc.Meta = meta
    summ = res.get("summary") or {}
    msg = [f"Overall: {res.get('overall', '?')} (DRAFT)"]
    if summ.get("zeta_E") is not None:
        msg.append(f"Safety index ζ_E = {summ['zeta_E']:.3g}, governing case "
                   f"{summ.get('governing', '?')}")  # fmt: skip
    msg.append(f"Report: {path}")
    if out.get("cached"):
        msg.append("Same walls and values as before: the saved result was used.")
    if skipped:
        msg.append(f"Skipped in FreeCAD ({len(skipped)}): " + "; ".join(skipped[:10]))
    msg += ["", "How the model was built:", *out.get("notes", [])[:30],
            *out.get("changes", [])[:30], "", DRAFT_NOTE]  # fmt: skip
    QtWidgets.QMessageBox.information(_main_window(), "Aedis", "\n".join(msg))
    _report_window(out["report"], str(path))


class ShowReport(_Command):
    menu = "Show the DRAFT report"
    tip = "Open the last Aedis report of this document."

    def IsActive(self) -> bool:
        doc = App.ActiveDocument
        return doc is not None and bool(doc.Meta.get("AedisReport"))

    def Activated(self) -> None:
        path = App.ActiveDocument.Meta.get("AedisReport", "")
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            QtWidgets.QMessageBox.warning(_main_window(), "Aedis", f"Cannot read {path}: {exc}")
            return
        _report_window(text, path)


class ClearResults(_Command):
    menu = "Clear the results"
    tip = "Remove the Aedis properties and colours from the objects."

    def Activated(self) -> None:
        doc = App.ActiveDocument
        n = clear_results(doc)
        doc.recompute()
        QtWidgets.QMessageBox.information(_main_window(), "Aedis", f"Cleared {n} objects.")


def _background(work: Any, done: Any, title: str, with_progress: bool = False) -> None:
    """Run ``work`` in a thread; call ``done(result)`` in the GUI thread, or show the error."""
    state: dict[str, Any] = {"message": title}
    dlg = QtWidgets.QProgressDialog(title, None, 0, 0, _main_window())
    dlg.setWindowTitle("Aedis")
    dlg.setMinimumDuration(0)
    dlg.setWindowModality(QtCore.Qt.WindowModal)
    dlg.show()

    def target() -> None:
        try:
            if with_progress:
                state["result"] = work(lambda m: state.__setitem__("message", m))
            else:
                state["result"] = work()
        except (CloudError, ValueError, OSError) as exc:
            state["error"] = str(exc)
        except Exception as exc:  # noqa: BLE001 (shown to the user)
            state["error"] = f"{type(exc).__name__}: {exc}"
        state["finished"] = True

    timer = QtCore.QTimer(dlg)

    def poll() -> None:
        dlg.setLabelText(state["message"])
        if not state.get("finished"):
            return
        timer.stop()
        dlg.close()
        if "error" in state:
            QtWidgets.QMessageBox.critical(_main_window(), "Aedis", state["error"])
        else:
            done(state.get("result"))

    timer.timeout.connect(poll)
    timer.start(200)
    threading.Thread(target=target, daemon=True).start()


#: document metadata key of the analysis-model changes kept with the drawing (EDIT-01)
EDITS_KEY = "AedisModelEdits"


def kept_edits(doc: Any) -> list[dict[str, Any]]:
    """The analysis-model changes kept in the document (none if unreadable)."""
    try:
        v = json.loads(doc.Meta.get(EDITS_KEY, "") or "[]")
    except ValueError:
        return []
    return v if isinstance(v, list) else []


class ForgetChanges(_Command):
    menu = "Forget the changes to the analysis model"
    tip = ("Drop the loads, supports and other changes made to the analysis model (with an "
           "AI client) that are kept in this document; the next check starts from the "
           "drawing again.")  # fmt: skip

    def IsActive(self) -> bool:
        doc = App.ActiveDocument
        return doc is not None and bool(kept_edits(doc))

    def Activated(self) -> None:
        doc = App.ActiveDocument
        n = len(kept_edits(doc))
        meta = dict(doc.Meta)
        meta.pop(EDITS_KEY, None)
        doc.Meta = meta
        QtWidgets.QMessageBox.information(_main_window(), "Aedis",
                                          f"Forgot {n} change(s) to the analysis model.")  # fmt: skip


def _report_file(doc: Any) -> Path:
    if doc.FileName:
        p = Path(doc.FileName)
        return p.with_name(f"{p.stem}_aedis_report.md")
    return Path(App.getUserAppDataDir()) / "Aedis" / f"{doc.Name}_aedis_report.md"


def _offer_redraw(doc: Any, members: dict[str, Any], out: dict[str, Any]) -> None:
    """Show the members the analysis model changed and, if the user agrees, draw them
    (register EDIT-02); nothing is drawn without the user's yes."""
    from freecad.aedis import redraw

    if not out.get("model"):
        return
    try:
        changes = redraw.model_changes(members, json.loads(out["model"]))
    except (ValueError, KeyError, TypeError) as exc:
        App.Console.PrintWarning(f"Aedis: cannot compare with the analysis model: {exc}\n")
        return
    if not changes:
        return
    lines = [f"  {c['text']}" for c in changes[:40]]
    more = [f"  … and {len(changes) - 40} more"] if len(changes) > 40 else []
    bad = redraw.problems(doc, changes)
    mw = _main_window()
    if bad:
        QtWidgets.QMessageBox.information(mw, "Aedis", "\n".join([
            "The analysis model differs from the FreeCAD model:", *lines, *more, "",
            "These cannot be drawn automatically, so nothing was drawn:",
            *[f"  {b}" for b in bad[:20]], "",
            "Change them in FreeCAD by hand, then use Aedis > Forget the changes to the "
            "analysis model."]))  # fmt: skip
        return
    ans = QtWidgets.QMessageBox.question(mw, "Aedis", "\n".join([
        "The analysis model differs from the FreeCAD model:", *lines, *more, "",
        "Draw these changes in the FreeCAD model? (Edit > Undo takes them back.)"]))  # fmt: skip
    if ans != QtWidgets.QMessageBox.Yes:
        return
    try:
        done = redraw.apply_changes(doc, changes)
    except Exception as exc:  # noqa: BLE001 - shown to the user, nothing drawn
        QtWidgets.QMessageBox.warning(mw, "Aedis", f"Nothing was drawn: {exc}")
        return
    meta = dict(doc.Meta)
    left = redraw.remaining_edits(kept_edits(doc))
    if left:
        meta[EDITS_KEY] = json.dumps(left)
    else:
        meta.pop(EDITS_KEY, None)
    doc.Meta = meta
    QtWidgets.QMessageBox.information(mw, "Aedis", "\n".join([
        *done[:40], "",
        "The geometry changes are now in the FreeCAD model; the other changes (loads, "
        "supports…) stay kept. Check the structure again to put the results on the new "
        "members."]))  # fmt: skip


def _show_results(doc: Any, out: dict[str, Any], skipped: list[str],
                  members: dict[str, Any] | None = None) -> None:  # fmt: skip
    res = out["verification"]
    path = _report_file(doc)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(out["report"], encoding="utf-8")
    ann = annotate(
        doc,
        res.get("elements") or {},
        report_sha256=res.get("report_sha256", ""),
        report_path=str(path),
        disclaimer=out.get("disclaimer", ""),
    )
    found = out.get("foundations")
    if found:
        draw_footings(doc, found.get("footings") or [])
    meta = dict(doc.Meta)
    meta["AedisReport"] = str(path)
    if out.get("edits"):
        meta[EDITS_KEY] = json.dumps(out["edits"])
    doc.Meta = meta
    doc.recompute()
    msg = [
        f"Overall: {res.get('overall', '?')} (DRAFT)",
        f"Objects with results: {len(ann['annotated'])}",
        f"Report: {path}",
    ]
    if found:
        fs = found.get("footings") or []
        msg.append(f"Footings: {found.get('overall', '?')}, {len(fs)} drawn in the group "
                   "'Aedis footings (DRAFT)'")  # fmt: skip
        msg += [f"  {n}" for n in found.get("notes") or []]
    if out.get("cached"):
        msg.append("Same model and loads as before: the saved result was used.")
    if out.get("changes"):
        msg.append(f"Your changes to the analysis model, applied again ({len(out['changes'])}):")
        msg += [f"  {c}" for c in out["changes"][:20]]
    if skipped:
        msg.append(f"Skipped in FreeCAD ({len(skipped)}): " + "; ".join(skipped[:10]))
    if ann["unmatched"]:
        msg.append("Results without a FreeCAD object: " + ", ".join(ann["unmatched"][:20]))
    notes = out["build"].get("report") or []
    msg += ["", "How the model was built:", *notes[:30], "", DRAFT_NOTE]
    QtWidgets.QMessageBox.information(_main_window(), "Aedis", "\n".join(msg))
    _report_window(out["report"], str(path))
    if members is not None:
        _offer_redraw(doc, members, out)


def _report_window(text: str, path: str) -> None:
    win = QtWidgets.QDialog(_main_window())
    win.setWindowTitle(f"Aedis DRAFT report: {os.path.basename(path)}")
    win.resize(900, 700)
    lay = QtWidgets.QVBoxLayout(win)
    view = QtWidgets.QTextBrowser()
    view.setOpenExternalLinks(True)
    view.setMarkdown(text)
    lay.addWidget(view)
    note = QtWidgets.QLabel(DRAFT_NOTE)
    note.setWordWrap(True)
    lay.addWidget(note)
    win.show()


COMMANDS = {
    "Aedis_Verify": Verify(),
    "Aedis_VerifyMasonry": VerifyMasonry(),
    "Aedis_VerifyIfc": VerifyIfc(),
    "Aedis_SignIn": SignIn(),
    "Aedis_ShowReport": ShowReport(),
    "Aedis_ClearResults": ClearResults(),
    "Aedis_Privacy": Privacy(),
    "Aedis_SignOut": SignOut(),
    "Aedis_Mode": Mode(),
    "Aedis_ForgetChanges": ForgetChanges(),
}


def register_commands() -> list[str]:
    for name, cmd in COMMANDS.items():
        Gui.addCommand(name, cmd)
    return list(COMMANDS)


__all__ = [
    "COMMANDS",
    "EDITS_KEY",
    "LoadsDialog",
    "MasonryDialog",
    "ask_consent",
    "kept_edits",
    "register_commands",
]
_ = QtGui  # FreeCAD's Qt wrapper exposes QtGui too; kept for older FreeCAD versions
