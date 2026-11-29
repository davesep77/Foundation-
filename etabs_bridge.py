"""
etabs_bridge.py  -  run on YOUR Windows PC (where ETABS is installed), not on the cloud.

Reads the open ETABS model through the API and writes ONE Excel workbook in the ETABS
table-export format. Upload that workbook in the web app (sidebar > Upload ETABS Excel / CSV).

    python etabs_bridge.py                     # attach to the running ETABS, all combinations
    python etabs_bridge.py --out my_model.xlsx
    python etabs_bridge.py --cases             # also include load cases (for the EC combination builder)

Tables written (when present in the model):
  Joint Reactions, Point Object Connectivity, Column Object Connectivity,
  Frame Assignments - Section Properties, Frame Section Property Definitions - Concrete Rectangular / Circle
Units: kN, m (set through the API before reading).
Raft on area springs (no point supports)? Joint Reactions is then empty - use
`--raft-story "<storey above the raft>"` to export column and wall forces at the raft top instead.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from datetime import datetime

import numpy as np
import pandas as pd

TABLES = [
    "Joint Reactions",
    "Point Object Connectivity",
    "Column Object Connectivity",
    "Frame Assignments - Section Properties",
    "Frame Section Property Definitions - Concrete Rectangular",
    "Frame Section Property Definitions - Concrete Circle",
]
FORCE_COLS = {"FX", "FY", "FZ", "F1", "F2", "F3"}
MOMENT_COLS = {"MX", "MY", "MZ", "M1", "M2", "M3"}
LENGTH_COLS = {"X", "Y", "Z", "Depth", "Width", "t3", "t2", "Diameter", "Length", "GlobalX", "GlobalY", "GlobalZ"}


def connect():
    if sys.platform != "win32":
        raise SystemExit("etabs_bridge.py must run on the Windows PC where ETABS is installed.")
    try:
        import comtypes.client
    except ImportError:
        raise SystemExit("Install comtypes first:  pip install comtypes")
    helper = comtypes.client.CreateObject("ETABSv1.Helper").QueryInterface(comtypes.gen.ETABSv1.cHelper)
    try:
        obj = helper.GetObject("CSI.ETABS.API.ETABSObject")
    except Exception:
        raise SystemExit("No running ETABS found. Open the model in ETABS and run the analysis first.")
    sm = obj.SapModel
    sm.SetPresentUnits(6)  # kN, m, C
    return sm


def read_table(sm, key):
    try:
        res = sm.DatabaseTables.GetTableForDisplayArray(key, [], "All", 0, [], 0, [])
        fields, n, data = list(res[2]), int(res[3]), list(res[4])   # (FieldKeyList, TableVersion, FieldsKeysIncluded, NumberRecords, TableData, ret)
        if n == 0 or not fields:
            return None
        return pd.DataFrame(np.array(data, dtype=object).reshape(n, len(fields)), columns=fields)
    except Exception:
        return None


def units_row(cols):
    out = []
    for c in cols:
        if c in FORCE_COLS:
            out.append("kN")
        elif c in MOMENT_COLS:
            out.append("kN-m")
        elif c in LENGTH_COLS:
            out.append("m")
        else:
            out.append("")
    return out


def raft_top_forces(sm, story: str):
    """
    Column + wall element-joint forces at the bottom of `story` (raft top), returned as a Joint Reactions
    table (with a Kind column: column / wall) plus a coordinate table for those joints.
    """
    rows = []
    pts = sm.PointObj.GetAllPoints()
    zmap = {str(a): float(z) for a, z in zip(pts[1], pts[4])}
    xyz_obj = {str(a): (float(x), float(y), float(z)) for a, x, y, z in zip(pts[1], pts[2], pts[3], pts[4])}
    coords = {}
    fr = sm.FrameObj.GetAllFrames()
    zb = None
    for i in range(fr[0]):
        if str(fr[3][i]) != story:
            continue
        a, b = str(fr[4][i]), str(fr[5][i])
        if abs(zmap[a] - zmap[b]) < 0.5:
            continue
        bot = a if zmap[a] < zmap[b] else b
        zb = zmap[bot] if zb is None else min(zb, zmap[bot])
        res = sm.Results.FrameJointForce(str(fr[1][i]), 0)
        for k in range(res[0]):
            if str(res[3][k]) != bot and abs(_elm_z(sm, str(res[3][k])) - zmap[bot]) > 0.05:
                continue
            rows.append(_row(story, f"C{fr[1][i]}", bot, res, k, "column"))
            coords[bot] = xyz_obj[bot]
    names = sm.AreaObj.GetNameList()[1]
    for nm in names:
        try:
            if sm.AreaObj.GetDesignOrientation(nm)[0] != 1:
                continue
            res = sm.Results.AreaJointForceShell(nm, 0)
        except Exception:
            continue
        for k in range(res[0]):
            pe = str(res[3][k])
            if zb is not None and abs(_elm_z(sm, pe) - zb) > 0.05:
                continue
            key = "W" + pe
            rows.append(_row(story, key, key, res, k, "wall"))
            coords[key] = tuple(float(v) for v in _ELM[pe])
    df = pd.DataFrame(rows)
    if df.empty:
        return df, None
    keys = ["Story", "Joint Label", "Unique Name", "Output Case", "Case Type", "Step Type", "Kind"]
    df = df.groupby(keys, as_index=False, sort=False)[["FX", "FY", "FZ", "MX", "MY", "MZ"]].sum()
    cdf = pd.DataFrame([{"UniqueName": k, "Story": story, "Label": k, "X": v[0], "Y": v[1], "Z": v[2]}
                        for k, v in coords.items()])
    return df, cdf


_ELM = {}


def _elm_z(sm, pe):
    if pe not in _ELM:
        _ELM[pe] = sm.PointElm.GetCoordCartesian(pe)[:3]
    return float(_ELM[pe][2])


def _row(story, label, pe, res, k, kind):
    return {"Story": story, "Joint Label": label, "Unique Name": pe, "Kind": kind, "Output Case": str(res[4][k]),
            "Case Type": "Combination", "Step Type": str(res[5][k]),
            "FX": float(res[7][k]), "FY": float(res[8][k]), "FZ": float(res[9][k]),
            "MX": float(res[10][k]), "MY": float(res[11][k]), "MZ": float(res[12][k])}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=None, help="output .xlsx (default: next to the model)")
    ap.add_argument("--cases", action="store_true", help="also export load cases")
    ap.add_argument("--raft-story", default=None, help="storey standing on a raft on springs")
    a = ap.parse_args()

    sm = connect()
    model = sm.GetModelFilename(True) or "etabs_model"
    print(f"Connected: {model}")
    combos = list(sm.RespCombo.GetNameList()[1] or [])
    cases = list(sm.LoadCases.GetNameList()[1] or []) if a.cases else []
    try:
        sm.DatabaseTables.SetLoadCombinationsSelectedForDisplay(combos)
        sm.DatabaseTables.SetLoadCasesSelectedForDisplay(cases)
    except Exception:
        pass
    st = sm.Results.Setup
    st.DeselectAllCasesAndCombosForOutput()
    for c in combos:
        st.SetComboSelectedForOutput(c)
    for c in cases:
        st.SetCaseSelectedForOutput(c)
    print(f"{len(combos)} combinations, {len(cases)} load cases selected")

    out = a.out or os.path.splitext(model)[0] + f"_foundation_export_{datetime.now():%Y%m%d_%H%M}.xlsx"
    written = 0
    with pd.ExcelWriter(out, engine="openpyxl") as xw:
        raft_coords = None
        for key in TABLES:
            if key == "Joint Reactions" and a.raft_story:
                print(f"Raft mode: column and wall forces at the bottom of '{a.raft_story}' (raft top)...")
                df, raft_coords = raft_top_forces(sm, a.raft_story)
            elif key == "Point Object Connectivity" and raft_coords is not None:
                df = raft_coords
            else:
                df = read_table(sm, key)
            if key == "Joint Reactions" and df is not None and len(df) > 1_000_000:
                raise SystemExit(f"Joint Reactions has {len(df):,} rows (more than Excel holds): the model is probably a "
                                 "raft on area springs. Rerun with  --raft-story \"<storey standing on the raft>\"")
            if df is None or df.empty:
                print(f"  - {key}: not in model / empty")
                continue
            grid = [[f"TABLE:  {key}"] + [""] * (len(df.columns) - 1), list(df.columns), units_row(df.columns)] + df.values.tolist()
            pd.DataFrame(grid).to_excel(xw, sheet_name=key[:31], header=False, index=False)
            print(f"  + {key}: {len(df)} rows")
            written += 1
    if not written:
        raise SystemExit("Nothing exported. Run the analysis in ETABS first.")
    print(f"\nSaved: {out}\nUpload this file in the web app: sidebar > Upload ETABS Excel / CSV.")


if __name__ == "__main__":
    main()
