"""
etabs_extractor.py  (v3)
Reads CSI ETABS base reactions, joint coordinates and column sizes from:
  1. A live ETABS model (COM / OAPI via comtypes, DatabaseTables API with per-object fallback)
  2. Real ETABS table exports (File > Export > ETABS Tables to Excel / CSV):
       - "TABLE: Joint Reactions" title row, header row and units row are detected automatically
       - Units are converted to kN / m (N, kN, kgf, tonf, lb, kip / mm, cm, m, in, ft)
       - Step Type Max / Min rows of envelope combos are kept as separate load sets
       - Coordinates are joined from "Point Object Connectivity" / "Joint Coordinates"
       - Column sizes are joined from "Column Object Connectivity" + section assignments
         + "Frame Section Property Definitions - Concrete Rectangular / Circle"
  3. Simple flat CSV / XLSX (v2 format: Joint, X_m, Y_m, Combo, FX_kN ... MZ_kNm)

SIGN CONVENTION (stored in every SupportLoad / ComboLoad / df_raw row):
  P  (= FZ_kN) > 0 : compression pushed DOWN onto the foundation (= ETABS reaction FZ)
  Mx (= MX_kNm)    : "eccentricity moment"  -> resultant offset  e_y = Mx / P
  My (= MY_kNm)    : "eccentricity moment"  -> resultant offset  e_x = My / P
  ETABS reaction moments are converted as  Mx = +MX_reaction,  My = -MY_reaction,
  horizontal loads as  Hx = -FX_reaction,  Hy = -FY_reaction  (load ON the foundation).
  Flat v2-format CSV files are assumed to already be in this convention.

COMBINATION TYPES (ComboType column):
  SLS       characteristic SLS (bearing / eccentricity / settlement)
  SLS_QP    quasi-permanent SLS (long-term settlement)
  ULS_A1    STR/GEO set A1 (DA1-C1, DA2, DA3 structural)          e.g. 1.35G+1.5Q
  ULS_A2    STR/GEO set A2 (DA1-C2 geotechnical)                   e.g. 1.0G+1.3Q
  ULS_SEIS  seismic design situation (EN 1998)                     e.g. 1.0G+0.3Q+E
  G         permanent actions only (favourable: sliding, uplift)  e.g. 1.0G
  IGNORE    not used
"""

from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

COMBO_TYPES = ["SLS", "SLS_QP", "ULS_A1", "ULS_A2", "ULS_SEIS", "G", "IGNORE"]
ULS_TYPES = ("ULS_A1", "ULS_A2", "ULS_SEIS")
SLS_TYPES = ("SLS", "SLS_QP")
LOAD_ROLES = ["G", "Q", "W", "E", "IGNORE"]


# =============================================================================
# Data model
# =============================================================================
@dataclass
class ComboLoad:
    """One load set (one ETABS combo / case / envelope step) at one support, foundation convention."""
    name: str
    ctype: str
    P: float
    Mx: float
    My: float
    Hx: float
    Hy: float


@dataclass
class SupportLoad:
    """Governing loads, geometry and every individual load set for a single base support."""
    joint_id: str
    label: str
    x: float
    y: float
    z: float = 0.0
    cx: float = 0.40
    cy: float = 0.40
    sls_combo: str = "SLS"
    P_sls: float = 0.0
    Mx_sls: float = 0.0
    My_sls: float = 0.0
    Hx_sls: float = 0.0
    Hy_sls: float = 0.0
    uls_combo: str = "ULS"
    P_uls: float = 0.0
    Mx_uls: float = 0.0
    My_uls: float = 0.0
    Hx_uls: float = 0.0
    Hy_uls: float = 0.0
    # v3 additions
    combos: List[ComboLoad] = field(default_factory=list)
    P_min: float = 0.0            # minimum P over all ULS sets (negative = net uplift / tension)
    P_min_combo: str = ""
    P_G: Optional[float] = None   # permanent-only vertical load if a "G" set exists
    story: str = ""
    kind: str = "column"          # "column" or "wall" (wall base joints: no punching check)

    def sets(self, *types: str) -> List[ComboLoad]:
        return [c for c in self.combos if c.ctype in types]

    @property
    def has_uplift(self) -> bool:
        return self.P_min < 0.0


# =============================================================================
# Unit handling
# =============================================================================
_FORCE_TO_KN = {
    "n": 1e-3, "kn": 1.0, "mn": 1e3, "kgf": 9.80665e-3, "kg": 9.80665e-3,
    "tonf": 9.80665, "tf": 9.80665, "t": 9.80665, "ton": 9.80665,
    "lb": 4.4482216e-3, "lbf": 4.4482216e-3, "kip": 4.4482216, "k": 4.4482216,
}
_LEN_TO_M = {"mm": 1e-3, "cm": 1e-2, "m": 1.0, "in": 0.0254, "ft": 0.3048, "inch": 0.0254, "feet": 0.3048}


def unit_factor(unit: str, kind: str) -> float:
    """Factor converting a value in `unit` to kN (force), m (length) or kN.m (moment)."""
    u = str(unit or "").strip().lower().replace(" ", "").replace("·", "-").replace("*", "-")
    if not u or u in ("nan", "none"):
        return 1.0
    if kind == "force":
        return _FORCE_TO_KN.get(u, 1.0)
    if kind == "length":
        return _LEN_TO_M.get(u, 1.0)
    if kind == "moment":
        parts = re.split(r"[-.]", u)
        if len(parts) == 2:
            f = _FORCE_TO_KN.get(parts[0])
            l = _LEN_TO_M.get(parts[1])
            if f is not None and l is not None:
                return f * l
        return 1.0
    return 1.0


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).strip().lower())


# =============================================================================
# Generic ETABS table reader (Excel workbook or CSV/TXT with TABLE: blocks)
# =============================================================================
@dataclass
class EtabsTable:
    name: str
    df: pd.DataFrame
    units: Dict[str, str]


def _looks_like_units_row(values: List) -> bool:
    tokens = [str(v).strip() for v in values if str(v).strip() not in ("", "nan", "None")]
    if not tokens:
        return False
    unit_like = 0
    for t in tokens:
        tl = t.lower().replace(" ", "")
        if tl in _FORCE_TO_KN or tl in _LEN_TO_M or re.fullmatch(r"[a-z]+-[a-z]+", tl) or tl in ("deg", "rad", "sec", "s", "c", "f", "kn/m", "kn/m2", "kn/m3"):
            unit_like += 1
        else:
            try:
                float(t)
                return False
            except ValueError:
                pass
    return unit_like >= max(1, int(0.6 * len(tokens)))


def _block_to_table(name: str, rows: List[List]) -> Optional[EtabsTable]:
    rows = [r for r in rows if any(str(v).strip() not in ("", "nan", "None") for v in r)]
    if not rows:
        return None
    header = [str(h).strip() for h in rows[0]]
    body = rows[1:]
    units: Dict[str, str] = {}
    if body and _looks_like_units_row(body[0]):
        units = {header[i]: str(body[0][i]).strip() for i in range(min(len(header), len(body[0])))
                 if str(body[0][i]).strip() not in ("", "nan", "None")}
        body = body[1:]
    width = len(header)
    body = [list(r)[:width] + [None] * max(0, width - len(r)) for r in body]
    df = pd.DataFrame(body, columns=header)
    df = df.loc[:, [c for c in df.columns if c and c.lower() != "nan"]]
    return EtabsTable(name=name, df=df, units=units)


def _split_blocks(grid: List[List], default_name: str) -> List[EtabsTable]:
    """Split a 2D cell grid into tables at every 'TABLE:' title row."""
    tables: List[EtabsTable] = []
    cur_name, cur_rows = None, []
    for row in grid:
        first = str(row[0]).strip() if row else ""
        if first.upper().startswith("TABLE:"):
            if cur_rows:
                t = _block_to_table(cur_name or default_name, cur_rows)
                if t is not None:
                    tables.append(t)
            cur_name = first.split(":", 1)[1].strip().strip('"').strip()
            cur_rows = []
        else:
            cur_rows.append(row)
    if cur_rows:
        t = _block_to_table(cur_name or default_name, cur_rows)
        if t is not None:
            tables.append(t)
    return tables


def read_etabs_tables(file_obj_or_path) -> Dict[str, EtabsTable]:
    """Reads every ETABS table in an Excel workbook (all sheets) or CSV/TXT file. Keys are normalised names."""
    name = file_obj_or_path if isinstance(file_obj_or_path, str) else getattr(file_obj_or_path, "name", "")
    is_excel = str(name).lower().endswith((".xlsx", ".xlsm", ".xls"))
    tables: Dict[str, EtabsTable] = {}

    if is_excel:
        sheets = pd.read_excel(file_obj_or_path, sheet_name=None, header=None, dtype=object)
        for sheet_name, raw in sheets.items():
            grid = raw.where(pd.notna(raw), "").values.tolist()
            for t in _split_blocks(grid, str(sheet_name)):
                tables.setdefault(_norm(t.name), t)
    else:
        if isinstance(file_obj_or_path, str):
            with open(file_obj_or_path, "r", encoding="utf-8-sig", errors="ignore") as fh:
                text = fh.read()
        else:
            raw = file_obj_or_path.read()
            text = raw.decode("utf-8-sig", errors="ignore") if isinstance(raw, bytes) else raw
        sep = "\t" if text.count("\t") > text.count(",") else ","
        grid = [line.split(sep) for line in text.splitlines()]
        grid = [[c.strip().strip('"') for c in row] for row in grid]
        for t in _split_blocks(grid, "Imported Table"):
            tables.setdefault(_norm(t.name), t)
    return tables


def _find_table(tables: Dict[str, EtabsTable], *candidates: str) -> Optional[EtabsTable]:
    for c in candidates:
        if _norm(c) in tables:
            return tables[_norm(c)]
    for key, t in tables.items():
        for c in candidates:
            if _norm(c) in key:
                return t
    return None


def _col(df: pd.DataFrame, *names: str) -> Optional[str]:
    lookup = {_norm(c): c for c in df.columns}
    for n in names:
        if _norm(n) in lookup:
            return lookup[_norm(n)]
    return None


def _num(series: pd.Series, factor: float = 1.0) -> pd.Series:
    return pd.to_numeric(series, errors="coerce").fillna(0.0) * factor


# =============================================================================
# Combination type inference
# =============================================================================
_SEIS_RE = re.compile(r"(?<![A-Z])(EQ|EX|EY|E\d|SEIS|RSX|RSY|RS|SPEC|SPX|SPY|EARTH)", re.I)


def infer_combo_type(name: str, case_type: str = "") -> str:
    n = str(name).upper()
    ct = str(case_type).upper().replace(" ", "")
    if any(t in ct for t in ("LINSTATIC", "LINRESPSPEC", "NONSTATIC", "LINMODAL", "MODAL", "LOADCASE")):
        return "IGNORE"   # raw load cases: use the combination builder instead
    if any(t in n for t in ("QP", "QUASI")):
        return "SLS_QP"
    if any(t in n for t in ("SLS", "SERV", "CHAR", "UNFACT", "WORKING")):
        return "SLS"
    if re.fullmatch(r"\s*(1\.0\s*)?(G|DL|DEAD|D|PERM|SW)\s*", n):
        return "G"
    if _SEIS_RE.search(n):
        return "ULS_SEIS"
    if any(t in n for t in ("A2", "GEO", "DA1-2", "DA1C2", "C2")) or "1.3Q" in n.replace(" ", ""):
        return "ULS_A2"
    compact = n.replace(" ", "")
    if re.search(r"(^|[^0-9.])1(\.0+)?[GD]L?\+1(\.0+)?[QL]", compact):
        return "SLS"
    return "ULS_A1"


def infer_case_role(name: str) -> str:
    n = str(name).upper().replace(" ", "")
    if n in ("DEAD", "DL", "D", "SW", "SDL", "SUPERDEAD", "G", "G1", "G2", "FINISH", "FINISHES", "WALL", "WALLS", "CLADDING", "PARTITION"):
        return "G"
    if n.startswith(("DEAD", "SDL", "SUPER", "SELF")):
        return "G"
    if n in ("LIVE", "LL", "L", "Q", "LR", "ROOFLIVE", "IMPOSED") or n.startswith(("LIVE", "LL", "IMPOS")):
        return "Q"
    if n.startswith(("WIND", "WX", "WY", "W+", "W-")) or n in ("W", "WL"):
        return "W"
    if _SEIS_RE.search(n):
        return "E"
    return "IGNORE"


# =============================================================================
# ETABS table export -> raw reaction DataFrame (foundation convention)
# =============================================================================
STD_COLS = ["Joint", "Label", "Story", "X_m", "Y_m", "Z_m", "cx_m", "cy_m",
            "Combo", "CaseType", "ComboType", "FX_kN", "FY_kN", "FZ_kN", "MX_kNm", "MY_kNm", "MZ_kNm", "Kind"]


@dataclass
class ImportReport:
    source: str
    n_rows: int = 0
    n_joints: int = 0
    n_cases: int = 0
    coords_joined: int = 0
    sections_joined: int = 0
    units: Dict[str, str] = field(default_factory=dict)
    messages: List[str] = field(default_factory=list)


def parse_etabs_export(tables: Dict[str, EtabsTable]) -> Tuple[pd.DataFrame, ImportReport]:
    rep = ImportReport(source="ETABS table export")
    react = _find_table(tables, "Joint Reactions", "Joint Reaction", "Base Reactions Joint", "Reactions")
    if react is None:
        raise ValueError(
            "No 'Joint Reactions' table found. In ETABS use Display > Show Tables > Analysis > Results > "
            "Joint Output > Reactions > Joint Reactions, then File > Export to Excel."
        )
    df = react.df.copy()
    units = react.units
    c_uniq = _col(df, "Unique Name", "UniqueName", "Joint", "Point")
    c_lab = _col(df, "Joint Label", "Label", "Point Label")
    c_story = _col(df, "Story")
    c_case = _col(df, "Output Case", "OutputCase", "Load Case/Combo", "Load Case", "Combo")
    c_ctype = _col(df, "Case Type", "CaseType")
    c_step = _col(df, "Step Type", "StepType")
    c_stepn = _col(df, "Step Number", "StepNum")
    if c_case is None:
        raise ValueError("Joint Reactions table has no 'Output Case' column.")
    if c_uniq is None and c_lab is None:
        raise ValueError("Joint Reactions table has no 'Unique Name' or 'Joint Label' column.")

    def fcol(n):
        c = _col(df, n)
        if c is None:
            return pd.Series(0.0, index=df.index), 1.0
        kind = "moment" if n.upper().startswith("M") else "force"
        return df[c], unit_factor(units.get(c, ""), kind)

    out = pd.DataFrame(index=df.index)
    out["Joint"] = df[c_uniq].astype(str).str.strip() if c_uniq else df[c_lab].astype(str).str.strip()
    out["Label"] = df[c_lab].astype(str).str.strip() if c_lab else out["Joint"]
    out["Story"] = df[c_story].astype(str).str.strip() if c_story else ""
    step = df[c_step].astype(str).str.strip() if c_step else pd.Series("", index=df.index)
    stepn = df[c_stepn].astype(str).str.strip() if c_stepn else pd.Series("", index=df.index)
    combo = df[c_case].astype(str).str.strip()
    suffix = np.where(step.str.lower().isin(["max", "min"]), " (" + step + ")",
                      np.where(stepn.str.len() > 0, " [" + stepn + "]", ""))
    out["Combo"] = combo + pd.Series(suffix, index=df.index).replace("nan", "")
    out["CaseType"] = df[c_ctype].astype(str).str.strip() if c_ctype else "Combination"

    fx, kx = fcol("FX"); fy, ky = fcol("FY"); fz, kz = fcol("FZ")
    mx, kmx = fcol("MX"); my, kmy = fcol("MY"); mz, kmz = fcol("MZ")
    rep.units = {k: v for k, v in units.items()}
    # Reaction -> foundation-load convention
    out["FX_kN"] = -_num(fx, kx)
    out["FY_kN"] = -_num(fy, ky)
    out["FZ_kN"] = _num(fz, kz)
    out["MX_kNm"] = _num(mx, kmx)
    out["MY_kNm"] = -_num(my, kmy)
    out["MZ_kNm"] = -_num(mz, kmz)
    out = out[out["Joint"].str.len() > 0]
    out = out[~out["Joint"].str.lower().isin(["nan", "none"])]

    # ---- coordinates -------------------------------------------------------
    out["X_m"] = np.nan; out["Y_m"] = np.nan; out["Z_m"] = np.nan
    coord_t = _find_table(tables, "Point Object Connectivity", "Joint Coordinates", "Point Coordinates",
                          "Objects and Elements - Joints", "Point Connectivity")
    if coord_t is not None:
        cdf = coord_t.df
        cu = _col(cdf, "UniqueName", "Unique Name", "Joint", "Point", "Name", "Element Name", "Object Name")
        cl = _col(cdf, "Label", "Point Label", "Joint Label", "PointBay")
        cs = _col(cdf, "Story")
        cX = _col(cdf, "X", "Global X", "GlobalX", "X Coord")
        cY = _col(cdf, "Y", "Global Y", "GlobalY", "Y Coord")
        cZ = _col(cdf, "Z", "Global Z", "GlobalZ", "Z Coord")
        if cX and cY:
            kl = unit_factor(coord_t.units.get(cX, ""), "length")
            look_u, look_ls = {}, {}
            for _, r in cdf.iterrows():
                xyz = (float(pd.to_numeric(r[cX], errors="coerce") or 0.0) * kl,
                       float(pd.to_numeric(r[cY], errors="coerce") or 0.0) * kl,
                       float(pd.to_numeric(r[cZ], errors="coerce") or 0.0) * kl if cZ else 0.0)
                if cu:
                    look_u[str(r[cu]).strip()] = xyz
                if cl:
                    look_ls[(str(r[cl]).strip(), str(r[cs]).strip() if cs else "")] = xyz
            xyz_list = []
            for _, r in out.iterrows():
                v = look_u.get(r["Joint"]) or look_ls.get((r["Label"], r["Story"])) or look_ls.get((r["Label"], ""))
                xyz_list.append(v if v else (np.nan, np.nan, np.nan))
            arr = np.array(xyz_list, dtype=float)
            out["X_m"], out["Y_m"], out["Z_m"] = arr[:, 0], arr[:, 1], arr[:, 2]
    rep.coords_joined = int(out.drop_duplicates("Joint")["X_m"].notna().sum())

    # ---- column sizes ----------------------------------------------------
    out["cx_m"] = np.nan; out["cy_m"] = np.nan
    sec_dims = _section_dimensions(tables)
    col_conn = _find_table(tables, "Column Object Connectivity", "Frame Object Connectivity", "Column Connectivity")
    sec_assign = _find_table(tables, "Frame Assignments - Section Properties", "Frame Section Assignments",
                             "Frame Assignments - Summary", "Column Section Assignments")
    if col_conn is not None and sec_dims:
        cc = col_conn.df
        c_u = _col(cc, "Unique Name", "UniqueName", "Name")
        c_pi = _col(cc, "UniquePtI", "Unique Point I", "Point I", "PointI", "UniquePt I")
        c_pj = _col(cc, "UniquePtJ", "Unique Point J", "Point J", "PointJ", "UniquePt J")
        c_sec_direct = _col(cc, "Section Property", "SectProp", "Section", "Analysis Section", "Design Section")
        frame_sec: Dict[str, str] = {}
        if sec_assign is not None:
            sa = sec_assign.df
            s_u = _col(sa, "UniqueName", "Unique Name", "Name")
            s_s = _col(sa, "Section Property", "SectProp", "Analysis Section", "Design Section", "Section")
            if s_u and s_s:
                frame_sec = {str(a).strip(): str(b).strip() for a, b in zip(sa[s_u], sa[s_s])}
        if c_u and (c_pi or c_pj):
            pt_sec: Dict[str, str] = {}
            for _, r in cc.iterrows():
                sec = frame_sec.get(str(r[c_u]).strip()) or (str(r[c_sec_direct]).strip() if c_sec_direct else None)
                if not sec:
                    continue
                for cpt in (c_pi, c_pj):
                    if cpt:
                        pt_sec.setdefault(str(r[cpt]).strip(), sec)
            cxs, cys = [], []
            for j in out["Joint"]:
                d = sec_dims.get(pt_sec.get(j, ""), None)
                cxs.append(d[0] if d else np.nan)
                cys.append(d[1] if d else np.nan)
            out["cx_m"], out["cy_m"] = cxs, cys
    rep.sections_joined = int(out.drop_duplicates("Joint")["cx_m"].notna().sum())

    out["ComboType"] = [infer_combo_type(c, t) for c, t in zip(out["Combo"], out["CaseType"])]
    c_kind = _col(df, "Kind")
    out["Kind"] = df.loc[out.index, c_kind].astype(str).str.lower().where(lambda k: k.isin(["column", "wall"]), "column")         if c_kind else "column"
    rep.n_rows = len(out)
    rep.n_joints = out["Joint"].nunique()
    rep.n_cases = out["Combo"].nunique()
    if rep.coords_joined < rep.n_joints:
        rep.messages.append(
            f"Coordinates found for {rep.coords_joined}/{rep.n_joints} joints. Also export the "
            "'Point Object Connectivity' table (Model > Objects and Elements) in the same workbook, "
            "or edit X/Y in the joint table."
        )
    colpts = out[out["Kind"] == "column"].drop_duplicates("Joint")
    n_col = len(colpts)
    rep.sections_joined = int(colpts["cx_m"].notna().sum()) + (rep.n_joints - n_col)
    if rep.sections_joined < rep.n_joints:
        rep.messages.append(
            f"Column sizes found for {rep.sections_joined - (rep.n_joints - n_col)}/{n_col} columns (default 0.40 x 0.40 m used). "
            "Export 'Column Object Connectivity', 'Frame Assignments - Section Properties' and "
            "'Frame Section Property Definitions - Concrete Rectangular' to auto-detect."
        )
    n_lin = int((out["ComboType"] == "IGNORE").sum())
    if n_lin:
        rep.messages.append(
            f"{out.loc[out['ComboType'] == 'IGNORE', 'Combo'].nunique()} raw load cases found "
            "(LinStatic etc.). Use the Eurocode combination builder or tag them manually."
        )
    out["X_m"] = out["X_m"].fillna(0.0)
    out["Y_m"] = out["Y_m"].fillna(0.0)
    out["Z_m"] = out["Z_m"].fillna(0.0)
    out["cx_m"] = out["cx_m"].fillna(0.40)
    out["cy_m"] = out["cy_m"].fillna(0.40)
    return out[STD_COLS].reset_index(drop=True), rep


def _section_dimensions(tables: Dict[str, EtabsTable]) -> Dict[str, Tuple[float, float]]:
    """Section name -> (cx along global X, cy along global Y) in metres. ETABS column: Depth (t3) // local 2 // global X."""
    dims: Dict[str, Tuple[float, float]] = {}
    rect = _find_table(tables, "Frame Section Property Definitions - Concrete Rectangular",
                       "Frame Sections - Concrete Rectangular", "Concrete Rectangular")
    if rect is not None:
        d = rect.df
        cn = _col(d, "Name", "Section Name")
        cd = _col(d, "Depth", "t3", "Total Depth")
        cw = _col(d, "Width", "t2", "Total Width")
        if cn and cd and cw:
            kd = unit_factor(rect.units.get(cd, ""), "length")
            kw = unit_factor(rect.units.get(cw, ""), "length")
            for n, dd, ww in zip(d[cn], d[cd], d[cw]):
                try:
                    dims[str(n).strip()] = (float(dd) * kd, float(ww) * kw)
                except (TypeError, ValueError):
                    pass
    circ = _find_table(tables, "Frame Section Property Definitions - Concrete Circle",
                       "Frame Sections - Concrete Circle", "Concrete Circle")
    if circ is not None:
        d = circ.df
        cn = _col(d, "Name", "Section Name")
        cd = _col(d, "Diameter", "t3", "Depth")
        if cn and cd:
            kd = unit_factor(circ.units.get(cd, ""), "length")
            for n, dd in zip(d[cn], d[cd]):
                try:
                    eq = 0.886 * float(dd) * kd    # equivalent square (same area)
                    dims[str(n).strip()] = (eq, eq)
                except (TypeError, ValueError):
                    pass
    summ = _find_table(tables, "Frame Section Property Definitions - Summary", "Frame Sections")
    if summ is not None and not dims:
        d = summ.df
        cn = _col(d, "Name")
        cd = _col(d, "Depth", "t3")
        cw = _col(d, "Width", "t2")
        if cn and cd and cw:
            k = unit_factor(summ.units.get(cd, ""), "length")
            for n, dd, ww in zip(d[cn], d[cd], d[cw]):
                try:
                    dims[str(n).strip()] = (float(dd) * k, float(ww) * k)
                except (TypeError, ValueError):
                    pass
    # Name-pattern fallback: C400X600, COL 40x60, 500x500
    return dims


def section_from_name(name: str) -> Optional[Tuple[float, float]]:
    m = re.search(r"(\d{2,4})\s*[xX*]\s*(\d{2,4})", str(name))
    if not m:
        return None
    a, b = float(m.group(1)), float(m.group(2))
    k = 0.001 if max(a, b) >= 100 else 0.01
    return a * k, b * k


# =============================================================================
# Simple flat CSV / XLSX (v2 format)
# =============================================================================
def _parse_flat(df: pd.DataFrame) -> pd.DataFrame:
    rename_map = {}
    for col in df.columns:
        c = _norm(col)
        if c in ("joint", "uniquename", "point", "pointname", "jointid"):
            rename_map[col] = "Joint"
        elif c in ("label", "column", "col", "columnid", "jointlabel"):
            rename_map[col] = "Label"
        elif c == "story":
            rename_map[col] = "Story"
        elif c in ("x", "xm", "xcoord", "globalx"):
            rename_map[col] = "X_m"
        elif c in ("y", "ym", "ycoord", "globaly"):
            rename_map[col] = "Y_m"
        elif c in ("z", "zm", "zcoord", "globalz"):
            rename_map[col] = "Z_m"
        elif c in ("cx", "cxm", "colx", "widthx"):
            rename_map[col] = "cx_m"
        elif c in ("cy", "cym", "coly", "depthy"):
            rename_map[col] = "cy_m"
        elif c in ("combo", "outputcase", "loadcase", "case", "combination"):
            rename_map[col] = "Combo"
        elif c in ("combotype", "type", "limitstate"):
            rename_map[col] = "ComboType"
        elif c == "casetype":
            rename_map[col] = "CaseType"
        elif c in ("fx", "fxkn", "f1"):
            rename_map[col] = "FX_kN"
        elif c in ("fy", "fykn", "f2"):
            rename_map[col] = "FY_kN"
        elif c in ("fz", "fzkn", "f3", "p", "axial"):
            rename_map[col] = "FZ_kN"
        elif c in ("mx", "mxknm", "m1"):
            rename_map[col] = "MX_kNm"
        elif c in ("my", "myknm", "m2"):
            rename_map[col] = "MY_kNm"
        elif c in ("mz", "mzknm", "m3"):
            rename_map[col] = "MZ_kNm"
    df = df.rename(columns=rename_map)
    if "Joint" not in df.columns:
        df["Joint"] = [f"J{i+1}" for i in range(len(df))]
    df["Joint"] = df["Joint"].astype(str).str.strip()
    if "Label" not in df.columns:
        df["Label"] = df["Joint"].apply(lambda j: f"C-{j}")
    if "Story" not in df.columns:
        df["Story"] = ""
    for col, default in [("X_m", 0.0), ("Y_m", 0.0), ("Z_m", 0.0), ("cx_m", 0.40), ("cy_m", 0.40),
                         ("FX_kN", 0.0), ("FY_kN", 0.0), ("FZ_kN", 0.0),
                         ("MX_kNm", 0.0), ("MY_kNm", 0.0), ("MZ_kNm", 0.0)]:
        if col not in df.columns:
            df[col] = default
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(default)
    if "Combo" not in df.columns:
        df["Combo"] = "ULS_1"
    if "CaseType" not in df.columns:
        df["CaseType"] = "Combination"
    if "Kind" not in df.columns:
        df["Kind"] = "column"
    df["Kind"] = df["Kind"].fillna("column").astype(str)
    if "ComboType" not in df.columns:
        df["ComboType"] = [infer_combo_type(c) for c in df["Combo"]]
    df["ComboType"] = df["ComboType"].astype(str).str.upper().str.strip().replace({"ULS": "ULS_A1"})
    df.loc[~df["ComboType"].isin(COMBO_TYPES), "ComboType"] = "ULS_A1"
    return df[STD_COLS]


def load_reaction_table(file_obj_or_path) -> Tuple[pd.DataFrame, ImportReport]:
    """Auto-detects ETABS table export vs. flat CSV and returns the standard raw reaction frame."""
    if not isinstance(file_obj_or_path, str) and hasattr(file_obj_or_path, "seek"):
        data = file_obj_or_path.read()
        buf = io.BytesIO(data) if isinstance(data, bytes) else io.StringIO(data)
        buf.name = getattr(file_obj_or_path, "name", "upload.csv")
        file_obj_or_path = buf
    tables = read_etabs_tables(file_obj_or_path)
    if hasattr(file_obj_or_path, "seek"):
        file_obj_or_path.seek(0)
    is_etabs = _find_table(tables, "Joint Reactions", "Joint Reaction") is not None
    if not is_etabs:
        # A single table whose header contains Output Case + FZ also counts as ETABS export
        for t in tables.values():
            if _col(t.df, "Output Case", "OutputCase") and _col(t.df, "FZ"):
                tables = {"jointreactions": t}
                is_etabs = True
                break
    if is_etabs:
        return parse_etabs_export(tables)
    # Flat format: first table is the data
    first = next(iter(tables.values()))
    df = _parse_flat(first.df.copy())
    rep = ImportReport(source="Flat reaction table", n_rows=len(df), n_joints=df["Joint"].nunique(),
                       n_cases=df["Combo"].nunique(), coords_joined=df["Joint"].nunique(),
                       sections_joined=df["Joint"].nunique())
    return df, rep


# =============================================================================
# Eurocode combination builder (from raw ETABS load cases)
# =============================================================================
@dataclass
class ComboFactors:
    """EN 1990 Table A1.2(B)/(C) & EN 1997-1 Table A.3 recommended values."""
    gG_A1: float = 1.35
    gQ_A1: float = 1.50
    gG_A2: float = 1.00
    gQ_A2: float = 1.30
    psi0_Q: float = 0.70
    psi0_W: float = 0.60
    psi2_Q: float = 0.30
    use_6_10ab: bool = False   # True -> EN 1990 Eq. 6.10a/6.10b (xi = 0.85)
    xi: float = 0.85


def build_eurocode_combinations(
    df_raw: pd.DataFrame,
    roles: Dict[str, str],
    f: Optional[ComboFactors] = None,
) -> pd.DataFrame:
    """
    Builds EN 1990 / EN 1997-1 combinations from ETABS load-case reactions (linear superposition).
    roles: {case name: 'G'|'Q'|'W'|'E'|'IGNORE'}. Several G (Dead+SDL) or Q cases are summed;
    every W and E case is a separate leading action, applied with + and - sign.
    Returns rows in the standard raw format (ComboType set). Existing combos are kept.
    """
    f = f or ComboFactors()
    comps = ["FX_kN", "FY_kN", "FZ_kN", "MX_kNm", "MY_kNm", "MZ_kNm"]
    meta = ["Joint", "Label", "Story", "X_m", "Y_m", "Z_m", "cx_m", "cy_m", "Kind"]
    case_rows = df_raw[df_raw["Combo"].isin(roles.keys())]
    if case_rows.empty:
        return df_raw.copy()

    out_rows = []
    for joint, grp in case_rows.groupby("Joint", sort=False):
        base = grp.iloc[0][meta].to_dict()
        vec = {c: grp.loc[grp["Combo"] == c, comps].sum().values for c in grp["Combo"].unique()}
        z = np.zeros(len(comps))
        G = sum((vec[c] for c in vec if roles.get(c) == "G"), z)
        Q = sum((vec[c] for c in vec if roles.get(c) == "Q"), z)
        Ws = {c: vec[c] for c in vec if roles.get(c) == "W"}
        Es = {c: vec[c] for c in vec if roles.get(c) == "E"}
        has_Q = bool(np.any(Q))

        combos: List[Tuple[str, str, np.ndarray]] = []
        if f.use_6_10ab:
            combos.append(("EC0 6.10a: 1.35G+1.05Q", "ULS_A1", f.gG_A1 * G + f.gQ_A1 * f.psi0_Q * Q))
            combos.append(("EC0 6.10b: 1.15G+1.5Q", "ULS_A1", f.xi * f.gG_A1 * G + f.gQ_A1 * Q))
        else:
            combos.append((f"A1: {f.gG_A1:g}G+{f.gQ_A1:g}Q", "ULS_A1", f.gG_A1 * G + f.gQ_A1 * Q))
        combos.append((f"A2: {f.gG_A2:g}G+{f.gQ_A2:g}Q", "ULS_A2", f.gG_A2 * G + f.gQ_A2 * Q))
        combos.append(("SLS char: G+Q", "SLS", G + Q))
        combos.append((f"SLS QP: G+{f.psi2_Q:g}Q", "SLS_QP", G + f.psi2_Q * Q))
        combos.append(("G only (favourable)", "G", 1.0 * G))
        for wn, W in Ws.items():
            for sgn, s in (("+", 1.0), ("-", -1.0)):
                combos.append((f"A1: {f.gG_A1:g}G+{f.gQ_A1:g}Q{sgn}{f.gQ_A1*f.psi0_W:g}{wn}", "ULS_A1",
                               f.gG_A1 * G + f.gQ_A1 * Q + s * f.gQ_A1 * f.psi0_W * W))
                if has_Q:
                    combos.append((f"A1: {f.gG_A1:g}G+{f.gQ_A1*f.psi0_Q:g}Q{sgn}{f.gQ_A1:g}{wn}", "ULS_A1",
                                   f.gG_A1 * G + f.gQ_A1 * f.psi0_Q * Q + s * f.gQ_A1 * W))
                combos.append((f"A1 uplift: 1.0G{sgn}{f.gQ_A1:g}{wn}", "ULS_A1", 1.0 * G + s * f.gQ_A1 * W))
                combos.append((f"A2: 1.0G+{f.gQ_A2*f.psi0_Q:g}Q{sgn}{f.gQ_A2:g}{wn}", "ULS_A2",
                               1.0 * G + f.gQ_A2 * f.psi0_Q * Q + s * f.gQ_A2 * W))
                combos.append((f"A2 uplift: 1.0G{sgn}{f.gQ_A2:g}{wn}", "ULS_A2", 1.0 * G + s * f.gQ_A2 * W))
                combos.append((f"SLS char: G+{f.psi0_Q:g}Q{sgn}{wn}", "SLS", G + f.psi0_Q * Q + s * W))
        for en, E in Es.items():
            for sgn, s in (("+", 1.0), ("-", -1.0)):
                combos.append((f"Seismic: G+{f.psi2_Q:g}Q{sgn}{en}", "ULS_SEIS", G + f.psi2_Q * Q + s * E))
        for name, ctype, v in combos:
            row = dict(base)
            row.update({"Combo": name, "CaseType": "EC-Builder", "ComboType": ctype})
            row.update({c: float(val) for c, val in zip(comps, v)})
            out_rows.append(row)

    built = pd.DataFrame(out_rows)
    keep = df_raw[~df_raw["Combo"].isin(roles.keys())]
    keep = keep[keep["ComboType"] != "IGNORE"]
    res = pd.concat([keep, built], ignore_index=True) if not keep.empty else built
    return res[STD_COLS]


# =============================================================================
# Aggregation: raw rows -> SupportLoad objects
# =============================================================================
def aggregate_support_loads(df_raw: pd.DataFrame) -> List[SupportLoad]:
    """
    Builds one SupportLoad per joint holding EVERY load set (combos) plus a governing envelope
    (used for structural design): max-P set with enveloped |M| and |H| of the same limit state.
    """
    if df_raw is None or df_raw.empty:
        return []
    df = df_raw.copy()
    if "ComboType" not in df.columns:
        df["ComboType"] = [infer_combo_type(c) for c in df["Combo"]]
    df["ComboType"] = df["ComboType"].astype(str).str.upper().replace({"ULS": "ULS_A1"})
    df = df[df["ComboType"] != "IGNORE"]
    if df.empty:
        return []

    supports: List[SupportLoad] = []
    for joint_id, grp in df.groupby("Joint", sort=False):
        first = grp.iloc[0]
        combos = [ComboLoad(str(r["Combo"]), str(r["ComboType"]), float(r["FZ_kN"]), float(r["MX_kNm"]),
                            float(r["MY_kNm"]), float(r["FX_kN"]), float(r["FY_kN"]))
                  for _, r in grp.iterrows()]
        sls = [c for c in combos if c.ctype == "SLS"] or [c for c in combos if c.ctype in SLS_TYPES]
        uls = [c for c in combos if c.ctype in ULS_TYPES]
        if not uls and not sls:
            uls = [ComboLoad(c.name, "ULS_A1", c.P, c.Mx, c.My, c.Hx, c.Hy) for c in combos]
        if not sls:
            sls = [ComboLoad(c.name + " /1.40", "SLS", c.P / 1.4, c.Mx / 1.4, c.My / 1.4, c.Hx / 1.4, c.Hy / 1.4) for c in uls]
            combos.extend(sls)
        if not uls:
            uls = [ComboLoad(c.name + " x1.40", "ULS_A1", c.P * 1.4, c.Mx * 1.4, c.My * 1.4, c.Hx * 1.4, c.Hy * 1.4) for c in sls]
            combos.extend(uls)

        def env(lst: List[ComboLoad]):
            gov = max(lst, key=lambda c: c.P)
            pick = lambda attr: getattr(max(lst, key=lambda c: abs(getattr(c, attr))), attr)
            return gov, pick("Mx"), pick("My"), pick("Hx"), pick("Hy")

        g_s, mx_s, my_s, hx_s, hy_s = env(sls)
        g_u, mx_u, my_u, hx_u, hy_u = env(uls)
        p_min_set = min(uls, key=lambda c: c.P)
        g_sets = [c for c in combos if c.ctype == "G"]
        supports.append(SupportLoad(
            joint_id=str(joint_id),
            label=str(first.get("Label", f"C-{joint_id}")),
            x=float(first["X_m"]), y=float(first["Y_m"]), z=float(first.get("Z_m", 0.0)),
            cx=float(first.get("cx_m", 0.40)), cy=float(first.get("cy_m", 0.40)),
            sls_combo=g_s.name, P_sls=max(0.0, g_s.P), Mx_sls=mx_s, My_sls=my_s, Hx_sls=hx_s, Hy_sls=hy_s,
            uls_combo=g_u.name, P_uls=max(0.0, g_u.P), Mx_uls=mx_u, My_uls=my_u, Hx_uls=hx_u, Hy_uls=hy_u,
            combos=combos, P_min=p_min_set.P, P_min_combo=p_min_set.name,
            P_G=min(c.P for c in g_sets) if g_sets else None,
            story=str(first.get("Story", "")),
            kind="wall" if str(first.get("Kind", "column")).lower() == "wall" else "column",
        ))
    return supports


def load_from_excel_or_csv(file_obj_or_path) -> Tuple[pd.DataFrame, List[SupportLoad]]:
    """Backward-compatible loader: any ETABS export or flat table -> (df_raw, supports)."""
    df, _ = load_reaction_table(file_obj_or_path)
    return df, aggregate_support_loads(df)


# =============================================================================
# Live ETABS (COM / OAPI)
# =============================================================================
class ETABSExtractor:
    """Connects to a running CSI ETABS instance (v17+) via comtypes."""

    def __init__(self):
        self.etabs_obj = None
        self.sap_model = None

    def connect(self, model_path: Optional[str] = None) -> Tuple[bool, str]:
        try:
            import comtypes.client
        except ImportError:
            return False, "Package 'comtypes' is missing or this is not Windows: pip install comtypes"
        try:
            helper = comtypes.client.CreateObject("ETABSv1.Helper")
            helper = helper.QueryInterface(comtypes.gen.ETABSv1.cHelper)
        except Exception:
            helper = None
        try:
            if model_path:
                self.etabs_obj = (helper.CreateObjectProgID("CSI.ETABS.API.ETABSObject") if helper
                                  else comtypes.client.CreateObject("CSI.ETABS.API.ETABSObject"))
                self.etabs_obj.ApplicationStart()
                self.sap_model = self.etabs_obj.SapModel
                ret = self.sap_model.File.OpenFile(model_path)
                if ret != 0:
                    return False, f"ETABS could not open {model_path} (code {ret})"
            else:
                self.etabs_obj = (helper.GetObject("CSI.ETABS.API.ETABSObject") if helper
                                  else comtypes.client.GetActiveObject("CSI.ETABS.API.ETABSObject"))
                self.sap_model = self.etabs_obj.SapModel
            self.sap_model.SetPresentUnits(6)  # kN_m_C
            return True, f"Connected: {self.sap_model.GetModelFilename(False)} (units kN-m-C)"
        except Exception as exc:
            return False, f"Could not attach to ETABS: {exc}. Open ETABS with the model and run analysis first."

    def get_load_combinations(self) -> List[str]:
        if self.sap_model is None:
            return []
        names: List[str] = []
        for api in (self.sap_model.RespCombo, self.sap_model.LoadCases):
            try:
                res = api.GetNameList()
                if len(res) >= 2 and res[1]:
                    names.extend(list(res[1]))
            except Exception:
                pass
        return list(dict.fromkeys(names))

    def _table(self, key: str) -> Optional[pd.DataFrame]:
        """DatabaseTables.GetTableForDisplayArray -> DataFrame (None if unavailable)."""
        try:
            res = self.sap_model.DatabaseTables.GetTableForDisplayArray(key, [], "All", 0, [], 0, [])
            # returns (FieldKeyList, GroupName, TableVersion, FieldsKeysIncluded, NumberRecords, TableData, ret)
            fields, n, data = list(res[2]), int(res[3]), list(res[4])   # (FieldKeyList, TableVersion, FieldsKeysIncluded, NumberRecords, TableData, ret)
            if n == 0 or not fields:
                return None
            return pd.DataFrame(np.array(data, dtype=object).reshape(n, len(fields)), columns=fields)
        except Exception:
            return None

    def extract_base_reactions(self, sls_combos: List[str], uls_combos: List[str],
                               run_analysis_if_needed: bool = False) -> Tuple[pd.DataFrame, List[SupportLoad]]:
        if self.sap_model is None:
            raise RuntimeError("Not connected to ETABS. Call connect() first.")
        sm = self.sap_model
        sm.SetPresentUnits(6)
        if run_analysis_if_needed:
            sm.Analyze.RunAnalysis()
        all_cases = list(dict.fromkeys(list(sls_combos) + list(uls_combos)))
        sm.Results.Setup.DeselectAllCasesAndCombosForOutput()
        for c in all_cases:
            if sm.Results.Setup.SetComboSelectedForOutput(c) != 0:
                sm.Results.Setup.SetCaseSelectedForOutput(c)

        # Preferred: database tables (same format as the Excel export, parsed by the same code)
        tables: Dict[str, EtabsTable] = {}
        for key in ("Joint Reactions", "Point Object Connectivity", "Column Object Connectivity",
                    "Frame Assignments - Section Properties",
                    "Frame Section Property Definitions - Concrete Rectangular",
                    "Frame Section Property Definitions - Concrete Circle"):
            t = self._table(key)
            if t is not None:
                tables[_norm(key)] = EtabsTable(key, t, {})
        if "jointreactions" in tables:
            df, _ = parse_etabs_export(tables)
            df = df[df["Combo"].str.replace(r" \((Max|Min)\)$", "", regex=True).isin(all_cases)].copy()
        else:
            df = self._extract_by_objects(all_cases)
        sls_set = set(sls_combos)
        base = df["Combo"].str.replace(r" \((Max|Min)\)$", "", regex=True)
        def _ctype(b: str, c: str) -> str:
            if b in sls_set:
                return infer_combo_type(c) if infer_combo_type(c) in SLS_TYPES else "SLS"
            t = infer_combo_type(c)
            return t if t in ULS_TYPES + ("G",) else "ULS_A1"
        df["ComboType"] = [_ctype(b, c) for b, c in zip(base, df["Combo"])]
        return df.reset_index(drop=True), aggregate_support_loads(df)

    def _extract_by_objects(self, cases: List[str]) -> pd.DataFrame:
        sm = self.sap_model
        pts = sm.PointObj.GetAllPoints()
        n_pts, names, px, py, pz = pts[0], pts[1], pts[2], pts[3], pts[4]
        base: Dict[str, Tuple[float, float, float]] = {}
        for i in range(n_pts):
            r = sm.PointObj.GetRestraint(str(names[i]))
            if any(bool(v) for v in r[0][:3]):
                base[str(names[i])] = (float(px[i]), float(py[i]), float(pz[i]))
        sizes = self._column_sizes(base)
        rows = []
        for j, (x, y, z) in base.items():
            res = sm.Results.JointReact(j, 0)
            n = res[0]
            for k in range(n):
                cx, cy = sizes.get(j, (0.40, 0.40))
                step = str(res[4][k]) if len(res) > 4 else ""
                name = str(res[3][k]) + (f" ({step})" if step.lower() in ("max", "min") else "")
                rows.append({"Joint": j, "Label": j, "Story": "Base", "X_m": x, "Y_m": y, "Z_m": z,
                             "cx_m": cx, "cy_m": cy, "Combo": name, "CaseType": "Combination", "Kind": "column",
                             "ComboType": "ULS_A1",
                             "FX_kN": -float(res[6][k]), "FY_kN": -float(res[7][k]), "FZ_kN": float(res[8][k]),
                             "MX_kNm": float(res[9][k]), "MY_kNm": -float(res[10][k]), "MZ_kNm": -float(res[11][k])})
        return pd.DataFrame(rows, columns=STD_COLS)

    def _column_sizes(self, base_joints) -> Dict[str, Tuple[float, float]]:
        out: Dict[str, Tuple[float, float]] = {}
        try:
            fr = self.sap_model.FrameObj.GetAllFrames()
            n, props, p1s, p2s = fr[0], fr[2], fr[4], fr[5]
            cache: Dict[str, Tuple[float, float]] = {}
            for i in range(n):
                p1, p2, prop = str(p1s[i]), str(p2s[i]), str(props[i])
                tgt = p1 if p1 in base_joints else (p2 if p2 in base_joints else None)
                if tgt is None:
                    continue
                if prop not in cache:
                    cx = cy = 0.40
                    try:
                        r = self.sap_model.PropFrame.GetRectangle(prop)  # (File, Mat, T3, T2, ...)
                        if r[-1] == 0:
                            cx, cy = float(r[2]), float(r[3])         # T3 // local 2 // global X
                        else:
                            c = self.sap_model.PropFrame.GetCircle(prop)
                            if c[-1] == 0:
                                cx = cy = 0.886 * float(c[2])
                    except Exception:
                        pass
                    cache[prop] = (max(cx, 0.2), max(cy, 0.2))
                out[tgt] = cache[prop]
        except Exception:
            pass
        return out


# =============================================================================
# Built-in sample data
# =============================================================================
def generate_sample_etabs_data() -> Tuple[pd.DataFrame, List[SupportLoad]]:
    """3x4 grid (12 columns) G+4 RC frame: SLS, A1, A2, seismic, and G-only load sets."""
    xs = [0.0, 5.0, 10.0, 15.0]
    ys = [0.0, 4.5, 9.0]
    letters = ["A", "B", "C", "D"]
    rows = []
    jid = 1
    for iy, y in enumerate(ys):
        for ix, x in enumerate(xs):
            label = f"{letters[ix]}{iy+1}"
            corner = ix in (0, 3) and iy in (0, 2)
            edge = (ix in (0, 3) or iy in (0, 2)) and not corner
            if corner:
                pg, pq, c, meq, heq = 420.0, 160.0, 0.35, (35.0, 38.0), (22.0, 20.0)
            elif edge:
                pg, pq, c, meq, heq = 780.0, 290.0, 0.40, (55.0, 60.0), (32.0, 30.0)
            else:
                pg, pq, c, meq, heq = 1280.0, 480.0, 0.45, (72.0, 78.0), (42.0, 40.0)
            sets = [
                ("SLS_1 (1.0G+1.0Q)", "SLS", pg + pq, 12.0, 15.0, 6.0, 5.0),
                ("ULS_1 (1.35G+1.5Q)", "ULS_A1", 1.35 * pg + 1.50 * pq, 18.0, 22.0, 9.0, 8.0),
                ("ULS_A2 (1.0G+1.3Q)", "ULS_A2", pg + 1.30 * pq, 15.6, 19.0, 7.8, 6.5),
                ("ULS_EQX (1.0G+0.3Q+EX)", "ULS_SEIS", pg + 0.3 * pq + 65.0, 20.0, meq[1], heq[0], 10.0),
                ("ULS_EQY (1.0G+0.3Q+EY)", "ULS_SEIS", pg + 0.3 * pq + 55.0, meq[0], 22.0, 10.0, heq[1]),
                ("G (1.0G)", "G", pg, 8.0, 10.0, 4.0, 3.0),
            ]
            for name, ctype, fz, mx, my, fx, fy in sets:
                rows.append({"Joint": str(jid), "Label": label, "Story": "Base", "X_m": x, "Y_m": y, "Z_m": 0.0,
                             "cx_m": c, "cy_m": c, "Combo": name, "CaseType": "Combination", "ComboType": ctype,
                             "FX_kN": round(fx, 2), "FY_kN": round(fy, 2), "FZ_kN": round(fz, 2),
                             "MX_kNm": round(mx, 2), "MY_kNm": round(my, 2), "MZ_kNm": 0.0, "Kind": "column"})
            jid += 1
    df = pd.DataFrame(rows, columns=STD_COLS)
    return df, aggregate_support_loads(df)


def write_sample_etabs_export(path: str) -> None:
    """Writes the sample model as a REAL-format ETABS Excel export (load cases + coordinates + sections)."""
    xs = [0.0, 5.0, 10.0, 15.0]
    ys = [0.0, 4.5, 9.0]
    react, pts, cols, assign = [], [], [], []
    uid = 1
    for iy, y in enumerate(ys):
        for ix, x in enumerate(xs):
            corner = ix in (0, 3) and iy in (0, 2)
            edge = (ix in (0, 3) or iy in (0, 2)) and not corner
            pg, pq = (420.0, 160.0) if corner else (780.0, 290.0) if edge else (1280.0, 480.0)
            sec = "C350X350" if corner else "C400X400" if edge else "C450X450"
            lab = f"{iy*4+ix+1}"
            for case, ctype, fz, mx, my, fx, fy in [
                ("Dead", "LinStatic", pg * 0.75, 6.0, -7.5, -3.0, -2.5),
                ("SDL", "LinStatic", pg * 0.25, 2.0, -2.5, -1.0, -0.5),
                ("Live", "LinStatic", pq, 4.0, -5.0, -2.0, -1.5),
                ("EQX", "LinStatic", 40.0, 5.0, -60.0, -30.0, -2.0),
            ]:
                # values in N and N-mm on purpose, to exercise unit conversion
                react.append(["Base", lab, str(uid), case, ctype, "", fx * 1e3, fy * 1e3, fz * 1e3,
                              mx * 1e6, my * 1e6, 0.0])
            pts.append([str(uid), "Base", lab, "No", x * 1000.0, y * 1000.0, 0.0])
            cols.append([f"C{uid}", "Story1", f"C{lab}", str(uid), str(100 + uid), 3000.0])
            assign.append(["Story1", f"C{lab}", f"C{uid}", "Concrete Rectangular", sec])
            uid += 1
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        def put(sheet, title, header, units, rows):
            data = [[f"TABLE:  {title}"], header, units] + rows
            pd.DataFrame(data).to_excel(xw, sheet_name=sheet[:31], header=False, index=False)
        put("Joint Reactions", "Joint Reactions",
            ["Story", "Joint Label", "Unique Name", "Output Case", "Case Type", "Step Type", "FX", "FY", "FZ", "MX", "MY", "MZ"],
            ["", "", "", "", "", "", "N", "N", "N", "N-mm", "N-mm", "N-mm"], react)
        put("Point Object Connectivity", "Point Object Connectivity",
            ["UniqueName", "Story", "Label", "Is Auto Point", "X", "Y", "Z"],
            ["", "", "", "", "mm", "mm", "mm"], pts)
        put("Column Object Connectivity", "Column Object Connectivity",
            ["Unique Name", "Story", "Column Bay", "UniquePtI", "UniquePtJ", "Length"],
            ["", "", "", "", "", "mm"], cols)
        put("Frame Assign - Sections", "Frame Assignments - Section Properties",
            ["Story", "Label", "UniqueName", "Shape", "Section Property"], ["", "", "", "", ""], assign)
        put("Conc Rect", "Frame Section Property Definitions - Concrete Rectangular",
            ["Name", "Material", "Depth", "Width"], ["", "", "mm", "mm"],
            [["C350X350", "C30/37", 350.0, 350.0], ["C400X400", "C30/37", 400.0, 400.0], ["C450X450", "C30/37", 450.0, 450.0]])


# =============================================================================
# Wall geometry from the ETABS text model (.$et / .e2k) for drawings
# =============================================================================
def walls_from_text_model(path: str, story: str) -> List[Dict[str, float]]:
    """
    Plan geometry of the wall panels assigned at `story` in an ETABS text model (.$et / .e2k).
    Returns [{name, pier, x1, y1, x2, y2, t}] in metres (length units read from the CONTROLS block).
    """
    txt = open(path, encoding="latin-1").read()

    def sec(n):
        m = re.search(r"^\$ " + re.escape(n) + r"\s*$(.*?)(?=^\$ )", txt, re.M | re.S)
        return m.group(1) if m else ""

    um = re.search(r'UNITS\s+"[^"]+"\s+"([^"]+)"', sec("CONTROLS"))
    k = unit_factor(um.group(1) if um else "m", "length")
    pts = {a: (float(x) * k, float(y) * k) for a, x, y in
           re.findall(r'POINT "([^"]+)"\s+([-\d.E+]+)\s+([-\d.E+]+)', sec("POINT COORDINATES"))}
    thick = {n: float(t) * k for n, t in re.findall(r'SHELLPROP\s+"([^"]+)"\s+PROPTYPE\s+"Wall".*?WALLTHICKNESS\s+([-\d.E+]+)',
                                                    sec("WALL PROPERTIES"))}
    panels = {}
    for name, body in re.findall(r'AREA "([^"]+)"\s+PANEL\s+\d+\s+(.*)', sec("AREA CONNECTIVITIES")):
        ids = re.findall(r'"([^"]+)"', body)
        uniq = list(dict.fromkeys(ids))
        if len(uniq) >= 2 and uniq[0] in pts and uniq[1] in pts:
            panels[name] = (pts[uniq[0]], pts[uniq[1]])
    out = []
    for name, st, prop, rest in re.findall(r'AREAASSIGN\s+"([^"]+)"\s+"([^"]+)"\s+SECTION\s+"([^"]+)"(.*)', sec("AREA ASSIGNS")):
        if st != story or name not in panels or prop not in thick:
            continue
        pm = re.search(r'PIER\s+"([^"]+)"', rest)
        (x1, y1), (x2, y2) = panels[name]
        out.append({"name": name, "pier": pm.group(1) if pm else "", "x1": x1, "y1": y1, "x2": x2, "y2": y2, "t": thick[prop]})
    return out
