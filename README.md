# Aedis for FreeCAD

Check the beams and columns of a FreeCAD BIM model against the Eurocodes and national
design codes, and masonry buildings by pushover. The utilisation of every member is shown on the model, and a DRAFT report
gives each formula, the clause it comes from, the numbers put in and the result.

Every result is a DRAFT. The responsible engineer reviews it and signs it; Aedis never
signs for you.

## How it works

The calculations run on the Aedis server (https://mcp.aego.ai). The add-on:

1. reads the BIM `Structure` objects with IFC type Beam, Column or Member: concrete
   members with a rectangular section, and steel members drawn from FreeCAD's profiles
   (IPE, HEA, HEB, HEM, RHS, SHS, CHS); and concrete walls and slabs of constant
   thickness with a four-sided outline and rectangular openings (windows, doors,
   shafts). The concrete class or steel grade comes from the material name (e.g.
   "Concrete C30/37", "Steel S355"). A wall or slab with no concrete material is left
   out: it may be a partition; a masonry wall (material named masonry, brick, stone…) is
   listed as left out, since this check is for frames. Curved shapes are read too (see
   "Curved beams, walls, slabs and domes" below);
2. asks you for the country, the supports, the floor loads and, if you want them, the
   wind, the earthquake and the soil for the footings;
3. sends the member geometry and these inputs to the server, which builds the analysis
   model, runs the analysis and checks every member;
4. writes the results onto the objects (group "Aedis" in the property editor), colours
   them by utilisation and shows the report. If you gave the soil, it also draws the
   footings it sized as boxes in the group "Aedis footings (DRAFT)": green if they pass,
   red if they fail. "Clear results" removes them.

Wind (EN 1991-1-4, with the German or French annex where the country asks for it) acts on
the outer walls of the building's bounding box, as forces at each floor, from four
directions. Earthquake (EN 1998-1) is a response-spectrum analysis of the whole frame.
You give the site values (basic wind velocity, terrain, ground acceleration, ground type)
from your national maps: the add-on does not guess them.

Footings (EN 1997-1, with the national rules where Aedis has them): a square pad under
each column and a strip under each wall standing on the ground, each the smallest size
(5 cm steps) that the soil can carry in every load combination. You give the soil: sand
or gravel (friction angle) or clay (undrained shear strength), its weight and the depth
of the footings. Their reinforcement and settlement are not designed: the report says so.

Changes to the analysis model: if you (or your AI assistant, connected to the same Aedis
account) change the analysis model on the server — extra loads, other supports, a hinge,
another section — the next check from FreeCAD picks those changes up, keeps them in the
FreeCAD document and applies them again to the model rebuilt from your drawing. Beams and
columns are recognised by their FreeCAD object, nodes by their position. The message
after each check lists the changes applied; "Forget the changes to the analysis model"
starts again from the drawing alone. A change that no longer fits the drawing (the beam
was deleted, the node moved) stops the check and names the change.

Drawing the changes: when those changes resize, re-profile, move, add or remove beams and
columns, the add-on lists them after the check and asks whether to draw them in FreeCAD.
Nothing changes in your model unless you say yes; then every change is drawn in one step
that Edit > Undo takes back, and the geometry changes leave the kept list (the loads and
supports stay). Plain BIM structure boxes and members drawn from FreeCAD's steel profiles
are redrawn; if one change cannot be drawn (a member with additions or subtractions, a
profile FreeCAD has no preset for, a member the analysis split), nothing is drawn and the
list says what to change by hand. Concrete slabs and walls are redrawn too: a new
thickness (BIM walls and plain BIM structure boxes, keeping the middle surface), openings
added in the analysis model (cut with a hidden box, which a later change can take out
again), a new slab or wall (a BIM structure box), and one removed in the analysis model
(deleted). A slab or wall moved in the analysis model (its four corners by the same
amount) is moved with its openings, windows and doors; an opening made by a window or
door object is removed by deleting that object; a new four-sided slab or wall that is not
a rectangle is drawn from its outline. A slab or wall reshaped or turned is listed to
change by hand. Curved walls, slabs and domes: see below.

## Curved beams, walls, slabs and domes

The add-on reads these curved shapes; anything else curved is listed as left out, with
the reason.

- **Curved concrete beams**: ring beams and beams curved in plan, and arches, drawn as a
  BIM structure whose solid is a rectangular section swept along a circular arc. Set the
  two end points of its axis (the structure's Nodes) yourself. Curved steel members do
  not come from FreeCAD (FreeCAD 1.0 builds them flat without its interface): send them
  through an IFC file.
- **Curved walls**: a vertical wall on a circular arc, with openings that are rectangles in
  angle and height (windows, doors).
- **Slabs curved in plan**: a level slab with four sides, each straight or a circular arc.
  Openings are read only in an annular sector (two arcs about one centre and two radial
  sides), and must be polar rectangles about the same centre.
- **Domes**: a shell between two concentric spheres with plane sides, its outer face
  bounded by four circular arcs, no openings. The server checks that the surface it builds
  through the edges and the top stays within 5 mm of the dome.

On the server, curved members and surfaces get curved elements, and prestressing tendons
can run in the concrete ones. Some checks stay with the engineer and the report says so: punching shear on domes
(the Eurocode rules are written for flat slabs), and shear, boundary elements and
ductility of curved walls. For the bars of curved beams, the report checks the outward
pull of the bars (EN 1992-1-1 §8.3 with the links as ties) and asks the engineer for a
strut-and-tie design when it fails.

Drawing the changes works for these shapes too: a curved wall, slab or dome added in the
analysis model is drawn as a solid (a BIM wall, or a BIM structure); one whose thickness or
openings changed, or that was moved as a whole, has its solid rebuilt about the same
middle surface. This needs a BIM wall or structure on a plain solid, with no windows,
doors or cuts; a slab extruded from its outline only takes a new thickness this way.
Openings are drawn in curved walls and in annular-sector slabs, not in domes; anything
else is listed to change by hand.

## Masonry buildings

"Aedis > Check the masonry building" reads the BIM walls whose material name says
masonry, brick, block or stone (also muratura, maçonnerie, Mauerwerk…). Walls stacked on
the same line become one wall with a floor at the top of each piece (and a thickness per
storey); doors and windows become openings. A dialog asks for what the drawing does not
say, with no default value: the masonry of each material (for existing Italian masonry,
the Circolare 2019 Table C8.5.I type and the knowledge level; otherwise your own
strength, moduli, shear strength and unit weight), the floor type (rigid, or timber with
your E1 and E2), the floor and roof loads and the earthquake (NTC 2018 in Italy, EN
1998-1 elsewhere). Each level gets one floor over the plan rectangle of the walls that
reach it, the top one being the roof. The server runs the pushover of the walls
(equivalent frame, capacity curves, N2 verification, safety index ζ_E) and returns a
DRAFT report. Ring beams, tie-rods and other changes can then be made on the model with
an AI client.

## Check from an IFC file

"Aedis > Check from IFC file" checks an IFC file directly, without converting it to
FreeCAD objects: the file of the open NativeIFC model, or one you pick. Aedis then reads
everything it can from the IFC: the beams, columns, slabs and walls (also mapped, clipped
and L-shaped ones), the country and site elevation, the roof slabs, the concrete cover,
exposure and strength class of Pset_ConcreteElementGeneral, and the EN 1991-1-1 use
category the spaces suggest (proposals you confirm in the loads dialog). The results
colour the NativeIFC objects by their GlobalId.

Before anything is sent, the add-on writes next to the file a copy without personal data
(`<name>.aedis-clean.ifc`): no address but the country code, no people or organisations,
no author in the file header, no site latitude, longitude or land title number, no names,
descriptions or long names of objects (a space keeps only its use category, as "Aedis use
category B"), no free-text properties except exposure class, strength class and fire
rating, no document or classification references. It tells you what was removed and asks
before sending the copy; you can open it first. Up to 25 MB. In local mode the original
file is read on the computer and nothing is sent.

## What is sent, and when

Nothing is sent until you sign in, agree to the data notice and run a check. Then, for
each beam and column: its two end points, its width and depth (or, for steel, the
profile name and the direction of its web), the concrete class or steel grade found in
its material name (e.g. C30/37, S355), its internal FreeCAD name and its IFC GlobalId; for
each concrete wall and slab: the four corners of its middle surface, its thickness, two
opposite corners of each opening, the concrete class, its internal name and GlobalId (for a
curved one also the middle point of each curved edge, and for a dome its top point and
points on its middle surface); for
the masonry check, each masonry wall: its plan line, base and top, thickness, the place
of each door and window, its internal name, and the masonry values you give (not the
material name); plus
the supports, loads, soil data and country you type, and the changes to the analysis model
kept in the document (made earlier on your Aedis workspace); for "Check from IFC file",
the copy of the IFC file without personal data described above. Object labels, the
document name and other objects are not sent.

The files are kept in your private Aedis workspace in the EU (Google Cloud, Belgium) and
deleted 90 days after they were last changed. They are never used to train AI models.
See the [privacy notice](https://mcp.aego.ai/privacy) and the
[terms of use](https://mcp.aego.ai/terms). "Aedis > Privacy" shows the notice again and
lets you withdraw your agreement.

## Offline use (in-house installations)

On computers without internet, the same commands can run on the computer itself, where
the Aedis library is installed in FreeCAD's Python (licensed in-house installations; the
library is not part of this add-on; the in-house offline package installs it into
FreeCAD's user folder, `AedisLib`). Choose "Aedis > Where checks run > On this computer".
Then nothing is sent and no sign-in is needed; the files go to a folder next to the
FreeCAD document (`<name>_aedis/`).

To build and install the offline package locally or link `AedisLib` for live development,
see the [Local Installation & Development Guide](../../docs/LOCAL_INSTALL.md).

## Install

FreeCAD 1.0 or later, with the BIM workbench. Until the add-on is in the FreeCAD Addon
Manager (planned for January 2027):

1. Download this add-on: green **Code** button above, then **Download ZIP**.
2. Find your FreeCAD `Mod` folder. In FreeCAD, open **View → Panels → Python console** and
   type `App.getUserAppDataDir()`: the `Mod` folder is inside the folder it shows (create
   it if it is not there).
3. Unzip the download into the `Mod` folder, so that you get `Mod/aedis-freecad-main/`.
4. Restart FreeCAD, choose the **Aedis** workbench and run **Sign in to Aedis**.

With git you can instead clone this repository into the `Mod` folder.

## Licence and support

LGPL-2.1-or-later (see `LICENSE`). The add-on holds no calculation code; the Aedis server
is a separate service with its own terms. Questions and problems:
https://github.com/Alter-Ego-Eng/aedis-freecad/issues or https://mcp.aego.ai/feedback.
