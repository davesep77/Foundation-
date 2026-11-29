# EC7 + EC2 ETABS Foundation Design Suite — v3

Takes CSI ETABS base reactions and designs every foundation type in the Eurocode 7 guide:
isolated pads, combined, strap, strip, raft (2D FEM) and **piles + pile caps**. It checks **every ETABS load combination on its own**
and writes a clause-referenced **HTML calculation report**, plus the Excel workbook, bar bending schedule and DXF drawings from v2.

## Run it

Double-click `run_app.bat`, or:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
streamlit run app.py
```

Tests (18 checks, including both worked examples from the EC7 guide):

```powershell
python tests/test_suite.py
```

## Getting loads out of ETABS

**Option A — Excel export (works anywhere):**
1. ETABS: *Display > Show Tables*.
2. Tick *Analysis > Results > Joint Output > Reactions > Joint Reactions*, and for coordinates and column sizes also
   *Model > Objects > Point Object Connectivity*, *Column Object Connectivity*,
   *Frame Assignments - Section Properties*, *Frame Section Property Definitions - Concrete Rectangular*.
3. Select the load combinations (or just the load cases Dead, SDL, Live, EQX ...).
4. *File > Export to Excel*. Upload the workbook in the app sidebar.

The title row, units row (N, kN, kgf, tonf, kip / mm, m, ft ...) and Step Type Max/Min rows are handled automatically.
A sample in the real format is in `sample_etabs_export.xlsx`.

**Option B — live COM connection** (Windows, ETABS open with analysis run): sidebar > *Live CSI ETABS COM Connection*.
This works only when the app runs on the same Windows PC as ETABS. It is hidden in the web (Streamlit Cloud) version.

**Option C — bridge for the web version:** on your PC, with the model open and analysed in ETABS:

```powershell
pip install comtypes pandas openpyxl
python etabs_bridge.py
```

It writes one Excel file in the ETABS export format; upload it in the web app.
For a raft on area springs (no point supports), add `--raft-story "1st Basement"`. That exports the column and wall forces at the raft top, with wall joints flagged.

## Load sets

In the *ETABS data* tab every combination gets a type:

| Type | Used for | Example |
|---|---|---|
| SLS | bearing pressure, no-gapping, settlement | G+Q |
| SLS_QP | long-term settlement | G+0.3Q |
| ULS_A1 | DA1-C1, DA2, DA3 and all structural design | 1.35G+1.5Q |
| ULS_A2 | DA1-C2 | 1.0G+1.3Q |
| ULS_SEIS | seismic | G+0.3Q±E |
| G | favourable permanent load for sliding and uplift | 1.0G |

If you export **load cases** instead of combinations, the *Build Eurocode combinations* panel assigns G / Q / W / E roles and
generates all EN 1990 + EN 1997-1 Annex A sets (A1, A2, SLS, QP, G-only, wind ±, seismic ±).

Sign convention: P = ETABS FZ reaction (load down on the footing); e_x = −MY_reaction / P; e_y = MX_reaction / P.

## What changed from v2

- Reads real ETABS table exports (v2 could only read a hand-made flat CSV).
- Each footing is checked for every load set and every DA factor set, instead of mixing the max P of one combo with the max moments of another.
- Uplift (tension) at a support: UPL check (γG,stb = 0.9) plus top steel. v2 set tension to zero.
- Sliding uses φ'cv and the permanent load only (guide §3.4).
- **Raft FEM fixed:** v2's 1-point shear rule had hourglass modes that produced false soil tension and about 2.5× the peak pressure.
  v3 uses MITC4 shear. It now matches the closed-form Winkler plate solution (25.8 vs 25.9 kPa).
- New `pile_designer.py`: α/β method, ξ factors (Table A.10), R1–R4 for bored, driven and CFA piles (Tables A.6–A.8), DA1/DA2/DA3,
  tension, structural pile check (EC2 2.3.4.2 / 2.4.2.5), standard groups of 1–16 piles, and cap flexure, av-enhanced shear and punching.
- New `html_report.py`: summary with utilisation bars, items for the checking engineer, worked Annex D calculation and an all-load-set table.

## Not covered yet (verify separately)
Lateral pile capacity (Cl. 7.7), pile group settlement, layered-soil settlement, EN 1998-5 soil inertia.
All partial factors are the Annex A recommended values: check your National Annex.

## Raft workflow in the app
1. Load the forces. Upload the ETABS export, or `projects/<name>/foundation_load_sets.csv` for a raft on springs.
2. Sidebar: ks, q_allow and cover. Switch on *Basement above* when the raft is under a basement.
3. *Raft (2D FEM)* tab: enter the real raft outline and the thickness. To check a fixed thickness, set the min equal to the max. Press *Run*.
4. *Size thickenings*: sizes downstands where punching fails, and merges them into strips along grid lines.
   *Wall outlines*: upload the `.$et` / `.e2k` text model to draw the walls.
5. *Export & report*: download the raft DXF (plan, section, edge detail), the raft BBS (.xlsx) and the HTML report, which includes the thickenings.

## Project folders
Project inputs and results live in `projects/<name>/`. That folder is git-ignored, so client data stays on your machine.
A project script can rebuild everything from the ETABS forces: report, raft DXF and BBS.
For a raft on soil springs (no joint reactions), read the column and wall forces at the raft top through the ETABS API.
