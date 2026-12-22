# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""A copy of an IFC file without personal data, made on this computer before the file is
sent to Aedis ("Check from IFC file"). What is removed:

* addresses: street, town, region, postal code, telephone, e-mail, web pages; the country
  is kept as its ISO code (it picks the design code);
* people and organisations (names, identifiers, roles), so the owner history no longer
  names anyone; the file header's author, organisation and authorisation;
* the latitude, longitude and land title number of the site (the elevation is kept: it
  sets the snow load);
* the names, descriptions, long names and object types of every object (beams, walls,
  storeys, spaces...; the project is named "project"): the GlobalIds are kept to put the
  results back on the right objects;
* free-text property values (labels, texts, identifiers), except the exposure class, the
  strength class and the fire rating; numbers, booleans, enumerations, quantities and the
  Aedis property sets are kept;
* document, classification and library references, text annotations.

A space keeps only the EN 1991-1-1 use category its type and names suggest (as the
name "Aedis use category B"), so the server can still propose it.

Materials and profiles keep their names (the concrete class and steel section are read
from them). Nothing else is changed.
"""

from __future__ import annotations

import contextlib
from typing import Any

from .context import country_code, space_category

__all__ = ["KEEP_TEXT", "hints", "sanitize"]

#: free-text properties kept (technical values the check reads)
KEEP_TEXT = frozenset({"ExposureClass", "StrengthClass", "FireRating"})
_TEXT_TYPES = ("IfcLabel", "IfcText", "IfcIdentifier")
_ADDRESS = ("Purpose", "Description", "UserDefinedPurpose", "InternalLocation",
            "AddressLines", "PostalBox", "Town", "Region", "PostalCode")  # fmt: skip
_TELECOM = ("TelephoneNumbers", "FacsimileNumbers", "PagerNumber", "ElectronicMailAddresses",
            "WWWHomePageURL", "MessagingIDs")  # fmt: skip
_PERSON = ("Identification", "Id", "FamilyName", "GivenName", "MiddleNames", "PrefixTitles",
           "SuffixTitles", "Roles", "Addresses")  # fmt: skip
_ORG = ("Identification", "Id", "Description", "Roles", "Addresses")
_REFS = ("IfcExternalReference", "IfcDocumentInformation", "IfcLibraryInformation",
         "IfcClassification", "IfcApproval")  # fmt: skip


def _set(ent: Any, attrs: tuple[str, ...], value: Any = None) -> int:
    n = 0
    for a in attrs:
        if hasattr(ent, a) and getattr(ent, a) not in (None, (), ""):
            try:
                setattr(ent, a, value)
                n += 1
            except Exception:  # a required attribute: blank it
                with contextlib.suppress(Exception):
                    setattr(ent, a, "" if isinstance(getattr(ent, a), str) else value)
    return n


def _types(f: Any, name: str) -> list[Any]:
    try:
        return list(f.by_type(name))
    except RuntimeError:  # not in this schema
        return []


def _space_texts(sp: Any) -> list[str]:
    texts = [getattr(sp, a, None) for a in ("Name", "LongName", "ObjectType", "Description",
                                            "PredefinedType")]  # fmt: skip
    texts = [t for t in texts if t not in ("USERDEFINED", "NOTDEFINED")]
    for rel in getattr(sp, "IsDefinedBy", None) or []:
        pset = getattr(rel, "RelatingPropertyDefinition", None)
        for p in getattr(pset, "HasProperties", None) or []:
            if p.is_a("IfcPropertySingleValue") and p.Name == "OccupancyType" and p.NominalValue:
                texts.append(str(p.NominalValue.wrappedValue))
    return [t for t in texts if t]


def hints(path: str) -> dict[str, Any]:
    """{"site": {country, elevation_m}, "use_categories": [...]} of an IFC file, for the
    loads dialog (as :func:`freecad.aedis.context.document_hints`)."""
    import ifcopenshell
    import ifcopenshell.util.unit

    f = ifcopenshell.open(path)
    site: dict[str, Any] = {}
    for a in _types(f, "IfcPostalAddress"):
        if cc := country_code(a.Country):
            site["country"] = cc
            break
    sites = _types(f, "IfcSite")
    if sites and sites[0].RefElevation:
        scale = ifcopenshell.util.unit.calculate_unit_scale(f)  # metres per unit
        site["elevation_m"] = round(float(sites[0].RefElevation) * scale, 3)
    cats = {c for sp in _types(f, "IfcSpace") if (c := space_category(*_space_texts(sp)))}
    out: dict[str, Any] = {}
    if site:
        out["site"] = site
    if cats:
        out["use_categories"] = sorted(cats)
    return out


def sanitize(src: str, dst: str) -> dict[str, int]:
    """Write the cleaned copy of the IFC file ``src`` to ``dst``; counts of what was
    removed."""
    import ifcopenshell

    f = ifcopenshell.open(src)
    count = {"addresses": 0, "people and organisations": 0, "names and descriptions": 0,
             "text properties": 0, "references": 0, "site location": 0}  # fmt: skip
    for a in _types(f, "IfcPostalAddress"):
        count["addresses"] += _set(a, _ADDRESS)
        if a.Country:
            a.Country = country_code(a.Country)
    for a in _types(f, "IfcTelecomAddress"):
        count["addresses"] += _set(a, (*_TELECOM, "Purpose", "Description", "UserDefinedPurpose"))
    for p in _types(f, "IfcPerson"):
        count["people and organisations"] += _set(p, _PERSON)
    for o in _types(f, "IfcOrganization"):
        count["people and organisations"] += _set(o, _ORG)
        if o.Name:
            o.Name = "organisation"
    for s in _types(f, "IfcSite"):
        count["site location"] += _set(s, ("RefLatitude", "RefLongitude", "LandTitleNumber"))
    cats = {sp.id(): space_category(*_space_texts(sp)) for sp in _types(f, "IfcSpace")}
    for e in [*_types(f, "IfcObject"), *_types(f, "IfcContext")]:
        count["names and descriptions"] += _set(e, ("Name", "Description", "LongName",
                                                    "ObjectType"))  # fmt: skip
        cat = cats.get(e.id())
        if cat:
            e.Name = f"Aedis use category {cat}"
        elif e.is_a("IfcContext"):
            e.Name = "project"
    for e in _types(f, "IfcRoot"):
        if not e.is_a("IfcPropertyDefinition"):
            count["names and descriptions"] += _set(e, ("Description",))
    aedis = {p.id() for ps in _types(f, "IfcPropertySet") if str(ps.Name or "").startswith("Aedis")
             for p in ps.HasProperties or []}  # fmt: skip
    for p in _types(f, "IfcPropertySingleValue"):
        v = p.NominalValue
        if v is None or v.is_a() not in _TEXT_TYPES or p.Name in KEEP_TEXT or p.id() in aedis:
            continue
        p.NominalValue = None
        count["text properties"] += 1
    for name in _REFS:
        for r in _types(f, name):
            count["references"] += _set(r, ("Location", "Identification", "ItemReference",
                                            "Name", "Description", "Source", "Publisher",
                                            "Specification"))  # fmt: skip
    for t in _types(f, "IfcTextLiteral"):
        t.Literal = ""
        count["references"] += 1
    for get in (lambda: f.header.file_name, lambda: f.wrapped_data.header.file_name):
        try:
            fn = get()
            fn.author, fn.organization, fn.authorization = ("",), ("",), ""
            break
        except Exception:  # header layout of another IfcOpenShell version
            continue
    f.write(dst)
    return count
