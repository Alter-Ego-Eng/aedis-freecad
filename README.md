# Aedis for FreeCAD

Check the beams and columns of a FreeCAD BIM model against the Eurocodes and national
design codes. The utilisation of every member is shown on the model, and a DRAFT report
gives each formula, the clause it comes from, the numbers put in and the result.

Every result is a DRAFT. The responsible engineer reviews it and signs it; Aedis never
signs for you.

## How it works

The calculations run on the Aedis server (https://mcp.aego.ai). The add-on:

1. reads the BIM `Structure` objects with IFC type Beam, Column or Member and a
   rectangular section;
2. asks you for the country, the supports and the floor loads;
3. sends the member geometry and these inputs to the server, which builds the analysis
   model, runs the analysis and checks every member;
4. writes the results onto the objects (group "Aedis" in the property editor), colours
   them by utilisation and shows the report.

Wind and earthquake loads are not included yet.

## What is sent, and when

Nothing is sent until you sign in, agree to the data notice and run a check. Then, for
each beam and column: its two end points, its width and depth, the concrete class found
in its material name (e.g. C30/37), its internal FreeCAD name and its IFC GlobalId; plus
the supports, loads and country you type. Object labels, the document name and other
objects are not sent.

The files are kept in your private Aedis workspace in the EU (Google Cloud, Belgium) and
deleted 90 days after they were last changed. They are never used to train AI models.
See the [privacy notice](https://mcp.aego.ai/privacy) and the
[terms of use](https://mcp.aego.ai/terms). "Aedis > Privacy" shows the notice again and
lets you withdraw your agreement.

## Install

FreeCAD 1.0 or later, with the BIM workbench. Until the add-on is in the FreeCAD Addon
Manager, clone this repository into your FreeCAD `Mod` folder and restart FreeCAD. Then
choose the Aedis workbench and run "Sign in to Aedis".

## Licence and support

LGPL-2.1-or-later (see `LICENSE`). The add-on holds no calculation code; the Aedis server
is a separate service with its own terms. Questions and problems:
https://github.com/Alter-Ego-Eng/aedis-freecad/issues or https://mcp.aego.ai/feedback.
