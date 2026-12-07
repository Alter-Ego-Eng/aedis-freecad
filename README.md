# Aedis for FreeCAD

Check the beams and columns of a FreeCAD BIM model against the Eurocodes and national
design codes. The utilisation of every member is shown on the model, and a DRAFT report
gives each formula, the clause it comes from, the numbers put in and the result.

Every result is a DRAFT. The responsible engineer reviews it and signs it; Aedis never
signs for you.

## How it works

The calculations run on the Aedis server (https://mcp.aego.ai). The add-on:

1. reads the BIM `Structure` objects with IFC type Beam, Column or Member: concrete
   members with a rectangular section, and steel members drawn from FreeCAD's profiles
   (IPE, HEA, HEB, HEM, RHS, SHS, CHS); and concrete walls and slabs that are plain
   boxes (no openings yet). The concrete class or steel grade comes from the material
   name (e.g. "Concrete C30/37", "Steel S355"). A wall or slab with no concrete material
   is left out: it may be a partition;
2. asks you for the country, the supports, the floor loads and, if you want them, the
   wind and the earthquake;
3. sends the member geometry and these inputs to the server, which builds the analysis
   model, runs the analysis and checks every member;
4. writes the results onto the objects (group "Aedis" in the property editor), colours
   them by utilisation and shows the report.

Wind (EN 1991-1-4, with the German or French annex where the country asks for it) acts on
the outer walls of the building's bounding box, as forces at each floor, from four
directions. Earthquake (EN 1998-1) is a response-spectrum analysis of the whole frame.
You give the site values (basic wind velocity, terrain, ground acceleration, ground type)
from your national maps: the add-on does not guess them.

## What is sent, and when

Nothing is sent until you sign in, agree to the data notice and run a check. Then, for
each beam and column: its two end points, its width and depth (or, for steel, the
profile name and the direction of its web), the concrete class or steel grade found in
its material name (e.g. C30/37, S355), its internal FreeCAD name and its IFC GlobalId; for
each concrete wall and slab: the four corners of its middle surface, its thickness, the
concrete class, its internal name and GlobalId; plus the supports, loads and country you
type. Object labels, the document name and other
objects are not sent.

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
