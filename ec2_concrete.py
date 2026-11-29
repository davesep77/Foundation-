"""
ec2_concrete.py
Eurocode 2 (EN 1992-1-1) Structural Concrete Design Engine for Foundations:
- Flexural reinforcement (bending)
- Minimum & maximum reinforcement (Section 9.2.1.1 / 9.3.1.1)
- One-way beam shear (Section 6.2.2) and shear link design (Section 6.2.3)
- Two-way punching shear for column bases with 2d/a factor (Section 6.4.4(2))
- Rebar layout selection and anchorage length check (Section 8.4)
"""

from dataclasses import dataclass
from typing import Tuple, List, Optional
import math


CONCRETE_CLASSES = {
    "C20/25": {"fck": 20.0, "fctm": 2.2},
    "C25/30": {"fck": 25.0, "fctm": 2.6},
    "C30/37": {"fck": 30.0, "fctm": 2.9},
    "C35/45": {"fck": 35.0, "fctm": 3.2},
    "C40/50": {"fck": 40.0, "fctm": 3.5},
    "C45/55": {"fck": 45.0, "fctm": 3.8},
    "C50/60": {"fck": 50.0, "fctm": 4.1},
}

STEEL_GRADES = {
    "S400 / B400": 400.0,
    "S420 / Grade 60": 420.0,
    "S460": 460.0,
    "S500 / B500B": 500.0,
}

STANDARD_BARS_MM = [10, 12, 14, 16, 20, 25, 32]


@dataclass
class ConcreteMaterials:
    concrete_class: str = "C25/30"
    steel_grade: str = "S500 / B500B"
    alpha_cc: float = 0.85         # National Annex parameter (0.85 UK/ES, 1.0 EN recommended)
    gamma_c: float = 1.50
    gamma_s: float = 1.15
    c_nom_mm: float = 50.0         # Nominal cover to foundation bottom/sides (mm)
    preferred_bar_mm: int = 16     # Preferred main bar diameter (mm)
    min_bar_mm: int = 12
    max_bar_mm: int = 25

    @property
    def fck(self) -> float:
        return CONCRETE_CLASSES.get(self.concrete_class, {"fck": 25.0})["fck"]

    @property
    def fctm(self) -> float:
        return CONCRETE_CLASSES.get(self.concrete_class, {"fctm": 2.6})["fctm"]

    @property
    def fyk(self) -> float:
        return STEEL_GRADES.get(self.steel_grade, 500.0)

    @property
    def fcd(self) -> float:
        return self.alpha_cc * self.fck / self.gamma_c

    @property
    def fyd(self) -> float:
        return self.fyk / self.gamma_s


@dataclass
class FlexureResult:
    M_ed_kNm: float
    b_mm: float
    d_mm: float
    K: float
    K_bal: float
    z_mm: float
    As_calc_mm2: float
    As_min_mm2: float
    As_max_mm2: float
    As_req_mm2: float
    compression_steel_needed: bool
    bar_dia_mm: int
    spacing_mm: int
    n_bars: int
    As_prov_mm2: float
    layout_str: str


@dataclass
class OneWayShearResult:
    V_ed_kN: float
    V_rdc_kN: float
    v_ed_MPa: float
    v_rdc_MPa: float
    ratio: float
    shear_ok_without_links: bool
    Asw_s_req_mm2_per_m: float
    link_layout_str: str


@dataclass
class PunchingShearResult:
    V_ed_total_kN: float
    beta: float
    u0_mm: float
    v_ed_u0_MPa: float
    v_rd_max_MPa: float
    u0_ok: bool
    critical_a_over_d: float
    u_crit_mm: float
    V_ed_red_kN: float
    v_ed_crit_MPa: float
    v_rd_crit_MPa: float
    ratio: float
    punching_ok: bool


def design_flexure_ec2(
    M_ed_kNm: float,
    b_m: float,
    h_m: float,
    d_m: float,
    mat: ConcreteMaterials,
    per_meter_strip: bool = False,
) -> FlexureResult:
    """
    Designs rectangular reinforced concrete section in bending per EN 1992-1-1 Section 6.1.
    If per_meter_strip=True, b_m should be 1.0 and layout_str returns 'T16 @ 150 c/c'.
    """
    b_mm = b_m * 1000.0
    h_mm = h_m * 1000.0
    d_mm = max(d_m * 1000.0, 50.0)
    M_Nmm = abs(M_ed_kNm) * 1e6

    # K = M / (b * d^2 * fck), balanced limit K_bal = 0.167 (for alpha_cc=0.85, x/d<=0.45)
    K_bal = 0.167 * (mat.alpha_cc / 0.85)
    K = M_Nmm / (b_mm * (d_mm ** 2) * mat.fck) if M_Nmm > 0 else 0.0

    comp_needed = K > K_bal
    K_eff = min(K, K_bal)

    # Lever arm z per EC2 rectangular stress block (lambda=0.8, eta=1.0 for fck<=50)
    # Using K' = M / (b d^2 fcd): z/d = 0.5 + sqrt(0.25 - K'/(2*0.567)) => using fcd directly
    K_fcd = M_Nmm / (b_mm * (d_mm ** 2) * mat.fcd) if M_Nmm > 0 else 0.0
    K_fcd_lim = 0.295  # corresponds to x/d = 0.45 (eta=1, lambda=0.8)
    if K_fcd > K_fcd_lim:
        comp_needed = True
        K_fcd_eff = K_fcd_lim
    else:
        K_fcd_eff = K_fcd

    inner = max(0.0, 0.25 - K_fcd_eff / 1.134)
    z_mm = d_mm * min(0.95, 0.5 + math.sqrt(inner))

    As_calc = M_Nmm / (mat.fyd * z_mm) if M_Nmm > 0 else 0.0
    As_min = max(0.26 * (mat.fctm / mat.fyk) * b_mm * d_mm, 0.0013 * b_mm * d_mm)
    As_max = 0.04 * b_mm * h_mm
    As_req = max(As_calc, As_min)

    dia, spacing, n_bars, As_prov, layout_str = select_rebar(
        As_req, b_mm, mat, per_meter_strip=per_meter_strip
    )

    return FlexureResult(
        M_ed_kNm=abs(M_ed_kNm),
        b_mm=b_mm,
        d_mm=d_mm,
        K=K,
        K_bal=K_bal,
        z_mm=z_mm,
        As_calc_mm2=As_calc,
        As_min_mm2=As_min,
        As_max_mm2=As_max,
        As_req_mm2=As_req,
        compression_steel_needed=comp_needed,
        bar_dia_mm=dia,
        spacing_mm=spacing,
        n_bars=n_bars,
        As_prov_mm2=As_prov,
        layout_str=layout_str,
    )


def select_rebar(
    As_req_mm2: float,
    b_mm: float,
    mat: ConcreteMaterials,
    per_meter_strip: bool = False,
    max_spacing_mm: int = 250,
    min_spacing_mm: int = 100,
) -> Tuple[int, int, int, float, str]:
    """
    Selects practical bar diameter and spacing (mm) satisfying As_prov >= As_req_mm2
    and Eurocode 2 spacing limits (100 mm <= s <= 250 mm).
    """
    candidates = [d for d in STANDARD_BARS_MM if mat.min_bar_mm <= d <= mat.max_bar_mm]
    if not candidates:
        candidates = [12, 16, 20, 25]

    # Sort candidates starting near preferred diameter, then stepping up
    ordered = sorted(candidates, key=lambda d: (0 if d >= mat.preferred_bar_mm else 1, abs(d - mat.preferred_bar_mm)))

    As_req_per_m = As_req_mm2 * (1000.0 / max(b_mm, 1.0))

    best = None
    for dia in ordered:
        bar_area = math.pi * (dia ** 2) / 4.0
        # Required spacing for 1000 mm strip
        if As_req_per_m > 1e-3:
            s_exact = (bar_area / As_req_per_m) * 1000.0
        else:
            s_exact = max_spacing_mm

        # Round spacing down to nearest 25 mm (or 10 mm if tight)
        if s_exact >= 125:
            s_chosen = int(min(max_spacing_mm, (int(s_exact) // 25) * 25))
        else:
            s_chosen = int(min(max_spacing_mm, (int(s_exact) // 10) * 10))

        if s_chosen >= min_spacing_mm:
            if per_meter_strip:
                As_prov = bar_area * (1000.0 / s_chosen)
                n_bars = int(math.ceil(1000.0 / s_chosen))
                layout = f"T{dia} @ {s_chosen} mm c/c"
            else:
                eff_width = max(b_mm - 2.0 * mat.c_nom_mm, 100.0)
                n_bars = max(3, int(math.ceil(eff_width / s_chosen)) + 1)
                As_prov = n_bars * bar_area
                actual_s = int(eff_width / max(n_bars - 1, 1))
                layout = f"{n_bars}-T{dia} (~{actual_s} mm c/c)"
            if As_prov >= As_req_mm2 * 0.999:
                best = (dia, s_chosen, n_bars, As_prov, layout)
                break

    if best is None:
        # Fallback to largest bar at minimum spacing or exact bar count
        dia = max(candidates)
        bar_area = math.pi * (dia ** 2) / 4.0
        n_bars = max(3, int(math.ceil(As_req_mm2 / bar_area)))
        As_prov = n_bars * bar_area
        s_chosen = max(75, int((b_mm - 2.0 * mat.c_nom_mm) / max(n_bars - 1, 1)))
        layout = f"T{dia} @ {s_chosen} mm c/c" if per_meter_strip else f"{n_bars}-T{dia} (@ {s_chosen} mm)"
        best = (dia, s_chosen, n_bars, As_prov, layout)

    return best


def check_one_way_shear_ec2(
    V_ed_kN: float,
    b_m: float,
    d_m: float,
    As_prov_mm2: float,
    mat: ConcreteMaterials,
    design_links_if_needed: bool = True,
) -> OneWayShearResult:
    """
    Checks one-way beam shear resistance without shear reinforcement per EN 1992-1-1 Section 6.2.2,
    and computes stirrups per Section 6.2.3 if required (for combined/strip beams).
    """
    b_mm = b_m * 1000.0
    d_mm = max(d_m * 1000.0, 50.0)
    V_ed_N = abs(V_ed_kN) * 1000.0

    k = min(2.0, 1.0 + math.sqrt(200.0 / d_mm))
    rho_l = min(0.02, As_prov_mm2 / (b_mm * d_mm))
    C_Rdc = 0.18 / mat.gamma_c
    v_min = 0.035 * (k ** 1.5) * math.sqrt(mat.fck)
    v_rdc = max(C_Rdc * k * ((100.0 * rho_l * mat.fck) ** (1.0 / 3.0)), v_min)

    V_rdc_kN = (v_rdc * b_mm * d_mm) / 1000.0
    v_ed_MPa = V_ed_N / (b_mm * d_mm)
    ratio = abs(V_ed_kN) / max(V_rdc_kN, 1e-6)
    ok_no_links = ratio <= 1.0

    Asw_s_req = 0.0
    link_str = "None required (V_Ed <= V_Rd,c)"

    if (not ok_no_links) and design_links_if_needed:
        # EN 1992-1-1 Eq. 6.8 with cot(theta) = 2.0 (conservative, theta = 26.6 deg)
        z_mm = 0.9 * d_mm
        cot_theta = 2.0
        # Check compression strut capacity V_Rd,max (Eq. 6.9)
        nu_1 = 0.6 * (1.0 - mat.fck / 250.0)
        V_rd_max_kN = (b_mm * z_mm * nu_1 * mat.fcd / (cot_theta + 1.0 / cot_theta)) / 1000.0
        if abs(V_ed_kN) > V_rd_max_kN:
            Asw_s_req = 99999.0
            link_str = f"FAIL: V_Ed > V_Rd,max ({V_rd_max_kN:.0f} kN) — increase depth"
        else:
            Asw_s_mm2_per_mm = V_ed_N / (z_mm * mat.fyd * cot_theta)
            rho_w_min = 0.08 * math.sqrt(mat.fck) / mat.fyk
            Asw_s_min = rho_w_min * b_mm
            Asw_s_req = max(Asw_s_mm2_per_mm, Asw_s_min) * 1000.0  # mm2/m
            # Propose 4-leg or 2-leg T10/T12 stirrups
            n_legs = 4 if b_mm >= 900 else 2
            dia_l = 10 if Asw_s_req < 1800 else 12
            A_legs = n_legs * math.pi * (dia_l ** 2) / 4.0
            s_l = min(int(0.75 * d_mm), 300, int((A_legs / Asw_s_req) * 1000.0))
            s_l = max(75, (s_l // 25) * 25)
            link_str = f"{n_legs}-leg T{dia_l} @ {s_l} mm c/c"

    return OneWayShearResult(
        V_ed_kN=abs(V_ed_kN),
        V_rdc_kN=V_rdc_kN,
        v_ed_MPa=v_ed_MPa,
        v_rdc_MPa=v_rdc,
        ratio=ratio,
        shear_ok_without_links=ok_no_links,
        Asw_s_req_mm2_per_m=Asw_s_req,
        link_layout_str=link_str,
    )


def check_punching_shear_base_ec2(
    V_ed_kN: float,
    Mx_ed_kNm: float,
    My_ed_kNm: float,
    cx_m: float,
    cy_m: float,
    d_m: float,
    q_net_uls_kPa: float,
    rho_lx: float,
    rho_ly: float,
    mat: ConcreteMaterials,
    edge_dist_x_neg: float = 99.0,
    edge_dist_x_pos: float = 99.0,
    edge_dist_y_neg: float = 99.0,
    edge_dist_y_pos: float = 99.0,
) -> PunchingShearResult:
    """
    Checks punching shear for a column base / footing / mat per EN 1992-1-1 Section 6.4.4(2).
    - Checks column face perimeter u0 against v_Rd,max = 0.4 * nu * fcd
    - Scans control perimeters at distances a in [0.5d, 2.0d] from column face:
        v_Rd = C_Rd,c * k * (100 * rho_l * fck)^(1/3) * (2d / a) >= v_min * (2d / a)
        V_Ed,red = V_Ed - Delta_V_Ed (upward soil reaction within control perimeter)
    - Automatically truncates perimeter if column is near footing/mat edge!
    """
    d_mm = max(d_m * 1000.0, 50.0)
    cx_mm = cx_m * 1000.0
    cy_mm = cy_m * 1000.0

    # Determine column face perimeter u0 (considering free edges)
    open_x_neg = edge_dist_x_neg < 0.05
    open_x_pos = edge_dist_x_pos < 0.05
    open_y_neg = edge_dist_y_neg < 0.05
    open_y_pos = edge_dist_y_pos < 0.05

    sides_x = (0 if open_y_neg else 1) + (0 if open_y_pos else 1)
    sides_y = (0 if open_x_neg else 1) + (0 if open_x_pos else 1)
    u0_mm = max(cx_mm * sides_x + cy_mm * sides_y, cx_mm + cy_mm)

    # Eccentricity factor beta (EN 1992-1-1 Section 6.4.3)
    # Approximate biaxial eccentricity magnification using k_ec2 = 0.6 and W1
    ex = abs(My_ed_kNm) / max(abs(V_ed_kN), 1e-3)
    ey = abs(Mx_ed_kNm) / max(abs(V_ed_kN), 1e-3)
    # Use standard conservative simplified beta when moments exist
    c1 = max(cx_m, 0.2)
    c2 = max(cy_m, 0.2)
    u1_nom = 2.0 * (c1 + c2) + 2.0 * math.pi * 2.0 * d_m
    W1_x = 0.5 * (c1 ** 2) + c1 * c2 + 4.0 * c2 * d_m + 16.0 * (d_m ** 2) + 2.0 * math.pi * d_m * c1
    W1_y = 0.5 * (c2 ** 2) + c2 * c1 + 4.0 * c1 * d_m + 16.0 * (d_m ** 2) + 2.0 * math.pi * d_m * c2
    beta_calc = 1.0 + 0.6 * u1_nom * math.hypot(ex / max(W1_x, 0.01), ey / max(W1_y, 0.01))
    # Cap/floor reasonably (EC2 Fig 6.21N suggests 1.15 interior, 1.4 edge, 1.5 corner)
    num_open = sum([open_x_neg, open_x_pos, open_y_neg, open_y_pos])
    beta_min = 1.0 if (ex < 1e-4 and ey < 1e-4 and num_open == 0) else (1.15 if num_open == 0 else (1.40 if num_open == 1 else 1.50))
    beta = min(2.0, max(beta_min, beta_calc))

    # 1) Column perimeter u0 check
    nu = 0.6 * (1.0 - mat.fck / 250.0)
    v_rd_max = 0.4 * nu * mat.fcd
    v_ed_u0 = (beta * abs(V_ed_kN) * 1000.0) / (u0_mm * d_mm)
    u0_ok = v_ed_u0 <= v_rd_max

    # 2) Control perimeter sweep a in [0.5d, 2.0d] per EN 1992-1-1 Section 6.4.4(2)
    rho_l = min(0.02, math.sqrt(max(rho_lx, 0.0013) * max(rho_ly, 0.0013)))
    k = min(2.0, 1.0 + math.sqrt(200.0 / d_mm))
    C_Rdc = 0.18 / mat.gamma_c
    v_min = 0.035 * (k ** 1.5) * math.sqrt(mat.fck)
    v_rdc_base = max(C_Rdc * k * ((100.0 * rho_l * mat.fck) ** (1.0 / 3.0)), v_min)

    worst_ratio = v_ed_u0 / max(v_rd_max, 1e-6)
    worst_state = (2.0, u1_nom * 1000.0, abs(V_ed_kN), v_ed_u0, v_rd_max)

    # Check a/d from 0.50 to 2.00 in increments of 0.10
    for step in range(5, 21):
        a_over_d = step * 0.10
        a_m = a_over_d * d_m

        # Effective projection inside footing boundaries in each direction
        ax_neg = min(a_m, max(0.0, edge_dist_x_neg))
        ax_pos = min(a_m, max(0.0, edge_dist_x_pos))
        ay_neg = min(a_m, max(0.0, edge_dist_y_neg))
        ay_pos = min(a_m, max(0.0, edge_dist_y_pos))

        # Control perimeter length (exact rounded corners for interior; clipped at edges)
        if (edge_dist_x_neg >= a_m and edge_dist_x_pos >= a_m and
                edge_dist_y_neg >= a_m and edge_dist_y_pos >= a_m):
            u_a_m = 2.0 * (cx_m + cy_m) + 2.0 * math.pi * a_m
            area_in_m2 = cx_m * cy_m + 2.0 * (cx_m + cy_m) * a_m + math.pi * (a_m ** 2)
        else:
            # Conservative rectangular/clipped control perimeter at edge/corner
            len_x = cx_m + ax_neg + ax_pos
            len_y = cy_m + ay_neg + ay_pos
            # Active edges (only sides not truncated by footing edge contribute to shear resistance)
            u_a_m = 0.0
            if edge_dist_y_pos >= a_m:
                u_a_m += len_x
            if edge_dist_y_neg >= a_m:
                u_a_m += len_x
            if edge_dist_x_pos >= a_m:
                u_a_m += len_y
            if edge_dist_x_neg >= a_m:
                u_a_m += len_y
            # If footing itself is smaller than a_m on all sides, punching cone falls outside footing
            if u_a_m < 1e-4:
                continue
            area_in_m2 = len_x * len_y

        delta_V = max(0.0, q_net_uls_kPa * area_in_m2)
        V_ed_red = max(0.0, abs(V_ed_kN) - delta_V)
        u_a_mm = u_a_m * 1000.0
        v_ed_a = (beta * V_ed_red * 1000.0) / (u_a_mm * d_mm)
        v_rd_a = v_rdc_base * (2.0 / a_over_d)

        ratio_a = v_ed_a / max(v_rd_a, 1e-6)
        if ratio_a > worst_ratio or step == 5:
            if ratio_a >= worst_ratio or (step == 5 and v_ed_u0 <= v_rd_max):
                worst_ratio = max(ratio_a, v_ed_u0 / max(v_rd_max, 1e-6))
                worst_state = (a_over_d, u_a_mm, V_ed_red, v_ed_a, v_rd_a)

    # Ensure we report the critical perimeter even if u0 governs
    a_crit, u_crit_mm, V_red_crit, v_ed_crit, v_rd_crit = worst_state
    punching_ok = u0_ok and (v_ed_crit <= v_rd_crit)

    return PunchingShearResult(
        V_ed_total_kN=abs(V_ed_kN),
        beta=beta,
        u0_mm=u0_mm,
        v_ed_u0_MPa=v_ed_u0,
        v_rd_max_MPa=v_rd_max,
        u0_ok=u0_ok,
        critical_a_over_d=a_crit,
        u_crit_mm=u_crit_mm,
        V_ed_red_kN=V_red_crit,
        v_ed_crit_MPa=v_ed_crit,
        v_rd_crit_MPa=v_rd_crit,
        ratio=max(v_ed_u0 / max(v_rd_max, 1e-6), v_ed_crit / max(v_rd_crit, 1e-6)),
        punching_ok=punching_ok,
    )


def anchorage_length_mm(bar_dia_mm: int, mat: ConcreteMaterials) -> float:
    """Basic design anchorage length l_bd (mm) for good bond conditions (EN 1992-1-1 Section 8.4)."""
    fctk_005 = 0.7 * mat.fctm
    fctd = mat.alpha_cc * fctk_005 / mat.gamma_c
    fbd = 2.25 * 1.0 * 1.0 * fctd
    l_b_rqd = (bar_dia_mm / 4.0) * (mat.fyd / max(fbd, 0.5))
    return max(l_b_rqd, 10.0 * bar_dia_mm, 100.0)
