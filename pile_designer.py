"""
pile_designer.py  (v3)
EN 1997-1 Section 7 pile foundations + EN 1992-1-1 pile caps, driven by ETABS load sets.

Geotechnical (GEO):
  - Layered ground model: cohesive layers (alpha-method), granular layers (beta-method, Nq base)
  - Route 2 "model pile" from n ground profiles with correlation factors xi3/xi4 (Table A.10)
    or user-supplied profile results (Rb, Rs per borehole / CPT), optional stiff-structure /1.1
  - Partial resistance factors R1-R4 for driven / bored / CFA piles (Tables A.6-A.8)
  - DA1-C1 (A1+M1+R1), DA1-C2 (A2+M1+R4), DA2 (A1+M1+R2), DA3 (A1+M2+R3)
  - Compression (7.6.2) and tension (7.6.3, shaft only, gamma_s;t)
Group / cap:
  - Standard pile layouts (1-16 piles, spacing 3D), rigid-cap pile reactions under P, Mx, My
  - Pile count chosen per column so EVERY ULS load set passes compression and tension
  - Structural pile check (EN 1992-1-1 2.3.4.2 reduced diameter, 2.4.2.5 k_f = 1.1)
  - Cap flexure (bending theory at column face), column punching, one-way shear
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np

from ec2_concrete import ConcreteMaterials, FlexureResult, design_flexure_ec2, check_one_way_shear_ec2, \
    check_punching_shear_base_ec2, OneWayShearResult, PunchingShearResult

# -----------------------------------------------------------------------------
# EN 1997-1 Annex A tables
# -----------------------------------------------------------------------------
# gamma_b, gamma_s, gamma_t, gamma_s_t  for R1, R2, R3, R4
PILE_RESISTANCE_FACTORS: Dict[str, Dict[str, Tuple[float, float, float, float]]] = {
    "driven": {"R1": (1.00, 1.00, 1.00, 1.25), "R2": (1.10, 1.10, 1.10, 1.15),
               "R3": (1.00, 1.00, 1.00, 1.10), "R4": (1.30, 1.30, 1.30, 1.60)},
    "bored":  {"R1": (1.25, 1.00, 1.15, 1.25), "R2": (1.10, 1.10, 1.10, 1.15),
               "R3": (1.00, 1.00, 1.00, 1.10), "R4": (1.60, 1.30, 1.50, 1.60)},
    "CFA":    {"R1": (1.10, 1.00, 1.10, 1.25), "R2": (1.10, 1.10, 1.10, 1.15),
               "R3": (1.00, 1.00, 1.00, 1.10), "R4": (1.45, 1.30, 1.40, 1.60)},
}
# Table A.10 (ground test profiles)
_XI3 = {1: 1.40, 2: 1.35, 3: 1.33, 4: 1.31, 5: 1.29, 7: 1.27, 10: 1.25}
_XI4 = {1: 1.40, 2: 1.27, 3: 1.23, 4: 1.20, 5: 1.15, 7: 1.12, 10: 1.08}
# Table A.9 (static load tests)
_XI1 = {1: 1.40, 2: 1.30, 3: 1.20, 4: 1.10, 5: 1.00}
_XI2 = {1: 1.40, 2: 1.20, 3: 1.05, 4: 1.00, 5: 1.00}

# (name, actions set, gamma_phi, gamma_cu, resistance set)
PILE_APPROACHES = {
    "DA1": [("DA1-C1 (A1+M1+R1)", "A1", 1.00, 1.00, "R1"), ("DA1-C2 (A2+M1+R4)", "A2", 1.00, 1.00, "R4")],
    "DA2": [("DA2 (A1+M1+R2)", "A1", 1.00, 1.00, "R2")],
    "DA3": [("DA3 (A1+M2+R3)", "A1", 1.25, 1.40, "R3")],
}


def _interp_table(tab: Dict[int, float], n: int) -> float:
    keys = sorted(tab)
    if n <= keys[0]:
        return tab[keys[0]]
    if n >= keys[-1]:
        return tab[keys[-1]]
    for a, b in zip(keys[:-1], keys[1:]):
        if a <= n <= b:
            return tab[a] + (tab[b] - tab[a]) * (n - a) / (b - a)
    return tab[keys[-1]]


def xi_factors(n_profiles: int, stiff_structure: bool = False, load_tests: bool = False) -> Tuple[float, float]:
    """(xi_mean, xi_min). Stiff structure: divide by 1.1 but not below 1.0 (7.6.2.2(9) / 7.6.2.3(7))."""
    if load_tests:
        a, b = _interp_table(_XI1, n_profiles), _interp_table(_XI2, n_profiles)
    else:
        a, b = _interp_table(_XI3, n_profiles), _interp_table(_XI4, n_profiles)
    if stiff_structure:
        a, b = max(1.0, a / 1.1), max(1.0, b / 1.1)
    return a, b


# -----------------------------------------------------------------------------
# Ground model
# -----------------------------------------------------------------------------
@dataclass
class SoilLayer:
    name: str
    thickness: float               # m
    kind: str = "clay"             # "clay" (undrained alpha) or "sand" (drained beta)
    gamma: float = 19.0            # bulk unit weight (kN/m3)
    gamma_sat: float = 20.0        # saturated unit weight below GWT
    cu_k: float = 60.0             # kPa (clay)
    alpha: float = 0.50            # adhesion factor (clay)
    phi_k: float = 32.0            # deg (sand)
    Ks: float = 0.8                # earth pressure coefficient on shaft (sand)
    delta_ratio: float = 1.0       # delta / phi (1.0 cast in situ, 0.67-0.8 precast/steel)
    qs_lim: float = 120.0          # shaft friction cap (kPa)
    qb_lim: float = 10000.0        # base resistance cap (kPa)
    Nq: float = 0.0                # base factor; 0 -> Berezantsev-type default


# Base bearing factor Nq vs phi (Berezantsev, L/D ~ 20, typical Tomlinson chart values)
_NQ_TABLE = [(25, 9.0), (28, 15.0), (30, 22.0), (32, 32.0), (34, 45.0), (36, 65.0), (38, 95.0), (40, 140.0)]


def nq_default(phi_deg: float, pile_type: str) -> float:
    phi = phi_deg - (3.0 if pile_type in ("bored", "CFA") else 0.0)   # loosening for replacement piles
    xs = [p for p, _ in _NQ_TABLE]
    ys = [n for _, n in _NQ_TABLE]
    return float(np.interp(phi, xs, ys))


@dataclass
class PileSpec:
    pile_type: str = "bored"       # "bored" | "driven" | "CFA"
    D: float = 0.60                # diameter (m)
    L: float = 15.0                # length below cap underside (m)
    cap_depth: float = 1.5         # depth of cap underside / pile head below ground (m)
    zw: float = 2.0                # groundwater depth below ground (m)
    n_profiles: int = 1            # number of investigated ground profiles (xi3/xi4)
    stiff_structure: bool = False  # 7.6.2.3(7) xi / 1.1
    fck: float = 30.0              # pile concrete
    rho_long: float = 0.005        # longitudinal steel ratio (0.5% min EN 1536)
    fyk: float = 500.0
    spacing_factor: float = 3.0    # centre spacing / D
    edge_factor: float = 1.0       # pile centre to cap edge / D (>= D/2 + 150 mm)
    # Optional user results per profile [(Rb_cal, Rs_cal), ...] in kN; overrides the ground model
    profile_results: List[Tuple[float, float]] = field(default_factory=list)


@dataclass
class PileCapacity:
    Rb_cal: float
    Rs_cal: float
    Rc_cal: float
    Rb_k: float
    Rs_k: float
    Rc_k: float
    Rst_k: float                   # tension (shaft) characteristic
    xi_mean: float
    xi_min: float
    governs: str
    z: np.ndarray = field(default_factory=lambda: np.zeros(0))
    Rs_z: np.ndarray = field(default_factory=lambda: np.zeros(0))
    layer_rows: List[dict] = field(default_factory=list)


def _sigma_v_eff(z: float, layers: List[SoilLayer], zw: float) -> float:
    """Effective vertical stress at depth z below ground surface."""
    s, top = 0.0, 0.0
    for ly in layers:
        bot = top + ly.thickness
        if z <= top:
            break
        seg_top, seg_bot = top, min(z, bot)
        dry = max(0.0, min(seg_bot, zw) - seg_top)
        wet = max(0.0, seg_bot - max(seg_top, zw))
        s += ly.gamma * dry + (ly.gamma_sat - 9.81) * wet
        top = bot
    if z > top and layers:          # below the last layer: extend it
        ly = layers[-1]
        dry = max(0.0, min(z, zw) - top)
        wet = max(0.0, z - max(top, zw))
        s += ly.gamma * dry + (ly.gamma_sat - 9.81) * wet
    return s


def pile_capacity(layers: List[SoilLayer], p: PileSpec, gamma_phi: float = 1.0, gamma_cu: float = 1.0,
                  dz: float = 0.25) -> PileCapacity:
    """Single-pile resistance by the alpha / beta method (or from user profile results) with xi factors."""
    xi_m, xi_n = xi_factors(max(1, p.n_profiles), p.stiff_structure)
    Ab = math.pi * p.D ** 2 / 4.0
    per = math.pi * p.D

    if p.profile_results:
        rb = np.array([r[0] for r in p.profile_results], dtype=float)
        rs = np.array([r[1] for r in p.profile_results], dtype=float)
        rc = rb + rs
        n = len(rc)
        xi_m, xi_n = xi_factors(n, p.stiff_structure)
        k_mean, k_min = rc.mean() / xi_m, rc.min() / xi_n
        if k_mean <= k_min:
            Rb_k, Rs_k, gov = rb.mean() / xi_m, rs.mean() / xi_m, f"mean / xi3 ({xi_m:.2f})"
        else:
            i = int(np.argmin(rc))
            Rb_k, Rs_k, gov = rb[i] / xi_n, rs[i] / xi_n, f"min / xi4 ({xi_n:.2f})"
        return PileCapacity(float(rb.mean()), float(rs.mean()), float(rc.mean()), float(Rb_k), float(Rs_k),
                            float(Rb_k + Rs_k), float(Rs_k), xi_m, xi_n, gov)

    z_top, z_bot = p.cap_depth, p.cap_depth + p.L
    zs = np.arange(z_top, z_bot + 1e-9, dz)
    Rs_cum = [0.0]
    rows: Dict[str, dict] = {}
    for za, zb in zip(zs[:-1], zs[1:]):
        zm = 0.5 * (za + zb)
        ly = _layer_at(layers, zm)
        if ly.kind == "clay":
            qs = ly.alpha * ly.cu_k / gamma_cu
        else:
            tan_phi_d = math.tan(math.radians(ly.phi_k)) / gamma_phi
            delta = math.atan(tan_phi_d) * ly.delta_ratio
            qs = ly.Ks * _sigma_v_eff(zm, layers, p.zw) * math.tan(delta)
        qs = min(qs, ly.qs_lim)
        dR = qs * per * (zb - za)
        Rs_cum.append(Rs_cum[-1] + dR)
        r = rows.setdefault(ly.name, {"Layer": ly.name, "Type": ly.kind, "From (m)": za, "To (m)": zb, "Rs (kN)": 0.0})
        r["To (m)"] = zb
        r["Rs (kN)"] += dR
    Rs = Rs_cum[-1]
    lb = _layer_at(layers, z_bot)
    if lb.kind == "clay":
        qb = 9.0 * lb.cu_k / gamma_cu
    else:
        phi_d = math.degrees(math.atan(math.tan(math.radians(lb.phi_k)) / gamma_phi))
        Nq = lb.Nq if lb.Nq > 0 else nq_default(phi_d, p.pile_type)
        qb = Nq * _sigma_v_eff(z_bot, layers, p.zw)
    qb = min(qb, lb.qb_lim)
    Rb = qb * Ab
    # one calculated profile: mean = min -> xi3 governs (xi3 >= xi4)
    Rb_k, Rs_k = Rb / xi_m, Rs / xi_m
    layer_rows = list(rows.values()) + [{"Layer": f"Base in {lb.name}", "Type": lb.kind, "From (m)": z_bot,
                                         "To (m)": z_bot, "Rs (kN)": 0.0, "qb (kPa)": qb, "Rb (kN)": Rb}]
    for r in layer_rows:
        r["Rs (kN)"] = round(r["Rs (kN)"], 1)
    return PileCapacity(Rb, Rs, Rb + Rs, Rb_k, Rs_k, Rb_k + Rs_k, Rs_k, xi_m, xi_n,
                        f"single calculated profile, n={p.n_profiles}: xi3 = {xi_m:.2f}",
                        z=zs, Rs_z=np.array(Rs_cum), layer_rows=layer_rows)


def _layer_at(layers: List[SoilLayer], z: float) -> SoilLayer:
    top = 0.0
    for ly in layers:
        if z <= top + ly.thickness + 1e-9:
            return ly
        top += ly.thickness
    return layers[-1]


def design_resistances(cap: PileCapacity, pile_type: str, rset: str, from_load_tests: bool = False) -> Tuple[float, float]:
    """(Rc_d, Rt_d) for resistance set R1..R4."""
    gb, gs, gt, gst = PILE_RESISTANCE_FACTORS[pile_type][rset]
    Rc_d = cap.Rc_k / gt if from_load_tests else cap.Rb_k / gb + cap.Rs_k / gs
    Rt_d = cap.Rst_k / gst
    return Rc_d, Rt_d


def pile_structural_capacity(p: PileSpec, gamma_c: float = 1.5, alpha_cc: float = 0.85) -> Tuple[float, float]:
    """(N_Rd compression, N_Rd tension) in kN. EN 1992-1-1 2.3.4.2 reduced diameter; 2.4.2.5 k_f=1.1 for bored/CFA."""
    d_mm = p.D * 1000.0
    if d_mm < 400:
        d_red = d_mm - 20.0
    elif d_mm <= 1000:
        d_red = 0.95 * d_mm
    else:
        d_red = d_mm - 50.0
    kf = 1.1 if p.pile_type in ("bored", "CFA") else 1.0
    Ac = math.pi * d_red ** 2 / 4.0
    As = p.rho_long * math.pi * d_mm ** 2 / 4.0
    fcd = alpha_cc * p.fck / (gamma_c * kf)
    fyd = p.fyk / 1.15
    N_c = (fcd * (Ac - As) + fyd * As) / 1000.0
    N_t = fyd * As / 1000.0
    return N_c, N_t


# -----------------------------------------------------------------------------
# Pile group layouts and cap design
# -----------------------------------------------------------------------------
def pile_layout(n: int, s: float) -> List[Tuple[float, float]]:
    """Standard pile positions (relative to the column centre) for n piles at spacing s."""
    if n == 1:
        return [(0.0, 0.0)]
    if n == 2:
        return [(-s / 2, 0.0), (s / 2, 0.0)]
    if n == 3:
        r = s / math.sqrt(3.0)
        return [(r * math.cos(math.radians(a)), r * math.sin(math.radians(a))) for a in (90, 210, 330)]
    if n == 4:
        return [(sx * s / 2, sy * s / 2) for sy in (-1, 1) for sx in (-1, 1)]
    if n == 5:
        h = s / math.sqrt(2.0)
        return [(-h, -h), (h, -h), (0.0, 0.0), (-h, h), (h, h)]
    if n == 6:
        return [(sx * s, sy * s / 2) for sy in (-1, 1) for sx in (-1, 0, 1)]
    if n == 8:
        return [(sx * s, sy * s) for sy in (-1, 0, 1) for sx in (-1, 0, 1) if not (sx == 0 and sy == 0)]
    if n == 9:
        return [(sx * s, sy * s) for sy in (-1, 0, 1) for sx in (-1, 0, 1)]
    if n == 12:
        return [(sx * s / 2, sy * s) for sy in (-1, 0, 1) for sx in (-3, -1, 1, 3)]
    if n == 16:
        return [(sx * s / 2, sy * s / 2) for sy in (-3, -1, 1, 3) for sx in (-3, -1, 1, 3)]
    raise ValueError(f"No standard layout for {n} piles")


PILE_COUNTS = [1, 2, 3, 4, 5, 6, 8, 9, 12, 16]


def pile_reactions(V: float, Mx: float, My: float, pos: List[Tuple[float, float]]) -> np.ndarray:
    """Rigid cap: N_i = V/n + My x_i / sum x^2 + Mx y_i / sum y^2 (foundation convention)."""
    xs = np.array([p[0] for p in pos])
    ys = np.array([p[1] for p in pos])
    n = len(pos)
    sx2 = float(np.sum(xs ** 2))
    sy2 = float(np.sum(ys ** 2))
    N = np.full(n, V / n)
    if sx2 > 1e-9:
        N = N + My * xs / sx2
    if sy2 > 1e-9:
        N = N + Mx * ys / sy2
    return N


@dataclass
class PileSetCheck:
    load_set: str
    set_type: str
    approach: str
    V_d: float
    N_max: float
    N_min: float
    Rc_d: float
    Rt_d: float
    util_c: float
    util_t: float
    H_per_pile: float
    ok: bool


@dataclass
class PileCapDesign:
    support: object
    spec: PileSpec
    capacity: PileCapacity
    n_piles: int
    layout: List[Tuple[float, float]]
    cap_Bx: float
    cap_Ly: float
    cap_h: float
    checks: List[PileSetCheck]
    util_geo: float
    governing: str
    N_Ed_max: float
    N_Rd_struct: float
    util_struct: float
    N_t_max: float
    N_Rd_tension: float
    flex_x: FlexureResult
    flex_y: FlexureResult
    shear: OneWayShearResult
    punching: PunchingShearResult
    concrete_cap_m3: float
    concrete_piles_m3: float
    steel_kg: float
    status: str
    notes: List[str] = field(default_factory=list)


def _pile_load_sets(sup) -> Dict[str, list]:
    a1 = sup.sets("ULS_A1")
    a2 = sup.sets("ULS_A2")
    seis = sup.sets("ULS_SEIS")
    sls = sup.sets("SLS")
    if not a1 and not sup.combos:
        from etabs_extractor import ComboLoad
        a1 = [ComboLoad(sup.uls_combo, "ULS_A1", sup.P_uls, sup.Mx_uls, sup.My_uls, sup.Hx_uls, sup.Hy_uls)]
        sls = [ComboLoad(sup.sls_combo, "SLS", sup.P_sls, sup.Mx_sls, sup.My_sls, sup.Hx_sls, sup.Hy_sls)]
    approx = False
    if not a2:
        mk = type(a1[0]) if a1 else None
        a2 = [mk(c.name + " ~A2(x1.15)", "ULS_A2", 1.15 * c.P, 1.15 * c.Mx, 1.15 * c.My, 1.15 * c.Hx, 1.15 * c.Hy) for c in sls]
        a2 += [mk(c.name + " ~A2(/1.35)", "ULS_A2", c.P / 1.35, c.Mx / 1.35, c.My / 1.35, c.Hx / 1.35, c.Hy / 1.35) for c in a1]
        approx = True
    return {"A1": a1 + seis, "A2": a2 + seis, "approx_A2": approx}


def design_pile_cap(
    sup,
    layers: List[SoilLayer],
    spec: PileSpec,
    mat: ConcreteMaterials,
    design_approach: str = "DA1",
    min_cap_h: float = 0.60,
    max_piles: int = 16,
) -> PileCapDesign:
    """Chooses the smallest standard pile group under one ETABS column that passes EN 1997-1 Section 7
    for every ULS load set, then sizes the cap (EN 1992-1-1)."""
    approaches = PILE_APPROACHES.get(design_approach, PILE_APPROACHES["DA1"])
    sets = _pile_load_sets(sup)
    s = spec.spacing_factor * spec.D
    edge = max(spec.edge_factor * spec.D, spec.D / 2 + 0.15)
    caps = {}
    for name, aset, gphi, gcu, rset in approaches:
        cap = pile_capacity(layers, spec, gphi, gcu)
        caps[name] = (cap, design_resistances(cap, spec.pile_type, rset))
    cap_m1 = pile_capacity(layers, spec)
    N_Rd_c, N_Rd_t = pile_structural_capacity(spec, mat.gamma_c, mat.alpha_cc)
    notes: List[str] = []
    if sets["approx_A2"]:
        notes.append("DA1-C2 load sets approximated (no ULS_A2 combinations supplied).")

    chosen = None
    for n in [k for k in PILE_COUNTS if k <= max_piles]:
        pos = pile_layout(n, s)
        xs = [p[0] for p in pos]
        ys = [p[1] for p in pos]
        Bx = max(max(xs) - min(xs) + 2 * edge, sup.cx + 0.3)
        Ly = max(max(ys) - min(ys) + 2 * edge, sup.cy + 0.3)
        h = max(min_cap_h, round(math.ceil((spec.D + 0.3) / 0.05) * 0.05, 2) if n > 1 else min_cap_h)
        W_cap = Bx * Ly * (h * 25.0 + max(0.0, spec.cap_depth - h) * 19.0)
        checks: List[PileSetCheck] = []
        for name, aset, gphi, gcu, rset in approaches:
            _, (Rc_d, Rt_d) = caps[name]
            gG = 1.35 if aset == "A1" else 1.0
            for c in sets[aset]:
                gw = gG if c.ctype in ("ULS_A1", "ULS_A2") else 1.0
                V = c.P + gw * W_cap
                N = pile_reactions(V, c.Mx + abs(c.Hy) * h * np.sign(c.Mx or 1), c.My + abs(c.Hx) * h * np.sign(c.My or 1), pos)
                # tension with favourable self weight (gamma_G,fav = 1.0)
                N_t = pile_reactions(c.P + 1.0 * W_cap, c.Mx, c.My, pos)
                nmax, nmin = float(N.max()), float(min(N.min(), N_t.min()))
                uc = nmax / max(Rc_d, 1e-6)
                ut = (-nmin / max(Rt_d, 1e-6)) if nmin < 0 else 0.0
                checks.append(PileSetCheck(c.name, c.ctype, name, V, nmax, nmin, Rc_d, Rt_d, uc, ut,
                                           math.hypot(c.Hx, c.Hy) / n, uc <= 1.0 and ut <= 1.0))
        N_Ed_max = max(k.N_max for k in checks if k.approach.startswith(("DA1-C1", "DA2", "DA3")))
        N_t_max = max(0.0, -min(k.N_min for k in checks))
        util_geo = max(max(k.util_c, k.util_t) for k in checks)
        util_str = max(N_Ed_max / N_Rd_c, N_t_max / max(N_Rd_t, 1e-6) if N_t_max > 0 else 0.0)
        chosen = (n, pos, Bx, Ly, h, checks, util_geo, util_str, N_Ed_max, N_t_max)
        if util_geo <= 1.0 and util_str <= 1.0:
            break

    n, pos, Bx, Ly, h, checks, util_geo, util_str, N_Ed_max, N_t_max = chosen
    gov = max(checks, key=lambda k: max(k.util_c, k.util_t))

    # ---------------- Cap structural design (A1 / STR, envelope of ULS sets) -------------
    cover = mat.c_nom_mm / 1000.0
    bar = mat.preferred_bar_mm / 1000.0
    a1_sets = sets["A1"]
    best = None
    h_cap = h
    while h_cap <= 3.0 + 1e-9:
        d_x = h_cap - max(cover, 0.075) - 0.5 * bar   # piles embedded 75 mm min
        d_y = d_x - bar
        d_avg = 0.5 * (d_x + d_y)
        Mx_face = My_face = V_face_x = V_face_y = 0.0
        V_col = 0.0
        for c in a1_sets:
            N = pile_reactions(c.P, c.Mx, c.My, pos)       # cap self-weight balanced by its own soil/pile share
            V_col = max(V_col, c.P)
            for sgn in (1, -1):
                mx_ = sum(Ni * (sgn * xi - sup.cx / 2) for Ni, (xi, yi) in zip(N, pos) if sgn * xi > sup.cx / 2)
                my_ = sum(Ni * (sgn * yi - sup.cy / 2) for Ni, (xi, yi) in zip(N, pos) if sgn * yi > sup.cy / 2)
                vx_ = sum(Ni for Ni, (xi, yi) in zip(N, pos) if sgn * xi > sup.cx / 2 + d_x)
                vy_ = sum(Ni for Ni, (xi, yi) in zip(N, pos) if sgn * yi > sup.cy / 2 + d_y)
                Mx_face, My_face = max(Mx_face, mx_), max(My_face, my_)
                V_face_x, V_face_y = max(V_face_x, vx_), max(V_face_y, vy_)
        fx = design_flexure_ec2(Mx_face, Ly, h_cap, d_x, mat)   # bars along X resist bending about Y
        fy = design_flexure_ec2(My_face, Bx, h_cap, d_y, mat)
        sh = _cap_shear_av(a1_sets, pos, sup, spec.D, Bx, Ly, d_x, d_y, fx, fy, mat)
        # Column punching (EC2 6.4): face check u0 + basic perimeter 2d carrying only piles outside it
        V_out = 0.0
        for c in a1_sets:
            N = pile_reactions(c.P, c.Mx, c.My, pos)
            V_out = max(V_out, sum(Ni for Ni, (xi, yi) in zip(N, pos)
                                   if abs(xi) > sup.cx / 2 + 2 * d_avg or abs(yi) > sup.cy / 2 + 2 * d_avg))
        pun = check_punching_shear_base_ec2(
            V_ed_kN=V_col, Mx_ed_kNm=max((abs(c.Mx) for c in a1_sets), default=0.0),
            My_ed_kNm=max((abs(c.My) for c in a1_sets), default=0.0),
            cx_m=sup.cx, cy_m=sup.cy, d_m=d_avg, q_net_uls_kPa=0.0,
            rho_lx=fx.As_prov_mm2 / (Ly * 1e6 * d_x), rho_ly=fy.As_prov_mm2 / (Bx * 1e6 * d_y), mat=mat,
        )
        # u1 part only matters for piles outside 2d; scale the u1 utilisation by V_out / V_col
        if V_col > 0:
            scale = V_out / V_col
            u1_ratio = (pun.v_ed_crit_MPa * scale) / max(pun.v_rd_crit_MPa, 1e-6)
            u0_ratio = pun.v_ed_u0_MPa / max(pun.v_rd_max_MPa, 1e-6)
            pun.v_ed_crit_MPa *= scale
            pun.V_ed_red_kN *= scale
            pun.ratio = max(u0_ratio, u1_ratio)
            pun.punching_ok = pun.ratio <= 1.0
        ok = (not fx.compression_steel_needed and not fy.compression_steel_needed
              and sh.shear_ok_without_links and pun.punching_ok)
        best = (h_cap, fx, fy, sh, pun, ok)
        if ok:
            break
        h_cap = round(h_cap + 0.05, 3)
    h_cap, fx, fy, sh, pun, cap_ok = best
    if n == 1:
        notes.append("Single pile: cap acts as a pile head block; provide tie beams in two directions.")
    if any(k.H_per_pile > 0.05 * k.Rc_d for k in checks):
        notes.append("Horizontal load per pile > 5% of Rc;d: verify lateral capacity (Cl. 7.7, Broms / p-y).")

    vol_cap = Bx * Ly * h_cap
    vol_piles = n * math.pi * spec.D ** 2 / 4 * spec.L
    wt_cap = ((fx.n_bars * (Bx + 2 * (h_cap - 0.15)) * fx.bar_dia_mm ** 2 +
               fy.n_bars * (Ly + 2 * (h_cap - 0.15)) * fy.bar_dia_mm ** 2) / 162.0) * 1.2  # + top mesh / laces
    wt_piles = n * spec.rho_long * math.pi * spec.D ** 2 / 4 * spec.L * 7850.0 * 1.1
    status = "PASS" if (util_geo <= 1.0 and util_str <= 1.0 and cap_ok) else "CHECK"
    return PileCapDesign(
        support=sup, spec=spec, capacity=cap_m1, n_piles=n, layout=pos,
        cap_Bx=round(Bx, 3), cap_Ly=round(Ly, 3), cap_h=round(h_cap, 3), checks=checks,
        util_geo=util_geo, governing=f"{gov.load_set} | {gov.approach}",
        N_Ed_max=N_Ed_max, N_Rd_struct=N_Rd_c, util_struct=util_str, N_t_max=N_t_max, N_Rd_tension=N_Rd_t,
        flex_x=fx, flex_y=fy, shear=sh, punching=pun,
        concrete_cap_m3=round(vol_cap, 2), concrete_piles_m3=round(vol_piles, 2),
        steel_kg=round(wt_cap + wt_piles, 1), status=status, notes=notes,
    )


def _cap_shear_av(a1_sets, pos, sup, D, Bx, Ly, d_x, d_y, fx, fy, mat) -> OneWayShearResult:
    """
    Pile-cap shear at the column face, EN 1992-1-1 6.2.2(6): each pile load is reduced by
    beta = av / 2d (0.5d <= av <= 2d), av = clear distance column face -> pile face + 0.2 D.
    V_Ed,red <= V_Rd,c over the full cap width, and V_Ed <= 0.5 b d nu fcd (Eq. 6.5).
    """
    worst = None
    nu = 0.6 * (1.0 - mat.fck / 250.0)
    for axis in ("x", "y"):
        d = d_x if axis == "x" else d_y
        b = Ly if axis == "x" else Bx
        c_half = (sup.cx if axis == "x" else sup.cy) / 2
        As = fx.As_prov_mm2 if axis == "x" else fy.As_prov_mm2
        base = check_one_way_shear_ec2(1.0, b, d, As, mat, design_links_if_needed=False)
        for c in a1_sets:
            N = pile_reactions(c.P, c.Mx, c.My, pos)
            for sgn in (1, -1):
                V_full = V_red = 0.0
                for Ni, (xi, yi) in zip(N, pos):
                    r = sgn * (xi if axis == "x" else yi)
                    if r - D / 2 <= c_half - 1e-6 or Ni <= 0:
                        continue           # pile under the column: no shear across the face
                    av = max(0.0, r - D / 2 - c_half) + 0.2 * D
                    beta = min(1.0, max(0.25, av / (2 * d)))
                    V_full += Ni
                    V_red += beta * Ni
                v_max_kN = 0.5 * b * d * 1e6 * nu * mat.fcd / 1000.0
                ratio = max(V_red / max(base.V_rdc_kN, 1e-6), V_full / max(v_max_kN, 1e-6))
                if worst is None or ratio > worst.ratio:
                    worst = OneWayShearResult(
                        V_ed_kN=V_red, V_rdc_kN=base.V_rdc_kN, v_ed_MPa=V_red * 1000 / (b * 1e6 * d),
                        v_rdc_MPa=base.v_rdc_MPa, ratio=ratio, shear_ok_without_links=ratio <= 1.0,
                        Asw_s_req_mm2_per_m=0.0,
                        link_layout_str=f"av-enhanced face shear ({axis}), V_Ed,red={V_red:.0f} kN (EC2 6.2.2(6))",
                    )
    return worst


def default_ground_model() -> List[SoilLayer]:
    """Example profile: soft clay over stiff clay over dense sand."""
    return [
        SoilLayer("Made ground / soft clay", 3.0, "clay", 18.0, 18.5, cu_k=30.0, alpha=0.5, qs_lim=60.0),
        SoilLayer("Stiff clay", 8.0, "clay", 19.5, 20.0, cu_k=90.0, alpha=0.5, qs_lim=110.0),
        SoilLayer("Dense sand", 15.0, "sand", 19.0, 20.5, phi_k=34.0, Ks=0.8, delta_ratio=1.0, qs_lim=120.0, qb_lim=8000.0),
    ]
