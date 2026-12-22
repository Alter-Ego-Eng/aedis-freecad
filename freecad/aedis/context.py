# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""What the BIM model already says around the structure, read in FreeCAD and sent as codes
and numbers only (the Aedis server's "context hints"):

* per beam, column, slab or wall: the nominal cover (``Pset_ConcreteElementGeneral``:
  ``ConcreteCoverAtMainBars`` for slabs and walls, ``ConcreteCoverAtLinks`` for beams and
  columns, else ``ConcreteCover``; a value below 1 is taken in metres, else in mm) and, for
  slabs and walls, the EN 206 exposure classes found in ``ExposureClass`` (e.g. "XC4,
  XF1"); a slab whose PredefinedType is ROOF is flagged as a roof (roof loads and snow);
* the country of the BIM site, sent as its ISO code (the address itself is not sent),
  and the site elevation in metres (it picks ψ for snow);
* the use categories of EN 1991-1-1 Table 6.1 that the spaces' types and names suggest
  (only the letters are sent: never the names).

The properties are read from the IFC properties FreeCAD keeps on each object
(``IfcProperties``: "Name;;Pset" → "Type;;Value", or "Name" → "Pset;;Type;;Value").
"""

from __future__ import annotations

import re
from typing import Any

#: country names (lower case, several languages) → ISO 3166 alpha-2
COUNTRY_NAMES: dict[str, str] = {
    **{k: "IT" for k in ("italy", "italia", "italien", "italie", "ita")},
    **{k: "DE" for k in ("germany", "deutschland", "germania", "allemagne", "alemania", "deu")},
    **{k: "FR" for k in ("france", "francia", "frankreich", "fra")},
    **{k: "ES" for k in ("spain", "españa", "espana", "spagna", "spanien", "espagne", "esp")},
    **{k: "FI" for k in ("finland", "suomi", "finlandia", "finnland", "finlande", "fin")},
    **{k: "SE" for k in ("sweden", "sverige", "svezia", "schweden", "suède", "suecia", "swe")},
    **{k: "DK" for k in ("denmark", "danmark", "danimarca", "dänemark", "danemark",
                         "dinamarca", "dnk")},
    **{k: "GB" for k in ("united kingdom", "uk", "great britain", "england", "scotland",
                         "wales", "regno unito", "vereinigtes königreich", "royaume-uni",
                         "reino unido", "gbr")},
    **{k: "IE" for k in ("ireland", "irlanda", "irland", "irlande", "éire", "irl")},
    **{k: "AT" for k in ("austria", "österreich", "autriche", "aut")},
    **{k: "CH" for k in ("switzerland", "schweiz", "suisse", "svizzera", "suiza", "che")},
    **{k: "NL" for k in ("netherlands", "nederland", "paesi bassi", "niederlande", "pays-bas",
                         "países bajos", "nld")},
    **{k: "BE" for k in ("belgium", "belgië", "belgique", "belgio", "belgien", "bélgica", "bel")},
    **{k: "PT" for k in ("portugal", "portogallo", "prt")},
    **{k: "CY" for k in ("cyprus", "cipro", "zypern", "chypre", "chipre", "κύπρος", "cyp")},
    **{k: "GR" for k in ("greece", "grecia", "griechenland", "grèce", "ελλάδα", "grc")},
    **{k: "PL" for k in ("poland", "polska", "polonia", "polen", "pologne", "pol")},
    **{k: "NO" for k in ("norway", "norge", "norvegia", "norwegen", "norvège", "noruega", "nor")},
    **{k: "CA" for k in ("canada", "can")},
    **{k: "US" for k in ("united states", "usa", "united states of america", "stati uniti",
                         "vereinigte staaten", "états-unis", "estados unidos")},
    **{k: "IN" for k in ("india", "indien", "inde", "ind")},
    **{k: "MX" for k in ("mexico", "méxico", "messico", "mexiko", "mexique", "mex")},
    **{k: "SM" for k in ("san marino", "smr")},
    **{k: "VA" for k in ("vatican", "città del vaticano", "vatican city")},
}

#: EN 1991-1-1 Table 6.1 use categories → keywords (lower case; whole words, plurals in
#: -s, -es, -e, -en, -i, -n allowed)
USE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "F": ("parking", "garage", "car park", "carpark", "autorimessa", "box auto", "tiefgarage",
          "stellplatz", "aparcamiento", "estacionamiento", "parcheggio"),
    "E": ("storage", "store room", "storeroom", "warehouse", "archive", "depot", "deposito",
          "magazzino", "archivio", "lager", "archiv", "entrepôt", "entrepot", "stockage",
          "réserve", "almacén", "almacen", "archivo", "library stack"),
    "D": ("shop", "retail", "sales", "supermarket", "negozio", "vendita", "commerciale",
          "laden", "verkauf", "geschäft", "magasin", "boutique", "commerce", "tienda",
          "comercio"),
    "C": ("assembly", "meeting", "conference", "classroom", "class room", "lecture",
          "auditorium", "school", "restaurant", "canteen", "cafeteria", "café", "cafe", "bar",
          "church", "theatre", "theater", "cinema", "gym", "gymnasium", "sport", "museum",
          "exhibition", "lobby", "waiting", "aula", "riunioni", "scuola",
          "mensa", "ristorante", "chiesa", "teatro", "palestra", "museo", "attesa",
          "versammlung", "besprechung", "klassenzimmer", "hörsaal", "schule", "kantine",
          "kirche", "turnhalle", "ausstellung", "réunion", "classe", "école",
          "cantine", "église", "théâtre", "gymnase", "reunión", "aula", "escuela",
          "comedor", "iglesia"),
    "B": ("office", "ufficio", "uffici", "büro", "buero", "bureau", "oficina",
          "despacho"),
    "A": ("residential", "dwelling", "apartment", "flat", "bedroom", "living", "kitchen",
          "bathroom", "bath", "toilet", "wc", "hotel room", "ward", "abitazione",
          "residenziale", "appartamento", "alloggio", "camera", "soggiorno", "cucina",
          "bagno", "letto", "wohnen", "wohnung", "wohnzimmer", "schlafzimmer", "küche",
          "kueche", "bad", "kinderzimmer", "logement", "appartement", "chambre", "séjour",
          "sejour", "cuisine", "salle de bain", "vivienda", "dormitorio", "cocina", "baño",
          "salón", "salon"),
}
#: categories in the order a match is tried (the more specific first)
ORDER = ("F", "E", "D", "C", "B", "A")
EXPOSURE_RE = re.compile(r"\bX(?:0|C[1-4]|D[1-3]|S[1-3]|F[1-4]|A[1-3])\b")
PSET = "Pset_ConcreteElementGeneral"


def space_category(*texts: Any) -> str | None:
    """EN 1991-1-1 category the texts of a space suggest, or None."""
    words = " ".join(str(t) for t in texts if t).lower()
    if m := re.search(r"\baedis use category ([a-h])\b", words):  # a cleaned IFC copy
        return m.group(1).upper()
    for cat in ORDER:
        for kw in USE_KEYWORDS[cat]:
            if re.search(r"(?<![a-zà-ÿ])" + re.escape(kw) + r"(?:s|es|e|en|i|n)?(?![a-zà-ÿ])",
                         words):  # fmt: skip
                return cat
    return None


def country_code(text: Any) -> str | None:
    """ISO 3166 alpha-2 code of a country name or code, or None."""
    t = str(text or "").strip().lower()
    if not t:
        return None
    if t in COUNTRY_NAMES:
        return COUNTRY_NAMES[t]
    if re.fullmatch(r"[a-z]{2}", t) and t.upper() in set(COUNTRY_NAMES.values()):
        return t.upper()
    return None


def ifc_properties(obj: Any) -> dict[tuple[str, str], str]:
    """{(pset, name): value text} of an object's IfcProperties map."""
    out: dict[tuple[str, str], str] = {}
    raw = getattr(obj, "IfcProperties", None)
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        name, _, pset = str(key).partition(";;")
        parts = str(value).split(";;")
        if len(parts) == 3:
            pset, val = parts[0], parts[2]
        elif len(parts) == 2:
            val = parts[1]
        else:
            val = parts[0]
        if pset:
            out[(pset, name)] = val
    return out


def _number(text: str | None) -> float | None:
    try:
        v = float(str(text).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    return v if v > 0 and v == v and v != float("inf") else None


def item_hints(obj: Any, surface: bool) -> dict[str, Any]:
    """cover_mm, exposure_classes (surfaces) and roof (slabs) of one object."""
    p = ifc_properties(obj)
    out: dict[str, Any] = {}
    keys = (("ConcreteCoverAtMainBars", "ConcreteCover") if surface
            else ("ConcreteCoverAtLinks", "ConcreteCover"))  # fmt: skip
    for k in keys:
        v = _number(p.get((PSET, k)))
        if v is not None:
            mm = v * 1000.0 if v < 1.0 else v
            if 5.0 <= mm <= 150.0:
                out["cover_mm"] = round(mm, 3)
                break
    if surface:
        ex = str(p.get((PSET, "ExposureClass")) or "").upper()
        found = EXPOSURE_RE.findall(ex.replace(" ", "")) or EXPOSURE_RE.findall(ex)
        if found:
            out["exposure_classes"] = list(dict.fromkeys(found))
        if str(getattr(obj, "PredefinedType", "") or "").upper() == "ROOF":
            out["roof"] = True
    return out


def document_hints(doc: Any) -> dict[str, Any]:
    """{"site": {country, elevation_m}, "use_categories": [...]} of a document (empty
    entries left out)."""
    out: dict[str, Any] = {}
    site: dict[str, Any] = {}
    cats: set[str] = set()
    seen_site = False
    for obj in doc.Objects:
        kind = getattr(getattr(obj, "Proxy", None), "Type", None)
        if kind == "Site" and not seen_site:  # the first site
            seen_site = True
            cc = country_code(getattr(obj, "Country", None))
            if cc:
                site["country"] = cc
            el = getattr(obj, "Elevation", None)
            v = float(getattr(el, "Value", el)) if el is not None else 0.0
            if v:
                site["elevation_m"] = round(v / 1000.0, 3)  # FreeCAD lengths in mm
        elif kind == "Space":
            texts = [getattr(obj, a, None) for a in ("SpaceType", "LongName", "Label",
                                                     "Description")]  # fmt: skip
            cat = space_category(*[t for t in texts if t and t != "Undefined"])
            if cat:
                cats.add(cat)
    if site:
        out["site"] = site
    if cats:
        out["use_categories"] = sorted(cats)
    return out
