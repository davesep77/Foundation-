"""
ec7_geotech.py
Eurocode 7 (EN 1997-1) Geotechnical Bearing, Eccentricity, Sliding & Settlement Engine.
Supports Design Approaches DA1 (C1 & C2), DA2, DA3, and Direct Allowable Bearing Pressure mode.
"""

from dataclasses import dataclass, field
from typing import Dict, Tuple, List
import math


@dataclass
class SoilParameters:
    """Characteristic soil parameters (EN 1997-1)."""
    analysis_type: str = "drained"     # "drained", "undrained", or "direct_allowable"
    phi_k: float = 30.0                # Characteristic angle of shearing resistance (deg)
    c_k: float = 5.0                   # Characteristic effective cohesion (kPa)
    cu_k: float = 100.0                # Characteristic undrained shear strength (kPa)
    gamma: float = 19.0                # Unit weight of soil (kN/m3)
    gamma_sat: float = 20.0            # Saturated unit weight of soil (kN/m3)
    gamma_w: float = 9.81              # Unit weight of water (kN/m3)
    df: float = 1.5                    # Foundation embedment depth Df (m)
    zw: float = 10.0                   # Depth to groundwater table from ground surface (m)
    e_m: float = 25000.0               # Soil elastic modulus Em for Annex F settlement (kPa)
    nu_s: float = 0.30                 # Poisson's ratio of soil
    ks: float = 25000.0                # Modulus of subgrade reaction ks (kN/m3) for Winkler models
    q_allow_sls: float = 200.0         # Direct allowable bearing pressure at SLS (kPa) if direct_allowable
    q_ult_factor: float = 1.5          # Multiplier from q_allow_sls to q_Rd_ULS (typical ~1.35-1.5)
    cast_in_situ: bool = True          # Cast-in-situ concrete (delta = phi') vs precast (2/3 phi')
    settlement_limit_mm: float = 25.0  # Allowable total settlement limit (mm)
    phi_cv_k: float = 0.0              # Critical-state friction angle for sliding delta (deg); 0 -> use phi_k
    passive_allowed: bool = False      # Passive resistance on footing sides (normally neglected, Cl. 6.5.3)
    backfill_above: bool = True        # False for a raft under a basement (no soil above the slab)
    q_relief_kPa: float = 0.0          # direct_allowable: excavation relief; q_allow is then a NET pressure


@dataclass
class EC7PartialFactors:
    """EN 1997-1 Annex A recommended partial factors for STR/GEO."""
    name: str
    gamma_G_unfav: float
    gamma_G_fav: float
    gamma_Q_unfav: float
    gamma_phi: float
    gamma_c: float
    gamma_cu: float
    gamma_Rv: float
    gamma_Rh: float


# Standard EN 1997-1 Annex A Design Approach Factor Sets
DESIGN_APPROACHES: Dict[str, List[EC7PartialFactors]] = {
    "DA1": [
        # DA1 Combination 1: A1 + M1 + R1
        EC7PartialFactors("DA1-C1 (A1+M1+R1)", 1.35, 1.00, 1.50, 1.00, 1.00, 1.00, 1.00, 1.00),
        # DA1 Combination 2: A2 + M2 + R1
        EC7PartialFactors("DA1-C2 (A2+M2+R1)", 1.00, 1.00, 1.30, 1.25, 1.25, 1.40, 1.00, 1.00),
    ],
    "DA2": [
        # DA2: A1 + M1 + R2
        EC7PartialFactors("DA2 (A1+M1+R2)", 1.35, 1.00, 1.50, 1.00, 1.00, 1.00, 1.40, 1.10),
    ],
    "DA3": [
        # DA3: A1 (structural) + M2 + R3
        EC7PartialFactors("DA3 (A1+M2+R3)", 1.35, 1.00, 1.50, 1.25, 1.25, 1.40, 1.00, 1.00),
    ],
}


@dataclass
class GeotechCheckResult:
    approach_combo: str
    B_eff: float
    L_eff: float
    A_eff: float
    e_x: float
    e_y: float
    q_ed_uniform: float       # Design bearing pressure on effective area Vd / A' (kPa)
    q_max_trapezoid: float    # Max corner pressure under linear distribution (kPa)
    q_min_trapezoid: float    # Min corner pressure under linear distribution (kPa)
    q_rd: float               # Design bearing resistance (kPa)
    bearing_ratio: float      # q_ed_uniform / q_rd
    bearing_ok: bool
    sliding_H: float          # Design horizontal force (kN)
    sliding_R: float          # Design sliding resistance (kN)
    sliding_ratio: float
    sliding_ok: bool
    eccentricity_ok: bool     # e_x/B + e_y/L <= 1/6 (SLS) or <= 1/3 (ULS)
    settlement_mm: float
    settlement_ok: bool
    overall_ok: bool
    details: Dict[str, float] = field(default_factory=dict)
    governing_set: str = ""          # ETABS load set that governs (v3)
    upl_ratio: float = 0.0           # UPL: V_dst,d / G_stb,d (v3)
    upl_ok: bool = True
    checks: List["ComboCheck"] = field(default_factory=list)


def effective_unit_weights(soil: SoilParameters, B_eff: float) -> Tuple[float, float]:
    """
    Returns effective overburden pressure q' at foundation base level and
    effective unit weight gamma_eff below the base considering groundwater table zw.
    """
    df = soil.df
    zw = soil.zw
    gamma_sub = max(soil.gamma_sat - soil.gamma_w, 1.0)

    # Effective overburden q' at founding depth Df
    if zw >= df:
        q_prime = soil.gamma * df
    elif zw <= 0.0:
        q_prime = gamma_sub * df
    else:
        q_prime = soil.gamma * zw + gamma_sub * (df - zw)

    # Effective unit weight within zone B_eff below foundation base
    z_below = zw - df
    if z_below <= 0.0:
        gamma_eff = gamma_sub
    elif z_below >= B_eff:
        gamma_eff = soil.gamma
    else:
        gamma_eff = gamma_sub + (z_below / max(B_eff, 0.01)) * (soil.gamma - gamma_sub)

    return q_prime, gamma_eff


def bearing_resistance_annex_d(
    soil: SoilParameters,
    pf: EC7PartialFactors,
    B_eff: float,
    L_eff: float,
    V_d: float,
    H_d: float = 0.0,
    H_angle_deg: float = 0.0,
) -> Tuple[float, Dict[str, float]]:
    """
    Computes design bearing resistance q_Rd (kPa) per EN 1997-1 Annex D.
    B_eff <= L_eff convention is handled internally.
    """
    if B_eff <= 0.01 or L_eff <= 0.01:
        return 0.0, {"error": 1.0}

    # Direct allowable bearing pressure mode
    if soil.analysis_type == "direct_allowable":
        q_rd = soil.q_allow_sls * soil.q_ult_factor / pf.gamma_Rv + soil.q_relief_kPa
        return q_rd, {"mode": "direct_allowable", "q_rd": q_rd, "q_relief": soil.q_relief_kPa}

    b_min = min(B_eff, L_eff)
    l_max = max(B_eff, L_eff)
    A_eff = b_min * l_max
    q_prime, gamma_eff = effective_unit_weights(soil, b_min)

    if soil.analysis_type == "undrained":
        cu_d = soil.cu_k / pf.gamma_cu
        s_c = 1.0 + 0.2 * (b_min / l_max)
        b_c = 1.0  # horizontal base
        # Inclination factor i_c (EN 1997-1 Annex D.3)
        if A_eff * cu_d > 1e-6 and H_d < A_eff * cu_d:
            i_c = 0.5 * (1.0 + math.sqrt(max(0.0, 1.0 - H_d / (A_eff * cu_d))))
        elif H_d == 0.0:
            i_c = 1.0
        else:
            i_c = 0.0
        q_ult = (math.pi + 2.0) * cu_d * s_c * i_c * b_c + q_prime
        q_rd = q_ult / pf.gamma_Rv
        return q_rd, {
            "cu_d": cu_d, "s_c": s_c, "i_c": i_c, "q_prime": q_prime,
            "q_ult": q_ult, "q_rd": q_rd
        }

    # Drained analysis (EN 1997-1 Annex D.4)
    tan_phi_d = math.tan(math.radians(soil.phi_k)) / pf.gamma_phi
    phi_d_rad = math.atan(tan_phi_d)
    phi_d_deg = math.degrees(phi_d_rad)
    c_d = soil.c_k / pf.gamma_c

    # Bearing capacity factors
    N_q = math.exp(math.pi * tan_phi_d) * (math.tan(math.radians(45.0) + phi_d_rad / 2.0) ** 2)
    N_c = (N_q - 1.0) / tan_phi_d if tan_phi_d > 1e-6 else (math.pi + 2.0)
    N_gamma = 2.0 * (N_q - 1.0) * tan_phi_d

    # Shape factors (rectangular footing)
    s_q = 1.0 + (b_min / l_max) * math.sin(phi_d_rad)
    s_gamma = max(0.6, 1.0 - 0.3 * (b_min / l_max))
    s_c = (s_q * N_q - 1.0) / (N_q - 1.0) if (N_q - 1.0) > 1e-6 else (1.0 + 0.2 * b_min / l_max)

    # Load inclination factors
    theta_rad = math.radians(H_angle_deg)
    m_B = (2.0 + b_min / l_max) / (1.0 + b_min / l_max)
    m_L = (2.0 + l_max / b_min) / (1.0 + l_max / b_min)
    m = m_L * (math.cos(theta_rad) ** 2) + m_B * (math.sin(theta_rad) ** 2)

    denom = V_d + (A_eff * c_d / tan_phi_d if tan_phi_d > 1e-6 else 0.0)
    if denom > 1e-6 and H_d > 0.0:
        ratio_h = min(0.999, H_d / denom)
        i_q = max(0.0, (1.0 - ratio_h) ** m)
        i_gamma = max(0.0, (1.0 - ratio_h) ** (m + 1.0))
        i_c = i_q - (1.0 - i_q) / (N_c * tan_phi_d) if (N_c * tan_phi_d) > 1e-6 else i_q
        i_c = max(0.0, i_c)
    else:
        i_q = i_gamma = i_c = 1.0

    # Net ultimate bearing capacity per unit area
    q_ult = (
        c_d * N_c * s_c * i_c
        + q_prime * N_q * s_q * i_q
        + 0.5 * gamma_eff * b_min * N_gamma * s_gamma * i_gamma
    )
    q_rd = q_ult / pf.gamma_Rv

    return q_rd, {
        "phi_d_deg": phi_d_deg, "c_d": c_d,
        "N_c": N_c, "N_q": N_q, "N_gamma": N_gamma,
        "s_c": s_c, "s_q": s_q, "s_gamma": s_gamma,
        "i_c": i_c, "i_q": i_q, "i_gamma": i_gamma,
        "q_prime": q_prime, "gamma_eff": gamma_eff,
        "q_ult": q_ult, "q_rd": q_rd,
    }


def sliding_resistance(
    soil: SoilParameters,
    pf: EC7PartialFactors,
    V_d_fav: float,
    A_eff: float,
) -> float:
    """Computes design sliding resistance R_d (kN) per EN 1997-1 Section 6.5.3."""
    if soil.analysis_type == "undrained":
        cu_d = soil.cu_k / pf.gamma_cu
        R_d = min(A_eff * cu_d, 0.4 * V_d_fav) / pf.gamma_Rh
        return max(0.0, R_d)
    else:
        phi_slide = soil.phi_cv_k if soil.phi_cv_k > 0.0 else soil.phi_k
        tan_phi_d = math.tan(math.radians(phi_slide)) / pf.gamma_phi
        phi_d_rad = math.atan(tan_phi_d)
        delta_d = phi_d_rad if soil.cast_in_situ else (2.0 / 3.0) * phi_d_rad
        R_d = (V_d_fav * math.tan(delta_d)) / pf.gamma_Rh
        return max(0.0, R_d)


def elastic_settlement_mm(
    soil: SoilParameters,
    q_sls_net: float,
    B: float,
    L: float,
) -> float:
    """
    Immediate elastic settlement (mm) per EN 1997-1 Annex F (adjusted elasticity method).
    s = p * B * f / Em
    """
    if soil.e_m <= 1.0 or q_sls_net <= 0.0:
        return 0.0
    b_min = min(B, L)
    l_max = max(B, L)
    aspect = l_max / max(b_min, 0.01)
    # Rigid footing influence factor approximation (Steinbrenner / EN 1997-1 Annex F)
    # Typical rigid rectangular footing: f ~ (1 - nu^2) * I_s
    # I_s approx 0.82 for L/B=1, 1.12 for L/B=2, 1.53 for L/B=5, 1.85 for L/B>=10
    if aspect <= 1.0:
        I_s = 0.82
    elif aspect <= 2.0:
        I_s = 0.82 + 0.30 * (aspect - 1.0)
    elif aspect <= 5.0:
        I_s = 1.12 + 0.41 * ((aspect - 2.0) / 3.0)
    elif aspect <= 10.0:
        I_s = 1.53 + 0.32 * ((aspect - 5.0) / 5.0)
    else:
        I_s = 1.85
    f = (1.0 - soil.nu_s ** 2) * I_s
    s_m = (q_sls_net * b_min * f) / soil.e_m
    return s_m * 1000.0


def verify_spread_foundation_ec7(
    B: float,
    L: float,
    h: float,
    V_uls: float,
    Mx_uls: float,
    My_uls: float,
    Hx_uls: float,
    Hy_uls: float,
    V_sls: float,
    Mx_sls: float,
    My_sls: float,
    soil: SoilParameters,
    design_approach: str = "DA1",
    gamma_conc: float = 25.0,
) -> GeotechCheckResult:
    """
    Verifies a spread footing (B along X, L along Y, thickness h) against EN 1997-1
    across all combinations of the chosen Design Approach (DA1 checks both C1 and C2)
    plus SLS bearing, eccentricity, and settlement.
    Note on moment convention:
      My causes eccentricity along X: e_x = |My| / V
      Mx causes eccentricity along Y: e_y = |Mx| / V
    """
    # Footing self-weight + soil backfill above footing
    h_soil = max(0.0, soil.df - h)
    W_self_k = B * L * (h * gamma_conc + (h_soil * soil.gamma if soil.backfill_above else 0.0))

    pf_list = DESIGN_APPROACHES.get(design_approach, DESIGN_APPROACHES["DA1"])
    worst_result = None
    worst_util = -1.0

    # SLS checks
    V_sls_tot = max(V_sls + W_self_k, 1e-3)
    ex_sls = abs(My_sls) / V_sls_tot
    ey_sls = abs(Mx_sls) / V_sls_tot
    q_sls_avg = V_sls_tot / (B * L)
    q_sls_max = q_sls_avg * (1.0 + 6.0 * ex_sls / B + 6.0 * ey_sls / L)
    q_sls_min = q_sls_avg * (1.0 - 6.0 * ex_sls / B - 6.0 * ey_sls / L)
    q_overburden = soil.gamma * soil.df
    s_mm = elastic_settlement_mm(soil, max(0.0, q_sls_avg - q_overburden), B, L)
    sett_ok = s_mm <= soil.settlement_limit_mm
    sls_ecc_ok = (ex_sls / B + ey_sls / L) <= (1.0 / 6.0 + 1e-6)

    for pf in pf_list:
        # Note: ETABS ULS combinations already include structural action factors (e.g. 1.35G+1.5Q).
        # For DA1-C2 (A2: 1.0G+1.3Q), using the ULS factored load or SLS scaled by ~1.15 is conservative;
        # we take max(V_sls * 1.15, V_uls * (pf.gamma_G_unfav / 1.35)) to avoid double-factoring ETABS ULS combos!
        scale = pf.gamma_G_unfav / 1.35  # 1.0 for DA1-C1/DA2/DA3, 0.741 for DA1-C2
        if pf.name.startswith("DA1-C2"):
            V_d = max(V_sls * 1.15, V_uls * scale) + pf.gamma_G_unfav * W_self_k
            Mx_d = max(abs(Mx_sls) * 1.15, abs(Mx_uls) * scale)
            My_d = max(abs(My_sls) * 1.15, abs(My_uls) * scale)
            Hx_d = abs(Hx_uls) * scale
            Hy_d = abs(Hy_uls) * scale
        else:
            V_d = V_uls + pf.gamma_G_unfav * W_self_k
            Mx_d = abs(Mx_uls)
            My_d = abs(My_uls)
            Hx_d = abs(Hx_uls)
            Hy_d = abs(Hy_uls)

        V_d = max(V_d, 1e-3)
        H_d = math.hypot(Hx_d, Hy_d)
        # Moment at base level includes horizontal shear * h
        My_base = My_d + abs(Hx_d) * h
        Mx_base = Mx_d + abs(Hy_d) * h

        e_x = My_base / V_d
        e_y = Mx_base / V_d
        B_eff = B - 2.0 * e_x
        L_eff = L - 2.0 * e_y

        if B_eff <= 0.1 * B or L_eff <= 0.1 * L:
            q_rd = 0.0
            q_ed_unif = 1e9
            bearing_ratio = 999.0
            det = {"note": "Excessive eccentricity"}
        else:
            A_eff = B_eff * L_eff
            q_ed_unif = V_d / A_eff
            # Angle of H relative to long side L_eff
            if L_eff >= B_eff:
                h_angle = math.degrees(math.atan2(abs(Hx_d), max(abs(Hy_d), 1e-9)))
            else:
                h_angle = math.degrees(math.atan2(abs(Hy_d), max(abs(Hx_d), 1e-9)))

            q_rd, det = bearing_resistance_annex_d(soil, pf, B_eff, L_eff, V_d, H_d, h_angle)
            bearing_ratio = q_ed_unif / max(q_rd, 1e-6)

        # In direct allowable mode, also enforce q_sls_max <= q_allow_sls
        if soil.analysis_type == "direct_allowable":
            sls_ratio = (q_sls_max - soil.q_relief_kPa) / max(soil.q_allow_sls, 1e-6)
            bearing_ratio = max(bearing_ratio, sls_ratio)

        # Sliding resistance using favorable vertical load (SLS dead/gravity approx)
        V_d_fav = max(0.9 * V_sls + pf.gamma_G_fav * W_self_k, 0.0)
        A_eff_pos = max(0.0, B_eff) * max(0.0, L_eff)
        R_slide = sliding_resistance(soil, pf, V_d_fav, A_eff_pos)
        sliding_ratio = H_d / max(R_slide, 1e-6) if H_d > 1e-6 else 0.0

        uls_ecc_ok = (e_x / B <= 1.0 / 3.0) and (e_y / L <= 1.0 / 3.0)
        ecc_ok = sls_ecc_ok and uls_ecc_ok
        bearing_ok = bearing_ratio <= 1.0
        sliding_ok = sliding_ratio <= 1.0
        overall_ok = bearing_ok and sliding_ok and ecc_ok and sett_ok

        res = GeotechCheckResult(
            approach_combo=pf.name,
            B_eff=max(0.0, B_eff),
            L_eff=max(0.0, L_eff),
            A_eff=A_eff_pos,
            e_x=e_x,
            e_y=e_y,
            q_ed_uniform=q_ed_unif,
            q_max_trapezoid=q_sls_max,
            q_min_trapezoid=q_sls_min,
            q_rd=q_rd,
            bearing_ratio=bearing_ratio,
            bearing_ok=bearing_ok,
            sliding_H=H_d,
            sliding_R=R_slide,
            sliding_ratio=sliding_ratio,
            sliding_ok=sliding_ok,
            eccentricity_ok=ecc_ok,
            settlement_mm=s_mm,
            settlement_ok=sett_ok,
            overall_ok=overall_ok,
            details=det,
        )

        governing_score = max(bearing_ratio, sliding_ratio, 0.0 if ecc_ok else 2.0)
        if governing_score > worst_util:
            worst_util = governing_score
            worst_result = res

    return worst_result


# =============================================================================
# v3: PER-LOAD-SET VERIFICATION (every ETABS combination checked on its own)
# =============================================================================
@dataclass
class ComboCheck:
    """Result of one ETABS load set under one EC7 partial-factor set."""
    load_set: str
    set_type: str
    approach: str
    V_d: float
    H_d: float
    e_x: float
    e_y: float
    B_eff: float
    L_eff: float
    q_ed: float
    q_rd: float
    R_d: float
    bearing_ratio: float
    R_slide: float
    sliding_ratio: float
    upl_ratio: float
    ecc_ok: bool
    ok: bool
    note: str = ""
    factors: Dict[str, float] = field(default_factory=dict)


UPL_GAMMA_G_STB = 0.90   # EN 1997-1 Table A.15
UPL_GAMMA_G_DST = 1.00


def _bearing_one(soil, pf, B, L, h, V_d, Mx_d, My_d, Hx_d, Hy_d):
    """Bearing check of one factored load set. Moments at column base; base moment adds H*h."""
    H_d = math.hypot(Hx_d, Hy_d)
    My_base = abs(My_d) + abs(Hx_d) * h
    Mx_base = abs(Mx_d) + abs(Hy_d) * h
    e_x = My_base / V_d
    e_y = Mx_base / V_d
    B_eff = B - 2.0 * e_x
    L_eff = L - 2.0 * e_y
    if B_eff <= 0.1 * B or L_eff <= 0.1 * L:
        return e_x, e_y, max(B_eff, 0.0), max(L_eff, 0.0), 1e9, 0.0, 999.0, H_d, {"note": "Excessive eccentricity"}
    q_ed = V_d / (B_eff * L_eff)
    if L_eff >= B_eff:
        ang = math.degrees(math.atan2(abs(Hx_d), max(abs(Hy_d), 1e-9)))
    else:
        ang = math.degrees(math.atan2(abs(Hy_d), max(abs(Hx_d), 1e-9)))
    q_rd, det = bearing_resistance_annex_d(soil, pf, B_eff, L_eff, V_d, H_d, ang)
    return e_x, e_y, B_eff, L_eff, q_ed, q_rd, q_ed / max(q_rd, 1e-6), H_d, det


def verify_spread_all_sets(
    B: float,
    L: float,
    h: float,
    combos: list,
    soil: SoilParameters,
    design_approach: str = "DA1",
    P_G: float = None,
    gamma_conc: float = 25.0,
    extra_W_k: float = 0.0,
) -> GeotechCheckResult:
    """
    EN 1997-1 verification of a spread foundation for EVERY load set (ComboLoad objects,
    foundation convention, see etabs_extractor). Per load set and partial-factor set:
      GEO bearing (Annex D), sliding (6.5.3 with phi_cv and favourable permanent load only),
      UPL (2.4.7.4, gamma_G,stb = 0.9), ULS eccentricity e <= B/3 (6.5.4);
    per SLS set: middle-third (no gapping), settlement (Annex F), direct q_allow.
    DA1-C2 uses ULS_A2 sets (1.0G+1.3Q). Without them A2 is approximated from SLS x1.15
    and A1 / 1.35 (flagged in the note).
    """
    W_k = B * L * (h * gamma_conc + (max(0.0, soil.df - h) * soil.gamma if soil.backfill_above else 0.0)) + extra_W_k
    pf_list = DESIGN_APPROACHES.get(design_approach, DESIGN_APPROACHES["DA1"])
    a1 = [c for c in combos if c.ctype == "ULS_A1"]
    a2 = [c for c in combos if c.ctype == "ULS_A2"]
    seis = [c for c in combos if c.ctype == "ULS_SEIS"]
    sls = [c for c in combos if c.ctype == "SLS"]
    qp = [c for c in combos if c.ctype == "SLS_QP"]
    g_sets = [c for c in combos if c.ctype == "G"]
    if P_G is None and g_sets:
        P_G = min(c.P for c in g_sets)
    mk = type(combos[0]) if combos else None

    # ---------------- SLS ----------------
    sls_use = sls or [mk(c.name + " /1.4", "SLS", c.P / 1.4, c.Mx / 1.4, c.My / 1.4, c.Hx / 1.4, c.Hy / 1.4) for c in a1]
    worst_sls_ratio, sls_ecc_ok, q_max_g, q_min_g = 0.0, True, 0.0, 0.0
    for c in sls_use:
        V = max(c.P + W_k, 1e-3)
        ex, ey = abs(c.My) / V, abs(c.Mx) / V
        qa = V / (B * L)
        qmax = qa * (1 + 6 * ex / B + 6 * ey / L)
        qmin = qa * (1 - 6 * ex / B - 6 * ey / L)
        if qmax > q_max_g:
            q_max_g, q_min_g = qmax, qmin
        if c.P > 0 and (ex / B + ey / L) > 1.0 / 6.0 + 1e-6:
            sls_ecc_ok = False
        if soil.analysis_type == "direct_allowable":
            worst_sls_ratio = max(worst_sls_ratio, (qmax - soil.q_relief_kPa) / max(soil.q_allow_sls, 1e-6))
    sett_sets = qp or sls_use
    P_sett = max((c.P for c in sett_sets), default=0.0)
    q_net = max(0.0, (P_sett + W_k) / (B * L) - soil.gamma * soil.df)
    s_mm = elastic_settlement_mm(soil, q_net, B, L)
    sett_ok = s_mm <= soil.settlement_limit_mm

    # ---------------- ULS ----------------
    checks: List[ComboCheck] = []
    for pf in pf_list:
        is_c2 = pf.name.startswith("DA1-C2")
        note = ""
        if is_c2:
            sets = list(a2)
            if not sets:
                sets = [mk(c.name + " ~A2(x1.15)", "ULS_A2", c.P * 1.15, c.Mx * 1.15, c.My * 1.15, c.Hx * 1.15, c.Hy * 1.15) for c in sls_use]
                sets += [mk(c.name + " ~A2(/1.35)", "ULS_A2", c.P / 1.35, c.Mx / 1.35, c.My / 1.35, c.Hx / 1.35, c.Hy / 1.35) for c in a1]
                note = "A2 approximated (no ULS_A2 sets)"
            sets += seis
        else:
            sets = a1 + seis
        for c in sets:
            gG = pf.gamma_G_unfav if c.ctype in ("ULS_A1", "ULS_A2") else 1.0
            if P_G is not None:
                V_fav_col, sl_note = min(P_G, c.P), ""
            else:
                V_fav_col, sl_note = (0.70 * c.P if c.P > 0 else c.P), "sliding V_fav = 0.7P (no G set)"
            V_fav = V_fav_col + pf.gamma_G_fav * W_k
            V_d = c.P + gG * W_k
            upl = 0.0
            if c.P < 0:
                upl = (UPL_GAMMA_G_DST * (-c.P)) / max(UPL_GAMMA_G_STB * W_k, 1e-6)
            if V_d <= 0.0:
                checks.append(ComboCheck(c.name, c.ctype, pf.name, V_d, math.hypot(c.Hx, c.Hy), 0, 0, 0, 0,
                                         0, 0, 0, 0, 0, 999.0 if (c.Hx or c.Hy) else 0.0, upl, False, False,
                                         "Net uplift: footing lifts off"))
                continue
            ex, ey, Be, Le, q_ed, q_rd, br, H_d, det = _bearing_one(soil, pf, B, L, h, V_d, c.Mx, c.My, c.Hx, c.Hy)
            if soil.analysis_type == "direct_allowable":
                br = max(br, worst_sls_ratio)
            R_sl = sliding_resistance(soil, pf, max(V_fav, 0.0), max(Be, 0) * max(Le, 0))
            sr = H_d / max(R_sl, 1e-6) if H_d > 1e-6 else 0.0
            ecc_ok = ex <= B / 3.0 + 1e-9 and ey <= L / 3.0 + 1e-9
            ok = br <= 1.0 and sr <= 1.0 and upl <= 1.0 and ecc_ok
            dnote = det.get("note", "") if isinstance(det.get("note", ""), str) else ""
            checks.append(ComboCheck(c.name, c.ctype, pf.name, V_d, H_d, ex, ey, Be, Le, q_ed, q_rd,
                                     q_rd * Be * Le, br, R_sl, sr, upl, ecc_ok, ok,
                                     "; ".join(t for t in (note, sl_note, dnote) if t), factors=det))

    if not checks:
        raise ValueError("No ULS load sets available for EC7 verification.")

    def score(k: ComboCheck) -> float:
        return max(k.bearing_ratio, k.sliding_ratio, k.upl_ratio, 0.0 if k.ecc_ok else 2.0)

    gov = max(checks, key=score)
    worst_b = max(checks, key=lambda k: k.bearing_ratio)
    worst_s = max(checks, key=lambda k: k.sliding_ratio)
    worst_u = max(checks, key=lambda k: k.upl_ratio)
    bearing_ok = worst_b.bearing_ratio <= 1.0
    sliding_ok = worst_s.sliding_ratio <= 1.0
    upl_ok = worst_u.upl_ratio <= 1.0
    ecc_ok = all(k.ecc_ok for k in checks) and sls_ecc_ok
    overall = bearing_ok and sliding_ok and upl_ok and ecc_ok and sett_ok
    return GeotechCheckResult(
        approach_combo=worst_b.approach, B_eff=worst_b.B_eff, L_eff=worst_b.L_eff,
        A_eff=worst_b.B_eff * worst_b.L_eff, e_x=worst_b.e_x, e_y=worst_b.e_y,
        q_ed_uniform=worst_b.q_ed, q_max_trapezoid=q_max_g, q_min_trapezoid=q_min_g,
        q_rd=worst_b.q_rd, bearing_ratio=worst_b.bearing_ratio, bearing_ok=bearing_ok,
        sliding_H=worst_s.H_d, sliding_R=worst_s.R_slide, sliding_ratio=worst_s.sliding_ratio,
        sliding_ok=sliding_ok, eccentricity_ok=ecc_ok, settlement_mm=s_mm, settlement_ok=sett_ok,
        overall_ok=overall, details={"W_self_k": W_k, "n_checks": float(len(checks))},
        governing_set=f"{gov.load_set} | {gov.approach}", upl_ratio=worst_u.upl_ratio, upl_ok=upl_ok,
        checks=checks,
    )


def group_load_sets(supports: list, xc: float, yc: float) -> list:
    """
    Sums the load sets of several supports (sets present at every support, matched by name)
    about point (xc, yc): P = sum P_i, Mx = sum(P_i (y_i - yc) + Mx_i), My = sum(P_i (x_i - xc) + My_i).
    """
    if not supports or not all(s.combos for s in supports):
        return []
    cls = type(supports[0].combos[0])
    maps = [{c.name: c for c in s.combos} for s in supports]
    common = set(maps[0])
    for m in maps[1:]:
        common &= set(m)
    out = []
    for c0 in supports[0].combos:
        if c0.name not in common:
            continue
        P = Mx = My = Hx = Hy = 0.0
        for s, m in zip(supports, maps):
            c = m[c0.name]
            P += c.P
            Mx += c.P * (s.y - yc) + c.Mx
            My += c.P * (s.x - xc) + c.My
            Hx += c.Hx
            Hy += c.Hy
        out.append(cls(c0.name, c0.ctype, P, Mx, My, Hx, Hy))
    return out


def rotate_load_sets(sets: list, ux: float, uy: float) -> list:
    """Load sets in a local frame with x-axis (ux, uy): returned My // long axis, Mx // transverse axis."""
    out = []
    for c in sets:
        my_l = c.My * ux + c.Mx * uy
        mx_l = -c.My * uy + c.Mx * ux
        hx_l = c.Hx * ux + c.Hy * uy
        hy_l = -c.Hx * uy + c.Hy * ux
        out.append(type(c)(c.name, c.ctype, c.P, mx_l, my_l, hx_l, hy_l))
    return out
