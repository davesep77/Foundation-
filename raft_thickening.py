"""
raft_thickening.py  (v3)
Local raft thickening (downstand "column head" / drop panel) under heavily loaded columns,
punching checked per EN 1992-1-1 6.4.2(8)-(11) and 6.4.4:
  - column face u0 with the thick depth: v_Ed <= v_Rd,max                       (6.4.5(3))
  - perimeters inside the thickening, distance a from the column face,
    a in [0.5 d_H, min(2 d_H, l_H)], depth d_H, v_Rd = v_Rd,c (2 d_H / a)        (6.4.4(2))
  - perimeters outside the thickening, distance a' from the thickening face,
    a' in [0.5 d, 2 d], slab depth d, v_Rd = v_Rd,c (2 d / a')                  (6.4.2(8))
V_Ed is reduced by the net ULS soil pressure inside each perimeter (foundation, 6.4.4(2)).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Tuple

from ec2_concrete import ConcreteMaterials


def _vrdc(d_m: float, rho: float, mat: ConcreteMaterials) -> float:
    d_mm = d_m * 1000.0
    k = min(2.0, 1.0 + math.sqrt(200.0 / d_mm))
    rho = min(0.02, max(rho, 0.0))
    v_min = 0.035 * k ** 1.5 * math.sqrt(mat.fck)
    return max(0.18 / mat.gamma_c * k * (100.0 * rho * mat.fck) ** (1.0 / 3.0), v_min)


@dataclass
class ThickeningResult:
    label: str
    x: float
    y: float
    cx: float
    cy: float
    V_Ed: float
    q_net: float
    beta: float
    l_H: float                    # projection of the thickening beyond the column face (m)
    plan_x: float                 # thickening plan size (m)
    plan_y: float
    h_slab: float
    h_head: float
    d_slab: float
    d_head: float
    u0_ratio: float
    inner_ratio: float
    inner_a_d: float
    outer_ratio: float
    outer_a_d: float
    ratio_without: float          # utilisation of the plain slab (no thickening)
    concrete_extra_m3: float
    ok: bool
    rows: List[Tuple[str, str, str, str]] = field(default_factory=list)


def _scan(V, q, beta, d, rho, mat, bx, by, a_lo, a_hi, enh_d, steps=16):
    """Worst v_Ed / v_Rd over rounded-rectangle perimeters around a bx x by core, a in [a_lo, a_hi]."""
    worst, worst_a = 0.0, a_lo
    if a_hi < a_lo - 1e-9:
        return 0.0, 0.0
    vrdc = _vrdc(d, rho, mat)
    for i in range(steps + 1):
        a = a_lo + (a_hi - a_lo) * i / steps
        u = 2 * (bx + by) + 2 * math.pi * a
        area = bx * by + 2 * (bx + by) * a + math.pi * a * a
        V_red = max(0.0, V - q * area)
        v_ed = beta * V_red * 1000.0 / (u * 1000.0 * d * 1000.0)
        v_rd = vrdc * 2.0 * enh_d / max(a, 1e-6)
        r = v_ed / v_rd
        if r > worst:
            worst, worst_a = r, a / enh_d
    return worst, worst_a


def check_thickening(label, x, y, cx, cy, V_Ed, q_net, beta, rho, mat: ConcreteMaterials,
                     h_slab: float, h_head: float, l_H: float, cover_m: float = 0.05, bar_m: float = 0.02) -> ThickeningResult:
    d_s = h_slab - cover_m - bar_m
    d_h = h_head - cover_m - bar_m
    nu = 0.6 * (1 - mat.fck / 250.0)
    v_max = 0.4 * nu * mat.fcd
    u0 = 2 * (cx + cy)
    u0_ratio = beta * V_Ed * 1000.0 / (u0 * 1000 * d_h * 1000) / v_max
    # Downstand on the TENSION face (raft soffit, column on top): the EC2 6.4.2(8) "enlarged column head"
    # rule does not apply. A crack at distance a from the column face exits inside the thickening (depth d_H)
    # when a <= l_H, otherwise through the plain slab (depth d). Both families are measured from the column face.
    inner, inner_a = _scan(V_Ed, q_net, beta, d_h, rho * d_s / d_h, mat, cx, cy, 0.5 * d_h, min(2 * d_h, l_H), d_h)
    Bx, By = cx + 2 * l_H, cy + 2 * l_H
    outer, outer_a = _scan(V_Ed, q_net, beta, d_s, rho, mat, cx, cy, max(l_H, 0.5 * d_s), 2 * d_s, d_s)
    plain, _ = _scan(V_Ed, q_net, beta, d_s, rho, mat, cx, cy, 0.5 * d_s, 2 * d_s, d_s)
    plain = max(plain, beta * V_Ed * 1000.0 / (u0 * 1e6 * d_s) / v_max)
    dh = h_head - h_slab
    # downstand with 45-degree sides: volume of a frustum-like block
    vol = dh * (Bx * By + (Bx + 2 * dh) * (By + 2 * dh)) / 2.0
    ok = max(u0_ratio, inner, outer) <= 1.0
    rows = [
        (f"Thickening {label}", f"h<sub>H</sub> = {h_head:.2f} m (slab {h_slab:.2f} m), l<sub>H</sub> = {l_H:.2f} m beyond column face",
         f"{Bx:.2f} × {By:.2f} m", "6.4.2(8)"),
        ("V<sub>Ed</sub>, q<sub>net</sub>, β", f"column {cx*1000:.0f}×{cy*1000:.0f} mm", f"{V_Ed:.0f} kN, {q_net:.0f} kPa, {beta:.2f}", "6.4.3"),
        ("u<sub>0</sub> (column face)", f"βV/(u<sub>0</sub>d<sub>H</sub>) ≤ 0.4νf<sub>cd</sub> = {v_max:.2f} MPa, d<sub>H</sub> = {d_h*1000:.0f} mm", f"{u0_ratio:.2f}", "6.4.5(3)"),
        ("Inside thickening", f"worst at a = {inner_a:.2f} d<sub>H</sub>", f"{inner:.2f}", "6.4.4(2)"),
        ("Beyond thickening", f"cracks exiting the plain slab, worst at a = {outer_a:.2f} d from column face, d = {d_s*1000:.0f} mm", f"{outer:.2f}", "6.4.4(2)"),
        ("Without thickening", "same column on the plain slab", f"{plain:.2f}", "–"),
    ]
    return ThickeningResult(label, x, y, cx, cy, V_Ed, q_net, beta, l_H, Bx, By, h_slab, h_head, d_s, d_h,
                            u0_ratio, inner, inner_a, outer, outer_a, plain, vol, ok, rows)


def size_thickening(label, x, y, cx, cy, V_Ed, q_net, beta, rho, mat, h_slab, h_head,
                    l_min: float = 0.5, l_max: float = 4.0, step: float = 0.1, **kw) -> ThickeningResult:
    """Smallest projection l_H (step 0.1 m) that passes all three punching checks."""
    l = l_min
    res = None
    while l <= l_max + 1e-9:
        res = check_thickening(label, x, y, cx, cy, V_Ed, q_net, beta, rho, mat, h_slab, h_head, round(l, 2), **kw)
        if res.ok:
            return res
        l += step
    return res



# =============================================================================
# Whole-raft workflow: size thickenings where punching fails, merge along grid lines
# =============================================================================
@dataclass
class Thickening:
    """Plan outline of a downstand at its soffit (m) and the columns it serves."""
    name: str
    x0: float
    x1: float
    y0: float
    y1: float
    columns: List[str]
    volume: float = 0.0

    @property
    def W(self):
        return self.x1 - self.x0

    @property
    def L(self):
        return self.y1 - self.y0


@dataclass
class ThickeningDesign:
    h_slab: float
    h_head: float
    checks: List[ThickeningResult]          # one per thickened column (rechecked inside strips)
    zones: dict                             # column label -> "pad" or strip name
    thickenings: List[Thickening]           # strips + remaining pads, for drawings / BBS
    extra_concrete_m3: float
    rho: float

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.checks)


def design_thickenings(raft, supports, mat: ConcreteMaterials, h_head: float, trigger: float = 0.95,
                       merge_gap: float = 2.5) -> ThickeningDesign:
    """
    For every column whose plain-raft punching utilisation exceeds `trigger`: smallest downstand of total
    depth h_head that passes (check_thickening). Downstands on the same x or y grid line with a clear gap
    < merge_gap are merged into one rectangular strip and every column is rechecked inside it.
    """
    h = raft.h_mat
    cover, bar = mat.c_nom_mm / 1000.0, mat.preferred_bar_mm / 1000.0
    q_grid = raft.q_uls_kPa - 1.35 * h * 25.0
    nx, ny = q_grid.shape[1] - 1, q_grid.shape[0] - 1
    d_x = h - cover - 0.5 * bar
    d_y = d_x - bar
    rho = (raft.peak_bot_x.As_prov_mm2 / (1e6 * d_x) * raft.peak_bot_y.As_prov_mm2 / (1e6 * d_y)) ** 0.5
    cols = {s.label: s for s in supports if getattr(s, "kind", "column") == "column"}
    heads: List[ThickeningResult] = []
    for lab, s in cols.items():
        p = raft.punching_results.get(lab)
        if p is None or p.ratio <= trigger:
            continue
        ix = min(nx, max(0, round((s.x - raft.x_min) / (raft.B_x / nx))))
        iy = min(ny, max(0, round((s.y - raft.y_min) / (raft.L_y / ny))))
        q = max(0.0, float(q_grid[iy, ix]))
        heads.append(size_thickening(lab, s.x, s.y, s.cx, s.cy, s.P_uls, q, p.beta, rho, mat, h, h_head,
                                     cover_m=cover, bar_m=bar))
    zones = {r.label: "pad" for r in heads}
    dh = h_head - h
    strips: List[Thickening] = []
    for axis in ("x", "y"):
        lines = {}
        for r in heads:
            if zones[r.label] == "pad":
                lines.setdefault(round(r.x if axis == "x" else r.y, 2), []).append(r)
        for c, rs in lines.items():
            along = (lambda r: r.y) if axis == "x" else (lambda r: r.x)
            size = (lambda r: r.plan_y) if axis == "x" else (lambda r: r.plan_x)
            rs.sort(key=along)
            groups, cur = [], [rs[0]]
            for a, b in zip(rs, rs[1:]):
                if (along(b) - size(b) / 2) - (along(a) + size(a) / 2) < merge_gap:
                    cur.append(b)
                else:
                    groups.append(cur)
                    cur = [b]
            groups.append(cur)
            for g in groups:
                if len(g) < 2:
                    continue
                name = f"S{len(strips) + 1}"
                if axis == "x":
                    W = max(r.plan_x for r in g)
                    a0, a1 = min(r.y - r.plan_y / 2 for r in g), max(r.y + r.plan_y / 2 for r in g)
                    t = Thickening(name, c - W / 2, c + W / 2, a0, a1, [r.label for r in g])
                else:
                    W = max(r.plan_y for r in g)
                    a0, a1 = min(r.x - r.plan_x / 2 for r in g), max(r.x + r.plan_x / 2 for r in g)
                    t = Thickening(name, a0, a1, c - W / 2, c + W / 2, [r.label for r in g])
                strips.append(t)
                for r in g:
                    s = cols[r.label]
                    lH = min(s.x - s.cx / 2 - t.x0, t.x1 - s.x - s.cx / 2, s.y - s.cy / 2 - t.y0, t.y1 - s.y - s.cy / 2)
                    rr = check_thickening(r.label, s.x, s.y, s.cx, s.cy, r.V_Ed, r.q_net, r.beta, rho, mat, h, h_head,
                                          round(lH, 2), cover_m=cover, bar_m=bar)
                    rr.plan_x, rr.plan_y, rr.concrete_extra_m3 = t.W, t.L, 0.0
                    rr.rows[0] = (f"Strip {name} at {r.label}", f"h<sub>H</sub> = {h_head:.2f} m, smallest projection "
                                  f"beyond column face l<sub>H</sub> = {lH:.2f} m", f"strip {t.W:.2f} × {t.L:.2f} m", "6.4")
                    heads[heads.index(r)] = rr
                    zones[r.label] = name
    pads = [Thickening(r.label, r.x - r.plan_x / 2, r.x + r.plan_x / 2, r.y - r.plan_y / 2, r.y + r.plan_y / 2, [r.label])
            for r in heads if zones[r.label] == "pad"]
    thick = strips + pads
    for t in thick:
        t.volume = dh * (t.W * t.L + (t.W + 2 * dh) * (t.L + 2 * dh)) / 2.0
    return ThickeningDesign(h, h_head, heads, zones, thick, sum(t.volume for t in thick), rho)


def thickening_report_section(td: ThickeningDesign):
    """(title, html, summary_rows) for html_report.build_html_report(extra_sections=...)."""
    from html_report import _calc, _table, _ubar, _badge
    heads = td.checks
    strips = [t for t in td.thickenings if t.name not in td.zones]
    st_html = ""
    if strips:
        st_html = "<h3>Merged strips</h3>" + _table(
            ["Strip", "Columns", "x range (m)", "y range (m)", "Width × length (m)", "Extra concrete (m³)"],
            [[t.name, ", ".join(t.columns), f"{t.x0:.2f} – {t.x1:.2f}", f"{t.y0:.2f} – {t.y1:.2f}",
              f"{t.W:.2f} × {t.L:.2f}", f"{t.volume:.1f}"] for t in strips], "compact")
    vol = {t.name: t.volume for t in td.thickenings}
    tab = st_html + "<h3>Punching at each thickened column</h3>" + _table(
        ["Column", "Position (m)", "V_Ed (kN)", "Thickening plan (m)", "l_H (m)", "u0", "Inside", "Beyond", "Plain slab",
         "Extra concrete (m³)", "Result"],
        [[r.label, f"({r.x:.2f}, {r.y:.2f})", f"{r.V_Ed:.0f}", f"{r.plan_x:.2f} × {r.plan_y:.2f}", f"{r.l_H:.2f}",
          _ubar(r.u0_ratio), _ubar(r.inner_ratio), _ubar(r.outer_ratio), _ubar(r.ratio_without),
          f"{vol.get(r.label, 0.0):.1f}" if td.zones[r.label] == "pad" else f"in {td.zones[r.label]}", _badge(r.ok)]
         for r in heads], "compact") + f"<p><b>Total extra concrete: {td.extra_concrete_m3:.1f} m³</b></p>"
    detail = "".join(f"<details><summary>{r.label}: punching calculation</summary>{_calc(r.rows)}</details>" for r in heads)
    note = (f"<p>Downstand thickenings {td.h_head:.2f} m total depth ({(td.h_head - td.h_slab) * 1000:.0f} mm below the "
            f"{td.h_slab:.2f} m raft soffit, 45° sides, cast with the raft). The downstand is on the tension face, so the "
            "EC2 6.4.2(8) column-head rule is not used: a punching crack at distance a from the column face is checked "
            "with the thick depth when it exits inside the thickening (a ≤ l<sub>H</sub>) and with the slab depth "
            "otherwise. Thickening bottom bars are cranked up the 45° sides and lapped with the raft bottom mesh.</p>")
    worst = max(heads, key=lambda r: max(r.u0_ratio, r.inner_ratio, r.outer_ratio))
    return ("Local raft thickenings under heavy columns (EN 1992-1-1 6.4)", note + tab + detail,
            [[f"Thickening punching (gov. {worst.label})", "EN 1992-1-1 6.4.4(2), 6.4.5(3)",
              max(worst.u0_ratio, worst.inner_ratio, worst.outer_ratio), td.ok]])
