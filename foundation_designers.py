"""
foundation_designers.py
Eurocode 7 (EN 1997-1) + Eurocode 2 (EN 1992-1-1) Design Engines for:
1. Isolated Pad Footings (auto-sizing B x L x h, EC7 + EC2 flexure, 1-way & punching shear)
2. Combined Footings (2+ collinear columns, resultant centering / property-line restraint,
   discretized SFD/BMD, top/bottom longitudinal & transverse rebar, punching & shear links)
3. Strip Footings:
   - Mode A: Continuous Wall Strip Footing (per linear meter)
   - Mode B: Multi-Column Continuous Strip Footing (1D Winkler Beam-on-Elastic-Foundation FEM)
4. Mat / Raft Foundations:
   - Rigid linear soil pressure check (EC7 bearing, eccentricity, uplift)
   - 2D Mindlin-Reissner Plate on Winkler Elastic Foundation FEM (selective reduced integration)
     yielding 2D settlement w(x,y), bearing pressure q(x,y), bending moments Mxx/Myy/Mxy,
     Wood-Armer design moments (top & bottom X/Y), punching shear at every column, and slab sizing.
"""

from dataclasses import dataclass, field
from typing import List, Dict, Optional, Tuple
import math
import numpy as np
from scipy.sparse import lil_matrix, csc_matrix
from scipy.sparse.linalg import spsolve

from etabs_extractor import SupportLoad
from ec7_geotech import (
    SoilParameters, GeotechCheckResult, verify_spread_foundation_ec7,
    DESIGN_APPROACHES, bearing_resistance_annex_d, elastic_settlement_mm,
    verify_spread_all_sets, group_load_sets, rotate_load_sets,
)
from ec2_concrete import (
    ConcreteMaterials, FlexureResult, OneWayShearResult, PunchingShearResult,
    design_flexure_ec2, check_one_way_shear_ec2, check_punching_shear_base_ec2,
    anchorage_length_mm, select_rebar
)


def _geo_isolated(sup: SupportLoad, B: float, L: float, h: float, soil: SoilParameters, da: str) -> GeotechCheckResult:
    """EC7 check of an isolated pad: every ETABS load set if available, else v2 envelope method."""
    if sup.combos:
        return verify_spread_all_sets(B, L, h, sup.combos, soil, da, P_G=sup.P_G)
    return verify_spread_foundation_ec7(
        B=B, L=L, h=h, V_uls=sup.P_uls, Mx_uls=sup.Mx_uls, My_uls=sup.My_uls,
        Hx_uls=sup.Hx_uls, Hy_uls=sup.Hy_uls, V_sls=sup.P_sls, Mx_sls=sup.Mx_sls, My_sls=sup.My_sls,
        soil=soil, design_approach=da,
    )


def _geo_group(sets: list, B: float, L: float, h: float, soil: SoilParameters, da: str, fallback: dict) -> GeotechCheckResult:
    """EC7 check of a multi-column footing from grouped load sets, or the v2 envelope fallback."""
    if sets:
        return verify_spread_all_sets(B, L, h, sets, soil, da)
    return verify_spread_foundation_ec7(B=B, L=L, h=h, soil=soil, design_approach=da, **fallback)


# =============================================================================
# 1. ISOLATED PAD FOOTING DESIGNER
# =============================================================================
@dataclass
class IsolatedFootingDesign:
    support: SupportLoad
    B_x: float
    L_y: float
    h: float
    d_x: float
    d_y: float
    d_avg: float
    geotech: GeotechCheckResult
    flexure_x: FlexureResult       # Bottom steel parallel to X (resisting My / cantilever X)
    flexure_y: FlexureResult       # Bottom steel parallel to Y (resisting Mx / cantilever Y)
    shear_x: OneWayShearResult
    shear_y: OneWayShearResult
    punching: PunchingShearResult
    anchorage_ok: bool
    l_bd_mm: float
    concrete_vol_m3: float
    formwork_area_m2: float
    steel_weight_kg: float
    status: str
    flexure_top: Optional[FlexureResult] = None   # top mesh when the column can go into tension (uplift)


def design_isolated_footing(
    sup: SupportLoad,
    soil: SoilParameters,
    mat: ConcreteMaterials,
    design_approach: str = "DA1",
    min_depth_m: float = 0.35,
    max_depth_m: float = 1.80,
    dim_step_m: float = 0.10,
    depth_step_m: float = 0.05,
    prefer_square: bool = True,
) -> IsolatedFootingDesign:
    """
    Auto-sizes an isolated pad footing (B_x along X, L_y along Y, depth h) for a single ETABS support
    satisfying EN 1997-1 bearing/sliding/eccentricity/settlement and EN 1992-1-1 flexure/shear/punching.
    """
    # Initial plan size estimate
    q_est = soil.q_allow_sls if soil.analysis_type == "direct_allowable" else 180.0
    area_init = max(1.0, (sup.P_sls * 1.15) / max(q_est, 50.0))
    side_init = math.ceil(math.sqrt(area_init) / dim_step_m) * dim_step_m
    B_x = max(side_init, sup.cx + 0.60, 1.0)
    L_y = max(side_init, sup.cy + 0.60, 1.0)
    if not prefer_square:
        diff = sup.cy - sup.cx
        L_y = max(1.0, round((B_x + diff) / dim_step_m) * dim_step_m)

    h = min_depth_m

    # Step 1: Grow B_x, L_y until EC7 geotechnical checks pass
    for _ in range(80):
        geo = _geo_isolated(sup, B_x, L_y, h, soil, design_approach)
        if geo.overall_ok:
            break
        # Expand more along direction with larger eccentricity
        if prefer_square:
            B_x = round(B_x + dim_step_m, 3)
            L_y = round(L_y + dim_step_m, 3)
        else:
            if geo.e_x / B_x >= geo.e_y / L_y:
                B_x = round(B_x + dim_step_m, 3)
            else:
                L_y = round(L_y + dim_step_m, 3)
        if B_x > 10.0 or L_y > 10.0:
            break

    # Step 2: Iterate thickness h until EC2 flexure (singly reinforced), one-way shear, and punching pass
    bar_est_m = mat.preferred_bar_mm / 1000.0
    cover_m = mat.c_nom_mm / 1000.0

    best_design = None
    while h <= max_depth_m + 1e-6:
        # Re-verify EC7 with updated self-weight h
        geo = _geo_isolated(sup, B_x, L_y, h, soil, design_approach)
        if not geo.overall_ok and B_x < 10.0:
            B_x = round(B_x + dim_step_m, 3)
            L_y = round(L_y + dim_step_m, 3)
            continue

        d_x = max(0.15, h - cover_m - 0.5 * bar_est_m)
        d_y = max(0.15, h - cover_m - 1.5 * bar_est_m)
        d_avg = 0.5 * (d_x + d_y)

        # Net ULS soil pressure under column loads (excluding footing self-weight which equilibrates itself)
        V_u = max(sup.P_uls, 1e-3)
        My_u = abs(sup.My_uls) + abs(sup.Hx_uls) * h
        Mx_u = abs(sup.Mx_uls) + abs(sup.Hy_uls) * h
        q_avg_u = V_u / (B_x * L_y)
        dq_x = (6.0 * My_u) / (L_y * (B_x ** 2))
        dq_y = (6.0 * Mx_u) / (B_x * (L_y ** 2))

        # Edge pressures along X (for bending/shear about Y) and along Y (about X)
        q_x_edge = q_avg_u + dq_x
        q_x_face = q_avg_u + dq_x * (sup.cx / B_x)
        cant_x = max(0.0, 0.5 * (B_x - sup.cx))

        q_y_edge = q_avg_u + dq_y
        q_y_face = q_avg_u + dq_y * (sup.cy / L_y)
        cant_y = max(0.0, 0.5 * (L_y - sup.cy))

        # Cantilever bending moments at column face (exact trapezoidal load integration)
        # M = L * cant^2 * (q_face/6 + q_edge/3)
        M_ed_x = L_y * (cant_x ** 2) * (q_x_face / 6.0 + q_x_edge / 3.0)
        M_ed_y = B_x * (cant_y ** 2) * (q_y_face / 6.0 + q_y_edge / 3.0)

        flex_x = design_flexure_ec2(M_ed_x, L_y, h, d_x, mat, per_meter_strip=False)
        flex_y = design_flexure_ec2(M_ed_y, B_x, h, d_y, mat, per_meter_strip=False)

        # One-way beam shear at distance d from column face
        shear_len_x = max(0.0, cant_x - d_x)
        if shear_len_x > 0:
            q_at_dx = q_avg_u + dq_x * ((sup.cx + 2.0 * d_x) / B_x)
            V_ed_x = L_y * shear_len_x * 0.5 * (q_at_dx + q_x_edge)
        else:
            V_ed_x = 0.0

        shear_len_y = max(0.0, cant_y - d_y)
        if shear_len_y > 0:
            q_at_dy = q_avg_u + dq_y * ((sup.cy + 2.0 * d_y) / L_y)
            V_ed_y = B_x * shear_len_y * 0.5 * (q_at_dy + q_y_edge)
        else:
            V_ed_y = 0.0

        sh_x = check_one_way_shear_ec2(V_ed_x, L_y, d_x, flex_x.As_prov_mm2, mat, design_links_if_needed=False)
        sh_y = check_one_way_shear_ec2(V_ed_y, B_x, d_y, flex_y.As_prov_mm2, mat, design_links_if_needed=False)

        # Two-way punching shear (EN 1992-1-1 Section 6.4.4(2))
        rho_lx = flex_x.As_prov_mm2 / (L_y * 1000.0 * d_x * 1000.0)
        rho_ly = flex_y.As_prov_mm2 / (B_x * 1000.0 * d_y * 1000.0)
        punch = check_punching_shear_base_ec2(
            V_ed_kN=V_u, Mx_ed_kNm=Mx_u, My_ed_kNm=My_u,
            cx_m=sup.cx, cy_m=sup.cy, d_m=d_avg,
            q_net_uls_kPa=q_avg_u, rho_lx=rho_lx, rho_ly=rho_ly, mat=mat,
            edge_dist_x_neg=cant_x, edge_dist_x_pos=cant_x,
            edge_dist_y_neg=cant_y, edge_dist_y_pos=cant_y,
        )

        # Anchorage check
        max_dia = max(flex_x.bar_dia_mm, flex_y.bar_dia_mm)
        l_bd = anchorage_length_mm(max_dia, mat)
        avail_anch = (min(cant_x, cant_y) * 1000.0 - mat.c_nom_mm) + (h * 1000.0 - 2.0 * mat.c_nom_mm)
        anch_ok = avail_anch >= l_bd

        # Uplift (column in tension): footing + backfill weight hangs from the column -> hogging, top steel
        flex_top = None
        if sup.P_min < 0.0:
            w_down = 1.0 * (h * 25.0 + max(0.0, soil.df - h) * soil.gamma)  # kPa, gamma_G = 1.0
            cant_max = max(cant_x, cant_y)
            M_top = max(B_x, L_y) * w_down * cant_max ** 2 / 2.0
            flex_top = design_flexure_ec2(M_top, max(B_x, L_y), h, d_x, mat, per_meter_strip=False)

        conc_vol = B_x * L_y * h
        form_area = 2.0 * (B_x + L_y) * h
        # Steel weight estimate (both layers including end L-hooks of 0.35*h)
        len_bar_x = (B_x - 2.0 * cover_m) + 2.0 * max(0.15, h - 2.0 * cover_m)
        len_bar_y = (L_y - 2.0 * cover_m) + 2.0 * max(0.15, h - 2.0 * cover_m)
        wt_x = flex_x.n_bars * len_bar_x * (flex_x.bar_dia_mm ** 2 / 162.0)
        wt_y = flex_y.n_bars * len_bar_y * (flex_y.bar_dia_mm ** 2 / 162.0)
        wt_top = 0.0
        if flex_top is not None:
            wt_top = flex_top.n_bars * 2.0 * (max(B_x, L_y) - 2.0 * cover_m) * (flex_top.bar_dia_mm ** 2 / 162.0)
        steel_kg = (wt_x + wt_y + wt_top) * 1.05  # +5% wastage/chairs

        all_ok = (
            geo.overall_ok
            and not flex_x.compression_steel_needed
            and not flex_y.compression_steel_needed
            and sh_x.shear_ok_without_links
            and sh_y.shear_ok_without_links
            and punch.punching_ok
        )

        best_design = IsolatedFootingDesign(
            support=sup, B_x=B_x, L_y=L_y, h=round(h, 3),
            d_x=round(d_x, 3), d_y=round(d_y, 3), d_avg=round(d_avg, 3),
            geotech=geo, flexure_x=flex_x, flexure_y=flex_y,
            shear_x=sh_x, shear_y=sh_y, punching=punch,
            anchorage_ok=anch_ok, l_bd_mm=l_bd,
            concrete_vol_m3=round(conc_vol, 3),
            formwork_area_m2=round(form_area, 2),
            steel_weight_kg=round(steel_kg, 1),
            status="PASS" if all_ok else "CHECK",
            flexure_top=flex_top,
        )
        if all_ok:
            break
        h = round(h + depth_step_m, 3)

    return best_design


# =============================================================================
# 2. COMBINED FOOTING DESIGNER (2+ COLLINEAR COLUMNS)
# =============================================================================
@dataclass
class CombinedFootingDesign:
    supports: List[SupportLoad]
    axis_angle_deg: float
    L_long: float                 # Longitudinal length (m)
    B_trans: float                # Transverse width (m)
    h: float                      # Thickness (m)
    x_origin_local: float         # Left edge local coordinate (m)
    col_local_positions: List[float]
    geotech: GeotechCheckResult
    x_stations: np.ndarray        # Discretized stations along length (m)
    q_uls_line: np.ndarray        # Net ULS soil line reaction (kN/m)
    V_uls_diagram: np.ndarray     # Shear force diagram (kN)
    M_uls_diagram: np.ndarray     # Bending moment diagram (kN.m) (+ve = tension bottom, -ve = tension top)
    flex_long_top: FlexureResult
    flex_long_bot: FlexureResult
    flex_trans_bot: FlexureResult
    one_way_shear: OneWayShearResult
    punching_results: Dict[str, PunchingShearResult]
    concrete_vol_m3: float
    formwork_area_m2: float
    steel_weight_kg: float
    status: str


def design_combined_footing(
    supports: List[SupportLoad],
    soil: SoilParameters,
    mat: ConcreteMaterials,
    design_approach: str = "DA1",
    left_edge_limit_m: Optional[float] = None,   # Max overhang left of first column (property line)
    right_edge_limit_m: Optional[float] = None,  # Max overhang right of last column
    min_depth_m: float = 0.45,
    max_depth_m: float = 2.00,
) -> CombinedFootingDesign:
    """
    Designs a rectangular combined footing supporting 2 or more collinear columns from ETABS.
    Aligns local longitudinal axis from first to last column, centers footing on SLS resultant
    (respecting property line constraints if specified), computes exact SFD/BMD, longitudinal
    top & bottom steel, transverse steel under column strips, one-way shear, and punching shear.
    """
    if len(supports) < 2:
        raise ValueError("Combined footing requires at least 2 columns.")

    # Project columns onto line from first to farthest column
    coords = np.array([[s.x, s.y] for s in supports], dtype=float)
    # Use PCA / line from min to max span
    diffs = coords[:, None, :] - coords[None, :, :]
    dists = np.hypot(diffs[:, :, 0], diffs[:, :, 1])
    i0, i1 = np.unravel_index(np.argmax(dists), dists.shape)
    p0 = coords[i0]
    vec = coords[i1] - coords[i0]
    span_len = max(float(np.linalg.norm(vec)), 0.1)
    u_long = vec / span_len
    axis_angle = math.degrees(math.atan2(u_long[1], u_long[0]))

    # Sort supports along local longitudinal axis s_loc
    s_locs = [float(np.dot(np.array([s.x, s.y]) - p0, u_long)) for s in supports]
    order = np.argsort(s_locs)
    sorted_sups = [supports[i] for i in order]
    col_s = [s_locs[i] - s_locs[order[0]] for i in order]  # Shift so first col is at s=0
    span_total = col_s[-1]

    # Resultant SLS vertical load & center of gravity
    P_sls_tot = sum(s.P_sls for s in sorted_sups)
    P_uls_tot = sum(s.P_uls for s in sorted_sups)
    # Project column moments onto longitudinal bending axis
    # Moment in plane of u_long: M_long = My * ux - Mx * uy
    M_sls_long_cols = sum(s.My_sls * u_long[0] + s.Mx_sls * u_long[1] for s in sorted_sups)
    M_uls_long_cols = sum(s.My_uls * u_long[0] + s.Mx_uls * u_long[1] for s in sorted_sups)

    x_res_sls = (sum(s.P_sls * pos for s, pos in zip(sorted_sups, col_s)) + M_sls_long_cols) / max(P_sls_tot, 1e-3)

    # Determine left/right overhang to center footing on resultant x_res_sls
    c0_half = 0.5 * max(sorted_sups[0].cx, sorted_sups[0].cy)
    cn_half = 0.5 * max(sorted_sups[-1].cx, sorted_sups[-1].cy)
    min_left = c0_half + 0.15
    min_right = cn_half + 0.15

    if left_edge_limit_m is not None:
        left_oh = max(c0_half, left_edge_limit_m)
    else:
        left_oh = max(min_left, 0.75)

    # Try centering: L_long = 2 * (x_res_sls + left_oh)
    L_ideal = 2.0 * (x_res_sls + left_oh)
    min_L_needed = left_oh + span_total + min_right
    L_long = max(L_ideal, min_L_needed)
    if right_edge_limit_m is not None:
        max_L = left_oh + span_total + max(cn_half, right_edge_limit_m)
        L_long = min(L_long, max_L)
    L_long = math.ceil(L_long / 0.10) * 0.10
    right_oh = L_long - left_oh - span_total
    if right_oh < cn_half:
        L_long = math.ceil((left_oh + span_total + min_right) / 0.10) * 0.10
        right_oh = L_long - left_oh - span_total

    # Local coordinates relative to footing left edge = 0
    col_x = [left_oh + p for p in col_s]
    footing_center = 0.5 * L_long

    # Eccentricity of resultant relative to footing geometric center
    M_sls_about_center = sum(s.P_sls * (x - footing_center) for s, x in zip(sorted_sups, col_x)) + M_sls_long_cols
    M_uls_about_center = sum(s.P_uls * (x - footing_center) for s, x in zip(sorted_sups, col_x)) + M_uls_long_cols
    Mx_sls_trans = sum(abs(s.Mx_sls * u_long[0] - s.My_sls * u_long[1]) for s in sorted_sups)
    Mx_uls_trans = sum(abs(s.Mx_uls * u_long[0] - s.My_uls * u_long[1]) for s in sorted_sups)
    Hx_uls_tot = sum(s.Hx_uls for s in sorted_sups)
    Hy_uls_tot = sum(s.Hy_uls for s in sorted_sups)

    # Per-load-set grouping about the footing centre (global coords), rotated to the footing axis
    c_glob = np.array([sorted_sups[0].x, sorted_sups[0].y]) + u_long * (footing_center - left_oh)
    comb_sets = rotate_load_sets(group_load_sets(sorted_sups, float(c_glob[0]), float(c_glob[1])),
                                 float(u_long[0]), float(u_long[1]))
    comb_fallback = dict(V_uls=P_uls_tot, Mx_uls=Mx_uls_trans, My_uls=M_uls_about_center,
                         Hx_uls=Hx_uls_tot, Hy_uls=Hy_uls_tot,
                         V_sls=P_sls_tot, Mx_sls=Mx_sls_trans, My_sls=M_sls_about_center)

    # Size transverse width B_trans via EC7
    q_est = soil.q_allow_sls if soil.analysis_type == "direct_allowable" else 180.0
    B_trans = max(1.20, math.ceil((P_sls_tot * 1.15 / (max(q_est, 50.0) * L_long)) / 0.10) * 0.10)
    h = min_depth_m

    for _ in range(80):
        geo = _geo_group(comb_sets, L_long, B_trans, h, soil, design_approach, comb_fallback)
        if geo.overall_ok:
            break
        B_trans = round(B_trans + 0.10, 3)
        if B_trans > 8.0:
            break

    # Compute discretized 1D net ULS soil reaction, SFD, BMD (N=1001 points)
    n_pts = 1001
    x_arr = np.linspace(0.0, L_long, n_pts)
    dx = x_arr[1] - x_arr[0]

    # Linear net ULS soil pressure line load w_soil(x) = q_net(x) * B_trans (kN/m)
    w_avg = P_uls_tot / L_long
    dw = (12.0 * M_uls_about_center) / (L_long ** 3)  # slope of line load (kN/m^2)
    w_soil = w_avg + dw * (x_arr - footing_center)

    # Integrate upward soil reaction and downward column loads (distributed over column width cx)
    w_cols = np.zeros_like(x_arr)
    for s, xc in zip(sorted_sups, col_x):
        c_len = max(s.cx, 0.25)
        mask = (x_arr >= xc - 0.5 * c_len) & (x_arr <= xc + 0.5 * c_len)
        if not np.any(mask):
            idx = int(np.argmin(np.abs(x_arr - xc)))
            w_cols[idx] += s.P_uls / dx
        else:
            w_cols[mask] += s.P_uls / (np.sum(mask) * dx)

    # Net upward intensity = w_soil - w_cols
    net_w = w_soil - w_cols
    V_arr = np.zeros_like(x_arr)
    M_arr = np.zeros_like(x_arr)
    # Trapezoidal integration
    V_arr[1:] = np.cumsum(0.5 * (net_w[:-1] + net_w[1:]) * dx)
    # Include concentrated column moments M_long at column centers
    M_conc = np.zeros_like(x_arr)
    for s, xc in zip(sorted_sups, col_x):
        m_c = s.My_uls * u_long[0] + s.Mx_uls * u_long[1]
        M_conc[x_arr >= xc] += m_c
    M_arr[1:] = np.cumsum(0.5 * (V_arr[:-1] + V_arr[1:]) * dx) + M_conc[1:]

    # Sign convention: upward soil reaction creates positive sagging (bottom tension) on cantilevers,
    # and negative hogging (top tension) between columns!
    M_bot_max = max(0.0, float(np.max(M_arr)))
    M_top_max = max(0.0, float(-np.min(M_arr)))

    # Iterate depth h for flexure, shear, and punching at every column
    cover_m = mat.c_nom_mm / 1000.0
    bar_m = mat.preferred_bar_mm / 1000.0

    best_res = None
    while h <= max_depth_m + 1e-6:
        geo = _geo_group(comb_sets, L_long, B_trans, h, soil, design_approach, comb_fallback)
        d_long = max(0.20, h - cover_m - 0.5 * bar_m)
        d_trans = max(0.20, h - cover_m - 1.5 * bar_m)
        d_avg = 0.5 * (d_long + d_trans)

        flex_top = design_flexure_ec2(M_top_max, B_trans, h, d_long, mat, per_meter_strip=False)
        flex_bot = design_flexure_ec2(M_bot_max, B_trans, h, d_long, mat, per_meter_strip=False)

        # Transverse bending under heaviest column (effective strip width b_eff = min(B_trans, cx + 1.5*d))
        max_col = max(sorted_sups, key=lambda s: s.P_uls)
        cant_t = max(0.0, 0.5 * (B_trans - max_col.cy))
        q_trans = max_col.P_uls / B_trans  # kN/m along transverse width
        M_trans = 0.5 * q_trans * (cant_t ** 2)
        b_strip = min(L_long, max_col.cx + 1.5 * d_long)
        flex_trans = design_flexure_ec2(M_trans / max(b_strip, 0.5), 1.0, h, d_trans, mat, per_meter_strip=True)

        # Critical one-way shear at distance d_long from every column face
        V_crit = 0.0
        for s, xc in zip(sorted_sups, col_x):
            x_left_d = xc - 0.5 * s.cx - d_long
            x_right_d = xc + 0.5 * s.cx + d_long
            if 0.0 <= x_left_d <= L_long:
                V_crit = max(V_crit, abs(float(np.interp(x_left_d, x_arr, V_arr))))
            if 0.0 <= x_right_d <= L_long:
                V_crit = max(V_crit, abs(float(np.interp(x_right_d, x_arr, V_arr))))

        As_shear = max(flex_top.As_prov_mm2, flex_bot.As_prov_mm2)
        sh_1way = check_one_way_shear_ec2(V_crit, B_trans, d_long, As_shear, mat, design_links_if_needed=True)

        # Punching shear at every column
        rho_l = max(flex_top.As_prov_mm2, flex_bot.As_prov_mm2) / (B_trans * 1000.0 * d_long * 1000.0)
        rho_t = flex_trans.As_prov_mm2 / (1000.0 * d_trans * 1000.0)
        punch_dict: Dict[str, PunchingShearResult] = {}
        all_punch_ok = True
        for s, xc in zip(sorted_sups, col_x):
            q_loc = float(np.interp(xc, x_arr, w_soil)) / B_trans
            p_res = check_punching_shear_base_ec2(
                V_ed_kN=s.P_uls, Mx_ed_kNm=s.Mx_uls, My_ed_kNm=s.My_uls,
                cx_m=s.cx, cy_m=s.cy, d_m=d_avg,
                q_net_uls_kPa=max(0.0, q_loc), rho_lx=rho_l, rho_ly=rho_t, mat=mat,
                edge_dist_x_neg=max(0.0, xc - 0.5 * s.cx),
                edge_dist_x_pos=max(0.0, (L_long - xc) - 0.5 * s.cx),
                edge_dist_y_neg=max(0.0, 0.5 * (B_trans - s.cy)),
                edge_dist_y_pos=max(0.0, 0.5 * (B_trans - s.cy)),
            )
            punch_dict[s.label] = p_res
            if not p_res.punching_ok:
                all_punch_ok = False

        conc_vol = L_long * B_trans * h
        form_area = 2.0 * (L_long + B_trans) * h
        wt_long = (flex_top.n_bars * (flex_top.bar_dia_mm ** 2 / 162.0) +
                   flex_bot.n_bars * (flex_bot.bar_dia_mm ** 2 / 162.0)) * (L_long + 0.4)
        n_trans = int(math.ceil(L_long * 1000.0 / max(flex_trans.spacing_mm, 100))) + 1
        wt_trans = 2.0 * n_trans * (B_trans + 0.3) * (flex_trans.bar_dia_mm ** 2 / 162.0)
        steel_kg = (wt_long + wt_trans) * 1.08

        ok_all = (
            geo.overall_ok
            and not flex_top.compression_steel_needed
            and not flex_bot.compression_steel_needed
            and sh_1way.shear_ok_without_links
            and all_punch_ok
        )

        best_res = CombinedFootingDesign(
            supports=sorted_sups, axis_angle_deg=axis_angle,
            L_long=round(L_long, 3), B_trans=round(B_trans, 3), h=round(h, 3),
            x_origin_local=-left_oh, col_local_positions=col_x,
            geotech=geo, x_stations=x_arr, q_uls_line=w_soil,
            V_uls_diagram=V_arr, M_uls_diagram=M_arr,
            flex_long_top=flex_top, flex_long_bot=flex_bot, flex_trans_bot=flex_trans,
            one_way_shear=sh_1way, punching_results=punch_dict,
            concrete_vol_m3=round(conc_vol, 3),
            formwork_area_m2=round(form_area, 2),
            steel_weight_kg=round(steel_kg, 1),
            status="PASS" if ok_all else "CHECK",
        )
        if ok_all:
            break
        h = round(h + 0.05, 3)

    return best_res


# =============================================================================
# 3. STRIP FOOTING DESIGNER (WALL STRIP & MULTI-COLUMN WINKLER BEAM FEM)
# =============================================================================
@dataclass
class WallStripFootingDesign:
    B: float
    h: float
    wall_thickness: float
    geotech: GeotechCheckResult
    flex_trans: FlexureResult       # Main transverse bottom steel per meter run
    flex_long_dist: FlexureResult   # Longitudinal distribution steel per meter width
    one_way_shear: OneWayShearResult
    concrete_vol_per_m: float
    steel_kg_per_m: float
    status: str


def design_wall_strip_footing(
    P_sls_kNm: float,
    P_uls_kNm: float,
    M_sls_kNm_m: float,
    M_uls_kNm_m: float,
    H_uls_kNm: float,
    wall_thickness_m: float,
    soil: SoilParameters,
    mat: ConcreteMaterials,
    design_approach: str = "DA1",
    min_depth_m: float = 0.30,
    max_depth_m: float = 1.50,
) -> WallStripFootingDesign:
    """Designs a continuous wall strip footing per 1.0 m run (EC7 + EC2)."""
    L_ref = 10.0  # Use L/B >= 10 strip assumption for EC7 shape factors
    q_est = soil.q_allow_sls if soil.analysis_type == "direct_allowable" else 180.0
    B = max(wall_thickness_m + 0.40, math.ceil((P_sls_kNm * 1.15 / max(q_est, 50.0)) / 0.05) * 0.05, 0.80)
    h = min_depth_m

    for _ in range(100):
        geo = verify_spread_foundation_ec7(
            B=B, L=L_ref, h=h,
            V_uls=P_uls_kNm * L_ref, Mx_uls=0.0, My_uls=M_uls_kNm_m * L_ref,
            Hx_uls=H_uls_kNm * L_ref, Hy_uls=0.0,
            V_sls=P_sls_kNm * L_ref, Mx_sls=0.0, My_sls=M_sls_kNm_m * L_ref,
            soil=soil, design_approach=design_approach,
        )
        if geo.overall_ok:
            break
        B = round(B + 0.05, 3)
        if B > 6.0:
            break

    cover_m = mat.c_nom_mm / 1000.0
    bar_m = mat.preferred_bar_mm / 1000.0
    best = None
    while h <= max_depth_m + 1e-6:
        geo = verify_spread_foundation_ec7(
            B=B, L=L_ref, h=h,
            V_uls=P_uls_kNm * L_ref, Mx_uls=0.0, My_uls=M_uls_kNm_m * L_ref,
            Hx_uls=H_uls_kNm * L_ref, Hy_uls=0.0,
            V_sls=P_sls_kNm * L_ref, Mx_sls=0.0, My_sls=M_sls_kNm_m * L_ref,
            soil=soil, design_approach=design_approach,
        )
        d = max(0.15, h - cover_m - 0.5 * bar_m)
        q_avg = P_uls_kNm / B
        dq = 6.0 * (abs(M_uls_kNm_m) + abs(H_uls_kNm) * h) / (B ** 2)
        q_edge = q_avg + dq
        q_face = q_avg + dq * (wall_thickness_m / B)
        cant = max(0.0, 0.5 * (B - wall_thickness_m))

        M_ed = (cant ** 2) * (q_face / 6.0 + q_edge / 3.0)
        flex_t = design_flexure_ec2(M_ed, 1.0, h, d, mat, per_meter_strip=True)
        # Longitudinal distribution steel >= max(20% As_main, As_min)
        flex_l = design_flexure_ec2(0.0, B, h, d - bar_m, mat, per_meter_strip=False)

        sh_len = max(0.0, cant - d)
        if sh_len > 0:
            q_d = q_avg + dq * ((wall_thickness_m + 2.0 * d) / B)
            V_ed = sh_len * 0.5 * (q_d + q_edge)
        else:
            V_ed = 0.0
        sh = check_one_way_shear_ec2(V_ed, 1.0, d, flex_t.As_prov_mm2, mat, design_links_if_needed=False)

        conc_m = B * h
        wt_t = (1000.0 / max(flex_t.spacing_mm, 100)) * (B + 0.3) * (flex_t.bar_dia_mm ** 2 / 162.0)
        wt_l = flex_l.n_bars * 1.0 * (flex_l.bar_dia_mm ** 2 / 162.0)
        ok_all = geo.overall_ok and not flex_t.compression_steel_needed and sh.shear_ok_without_links
        best = WallStripFootingDesign(
            B=round(B, 3), h=round(h, 3), wall_thickness=wall_thickness_m,
            geotech=geo, flex_trans=flex_t, flex_long_dist=flex_l,
            one_way_shear=sh, concrete_vol_per_m=round(conc_m, 3),
            steel_kg_per_m=round((wt_t + wt_l) * 1.05, 1),
            status="PASS" if ok_all else "CHECK",
        )
        if ok_all:
            break
        h = round(h + 0.05, 3)
    return best


@dataclass
class ContinuousStripWinklerDesign:
    supports: List[SupportLoad]
    L_total: float
    B_width: float
    h_depth: float
    col_local_x: List[float]
    x_nodes: np.ndarray
    settlement_sls_mm: np.ndarray
    q_sls_kPa: np.ndarray
    q_uls_kPa: np.ndarray
    V_uls_kN: np.ndarray
    M_uls_kNm: np.ndarray
    q_max_sls_kPa: float
    q_rd_uls_kPa: float
    max_settlement_mm: float
    flex_long_top: FlexureResult
    flex_long_bot: FlexureResult
    flex_trans_bot: FlexureResult
    one_way_shear: OneWayShearResult
    punching_results: Dict[str, PunchingShearResult]
    concrete_vol_m3: float
    formwork_area_m2: float
    steel_weight_kg: float
    status: str


def _solve_winkler_beam_1d(
    L: float,
    B: float,
    h: float,
    Ec_kPa: float,
    ks_kNm3: float,
    point_loads: List[Tuple[float, float, float]],  # (x, P_down_kN, M_kNm)
    n_elems: int = 120,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Solves a 1D Euler-Bernoulli beam on a Winkler elastic foundation (2 DOFs/node: w, theta)
    using exact Hermitian cubic finite elements with consistent Winkler spring matrix.
    Returns: x_nodes, w_m (downward positive), q_kPa, V_kN, M_kNm (+ve sagging / bottom tension).
    """
    n_nodes = n_elems + 1
    x = np.linspace(0.0, L, n_nodes)
    Le = L / n_elems
    I = B * (h ** 3) / 12.0
    EI = Ec_kPa * I
    kw = ks_kNm3 * B  # kN/m^2 (spring stiffness per unit length)

    # Element bending stiffness matrix (4x4)
    ke_b = (EI / (Le ** 3)) * np.array([
        [12.0,       6.0 * Le,  -12.0,       6.0 * Le],
        [6.0 * Le,   4.0 * Le**2, -6.0 * Le, 2.0 * Le**2],
        [-12.0,     -6.0 * Le,   12.0,      -6.0 * Le],
        [6.0 * Le,   2.0 * Le**2, -6.0 * Le, 4.0 * Le**2],
    ])
    # Consistent Winkler foundation stiffness matrix (4x4)
    ke_w = (kw * Le / 420.0) * np.array([
        [156.0,       22.0 * Le,   54.0,       -13.0 * Le],
        [22.0 * Le,    4.0 * Le**2, 13.0 * Le,  -3.0 * Le**2],
        [54.0,        13.0 * Le,  156.0,       -22.0 * Le],
        [-13.0 * Le,  -3.0 * Le**2, -22.0 * Le,  4.0 * Le**2],
    ])
    ke = ke_b + ke_w

    ndof = 2 * n_nodes
    K = lil_matrix((ndof, ndof), dtype=float)
    for e in range(n_elems):
        dofs = [2 * e, 2 * e + 1, 2 * e + 2, 2 * e + 3]
        for a in range(4):
            for b in range(4):
                K[dofs[a], dofs[b]] += ke[a, b]

    F = np.zeros(ndof, dtype=float)
    for xp, P, M in point_loads:
        # Map load to element using Hermitian shape functions for exact nodal equivalence
        e_idx = min(n_elems - 1, max(0, int(xp / Le)))
        xi = (xp - x[e_idx]) / Le
        N1 = 1.0 - 3.0 * xi**2 + 2.0 * xi**3
        N2 = Le * (xi - 2.0 * xi**2 + xi**3)
        N3 = 3.0 * xi**2 - 2.0 * xi**3
        N4 = Le * (-xi**2 + xi**3)
        dN1 = (-6.0 * xi + 6.0 * xi**2) / Le
        dN2 = 1.0 - 4.0 * xi + 3.0 * xi**2
        dN3 = (6.0 * xi - 6.0 * xi**2) / Le
        dN4 = -2.0 * xi + 3.0 * xi**2
        dofs = [2 * e_idx, 2 * e_idx + 1, 2 * e_idx + 2, 2 * e_idx + 3]
        F[dofs[0]] += P * N1 + M * dN1
        F[dofs[1]] += P * N2 + M * dN2
        F[dofs[2]] += P * N3 + M * dN3
        F[dofs[3]] += P * N4 + M * dN4

    u = spsolve(K.tocsc(), F)
    w = u[0::2]
    q_kPa = ks_kNm3 * w

    # Recover element internal M and V via element bending stiffness ke_b * u_e
    M_node = np.zeros(n_nodes, dtype=float)
    V_node = np.zeros(n_nodes, dtype=float)
    counts = np.zeros(n_nodes, dtype=float)
    for e in range(n_elems):
        dofs = [2 * e, 2 * e + 1, 2 * e + 2, 2 * e + 3]
        f_int = ke_b @ u[dofs]
        # With w downward positive, curvature w'' > 0 means bottom tension (sagging M > 0)
        # Element nodal moments: M_left = +f_int[1], M_right = -f_int[3]
        # Let's verify sign: for cantilever / sagging under downward load at center:
        # u = [w1, th1, w2, th2]; M(x) = -EI w'' (for upward w) -> for downward w, bottom tension is M = +EI w''?
        # Wait: under downward point load at midspan of a beam on Winkler springs, beam bends concave UP (smiley face -> bottom tension).
        # Concave UP in downward-positive w means w is MAX at center, so w'' < 0 at center!
        # Therefore sagging (bottom tension) corresponds to M = -EI * w''!
        # Let's compute M = -EI w'' directly from Hermite second derivatives at xi=0 and xi=1:
        ue = u[dofs]
        w_dd_0 = (-6.0 * ue[0] - 4.0 * Le * ue[1] + 6.0 * ue[2] - 2.0 * Le * ue[3]) / (Le ** 2)
        w_dd_1 = (6.0 * ue[0] + 2.0 * Le * ue[1] - 6.0 * ue[2] + 4.0 * Le * ue[3]) / (Le ** 2)
        w_ddd = (12.0 * ue[0] + 6.0 * Le * ue[1] - 12.0 * ue[2] + 6.0 * Le * ue[3]) / (Le ** 3)
        M0 = -EI * w_dd_0
        M1 = -EI * w_dd_1
        V_el = -EI * w_ddd

        M_node[e] += M0
        M_node[e + 1] += M1
        V_node[e] += V_el
        V_node[e + 1] += V_el
        counts[e] += 1.0
        counts[e + 1] += 1.0

    M_node /= counts
    V_node /= counts
    return x, w, q_kPa, V_node, M_node


def design_continuous_strip_footing(
    supports: List[SupportLoad],
    soil: SoilParameters,
    mat: ConcreteMaterials,
    design_approach: str = "DA1",
    overhang_m: float = 0.75,
    min_depth_m: float = 0.50,
    max_depth_m: float = 2.00,
) -> ContinuousStripWinklerDesign:
    """
    Designs a multi-column continuous strip footing along an axis of ETABS columns
    using 1D Beam-on-Winkler-Elastic-Foundation FEM.
    """
    if len(supports) < 2:
        raise ValueError("Continuous column strip footing requires at least 2 columns.")

    coords = np.array([[s.x, s.y] for s in supports], dtype=float)
    diffs = coords[:, None, :] - coords[None, :, :]
    dists = np.hypot(diffs[:, :, 0], diffs[:, :, 1])
    i0, i1 = np.unravel_index(np.argmax(dists), dists.shape)
    p0 = coords[i0]
    vec = coords[i1] - coords[i0]
    u_long = vec / max(float(np.linalg.norm(vec)), 0.1)

    s_locs = [float(np.dot(np.array([s.x, s.y]) - p0, u_long)) for s in supports]
    order = np.argsort(s_locs)
    sorted_sups = [supports[i] for i in order]
    col_s = [s_locs[i] - s_locs[order[0]] for i in order]

    L_total = math.ceil((col_s[-1] + 2.0 * overhang_m) / 0.10) * 0.10
    actual_oh = 0.5 * (L_total - col_s[-1])
    col_x = [actual_oh + p for p in col_s]

    P_sls_tot = sum(s.P_sls for s in sorted_sups)
    P_uls_tot = sum(s.P_uls for s in sorted_sups)
    Ec_kPa = 22000.0 * (((mat.fck + 8.0) / 10.0) ** 0.3) * 1000.0  # EN 1992-1-1 Table 3.1 Ecm

    # Size width B_width to satisfy EC7 bearing resistance
    q_est = soil.q_allow_sls if soil.analysis_type == "direct_allowable" else 180.0
    B_width = max(1.0, math.ceil((P_sls_tot * 1.15 / (max(q_est, 50.0) * L_total)) / 0.10) * 0.10)
    h = min_depth_m

    sls_loads = [(xc, s.P_sls, s.My_sls * u_long[0] + s.Mx_sls * u_long[1]) for s, xc in zip(sorted_sups, col_x)]
    uls_loads = [(xc, s.P_uls, s.My_uls * u_long[0] + s.Mx_uls * u_long[1]) for s, xc in zip(sorted_sups, col_x)]

    pf_list = DESIGN_APPROACHES.get(design_approach, DESIGN_APPROACHES["DA1"])
    pf_gov = pf_list[-1]

    # Step 1: Grow B_width until peak Winkler bearing pressure <= q_Rd (and SLS <= q_allow if direct)
    for _ in range(60):
        x_n, w_sls, q_sls, _, _ = _solve_winkler_beam_1d(L_total, B_width, h, Ec_kPa, soil.ks, sls_loads)
        _, _, q_uls, _, _ = _solve_winkler_beam_1d(L_total, B_width, h, Ec_kPa, soil.ks, uls_loads)
        q_rd, _ = bearing_resistance_annex_d(soil, pf_gov, B_width, L_total, P_uls_tot)
        q_self = h * 25.0 + max(0.0, soil.df - h) * soil.gamma
        q_sls_max = float(np.max(q_sls)) + q_self
        q_uls_max = float(np.max(q_uls)) + 1.35 * q_self
        sett_max_mm = float(np.max(w_sls)) * 1000.0

        sls_ok = (q_sls_max - soil.q_relief_kPa <= soil.q_allow_sls) if soil.analysis_type == "direct_allowable" else True
        if q_uls_max <= q_rd and sls_ok and sett_max_mm <= soil.settlement_limit_mm:
            break
        B_width = round(B_width + 0.10, 3)
        if B_width > 6.0:
            break

    # Step 2: Iterate thickness h for EC2 flexure, shear, punching
    cover_m = mat.c_nom_mm / 1000.0
    bar_m = mat.preferred_bar_mm / 1000.0
    best = None

    while h <= max_depth_m + 1e-6:
        x_n, w_sls, q_sls, _, _ = _solve_winkler_beam_1d(L_total, B_width, h, Ec_kPa, soil.ks, sls_loads)
        _, _, q_uls, V_uls, M_uls = _solve_winkler_beam_1d(L_total, B_width, h, Ec_kPa, soil.ks, uls_loads)
        q_rd, _ = bearing_resistance_annex_d(soil, pf_gov, B_width, L_total, P_uls_tot)
        q_self = h * 25.0 + max(0.0, soil.df - h) * soil.gamma
        q_sls_max = float(np.max(q_sls)) + q_self
        q_uls_max = float(np.max(q_uls)) + 1.35 * q_self
        sett_max_mm = float(np.max(w_sls)) * 1000.0

        d_long = max(0.20, h - cover_m - 0.5 * bar_m)
        d_trans = max(0.20, h - cover_m - 1.5 * bar_m)
        d_avg = 0.5 * (d_long + d_trans)

        M_bot_max = max(0.0, float(np.max(M_uls)))
        M_top_max = max(0.0, float(-np.min(M_uls)))

        flex_top = design_flexure_ec2(M_top_max, B_width, h, d_long, mat, per_meter_strip=False)
        flex_bot = design_flexure_ec2(M_bot_max, B_width, h, d_long, mat, per_meter_strip=False)

        # Transverse cantilever bending of strip flanges
        max_col_cy = min(s.cy for s in sorted_sups)
        cant_t = max(0.0, 0.5 * (B_width - max_col_cy))
        M_trans_per_m = 0.5 * float(np.max(q_uls)) * (cant_t ** 2)
        flex_trans = design_flexure_ec2(M_trans_per_m, 1.0, h, d_trans, mat, per_meter_strip=True)

        # Critical shear at d from column faces
        V_crit = 0.0
        for s, xc in zip(sorted_sups, col_x):
            for x_chk in (xc - 0.5 * s.cx - d_long, xc + 0.5 * s.cx + d_long):
                if 0.0 <= x_chk <= L_total:
                    V_crit = max(V_crit, abs(float(np.interp(x_chk, x_n, V_uls))))
        sh_1way = check_one_way_shear_ec2(
            V_crit, B_width, d_long, max(flex_top.As_prov_mm2, flex_bot.As_prov_mm2), mat, design_links_if_needed=True
        )

        # Punching shear at every column
        rho_l = max(flex_top.As_prov_mm2, flex_bot.As_prov_mm2) / (B_width * 1000.0 * d_long * 1000.0)
        rho_t = flex_trans.As_prov_mm2 / (1000.0 * d_trans * 1000.0)
        punch_dict: Dict[str, PunchingShearResult] = {}
        all_punch_ok = True
        for s, xc in zip(sorted_sups, col_x):
            q_loc = max(0.0, float(np.interp(xc, x_n, q_uls)))
            p_res = check_punching_shear_base_ec2(
                V_ed_kN=s.P_uls, Mx_ed_kNm=s.Mx_uls, My_ed_kNm=s.My_uls,
                cx_m=s.cx, cy_m=s.cy, d_m=d_avg,
                q_net_uls_kPa=q_loc, rho_lx=rho_l, rho_ly=rho_t, mat=mat,
                edge_dist_x_neg=max(0.0, xc - 0.5 * s.cx),
                edge_dist_x_pos=max(0.0, (L_total - xc) - 0.5 * s.cx),
                edge_dist_y_neg=max(0.0, 0.5 * (B_width - s.cy)),
                edge_dist_y_pos=max(0.0, 0.5 * (B_width - s.cy)),
            )
            punch_dict[s.label] = p_res
            if not p_res.punching_ok:
                all_punch_ok = False

        conc_vol = L_total * B_width * h
        form_area = 2.0 * (L_total + B_width) * h
        wt_long = (flex_top.n_bars * (flex_top.bar_dia_mm ** 2 / 162.0) +
                   flex_bot.n_bars * (flex_bot.bar_dia_mm ** 2 / 162.0)) * (L_total + 0.5)
        n_tr = int(math.ceil(L_total * 1000.0 / max(flex_trans.spacing_mm, 100))) + 1
        wt_trans = 2.0 * n_tr * (B_width + 0.3) * (flex_trans.bar_dia_mm ** 2 / 162.0)

        sls_ok = (q_sls_max - soil.q_relief_kPa <= soil.q_allow_sls) if soil.analysis_type == "direct_allowable" else True
        ok_all = (
            (q_uls_max <= q_rd) and sls_ok and (sett_max_mm <= soil.settlement_limit_mm)
            and not flex_top.compression_steel_needed and not flex_bot.compression_steel_needed
            and sh_1way.shear_ok_without_links and all_punch_ok
        )

        best = ContinuousStripWinklerDesign(
            supports=sorted_sups, L_total=round(L_total, 3), B_width=round(B_width, 3), h_depth=round(h, 3),
            col_local_x=col_x, x_nodes=x_n, settlement_sls_mm=w_sls * 1000.0,
            q_sls_kPa=q_sls + q_self, q_uls_kPa=q_uls + 1.35 * q_self,
            V_uls_kN=V_uls, M_uls_kNm=M_uls,
            q_max_sls_kPa=round(q_sls_max, 2), q_rd_uls_kPa=round(q_rd, 2),
            max_settlement_mm=round(sett_max_mm, 2),
            flex_long_top=flex_top, flex_long_bot=flex_bot, flex_trans_bot=flex_trans,
            one_way_shear=sh_1way, punching_results=punch_dict,
            concrete_vol_m3=round(conc_vol, 3), formwork_area_m2=round(form_area, 2),
            steel_weight_kg=round((wt_long + wt_trans) * 1.08, 1),
            status="PASS" if ok_all else "CHECK",
        )
        if ok_all:
            break
        h = round(h + 0.05, 3)

    return best


# =============================================================================
# 4. MAT / RAFT FOUNDATION DESIGNER (2D MINDLIN-REISSNER PLATE ON WINKLER FEM)
# =============================================================================
@dataclass
class MatFoundationDesign:
    supports: List[SupportLoad]
    x_min: float
    x_max: float
    y_min: float
    y_max: float
    B_x: float
    L_y: float
    h_mat: float
    geotech_rigid: GeotechCheckResult
    # 2D FEM Grid fields (shape: ny_nodes x nx_nodes or ny_el x nx_el)
    X_grid: np.ndarray
    Y_grid: np.ndarray
    w_sls_mm: np.ndarray
    q_sls_kPa: np.ndarray
    q_uls_kPa: np.ndarray
    Mxx_uls: np.ndarray
    Myy_uls: np.ndarray
    Mxy_uls: np.ndarray
    # Wood-Armer design moments (element centers, kN.m/m)
    Mx_bot_wa: np.ndarray
    My_bot_wa: np.ndarray
    Mx_top_wa: np.ndarray
    My_top_wa: np.ndarray
    # Reinforcement layouts (per meter strip)
    base_mesh_bot_x: FlexureResult
    base_mesh_bot_y: FlexureResult
    base_mesh_top_x: FlexureResult
    base_mesh_top_y: FlexureResult
    peak_bot_x: FlexureResult
    peak_bot_y: FlexureResult
    peak_top_x: FlexureResult
    peak_top_y: FlexureResult
    punching_results: Dict[str, PunchingShearResult]
    max_settlement_mm: float
    diff_settlement_mm: float
    max_q_sls_kPa: float
    min_q_sls_kPa: float
    concrete_vol_m3: float
    formwork_area_m2: float
    steel_weight_kg: float
    status: str
    fem_note: str = ""


def _wood_armer(Mxx: np.ndarray, Myy: np.ndarray, Mxy: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Computes Wood-Armer orthogonal reinforcement design moments (kN.m/m)
    incorporating twisting moment Mxy for both bottom (+ve) and top (-ve) faces.
    """
    abs_mxy = np.abs(Mxy)

    # Bottom reinforcement (positive moments)
    Mx_b = Mxx + abs_mxy
    My_b = Myy + abs_mxy
    mask_xb = Mx_b < 0.0
    Mx_b = np.where(mask_xb, 0.0, Mx_b)
    My_b = np.where(mask_xb, Myy + np.where(np.abs(Mxx) > 1e-6, (Mxy ** 2) / np.abs(Mxx), abs_mxy), My_b)
    mask_yb = My_b < 0.0
    My_b = np.where(mask_yb, 0.0, My_b)
    Mx_b = np.where(mask_yb, Mxx + np.where(np.abs(Myy) > 1e-6, (Mxy ** 2) / np.abs(Myy), abs_mxy), Mx_b)
    Mx_b = np.maximum(0.0, Mx_b)
    My_b = np.maximum(0.0, My_b)

    # Top reinforcement (negative hogging moments -> flip signs)
    mxx_t, myy_t = -Mxx, -Myy
    Mx_t = mxx_t + abs_mxy
    My_t = myy_t + abs_mxy
    mask_xt = Mx_t < 0.0
    Mx_t = np.where(mask_xt, 0.0, Mx_t)
    My_t = np.where(mask_xt, myy_t + np.where(np.abs(mxx_t) > 1e-6, (Mxy ** 2) / np.abs(mxx_t), abs_mxy), My_t)
    mask_yt = My_t < 0.0
    My_t = np.where(mask_yt, 0.0, My_t)
    Mx_t = np.where(mask_yt, mxx_t + np.where(np.abs(myy_t) > 1e-6, (Mxy ** 2) / np.abs(myy_t), abs_mxy), Mx_t)
    Mx_t = np.maximum(0.0, Mx_t)
    My_t = np.maximum(0.0, My_t)

    return Mx_b, My_b, Mx_t, My_t


def _solve_mindlin_mat_2d(
    x_min: float, x_max: float,
    y_min: float, y_max: float,
    h: float,
    Ec_kPa: float,
    nu_c: float,
    ks_kNm3: float,
    loads: List[Tuple[float, float, float, float, float]],  # (x, y, P_down, Mx, My)
    nx: int = 18,
    ny: int = 18,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    2D Q4 Mindlin-Reissner Plate on Winkler Elastic Foundation FEM (3 DOFs/node: w, theta_x, theta_y)
    with MITC4 assumed-strain transverse shear (2x2 Gauss for bending, shear and Winkler).
    Sign convention:
      w > 0 downward; theta_x = rotation causing dw/dy; theta_y = rotation causing dw/dx.
      Curvatures: kappa_x = d(theta_y)/dx, kappa_y = d(theta_x)/dy.
      To avoid sign ambiguity, we define DOFs as (w, beta_x, beta_y) where:
        gamma_xz = dw/dx - beta_x,  gamma_yz = dw/dy - beta_y
        kappa_xx = -d(beta_x)/dx,   kappa_yy = -d(beta_y)/dy,  kappa_xy = -(d(beta_x)/dy + d(beta_y)/dx)
      Then under a downward load at center (w > 0 peak at center), beta_x ~ dw/dx is +ve on left and -ve on right,
      so d(beta_x)/dx < 0 => kappa_xx = -d(beta_x)/dx > 0 => Mxx > 0 = BOTTOM TENSION (sagging)!
    """
    Lx = x_max - x_min
    Ly = y_max - y_min
    dx = Lx / nx
    dy = Ly / ny
    xs = np.linspace(x_min, x_max, nx + 1)
    ys = np.linspace(y_min, y_max, ny + 1)
    X_grid, Y_grid = np.meshgrid(xs, ys)  # shape (ny+1, nx+1)

    D = Ec_kPa * (h ** 3) / (12.0 * (1.0 - nu_c ** 2))
    Db = D * np.array([
        [1.0, nu_c, 0.0],
        [nu_c, 1.0, 0.0],
        [0.0, 0.0, 0.5 * (1.0 - nu_c)],
    ])
    G = Ec_kPa / (2.0 * (1.0 + nu_c))
    kappa_s = 5.0 / 6.0
    Ds = (kappa_s * G * h) * np.eye(2)

    # All elements have identical rectangular size (dx, dy) -> compute Ke ONCE!
    def q4_shape(xi, eta):
        N = 0.25 * np.array([
            (1 - xi) * (1 - eta),
            (1 + xi) * (1 - eta),
            (1 + xi) * (1 + eta),
            (1 - xi) * (1 + eta),
        ])
        dN_dx = np.array([
            -(1 - eta), (1 - eta), (1 + eta), -(1 + eta)
        ]) / (2.0 * dx)
        dN_dy = np.array([
            -(1 - xi), -(1 + xi), (1 + xi), (1 - xi)
        ]) / (2.0 * dy)
        return N, dN_dx, dN_dy

    detJ = 0.25 * dx * dy
    Ke = np.zeros((12, 12), dtype=float)

    # 2x2 Gauss quadrature for Bending + Winkler springs
    gp2 = [-1.0 / math.sqrt(3.0), 1.0 / math.sqrt(3.0)]
    for xi in gp2:
        for eta in gp2:
            N, dN_dx, dN_dy = q4_shape(xi, eta)
            Bb = np.zeros((3, 12), dtype=float)
            Nw = np.zeros((1, 12), dtype=float)
            for a in range(4):
                Nw[0, 3 * a] = N[a]
                Bb[0, 3 * a + 1] = -dN_dx[a]
                Bb[1, 3 * a + 2] = -dN_dy[a]
                Bb[2, 3 * a + 1] = -dN_dy[a]
                Bb[2, 3 * a + 2] = -dN_dx[a]
            Ke += (Bb.T @ Db @ Bb + ks_kNm3 * (Nw.T @ Nw)) * detJ

    # Transverse shear: MITC4 assumed natural strains (Bathe-Dvorkin), 2x2 Gauss.
    # Free of shear locking AND of the spurious zero-energy (hourglass) modes that the
    # v2 1-point shear rule produced (those gave false soil tension under point loads).
    def _bs_rows(xi, eta):
        Nt, dx_t, dy_t = q4_shape(xi, eta)
        r_xz = np.zeros(12)
        r_yz = np.zeros(12)
        for a in range(4):
            r_xz[3 * a] = dx_t[a]
            r_xz[3 * a + 1] = -Nt[a]
            r_yz[3 * a] = dy_t[a]
            r_yz[3 * a + 2] = -Nt[a]
        return r_xz, r_yz

    xzA, _ = _bs_rows(0.0, -1.0)
    xzC, _ = _bs_rows(0.0, 1.0)
    _, yzD = _bs_rows(-1.0, 0.0)
    _, yzB = _bs_rows(1.0, 0.0)
    for xi in gp2:
        for eta in gp2:
            Bs = np.vstack([
                0.5 * (1.0 - eta) * xzA + 0.5 * (1.0 + eta) * xzC,
                0.5 * (1.0 - xi) * yzD + 0.5 * (1.0 + xi) * yzB,
            ])
            Ke += (Bs.T @ Ds @ Bs) * detJ
    N0, dN0_dx, dN0_dy = q4_shape(0.0, 0.0)

    # Global sparse assembly (vectorized COO triplets for speed)
    n_nodes = (nx + 1) * (ny + 1)
    ndof = 3 * n_nodes
    rows_list = []
    cols_list = []
    vals_list = []

    def node_id(ix, iy):
        return iy * (nx + 1) + ix

    for iy in range(ny):
        for ix in range(nx):
            n0 = node_id(ix, iy)
            n1 = node_id(ix + 1, iy)
            n2 = node_id(ix + 1, iy + 1)
            n3 = node_id(ix, iy + 1)
            edofs = np.array([
                3*n0, 3*n0+1, 3*n0+2,
                3*n1, 3*n1+1, 3*n1+2,
                3*n2, 3*n2+1, 3*n2+2,
                3*n3, 3*n3+1, 3*n3+2,
            ])
            rr, cc = np.meshgrid(edofs, edofs, indexing="ij")
            rows_list.append(rr.ravel())
            cols_list.append(cc.ravel())
            vals_list.append(Ke.ravel())

    K_glob = csc_matrix(
        (np.concatenate(vals_list), (np.concatenate(rows_list), np.concatenate(cols_list))),
        shape=(ndof, ndof),
    )

    # Assemble consistent nodal load vector from column loads
    F = np.zeros(ndof, dtype=float)
    for lx, ly, P, Mx, My in loads:
        ix = min(nx - 1, max(0, int((lx - x_min) / dx)))
        iy = min(ny - 1, max(0, int((ly - y_min) / dy)))
        xi = 2.0 * ((lx - (x_min + ix * dx)) / dx) - 1.0
        eta = 2.0 * ((ly - (y_min + iy * dy)) / dy) - 1.0
        N, _, _ = q4_shape(xi, eta)
        nodes = [node_id(ix, iy), node_id(ix + 1, iy), node_id(ix + 1, iy + 1), node_id(ix, iy + 1)]
        for a, nd in enumerate(nodes):
            F[3 * nd] += P * N[a]
            # My tilts about Y (coupled with beta_x), Mx tilts about X (coupled with beta_y)
            F[3 * nd + 1] += My * N[a]
            F[3 * nd + 2] += Mx * N[a]

    u = spsolve(K_glob, F)

    w_grid = u[0::3].reshape((ny + 1, nx + 1))
    q_grid = ks_kNm3 * w_grid

    # Recover bending moments Mxx, Myy, Mxy at element centers and average to nodes
    Bb0 = np.zeros((3, 12), dtype=float)
    for a in range(4):
        Bb0[0, 3 * a + 1] = -dN0_dx[a]
        Bb0[1, 3 * a + 2] = -dN0_dy[a]
        Bb0[2, 3 * a + 1] = -dN0_dy[a]
        Bb0[2, 3 * a + 2] = -dN0_dx[a]
    DBb0 = Db @ Bb0

    Mxx_nod = np.zeros((ny + 1, nx + 1), dtype=float)
    Myy_nod = np.zeros((ny + 1, nx + 1), dtype=float)
    Mxy_nod = np.zeros((ny + 1, nx + 1), dtype=float)
    cnt = np.zeros((ny + 1, nx + 1), dtype=float)

    for iy in range(ny):
        for ix in range(nx):
            ns = [
                (ix, iy), (ix + 1, iy), (ix + 1, iy + 1), (ix, iy + 1)
            ]
            edofs = []
            for cx_i, cy_i in ns:
                nd = node_id(cx_i, cy_i)
                edofs.extend([3 * nd, 3 * nd + 1, 3 * nd + 2])
            M_el = DBb0 @ u[edofs]  # [Mxx, Myy, Mxy] in kN.m/m
            for cx_i, cy_i in ns:
                Mxx_nod[cy_i, cx_i] += M_el[0]
                Myy_nod[cy_i, cx_i] += M_el[1]
                Mxy_nod[cy_i, cx_i] += M_el[2]
                cnt[cy_i, cx_i] += 1.0

    Mxx_nod /= cnt
    Myy_nod /= cnt
    Mxy_nod /= cnt

    return X_grid, Y_grid, w_grid, q_grid, Mxx_nod, Myy_nod, Mxy_nod


def design_mat_foundation(
    supports: List[SupportLoad],
    soil: SoilParameters,
    mat: ConcreteMaterials,
    design_approach: str = "DA1",
    overhang_m: float = 1.0,
    min_depth_m: float = 0.50,
    max_depth_m: float = 2.00,
    mesh_div: int = 18,
    mat_settlement_limit_mm: float = 50.0,
    extents: Optional[Tuple[float, float, float, float]] = None,   # (x_min, x_max, y_min, y_max) real raft outline
    n_governing_uls: int = 6,
) -> MatFoundationDesign:
    """
    Designs a complete Mat / Raft foundation for all ETABS base columns:
    1. Computes mat footprint with edge overhang and checks EC7 rigid bearing/eccentricity/sliding.
    2. Runs 2D Mindlin-Reissner plate on Winkler elastic foundation FEM for SLS & ULS.
    3. Auto-sizes mat thickness h_mat so punching shear passes at every column (EN 1992-1-1 §6.4.4(2)).
    4. Computes Wood-Armer orthogonal moments and designs continuous base mesh + peak strip rebar.
    """
    if not supports:
        raise ValueError("Mat foundation requires at least 1 support.")

    xs_c = [s.x for s in supports]
    ys_c = [s.y for s in supports]
    if extents is not None:
        x_min, x_max, y_min, y_max = extents
    else:
        x_min = math.floor((min(xs_c) - overhang_m) * 10.0) / 10.0
        x_max = math.ceil((max(xs_c) + overhang_m) * 10.0) / 10.0
        y_min = math.floor((min(ys_c) - overhang_m) * 10.0) / 10.0
        y_max = math.ceil((max(ys_c) + overhang_m) * 10.0) / 10.0
    B_x = max(2.0, round(x_max - x_min, 3))
    L_y = max(2.0, round(y_max - y_min, 3))
    xc_mat = 0.5 * (x_min + x_max)
    yc_mat = 0.5 * (y_min + y_max)

    # Aggregate total loads about mat geometric centroid
    P_sls = sum(s.P_sls for s in supports)
    P_uls = sum(s.P_uls for s in supports)
    My_sls_tot = sum(s.P_sls * (s.x - xc_mat) + s.My_sls for s in supports)
    Mx_sls_tot = sum(s.P_sls * (s.y - yc_mat) + s.Mx_sls for s in supports)
    My_uls_tot = sum(s.P_uls * (s.x - xc_mat) + s.My_uls for s in supports)
    Mx_uls_tot = sum(s.P_uls * (s.y - yc_mat) + s.Mx_uls for s in supports)
    Hx_uls_tot = sum(s.Hx_uls for s in supports)
    Hy_uls_tot = sum(s.Hy_uls for s in supports)

    mat_sets = group_load_sets(supports, xc_mat, yc_mat)
    mat_fallback = dict(V_uls=P_uls, Mx_uls=Mx_uls_tot, My_uls=My_uls_tot, Hx_uls=Hx_uls_tot, Hy_uls=Hy_uls_tot,
                        V_sls=P_sls, Mx_sls=Mx_sls_tot, My_sls=My_sls_tot)
    Ec_kPa = 22000.0 * (((mat.fck + 8.0) / 10.0) ** 0.3) * 1000.0
    nu_c = 0.20

    # FEM load cases: with per-combination data, run the real governing ETABS combinations
    # (consistent loads at every column/wall point) instead of mixing per-support envelopes.
    fem_note = "envelope loads"
    if mat_sets:
        maps = [{c.name: c for c in s.combos} for s in supports]

        def _loads(name):
            return [(s.x, s.y, m[name].P, m[name].Mx, m[name].My) for s, m in zip(supports, maps)]

        sls_c = [c for c in mat_sets if c.ctype == "SLS"] or [c for c in mat_sets if c.ctype == "SLS_QP"]
        uls_c = [c for c in mat_sets if c.ctype in ("ULS_A1", "ULS_SEIS")]
        sls_gov = max(sls_c, key=lambda c: c.P + 6.0 * (abs(c.Mx) / L_y + abs(c.My) / B_x))
        picks = {}
        for key in (lambda c: c.P, lambda c: abs(c.Mx), lambda c: abs(c.My),
                    lambda c: c.P + 6 * (abs(c.Mx) / L_y + abs(c.My) / B_x),
                    lambda c: -c.P, lambda c: abs(c.Mx) / L_y + abs(c.My) / B_x):
            for c in sorted(uls_c, key=key, reverse=True)[:max(1, n_governing_uls // 6)]:
                picks[c.name] = c
        sls_loads = _loads(sls_gov.name)
        uls_runs = [(n, _loads(n)) for n in picks]
        fem_note = f"SLS: {sls_gov.name}; ULS envelope of {len(uls_runs)} governing sets: " + ", ".join(picks)
    else:
        sls_loads = [(s.x, s.y, s.P_sls, s.Mx_sls, s.My_sls) for s in supports]
        uls_runs = [("envelope", [(s.x, s.y, s.P_uls, s.Mx_uls, s.My_uls) for s in supports])]

    cover_m = mat.c_nom_mm / 1000.0
    bar_m = mat.preferred_bar_mm / 1000.0

    h = min_depth_m
    best = None

    while h <= max_depth_m + 1e-6:
        geo = _geo_group(mat_sets, B_x, L_y, h, soil, design_approach, mat_fallback)

        # Solve 2D Mindlin FEM for SLS & ULS
        nx = mesh_div
        ny = max(10, int(round(mesh_div * (L_y / B_x))))
        ny = min(26, ny)

        X_g, Y_g, w_sls, q_sls_net, _, _, _ = _solve_mindlin_mat_2d(
            x_min, x_max, y_min, y_max, h, Ec_kPa, nu_c, soil.ks, sls_loads, nx=nx, ny=ny
        )
        Mxx = Myy = Mxy = q_uls_net = None
        Mx_b = My_b = Mx_t = My_t = None
        for _name, uls_loads in uls_runs:
            _, _, _, q_u, mxx, myy, mxy = _solve_mindlin_mat_2d(
                x_min, x_max, y_min, y_max, h, Ec_kPa, nu_c, soil.ks, uls_loads, nx=nx, ny=ny
            )
            wa = _wood_armer(mxx, myy, mxy)
            if Mxx is None:
                Mxx, Myy, Mxy, q_uls_net = mxx, myy, mxy, q_u
                Mx_b, My_b, Mx_t, My_t = wa
            else:
                q_uls_net = np.maximum(q_uls_net, q_u)
                Mx_b, My_b, Mx_t, My_t = (np.maximum(a, b) for a, b in zip((Mx_b, My_b, Mx_t, My_t), wa))
                Mxx = np.where(np.abs(mxx) > np.abs(Mxx), mxx, Mxx)
                Myy = np.where(np.abs(myy) > np.abs(Myy), myy, Myy)
                Mxy = np.where(np.abs(mxy) > np.abs(Mxy), mxy, Mxy)

        # Add mat self-weight uniform pressure to soil bearing pressure (does not create bending)
        q_self = h * 25.0
        q_sls_tot = q_sls_net + q_self
        q_uls_tot = q_uls_net + 1.35 * q_self


        d_x = max(0.25, h - cover_m - 0.5 * bar_m)
        d_y = max(0.25, h - cover_m - 1.5 * bar_m)
        d_avg = 0.5 * (d_x + d_y)

        # Design base continuous mesh (75th percentile moment or min steel) & peak strips (max moment)
        m_bx_base, m_bx_peak = float(np.percentile(Mx_b, 75)), float(np.max(Mx_b))
        m_by_base, m_by_peak = float(np.percentile(My_b, 75)), float(np.max(My_b))
        m_tx_base, m_tx_peak = float(np.percentile(Mx_t, 75)), float(np.max(Mx_t))
        m_ty_base, m_ty_peak = float(np.percentile(My_t, 75)), float(np.max(My_t))

        base_bx = design_flexure_ec2(m_bx_base, 1.0, h, d_x, mat, per_meter_strip=True)
        base_by = design_flexure_ec2(m_by_base, 1.0, h, d_y, mat, per_meter_strip=True)
        base_tx = design_flexure_ec2(m_tx_base, 1.0, h, d_x, mat, per_meter_strip=True)
        base_ty = design_flexure_ec2(m_ty_base, 1.0, h, d_y, mat, per_meter_strip=True)

        peak_bx = design_flexure_ec2(m_bx_peak, 1.0, h, d_x, mat, per_meter_strip=True)
        peak_by = design_flexure_ec2(m_by_peak, 1.0, h, d_y, mat, per_meter_strip=True)
        peak_tx = design_flexure_ec2(m_tx_peak, 1.0, h, d_x, mat, per_meter_strip=True)
        peak_ty = design_flexure_ec2(m_ty_peak, 1.0, h, d_y, mat, per_meter_strip=True)

        # Punching shear at EVERY column on the mat
        rho_x_col = peak_bx.As_prov_mm2 / (1000.0 * d_x * 1000.0)
        rho_y_col = peak_by.As_prov_mm2 / (1000.0 * d_y * 1000.0)
        punch_dict: Dict[str, PunchingShearResult] = {}
        all_punch_ok = True

        for s in supports:
            if getattr(s, "kind", "column") == "wall":
                continue   # walls spread their load; punching applies to columns only
            # Interpolate local net ULS soil reaction at column
            ix_c = min(nx, max(0, int(round((s.x - x_min) / (B_x / nx)))))
            iy_c = min(ny, max(0, int(round((s.y - y_min) / (L_y / ny)))))
            q_loc = max(0.0, float(q_uls_net[iy_c, ix_c]))
            p_res = check_punching_shear_base_ec2(
                V_ed_kN=s.P_uls, Mx_ed_kNm=s.Mx_uls, My_ed_kNm=s.My_uls,
                cx_m=s.cx, cy_m=s.cy, d_m=d_avg,
                q_net_uls_kPa=q_loc, rho_lx=rho_x_col, rho_ly=rho_y_col, mat=mat,
                edge_dist_x_neg=max(0.0, (s.x - x_min) - 0.5 * s.cx),
                edge_dist_x_pos=max(0.0, (x_max - s.x) - 0.5 * s.cx),
                edge_dist_y_neg=max(0.0, (s.y - y_min) - 0.5 * s.cy),
                edge_dist_y_pos=max(0.0, (y_max - s.y) - 0.5 * s.cy),
            )
            punch_dict[s.label] = p_res
            if not p_res.punching_ok:
                all_punch_ok = False

        max_sett = float(np.max(w_sls)) * 1000.0
        min_sett = float(np.min(w_sls)) * 1000.0
        diff_sett = max_sett - min_sett
        max_q_sls = float(np.max(q_sls_tot))
        min_q_sls = float(np.min(q_sls_tot))

        # Quantities (Concrete, Formwork, Steel: base mesh + 25% area additional strip steel)
        conc_vol = B_x * L_y * h
        form_area = 2.0 * (B_x + L_y) * h
        area = B_x * L_y
        # kg/m2 per layer = As_mm2_per_m * 0.00785
        wt_base_kg_m2 = (
            base_bx.As_prov_mm2 + base_by.As_prov_mm2 +
            base_tx.As_prov_mm2 + base_ty.As_prov_mm2
        ) * 0.00785
        wt_add_kg_m2 = 0.25 * (
            max(0.0, peak_bx.As_prov_mm2 - base_bx.As_prov_mm2) +
            max(0.0, peak_by.As_prov_mm2 - base_by.As_prov_mm2) +
            max(0.0, peak_tx.As_prov_mm2 - base_tx.As_prov_mm2) +
            max(0.0, peak_ty.As_prov_mm2 - base_ty.As_prov_mm2)
        ) * 0.00785
        steel_kg = area * (wt_base_kg_m2 + wt_add_kg_m2) * 1.12  # +12% laps, chairs, edge U-bars

        flex_ok = not any([
            peak_bx.compression_steel_needed, peak_by.compression_steel_needed,
            peak_tx.compression_steel_needed, peak_ty.compression_steel_needed
        ])
        sls_q_ok = (max_q_sls - soil.q_relief_kPa <= soil.q_allow_sls) if soil.analysis_type == "direct_allowable" else True
        no_uplift = min_q_sls >= -1.0
        geo_mat_ok = geo.bearing_ok and geo.sliding_ok and geo.eccentricity_ok and (geo.settlement_mm <= mat_settlement_limit_mm) and (max_sett <= mat_settlement_limit_mm)
        ok_all = geo_mat_ok and sls_q_ok and no_uplift and flex_ok and all_punch_ok

        best = MatFoundationDesign(
            supports=supports, x_min=x_min, x_max=x_max, y_min=y_min, y_max=y_max,
            B_x=B_x, L_y=L_y, h_mat=round(h, 3), geotech_rigid=geo,
            X_grid=X_g, Y_grid=Y_g, w_sls_mm=w_sls * 1000.0,
            q_sls_kPa=q_sls_tot, q_uls_kPa=q_uls_tot,
            Mxx_uls=Mxx, Myy_uls=Myy, Mxy_uls=Mxy,
            Mx_bot_wa=Mx_b, My_bot_wa=My_b, Mx_top_wa=Mx_t, My_top_wa=My_t,
            base_mesh_bot_x=base_bx, base_mesh_bot_y=base_by,
            base_mesh_top_x=base_tx, base_mesh_top_y=base_ty,
            peak_bot_x=peak_bx, peak_bot_y=peak_by,
            peak_top_x=peak_tx, peak_top_y=peak_ty,
            punching_results=punch_dict,
            max_settlement_mm=round(max_sett, 2),
            diff_settlement_mm=round(diff_sett, 2),
            max_q_sls_kPa=round(max_q_sls, 2),
            min_q_sls_kPa=round(min_q_sls, 2),
            concrete_vol_m3=round(conc_vol, 2),
            formwork_area_m2=round(form_area, 2),
            steel_weight_kg=round(steel_kg, 1),
            status="PASS" if ok_all else "CHECK",
            fem_note=fem_note,
        )
        if all_punch_ok and flex_ok:
            break
        h = round(h + 0.05, 3)

    return best


# =============================================================================
# 5. STRAP (CANTILEVER) FOOTING DESIGNER (PROPERTY-LINE ECCENTRIC COLUMN + TIE)
# =============================================================================
@dataclass
class StrapFootingDesign:
    sup_ext: SupportLoad
    sup_int: SupportLoad
    axis_angle_deg: float
    col_spacing_S: float          # Center-to-center distance S (m)
    edge_dist_ext: float          # Property line to C1 center (m)
    eccentricity_e: float         # Offset from C1 center to Pad F1 centroid (m)
    # Exterior Pad F1 (under property-line column C1)
    L1_long: float
    B1_trans: float
    h1: float
    R1_sls: float
    R1_uls: float
    geo_pad1: GeotechCheckResult
    flex_pad1_trans: FlexureResult
    flex_pad1_long: FlexureResult
    shear_pad1: OneWayShearResult
    punch_pad1: PunchingShearResult
    # Interior Pad F2 (under balancing column C2)
    L2_long: float
    B2_trans: float
    h2: float
    R2_sls: float
    R2_uls: float
    uplift_ok: bool
    geo_pad2: GeotechCheckResult
    flex_pad2_trans: FlexureResult
    flex_pad2_long: FlexureResult
    shear_pad2: OneWayShearResult
    punch_pad2: PunchingShearResult
    # Strap Beam connecting F1 & F2 (isolated from soil bearing)
    strap_clear_span: float
    strap_total_len: float
    b_strap: float
    h_strap: float
    flex_strap_top: FlexureResult
    flex_strap_bot: FlexureResult
    shear_strap: OneWayShearResult
    strap_anchorage_ok: bool
    # Discretized SFD/BMD along full assembly (x=0 at property line)
    x_stations: np.ndarray
    w_soil_uls: np.ndarray
    V_uls_diagram: np.ndarray
    M_uls_diagram: np.ndarray
    # Quantities & status
    concrete_vol_m3: float
    formwork_area_m2: float
    steel_weight_kg: float
    status: str


def design_strap_footing(
    sup_ext: SupportLoad,
    sup_int: SupportLoad,
    soil: SoilParameters,
    mat: ConcreteMaterials,
    design_approach: str = "DA1",
    edge_dist_ext_m: Optional[float] = None,
    strap_width_m: Optional[float] = None,
    min_pad_depth_m: float = 0.40,
    min_strap_depth_m: float = 0.60,
    max_depth_m: float = 2.00,
) -> StrapFootingDesign:
    """
    Designs a Strap (Cantilever) Footing connecting an eccentric exterior/property-line
    column (sup_ext) to an interior balancing column (sup_int) per EN 1997-1 & EN 1992-1-1.
    - Pad F1 sits flush against (or offset by edge_dist_ext_m from) the property line (x = 0).
    - Rigid strap beam transfers the eccentric overturning moment from C1 to C2 so both
      pads F1 and F2 experience uniform bearing pressure (zero soil bearing under strap).
    """
    vec = np.array([sup_int.x - sup_ext.x, sup_int.y - sup_ext.y], dtype=float)
    S = float(np.linalg.norm(vec))
    if S < 1.0:
        raise ValueError("Exterior and interior columns must be at least 1.0 m apart for a strap footing.")
    u_long = vec / S
    axis_angle = math.degrees(math.atan2(u_long[1], u_long[0]))

    c1_long = max(sup_ext.cx, sup_ext.cy)
    c2_long = max(sup_int.cx, sup_int.cy)
    x1 = max(0.5 * c1_long, edge_dist_ext_m if edge_dist_ext_m is not None else 0.5 * c1_long)
    x2 = x1 + S

    # Longitudinal moments along strap axis (positive = tends to push C1 further onto property line)
    M1_sls = sup_ext.My_sls * u_long[0] + sup_ext.Mx_sls * u_long[1]
    M2_sls = sup_int.My_sls * u_long[0] + sup_int.Mx_sls * u_long[1]
    M1_uls = sup_ext.My_uls * u_long[0] + sup_ext.Mx_uls * u_long[1]
    M2_uls = sup_int.My_uls * u_long[0] + sup_int.Mx_uls * u_long[1]

    # Step 1: Iteratively size Pad F1 (L1 x B1) and Pad F2 (L2 x B2) since R1 depends on e = L1/2 - x1
    q_est = soil.q_allow_sls if soil.analysis_type == "direct_allowable" else 180.0
    L1 = max(1.20, math.ceil((math.sqrt(max(1.2, sup_ext.P_sls * 1.25 / max(q_est, 50.0))) * 0.85) / 0.10) * 0.10)
    # Keep L1 compact (typically <= 0.42 * S) so strap eccentricity stays economical
    L1 = min(L1, round(0.42 * S, 1))
    B1 = max(1.20, math.ceil((sup_ext.P_sls * 1.30 / (max(q_est, 50.0) * L1)) / 0.10) * 0.10)
    h1 = min_pad_depth_m

    # Compute coupled equilibrium reactions R1, R2
    def calc_reactions(L1_val: float):
        e_val = max(0.0, 0.5 * L1_val - x1)
        lever = max(S - e_val, 0.5)
        r1_s = (sup_ext.P_sls * S + abs(M1_sls) + abs(M2_sls)) / lever
        r2_s = sup_ext.P_sls + sup_int.P_sls - r1_s
        r1_u = (sup_ext.P_uls * S + abs(M1_uls) + abs(M2_uls)) / lever
        r2_u = sup_ext.P_uls + sup_int.P_uls - r1_u
        return e_val, r1_s, r2_s, r1_u, r2_u

    # Size Pad F1 via EC7 (uniform pressure since strap balances longitudinal eccentricity!)
    for _ in range(80):
        e_val, R1_sls, R2_sls, R1_uls, R2_uls = calc_reactions(L1)
        Mx1_t_sls = abs(sup_ext.Mx_sls * u_long[0] - sup_ext.My_sls * u_long[1])
        Mx1_t_uls = abs(sup_ext.Mx_uls * u_long[0] - sup_ext.My_uls * u_long[1])
        geo1 = verify_spread_foundation_ec7(
            B=L1, L=B1, h=h1,
            V_uls=R1_uls, Mx_uls=Mx1_t_uls, My_uls=0.0,
            Hx_uls=sup_ext.Hx_uls, Hy_uls=sup_ext.Hy_uls,
            V_sls=R1_sls, Mx_sls=Mx1_t_sls, My_sls=0.0,
            soil=soil, design_approach=design_approach,
        )
        if geo1.overall_ok:
            break
        # Grow B1 preferentially up to aspect ratio B1/L1 <= 2.2, then grow L1 slightly
        if B1 / max(L1, 0.5) < 2.2 or L1 >= 0.45 * S:
            B1 = round(B1 + 0.10, 3)
        else:
            L1 = round(L1 + 0.10, 3)
        if B1 > 8.0:
            break

    e_val, R1_sls, R2_sls, R1_uls, R2_uls = calc_reactions(L1)
    uplift_ok = (R2_sls > 0.10 * sup_int.P_sls) and (R2_uls > 0.0)
    R2_sls_pos = max(R2_sls, 10.0)
    R2_uls_pos = max(R2_uls, 15.0)

    # Size Pad F2 (square preferred, centered on C2) via EC7
    side2 = max(1.0, math.ceil(math.sqrt(max(1.0, R2_sls_pos * 1.15 / max(q_est, 50.0))) / 0.10) * 0.10)
    L2 = side2
    B2 = side2
    h2 = min_pad_depth_m
    Mx2_t_sls = abs(sup_int.Mx_sls * u_long[0] - sup_int.My_sls * u_long[1])
    Mx2_t_uls = abs(sup_int.Mx_uls * u_long[0] - sup_int.My_uls * u_long[1])

    for _ in range(80):
        geo2 = verify_spread_foundation_ec7(
            B=L2, L=B2, h=h2,
            V_uls=R2_uls_pos, Mx_uls=Mx2_t_uls, My_uls=0.0,
            Hx_uls=sup_int.Hx_uls, Hy_uls=sup_int.Hy_uls,
            V_sls=R2_sls_pos, Mx_sls=Mx2_t_sls, My_sls=0.0,
            soil=soil, design_approach=design_approach,
        )
        if geo2.overall_ok:
            break
        # Prevent F2 from overlapping F1
        max_L2 = max(1.0, 2.0 * (x2 - L1 - 0.30))
        if L2 + 0.10 <= max_L2:
            L2 = round(L2 + 0.10, 3)
        B2 = round(B2 + 0.10, 3)
        if B2 > 8.0:
            break

    # Step 2: Discretized 1D SFD & BMD from x=0 (property line) to x_end = x2 + L2/2
    x_end = x2 + 0.5 * L2
    n_pts = 1001
    x_arr = np.linspace(0.0, x_end, n_pts)
    dx = x_arr[1] - x_arr[0]

    w_soil = np.zeros_like(x_arr)
    mask_f1 = x_arr <= L1
    mask_f2 = (x_arr >= (x2 - 0.5 * L2)) & (x_arr <= (x2 + 0.5 * L2))
    # Exact nodal area normalization so discrete integral == exact R1_uls and R2_uls
    w_soil[mask_f1] = R1_uls / (np.sum(mask_f1) * dx)
    w_soil[mask_f2] = R2_uls / (np.sum(mask_f2) * dx)

    w_cols = np.zeros_like(x_arr)
    for xp, P_u, c_w in [(x1, sup_ext.P_uls, c1_long), (x2, sup_int.P_uls, c2_long)]:
        m_c = (x_arr >= xp - 0.5 * c_w) & (x_arr <= xp + 0.5 * c_w)
        if not np.any(m_c):
            w_cols[int(np.argmin(np.abs(x_arr - xp)))] += P_u / dx
        else:
            w_cols[m_c] += P_u / (np.sum(m_c) * dx)

    net_w = w_soil - w_cols
    V_arr = np.zeros_like(x_arr)
    M_arr = np.zeros_like(x_arr)
    V_arr[1:] = np.cumsum(0.5 * (net_w[:-1] + net_w[1:]) * dx)

    # Apply conservative column longitudinal moments at x1 and x2 (additive to hogging)
    M_conc = np.zeros_like(x_arr)
    M_conc[x_arr >= x1] -= abs(M1_uls)
    M_conc[x_arr >= x2] -= abs(M2_uls)
    M_arr[1:] = np.cumsum(0.5 * (V_arr[:-1] + V_arr[1:]) * dx) + M_conc[1:]

    # Step 3: Size Strap Beam (width b_strap, depth h_strap)
    b_strap = strap_width_m if strap_width_m is not None else max(c1_long, c2_long, 0.45)
    b_strap = math.ceil(b_strap / 0.05) * 0.05
    strap_clear = max(0.0, (x2 - 0.5 * L2) - L1)
    strap_total_len = x2 + 0.5 * c2_long  # extends from property line (0) through C2

    # Governing strap hogging moment (M < 0 -> top tension) and shear across strap beam
    M_strap_top_max = max(0.0, float(-np.min(M_arr)))
    M_strap_bot_max = max(0.0, float(np.max(M_arr)))
    # Peak shear in strap region (outside column face of C1 and across clear span)
    mask_strap_shear = (x_arr >= x1 + 0.5 * c1_long) & (x_arr <= x2 - 0.5 * c2_long)
    V_strap_max = float(np.max(np.abs(V_arr[mask_strap_shear]))) if np.any(mask_strap_shear) else abs(R1_uls - sup_ext.P_uls)

    cover_m = mat.c_nom_mm / 1000.0
    bar_m = mat.preferred_bar_mm / 1000.0

    # Iterate h_strap until singly-reinforced flexure & shear strut capacity V_Rd,max pass
    h_strap = min(max_depth_m, max(min_strap_depth_m, round(S / 9.0 / 0.05) * 0.05))
    while h_strap <= max_depth_m + 1e-6:
        d_s = max(0.25, h_strap - cover_m - 0.012 - 0.5 * bar_m)
        fl_st_top = design_flexure_ec2(M_strap_top_max, b_strap, h_strap, d_s, mat, per_meter_strip=False)
        # Bottom tie steel >= max(calculated sagging, 25% of top steel, As_min)
        fl_st_bot = design_flexure_ec2(max(M_strap_bot_max, 0.25 * M_strap_top_max), b_strap, h_strap, d_s, mat, per_meter_strip=False)
        sh_st = check_one_way_shear_ec2(V_strap_max, b_strap, d_s, fl_st_top.As_prov_mm2, mat, design_links_if_needed=True)
        strut_ok = "FAIL" not in sh_st.link_layout_str
        if (not fl_st_top.compression_steel_needed) and strut_ok:
            break
        h_strap = round(h_strap + 0.05, 3)

    l_bd_strap = anchorage_length_mm(fl_st_top.bar_dia_mm, mat)
    # Available anchorage at exterior end = horizontal projection + vertical hook down into F1
    avail_anch_strap = (x1 + 0.5 * c1_long - cover_m) * 1000.0 + (h_strap - 2.0 * cover_m) * 1000.0
    strap_anch_ok = avail_anch_strap >= l_bd_strap

    # Step 4: Structural Concrete Design of Pad F1 (transverse cantilever from strap beam + longitudinal strip)
    while h1 <= max_depth_m + 1e-6:
        geo1 = verify_spread_foundation_ec7(
            B=L1, L=B1, h=h1,
            V_uls=R1_uls, Mx_uls=Mx1_t_uls, My_uls=0.0,
            Hx_uls=sup_ext.Hx_uls, Hy_uls=sup_ext.Hy_uls,
            V_sls=R1_sls, Mx_sls=Mx1_t_sls, My_sls=0.0,
            soil=soil, design_approach=design_approach,
        )
        d1_t = max(0.20, h1 - cover_m - 0.5 * bar_m)
        d1_l = max(0.20, h1 - cover_m - 1.5 * bar_m)
        q1_net = R1_uls / (L1 * B1)
        cant1_t = max(0.0, 0.5 * (B1 - b_strap))
        M1_t = L1 * 0.5 * q1_net * (cant1_t ** 2)
        fl1_t = design_flexure_ec2(M1_t, L1, h1, d1_t, mat, per_meter_strip=False)
        # Longitudinal distribution / minor cantilever steel in F1
        fl1_l = design_flexure_ec2(0.0, B1, h1, d1_l, mat, per_meter_strip=False)
        V1_sh = L1 * q1_net * max(0.0, cant1_t - d1_t)
        sh1 = check_one_way_shear_ec2(V1_sh, L1, d1_t, fl1_t.As_prov_mm2, mat, design_links_if_needed=False)
        p1 = check_punching_shear_base_ec2(
            V_ed_kN=R1_uls, Mx_ed_kNm=Mx1_t_uls, My_ed_kNm=0.0,
            cx_m=c1_long, cy_m=b_strap, d_m=0.5 * (d1_t + d1_l),
            q_net_uls_kPa=q1_net,
            rho_lx=fl1_l.As_prov_mm2 / (B1 * 1000.0 * d1_l * 1000.0),
            rho_ly=fl1_t.As_prov_mm2 / (L1 * 1000.0 * d1_t * 1000.0),
            mat=mat,
            edge_dist_x_neg=max(0.0, x1 - 0.5 * c1_long),
            edge_dist_x_pos=max(0.0, L1 - x1 - 0.5 * c1_long),
            edge_dist_y_neg=cant1_t, edge_dist_y_pos=cant1_t,
        )
        if (not fl1_t.compression_steel_needed) and sh1.shear_ok_without_links and p1.punching_ok:
            break
        h1 = round(h1 + 0.05, 3)

    # Step 5: Structural Concrete Design of Pad F2 (isolated pad carrying R2)
    while h2 <= max_depth_m + 1e-6:
        geo2 = verify_spread_foundation_ec7(
            B=L2, L=B2, h=h2,
            V_uls=R2_uls_pos, Mx_uls=Mx2_t_uls, My_uls=0.0,
            Hx_uls=sup_int.Hx_uls, Hy_uls=sup_int.Hy_uls,
            V_sls=R2_sls_pos, Mx_sls=Mx2_t_sls, My_sls=0.0,
            soil=soil, design_approach=design_approach,
        )
        d2_t = max(0.20, h2 - cover_m - 0.5 * bar_m)
        d2_l = max(0.20, h2 - cover_m - 1.5 * bar_m)
        q2_net = R2_uls_pos / (L2 * B2)
        cant2_t = max(0.0, 0.5 * (B2 - sup_int.cy))
        cant2_l = max(0.0, 0.5 * (L2 - sup_int.cx))
        fl2_t = design_flexure_ec2(L2 * 0.5 * q2_net * (cant2_t ** 2), L2, h2, d2_t, mat, per_meter_strip=False)
        fl2_l = design_flexure_ec2(B2 * 0.5 * q2_net * (cant2_l ** 2), B2, h2, d2_l, mat, per_meter_strip=False)
        V2_sh = max(L2 * q2_net * max(0.0, cant2_t - d2_t), B2 * q2_net * max(0.0, cant2_l - d2_l))
        sh2 = check_one_way_shear_ec2(V2_sh, min(L2, B2), min(d2_t, d2_l), min(fl2_t.As_prov_mm2, fl2_l.As_prov_mm2), mat, design_links_if_needed=False)
        p2 = check_punching_shear_base_ec2(
            V_ed_kN=R2_uls_pos, Mx_ed_kNm=Mx2_t_uls, My_ed_kNm=0.0,
            cx_m=sup_int.cx, cy_m=sup_int.cy, d_m=0.5 * (d2_t + d2_l),
            q_net_uls_kPa=q2_net,
            rho_lx=fl2_l.As_prov_mm2 / (B2 * 1000.0 * d2_l * 1000.0),
            rho_ly=fl2_t.As_prov_mm2 / (L2 * 1000.0 * d2_t * 1000.0),
            mat=mat,
            edge_dist_x_neg=cant2_l, edge_dist_x_pos=cant2_l,
            edge_dist_y_neg=cant2_t, edge_dist_y_pos=cant2_t,
        )
        if (not fl2_t.compression_steel_needed) and (not fl2_l.compression_steel_needed) and sh2.shear_ok_without_links and p2.punching_ok:
            break
        h2 = round(h2 + 0.05, 3)

    # Ensure strap depth >= max(h1, h2) for clean monolithic detailing
    h_strap = max(h_strap, h1, h2)

    # Concrete volume (F1 + F2 + strap beam above/between pads)
    vol_f1 = L1 * B1 * h1
    vol_f2 = L2 * B2 * h2
    vol_strap_clear = strap_clear * b_strap * h_strap
    vol_strap_above = L1 * b_strap * max(0.0, h_strap - h1) + (0.5 * L2 + 0.5 * c2_long) * b_strap * max(0.0, h_strap - h2)
    conc_vol = vol_f1 + vol_f2 + vol_strap_clear + vol_strap_above
    form_area = 2.0 * (L1 + B1) * h1 + 2.0 * (L2 + B2) * h2 + 2.0 * strap_clear * h_strap

    # Steel weight estimate (pads + strap top/bot + links)
    wt_f1 = (fl1_t.n_bars * (B1 + 0.4) * (fl1_t.bar_dia_mm ** 2 / 162.0) +
             fl1_l.n_bars * (L1 + 0.4) * (fl1_l.bar_dia_mm ** 2 / 162.0))
    wt_f2 = (fl2_t.n_bars * (B2 + 0.4) * (fl2_t.bar_dia_mm ** 2 / 162.0) +
             fl2_l.n_bars * (L2 + 0.4) * (fl2_l.bar_dia_mm ** 2 / 162.0))
    wt_st_main = (fl_st_top.n_bars * (strap_total_len + 0.8) * (fl_st_top.bar_dia_mm ** 2 / 162.0) +
                  fl_st_bot.n_bars * (strap_total_len + 0.6) * (fl_st_bot.bar_dia_mm ** 2 / 162.0))
    # Stirrups along strap total length
    n_links = int(math.ceil(strap_total_len / 0.175)) + 1
    link_perim = 2.0 * ((b_strap - 2 * cover_m) + (h_strap - 2 * cover_m)) + 0.20
    wt_links = n_links * link_perim * (10.0 ** 2 / 162.0)
    steel_kg = (wt_f1 + wt_f2 + wt_st_main + wt_links) * 1.08

    all_ok = (
        uplift_ok and geo1.overall_ok and geo2.overall_ok
        and sh1.shear_ok_without_links and p1.punching_ok
        and sh2.shear_ok_without_links and p2.punching_ok
        and (not fl_st_top.compression_steel_needed)
        and ("FAIL" not in sh_st.link_layout_str)
    )

    return StrapFootingDesign(
        sup_ext=sup_ext, sup_int=sup_int, axis_angle_deg=axis_angle,
        col_spacing_S=round(S, 3), edge_dist_ext=round(x1, 3), eccentricity_e=round(e_val, 3),
        L1_long=round(L1, 3), B1_trans=round(B1, 3), h1=round(h1, 3),
        R1_sls=round(R1_sls, 2), R1_uls=round(R1_uls, 2),
        geo_pad1=geo1, flex_pad1_trans=fl1_t, flex_pad1_long=fl1_l,
        shear_pad1=sh1, punch_pad1=p1,
        L2_long=round(L2, 3), B2_trans=round(B2, 3), h2=round(h2, 3),
        R2_sls=round(R2_sls, 2), R2_uls=round(R2_uls, 2), uplift_ok=uplift_ok,
        geo_pad2=geo2, flex_pad2_trans=fl2_t, flex_pad2_long=fl2_l,
        shear_pad2=sh2, punch_pad2=p2,
        strap_clear_span=round(strap_clear, 3), strap_total_len=round(strap_total_len, 3),
        b_strap=round(b_strap, 3), h_strap=round(h_strap, 3),
        flex_strap_top=fl_st_top, flex_strap_bot=fl_st_bot, shear_strap=sh_st,
        strap_anchorage_ok=strap_anch_ok,
        x_stations=x_arr, w_soil_uls=w_soil, V_uls_diagram=V_arr, M_uls_diagram=M_arr,
        concrete_vol_m3=round(conc_vol, 3), formwork_area_m2=round(form_area, 2),
        steel_weight_kg=round(steel_kg, 1),
        status="PASS" if all_ok else "CHECK",
    )
