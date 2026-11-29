"""
bbs_generator.py
Automated Bar Bending Schedule (BBS) Generator per BS 8666 / ISO 3766 / EN 1992-1-1.
Generates itemized bar marks, shape codes (00, 11, 21, 51), bending dimensions (A, B, C),
cut lengths (including bends, hooks, and EC2 tension lap lengths for bars > 12 m),
total lengths, unit weights, and diameter-wise tonnage summaries for:
- Isolated Footings (Bottom X/Y U-bars + Column Starter L-dowels)
- Combined Footings (Long. Top/Bot, Transverse, Links)
- Strap (Cantilever) Footings (Pad F1, Pad F2, Strap Beam Top/Bot + Closed Links)
- Strip Footings (Wall Strip & Multi-Column Winkler Strip)
- Mat / Raft Foundations (Top/Bottom Base Meshes with 12m stock laps, Peak Strips, Edge U-bars, Chairs)
"""

from dataclasses import dataclass
from typing import List, Optional, Dict, Tuple
import math
import pandas as pd

from ec2_concrete import ConcreteMaterials
from foundation_designers import (
    IsolatedFootingDesign,
    CombinedFootingDesign,
    StrapFootingDesign,
    WallStripFootingDesign,
    ContinuousStripWinklerDesign,
    MatFoundationDesign,
)

STOCK_BAR_LENGTH_MM = 12000  # Standard 12 m rebar stock length


@dataclass
class BBSRow:
    member: str
    bar_mark: str
    steel_type: str
    dia_mm: int
    shape_code: str          # BS 8666: "00" Straight, "11" L-bar, "21" U-bar, "51" Closed Link
    n_members: int
    bars_per_member: int
    total_bars: int
    dim_A_mm: int
    dim_B_mm: int
    dim_C_mm: int
    cut_length_mm: int
    total_length_m: float
    unit_mass_kg_m: float
    total_weight_kg: float
    location_notes: str


def unit_mass_rebar(dia_mm: int) -> float:
    """Standard rebar linear mass (kg/m) = d^2 / 162.162 (density 7850 kg/m3)."""
    return round((math.pi * (dia_mm ** 2) / 4.0) * 7850.0 / 1e6, 3)


def _lap_length_mm(dia_mm: int) -> int:
    """Standard EC2 tension lap length (~45 * dia, rounded up to 50 mm)."""
    return int(math.ceil((45.0 * dia_mm) / 50.0) * 50)


def _round25(val_mm: float) -> int:
    return int(math.ceil(max(0.0, val_mm) / 25.0) * 25)


def _make_row(
    member: str,
    bar_mark: str,
    mat: ConcreteMaterials,
    dia_mm: int,
    shape_code: str,
    n_members: int,
    bars_per_member: int,
    dim_A_mm: int,
    dim_B_mm: int = 0,
    dim_C_mm: int = 0,
    cut_length_mm: Optional[int] = None,
    notes: str = "",
) -> BBSRow:
    if cut_length_mm is None:
        if shape_code == "00":
            raw_len = dim_A_mm
        elif shape_code == "11":
            # L-bar: A + B - 0.5*r - d (approx A + B - 1.5*d)
            raw_len = dim_A_mm + dim_B_mm - int(1.5 * dia_mm)
        elif shape_code == "21":
            # U-bar: A + B + C - 3*d
            raw_len = dim_A_mm + dim_B_mm + dim_C_mm - int(3.0 * dia_mm)
        elif shape_code == "51":
            # Closed link: 2*(A + B) + 20*d (two 135-deg seismic hooks)
            raw_len = 2 * (dim_A_mm + dim_B_mm) + 20 * dia_mm
        else:
            raw_len = dim_A_mm + dim_B_mm + dim_C_mm
        # Add lap allowance if continuous bar exceeds 12m stock length
        if raw_len > STOCK_BAR_LENGTH_MM and shape_code in ("00", "21"):
            n_laps = int(math.floor(raw_len / STOCK_BAR_LENGTH_MM))
            raw_len += n_laps * _lap_length_mm(dia_mm)
        cut_length_mm = _round25(raw_len)

    tot_bars = n_members * bars_per_member
    tot_len_m = round(tot_bars * cut_length_mm / 1000.0, 2)
    u_mass = unit_mass_rebar(dia_mm)
    tot_wt = round(tot_len_m * u_mass, 2)
    st_code = "H" if mat.fyk >= 500 else "T"

    return BBSRow(
        member=member,
        bar_mark=bar_mark,
        steel_type=f"{st_code}{dia_mm}",
        dia_mm=dia_mm,
        shape_code=shape_code,
        n_members=n_members,
        bars_per_member=bars_per_member,
        total_bars=tot_bars,
        dim_A_mm=dim_A_mm,
        dim_B_mm=dim_B_mm,
        dim_C_mm=dim_C_mm,
        cut_length_mm=cut_length_mm,
        total_length_m=tot_len_m,
        unit_mass_kg_m=u_mass,
        total_weight_kg=tot_wt,
        location_notes=notes,
    )


def generate_bbs_isolated(
    isolated_list: List[IsolatedFootingDesign],
    mat: ConcreteMaterials,
) -> List[BBSRow]:
    rows: List[BBSRow] = []
    cov = int(mat.c_nom_mm)
    for idx, d in enumerate(isolated_list, start=1):
        mem = f"ISO-{d.support.label}"
        hook_mm = max(150, _round25(d.h * 1000.0 - 2 * cov))
        # Bottom X U-bars (Shape 21)
        bx_len = _round25(d.B_x * 1000.0 - 2 * cov)
        rows.append(_make_row(
            mem, f"F{idx}-01", mat, d.flexure_x.bar_dia_mm, "21",
            1, d.flexure_x.n_bars, hook_mm, bx_len, hook_mm,
            notes=f"Bottom main X ({d.flexure_x.layout_str})",
        ))
        # Bottom Y U-bars (Shape 21)
        ly_len = _round25(d.L_y * 1000.0 - 2 * cov)
        rows.append(_make_row(
            mem, f"F{idx}-02", mat, d.flexure_y.bar_dia_mm, "21",
            1, d.flexure_y.n_bars, hook_mm, ly_len, hook_mm,
            notes=f"Bottom main Y ({d.flexure_y.layout_str})",
        ))
        # Column Starter / Dowel L-bars (Shape 11) — min 4T16 or 8T16 depending on column size
        n_dowels = 8 if max(d.support.cx, d.support.cy) >= 0.45 else 4
        d_dowel = 16
        vert_leg = _round25((d.h * 1000.0 - cov) + 45 * d_dowel)  # into footing + starter lap above top
        horiz_leg = 350
        rows.append(_make_row(
            mem, f"F{idx}-03", mat, d_dowel, "11",
            1, n_dowels, vert_leg, horiz_leg, 0,
            notes="Column starter dowels (L-bars)",
        ))
    return rows


def generate_bbs_combined(
    comb: CombinedFootingDesign,
    mat: ConcreteMaterials,
) -> List[BBSRow]:
    rows: List[BBSRow] = []
    cov = int(mat.c_nom_mm)
    mem = f"COMB-{'-'.join(s.label for s in comb.supports)}"
    hook_mm = max(200, _round25(comb.h * 1000.0 - 2 * cov))
    L_mm = _round25(comb.L_long * 1000.0 - 2 * cov)
    B_mm = _round25(comb.B_trans * 1000.0 - 2 * cov)

    rows.append(_make_row(
        mem, "CF-01", mat, comb.flex_long_top.bar_dia_mm, "21",
        1, comb.flex_long_top.n_bars, hook_mm, L_mm, hook_mm,
        notes=f"Longitudinal Top Hogging ({comb.flex_long_top.layout_str})",
    ))
    rows.append(_make_row(
        mem, "CF-02", mat, comb.flex_long_bot.bar_dia_mm, "21",
        1, comb.flex_long_bot.n_bars, hook_mm, L_mm, hook_mm,
        notes=f"Longitudinal Bottom ({comb.flex_long_bot.layout_str})",
    ))
    n_tr = int(math.ceil((comb.L_long * 1000.0 - 2 * cov) / max(comb.flex_trans_bot.spacing_mm, 100))) + 1
    rows.append(_make_row(
        mem, "CF-03", mat, comb.flex_trans_bot.bar_dia_mm, "21",
        1, n_tr, hook_mm, B_mm, hook_mm,
        notes=f"Transverse Bottom ({comb.flex_trans_bot.layout_str})",
    ))
    # Transverse Top distribution bars @ 250 mm c/c
    n_tr_top = int(math.ceil((comb.L_long * 1000.0 - 2 * cov) / 250.0)) + 1
    rows.append(_make_row(
        mem, "CF-04", mat, 12, "00",
        1, n_tr_top, B_mm, 0, 0,
        notes="Transverse Top distribution / tie bars (T12 @ 250)",
    ))
    if not comb.one_way_shear.shear_ok_without_links:
        n_links = int(math.ceil(comb.L_long * 1000.0 / 200.0)) + 1
        rows.append(_make_row(
            mem, "CF-05", mat, 10, "51",
            1, n_links, B_mm, _round25(comb.h * 1000.0 - 2 * cov), 0,
            notes=f"Shear Stirrups ({comb.one_way_shear.link_layout_str})",
        ))
    return rows


def generate_bbs_strap(
    strap: StrapFootingDesign,
    mat: ConcreteMaterials,
) -> List[BBSRow]:
    rows: List[BBSRow] = []
    cov = int(mat.c_nom_mm)
    mem = f"STRAP-{strap.sup_ext.label}-{strap.sup_int.label}"

    # Pad F1
    h1_hook = max(150, _round25(strap.h1 * 1000.0 - 2 * cov))
    rows.append(_make_row(
        f"{mem} (Pad F1)", "SF-01", mat, strap.flex_pad1_trans.bar_dia_mm, "21",
        1, strap.flex_pad1_trans.n_bars, h1_hook, _round25(strap.B1_trans * 1000.0 - 2 * cov), h1_hook,
        notes=f"Pad F1 Transverse Main ({strap.flex_pad1_trans.layout_str})",
    ))
    rows.append(_make_row(
        f"{mem} (Pad F1)", "SF-02", mat, strap.flex_pad1_long.bar_dia_mm, "21",
        1, strap.flex_pad1_long.n_bars, h1_hook, _round25(strap.L1_long * 1000.0 - 2 * cov), h1_hook,
        notes=f"Pad F1 Longitudinal Dist ({strap.flex_pad1_long.layout_str})",
    ))

    # Pad F2
    h2_hook = max(150, _round25(strap.h2 * 1000.0 - 2 * cov))
    rows.append(_make_row(
        f"{mem} (Pad F2)", "SF-03", mat, strap.flex_pad2_trans.bar_dia_mm, "21",
        1, strap.flex_pad2_trans.n_bars, h2_hook, _round25(strap.B2_trans * 1000.0 - 2 * cov), h2_hook,
        notes=f"Pad F2 Transverse ({strap.flex_pad2_trans.layout_str})",
    ))
    rows.append(_make_row(
        f"{mem} (Pad F2)", "SF-04", mat, strap.flex_pad2_long.bar_dia_mm, "21",
        1, strap.flex_pad2_long.n_bars, h2_hook, _round25(strap.L2_long * 1000.0 - 2 * cov), h2_hook,
        notes=f"Pad F2 Longitudinal ({strap.flex_pad2_long.layout_str})",
    ))

    # Strap Beam Main Top, Bottom Tie & Closed Links
    st_hook = max(300, _round25(strap.h_strap * 1000.0 - 2 * cov))
    st_len = _round25(strap.strap_total_len * 1000.0 - 2 * cov)
    rows.append(_make_row(
        f"{mem} (Beam)", "SB-01", mat, strap.flex_strap_top.bar_dia_mm, "21",
        1, strap.flex_strap_top.n_bars, st_hook, st_len, st_hook,
        notes=f"Strap Beam Main Top Tension ({strap.flex_strap_top.layout_str})",
    ))
    rows.append(_make_row(
        f"{mem} (Beam)", "SB-02", mat, strap.flex_strap_bot.bar_dia_mm, "21",
        1, strap.flex_strap_bot.n_bars, 250, st_len, 250,
        notes=f"Strap Beam Bottom Tie ({strap.flex_strap_bot.layout_str})",
    ))
    link_sp = 150 if not strap.shear_strap.shear_ok_without_links else 200
    n_links = int(math.ceil(st_len / link_sp)) + 1
    rows.append(_make_row(
        f"{mem} (Beam)", "SB-03", mat, 10, "51",
        1, n_links, _round25(strap.b_strap * 1000.0 - 2 * cov), _round25(strap.h_strap * 1000.0 - 2 * cov), 0,
        notes=f"Strap Closed Links ({strap.shear_strap.link_layout_str})",
    ))
    return rows


def generate_bbs_strip(
    mat: ConcreteMaterials,
    wall_strip: Optional[WallStripFootingDesign] = None,
    cont_strip: Optional[ContinuousStripWinklerDesign] = None,
    wall_run_length_m: float = 10.0,
) -> List[BBSRow]:
    rows: List[BBSRow] = []
    cov = int(mat.c_nom_mm)

    if wall_strip is not None:
        mem = f"WALL-STRIP ({wall_run_length_m:.1f}m run)"
        hook = max(150, _round25(wall_strip.h * 1000.0 - 2 * cov))
        n_tr = int(math.ceil((wall_run_length_m * 1000.0) / max(wall_strip.flex_trans.spacing_mm, 100))) + 1
        rows.append(_make_row(
            mem, "WS-01", mat, wall_strip.flex_trans.bar_dia_mm, "21",
            1, n_tr, hook, _round25(wall_strip.B * 1000.0 - 2 * cov), hook,
            notes=f"Wall Strip Main Transverse ({wall_strip.flex_trans.layout_str})",
        ))
        rows.append(_make_row(
            mem, "WS-02", mat, wall_strip.flex_long_dist.bar_dia_mm, "00",
            1, wall_strip.flex_long_dist.n_bars, _round25(wall_run_length_m * 1000.0), 0, 0,
            notes=f"Wall Strip Longitudinal Dist ({wall_strip.flex_long_dist.layout_str})",
        ))

    if cont_strip is not None:
        mem = f"STRIP-{'-'.join(s.label for s in cont_strip.supports)}"
        hook = max(200, _round25(cont_strip.h_depth * 1000.0 - 2 * cov))
        L_mm = _round25(cont_strip.L_total * 1000.0 - 2 * cov)
        B_mm = _round25(cont_strip.B_width * 1000.0 - 2 * cov)
        rows.append(_make_row(
            mem, "CS-01", mat, cont_strip.flex_long_top.bar_dia_mm, "21",
            1, cont_strip.flex_long_top.n_bars, hook, L_mm, hook,
            notes=f"Continuous Strip Long. Top ({cont_strip.flex_long_top.layout_str})",
        ))
        rows.append(_make_row(
            mem, "CS-02", mat, cont_strip.flex_long_bot.bar_dia_mm, "21",
            1, cont_strip.flex_long_bot.n_bars, hook, L_mm, hook,
            notes=f"Continuous Strip Long. Bot ({cont_strip.flex_long_bot.layout_str})",
        ))
        n_tr = int(math.ceil(L_mm / max(cont_strip.flex_trans_bot.spacing_mm, 100))) + 1
        rows.append(_make_row(
            mem, "CS-03", mat, cont_strip.flex_trans_bot.bar_dia_mm, "21",
            1, n_tr, hook, B_mm, hook,
            notes=f"Continuous Strip Transverse ({cont_strip.flex_trans_bot.layout_str})",
        ))
    return rows


def generate_bbs_mat(
    mat_res: MatFoundationDesign,
    mat: ConcreteMaterials,
) -> List[BBSRow]:
    rows: List[BBSRow] = []
    cov = int(mat.c_nom_mm)
    mem = f"MAT ({mat_res.B_x:.1f}x{mat_res.L_y:.1f}x{mat_res.h_mat:.2f}m)"
    Bx_mm = _round25(mat_res.B_x * 1000.0 - 2 * cov)
    Ly_mm = _round25(mat_res.L_y * 1000.0 - 2 * cov)
    h_mm = _round25(mat_res.h_mat * 1000.0 - 2 * cov)

    # 4 Full-Footprint Base Mesh Layers (automatically includes EC2 tension laps > 12m!)
    layers = [
        ("MAT-01", mat_res.base_mesh_bot_x, Bx_mm, Ly_mm, "Bottom Base Mesh X (with 12m stock laps)"),
        ("MAT-02", mat_res.base_mesh_bot_y, Ly_mm, Bx_mm, "Bottom Base Mesh Y (with 12m stock laps)"),
        ("MAT-03", mat_res.base_mesh_top_x, Bx_mm, Ly_mm, "Top Base Mesh X (with 12m stock laps)"),
        ("MAT-04", mat_res.base_mesh_top_y, Ly_mm, Bx_mm, "Top Base Mesh Y (with 12m stock laps)"),
    ]
    for mark, fl, bar_span, dist_span, note in layers:
        n_bars = int(math.ceil(dist_span / max(fl.spacing_mm, 100))) + 1
        rows.append(_make_row(
            mem, mark, mat, fl.bar_dia_mm, "00",
            1, n_bars, bar_span, 0, 0,
            notes=f"{note} — {fl.layout_str}",
        ))

    # Additional Peak Strip Bars where Peak As > Base Mesh As
    peak_pairs = [
        ("MAT-05", mat_res.peak_bot_x, mat_res.base_mesh_bot_x, Bx_mm, Ly_mm, "Bottom Add. Peak Strip X"),
        ("MAT-06", mat_res.peak_bot_y, mat_res.base_mesh_bot_y, Ly_mm, Bx_mm, "Bottom Add. Peak Strip Y"),
        ("MAT-07", mat_res.peak_top_x, mat_res.base_mesh_top_x, Bx_mm, Ly_mm, "Top Add. Peak Strip X"),
        ("MAT-08", mat_res.peak_top_y, mat_res.base_mesh_top_y, Ly_mm, Bx_mm, "Top Add. Peak Strip Y"),
    ]
    for mark, pk, bs, bar_span, dist_span, note in peak_pairs:
        diff_as = pk.As_prov_mm2 - bs.As_prov_mm2
        if diff_as > 50.0:
            # Cover ~30% peak strip width with 0.35*span strip bar length
            strip_len = _round25(max(3000.0, 0.35 * bar_span))
            n_add = max(4, int(math.ceil((0.30 * dist_span) / max(pk.spacing_mm, 100))))
            rows.append(_make_row(
                mem, mark, mat, pk.bar_dia_mm, "00",
                1, n_add, strip_len, 0, 0,
                notes=f"{note} ({pk.layout_str} peak)",
            ))

    # Perimeter Edge U-Bars (Shape 21) @ 200 mm c/c around full mat perimeter
    perim_mm = 2.0 * (mat_res.B_x + mat_res.L_y) * 1000.0
    n_edge_u = int(math.ceil(perim_mm / 200.0))
    rows.append(_make_row(
        mem, "MAT-09", mat, 12, "21",
        1, n_edge_u, 600, h_mm, 600,
        notes="Perimeter Edge Closing U-Bars (T12 @ 200)",
    ))

    # Top Mesh Support Chairs (1 chair per 1.2 m2)
    n_chairs = max(8, int(math.ceil((mat_res.B_x * mat_res.L_y) / 1.2)))
    chair_cut = _round25(2.0 * h_mm + 900.0)
    rows.append(_make_row(
        mem, "MAT-10", mat, 16 if mat_res.h_mat >= 0.70 else 12, "99",
        1, n_chairs, h_mm, 400, 250, cut_length_mm=chair_cut,
        notes="Top-mat support chairs / stools (~1/1.2 m2)",
    ))
    return rows


def build_bbs_dataframe(rows: List[BBSRow]) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Returns (detailed_bbs_df, diameter_summary_df)."""
    if not rows:
        return pd.DataFrame(), pd.DataFrame()

    df = pd.DataFrame([{
        "Member": r.member,
        "Bar Mark": r.bar_mark,
        "Type/Size": r.steel_type,
        "Dia (mm)": r.dia_mm,
        "Shape Code": r.shape_code,
        "No. Mbr": r.n_members,
        "Bars/Mbr": r.bars_per_member,
        "Total Bars": r.total_bars,
        "A (mm)": r.dim_A_mm,
        "B (mm)": r.dim_B_mm,
        "C (mm)": r.dim_C_mm,
        "Cut Len (mm)": r.cut_length_mm,
        "Total Len (m)": r.total_length_m,
        "Unit Wt (kg/m)": r.unit_mass_kg_m,
        "Total Wt (kg)": r.total_weight_kg,
        "Location / Notes": r.location_notes,
    } for r in rows])

    summary = (
        df.groupby("Dia (mm)", as_index=False)
        .agg({"Total Bars": "sum", "Total Len (m)": "sum", "Total Wt (kg)": "sum"})
        .sort_values("Dia (mm)")
    )
    summary["Total Wt +5% Waste (kg)"] = (summary["Total Wt (kg)"] * 1.05).round(2)
    summary["Tonnage (t)"] = (summary["Total Wt +5% Waste (kg)"] / 1000.0).round(3)
    return df, summary
