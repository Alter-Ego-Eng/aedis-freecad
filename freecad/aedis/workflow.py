# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""One verification, on the Aedis server or on this computer (local mode), without
the GUI:

1. upload the member list to the user's private Aedis workspace;
2. ``project_from_members``: the server builds the analysis model (supports, floor
   loads, wind, load combinations of the country's design code);
3. ``project_edit``: the changes made to the analysis model (loads, supports, releases,
   sections…) replayed on the rebuilt model. They are kept in the FreeCAD document; the
   changes made since the last run with an AI client on the model of this workspace are
   picked up first, so a rebuild from the FreeCAD geometry does not lose them. Members
   are named by their FreeCAD object and nodes by position (register EDIT-01);
4. ``frame3d_verify``: 3D analysis and member checks for every combination, and the
   earthquake when the user gave it (EN 1998-1 response spectrum);
5. read the DRAFT report back; with kept changes, also the edited model, so that the
   members it moved, resized, added or removed can be redrawn in FreeCAD once the user
   agrees (:mod:`freecad.aedis.redraw`, register EDIT-02).

The files are named after a digest of what was sent, so running the same check again
gets the saved result from the server instead of a new calculation.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

#: Load inputs of ``project_from_members`` the dialog asks for, with their defaults.
LOAD_DEFAULTS: dict[str, Any] = {
    "country": "",
    "supports": "fixed",
    "slab_g1_kN_m2": 0.0,
    "g2_kN_m2": 0.0,
    "q_kN_m2": 0.0,
    "use_category": "A",
    "roof_g2_kN_m2": None,
    "roof_q_kN_m2": 0.0,
    "snow_kN_m2": 0.0,
    "altitude_m": 0.0,
    "slab_span": "auto",
    "wind_v_b0_m_s": None,
    "wind_terrain": None,
    #: EN 1998-1 inputs of frame3d_verify: {a_gR [g], ground, importance, q}, or None
    "seismic": None,
    #: soil of frame3d_foundations: {phi_k_deg and c_k_kPa, or cu_k_kPa; gamma_soil_kN_m3,
    #: depth_m}, or None for no footings
    "foundations": None,
}
#: terrain categories of the wind, per national annex (the country picks it)
WIND_TERRAINS: dict[str, list[str]] = {
    "DE": ["inland", "coast", "north_sea_islands", "I", "II", "III", "IV"],
    "FR": ["0", "II", "IIIa", "IIIb", "IV"],
    "": ["0", "I", "II", "III", "IV"],
}


def folder(members: dict[str, Any], loads: dict[str, Any],
           edits: list[dict[str, Any]] | None = None) -> str:  # fmt: skip
    """Workspace folder for this model, these loads and these model changes (same
    inputs, same folder)."""
    data: dict[str, Any] = {"members": members, "loads": loads}
    if edits:
        data["edits"] = edits
    text = json.dumps(data, sort_keys=True)
    return f"freecad/{hashlib.sha256(text.encode()).hexdigest()[:16]}"


def model_edits(model_json: str) -> list[dict[str, Any]]:
    """Every change recorded in a model's edit log, oldest first, as replayable
    operations (members by FreeCAD object, nodes by position)."""
    log = json.loads(model_json).get("edit_log") or []
    return [op for rec in log for op in rec.get("ops") or []]


def pick_up_edits(cloud: Any, base: str, kept: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The kept changes plus those made since on the model of folder ``base`` (with an AI
    client): the model's log starts with the replayed kept ones."""
    try:
        now = model_edits(cloud.read(f"{base}/model.json"))
    except Exception:  # no model yet, or unreadable: keep what the document has
        return kept
    return now if len(now) > len(kept) and now[: len(kept)] == kept else kept


def run(
    cloud: Any,
    members: dict[str, Any],
    loads: dict[str, Any],
    progress: Callable[[str], None] = lambda _m: None,
    edits: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the steps above; returns the build report, the verification result, the
    report text, the disclaimer sent by the server and the model changes to keep in the
    document (``edits``)."""
    unknown = set(loads) - set(LOAD_DEFAULTS)
    if unknown:
        raise ValueError(f"unknown load inputs: {sorted(unknown)}")
    args = {k: v for k, v in loads.items() if v is not None and v != ""}
    kept = list(edits or [])
    kept = pick_up_edits(cloud, folder(members, args, kept), kept)
    base = folder(members, args, kept)
    seismic = args.pop("seismic", None)
    soil = args.pop("foundations", None)
    progress("Preparing the beams and columns…")
    cloud.upload(json.dumps(members), f"{base}/members.json")
    progress("Building the analysis model…")
    built = cloud.call(
        "project_from_members",
        {"members_path": f"{base}/members.json", "project_path": f"{base}/model.json", **args},
    )
    changes: list[str] = []
    if kept:
        progress("Applying your changes to the model…")
        ed = cloud.call(
            "project_edit",
            {"project_path": f"{base}/model.json", "edits": kept,
             "note": "changes kept in the FreeCAD document, replayed after the rebuild"},
        )  # fmt: skip
        changes = list((ed.get("result") or {}).get("changes") or [])
    #: the edited analysis model, to redraw its geometry changes in FreeCAD (EDIT-02)
    model = cloud.read(f"{base}/model.json") if kept else None
    progress("Analysing and checking every member (this can take a few minutes)…")
    ver = cloud.call(
        "frame3d_verify",
        {
            "project_path": f"{base}/model.json",
            "report_path": f"{base}/report.md",
            "detail": "full",
            **({"seismic": seismic} if seismic else {}),
        },
    )
    res = ver["result"]
    progress("Reading the DRAFT report…")
    report = cloud.read(res["report_path"])
    found = None
    if soil:
        progress("Sizing the footings…")
        fnd = cloud.call(
            "frame3d_foundations",
            {"project_path": f"{base}/model.json", "report_path": f"{base}/foundations.md", **soil},
        )
        found = fnd["result"]
        report += "\n\n" + cloud.read(found["report_path"])
    return {
        "build": built["result"],
        "verification": res,
        "foundations": found,
        "report": report,
        "disclaimer": ver.get("disclaimer", ""),
        "cached": bool(ver.get("cached")),
        "edits": kept,
        "changes": changes,
        "model": model,
    }
