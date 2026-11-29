"""
raft_detailer.py  (v3)
Raft drawings + bar bending schedule including local downstand thickenings (strips and pads).

DXF (metres, model space):
  - Foundation plan: raft outline, columns (labelled), wall base points, thickening strips/pads
    (inner soffit outline + 45-degree side outline), set-out dimensions, thickening schedule
  - Section A-A through a chosen y-line: raft, downstands, blinding, top/bottom meshes,
    cranked thickening bars, column stubs
  - Detail 1 (x4): thickening edge — 45-degree side, crank, lap into raft bottom mesh, cover
BBS: raft meshes (bbs_generator.generate_bbs_mat) + cranked thickening bottom bars, BS 8666 style.
Thickening bars: same diameter/spacing as the raft peak bottom steel, placed at the thickening soffit,
bent up the 45-degree sides and lapped (45 phi) with the raft bottom mesh.
"""

from __future__ import annotations

import math
from typing import List, Optional

from bbs_generator import BBSRow, _make_row, _lap_length_mm, _round25, generate_bbs_mat
from dxf_detailer import _DXFCanvas, LAYERS
from raft_thickening import Thickening

LAYERS.setdefault("THICKENING", 30)   # orange
LAYERS.setdefault("WALLS", 1)


# --------------------------------------------------------------------------- BBS
def generate_bbs_thickenings(thick: List[Thickening], raft, mat, h_head: float) -> List[BBSRow]:
    rows: List[BBSRow] = []
    dh = h_head - raft.h_mat
    cov = mat.c_nom_mm
    for t in thick:
        mem = f"THICKENING {t.name} ({t.W:.2f}x{t.L:.2f}x{h_head:.2f}m)"
        for k, (fl, span, dist, d) in enumerate([
            (raft.peak_bot_x, t.W, t.L, "X"),
            (raft.peak_bot_y, t.L, t.W, "Y"),
        ]):
            dia = fl.bar_dia_mm
            s = max(fl.spacing_mm, 100)
            lap = _lap_length_mm(dia)
            A = _round25(span * 1000 - 2 * cov)                      # flat length at the soffit
            B = _round25(math.sqrt(2) * dh * 1000)                    # 45-degree leg up each side
            C = lap                                                   # lap leg in raft bottom layer
            cut = A + 2 * B + 2 * C
            if cut > 12000:                                           # stock-length lap(s)
                cut += int(math.floor(cut / 12000)) * lap
            n = int(math.ceil((dist * 1000 - 2 * cov) / s)) + 1
            rows.append(_make_row(mem, f"{t.name}-0{k+1}", mat, dia, "99", 1, n, A, B, C,
                                  cut_length_mm=_round25(cut),
                                  notes=f"Bottom {d} at thickening soffit, cranked 45° both ends, lap {C} into raft bottom "
                                        f"mesh — {fl.layout_str}; cols {', '.join(t.columns)}"))
        # U-bars closing the 45-degree sides (T12 @ 200 along the perimeter)
        perim = 2 * (t.W + t.L)
        n_u = int(math.ceil(perim * 1000 / 200))
        rows.append(_make_row(mem, f"{t.name}-03", mat, 12, "21", 1, n_u, 600, _round25(dh * 1000 + 300), 600,
                              notes="Side bars on 45° faces (T12 @ 200)"))
    return rows


def generate_raft_bbs(raft, mat, thick: List[Thickening], h_head: float) -> List[BBSRow]:
    return generate_bbs_mat(raft, mat) + generate_bbs_thickenings(thick, raft, mat, h_head)


# --------------------------------------------------------------------------- DXF
def export_raft_dxf(raft, supports, thick: List[Thickening], mat, h_head: float,
                    section_y: Optional[float] = None, title: str = "RAFT FOUNDATION",
                    walls: Optional[list] = None) -> bytes:
    """walls: [{x1, y1, x2, y2, t}] wall centrelines in plan (etabs_extractor.walls_from_text_model)."""
    cv = _DXFCanvas()
    h = raft.h_mat
    dh = h_head - h
    cov = mat.c_nom_mm / 1000.0
    x0, x1, y0, y1 = raft.x_min, raft.x_max, raft.y_min, raft.y_max
    cols = [s for s in supports if getattr(s, "kind", "column") == "column"]
    wall_pts = [s for s in supports if getattr(s, "kind", "column") == "wall"]

    # ---------------- PLAN ----------------
    cv.text(f"{title} - PLAN  (raft {h*1000:.0f} THK, thickenings {h_head*1000:.0f} THK)", (x0, y1 + 1.6), 0.45)
    cv.rect(x0, y0, x1, y1)
    for t in thick:
        cv.rect(t.x0, t.y0, t.x1, t.y1, layer="THICKENING")                         # soffit of thick zone
        cv.rect(t.x0 - dh, t.y0 - dh, t.x1 + dh, t.y1 + dh, layer="THICKENING")     # top of 45-degree side
        cv.text(f"{t.name}: {t.W:.2f} x {t.L:.2f} DOWNSTAND, {h_head*1000:.0f} THK", (t.x0 + 0.1, t.y0 + 0.15), 0.22, "THICKENING")
        cv.dim_horiz(x0, t.x0, t.y0 - 0.6, f"{(t.x0 - x0)*1000:.0f}")
        cv.dim_horiz(t.x0, t.x1, t.y0 - 0.6, f"{t.W*1000:.0f}")
        cv.dim_vert(t.x1 + 0.6, y0, t.y0, f"{(t.y0 - y0)*1000:.0f}")
        cv.dim_vert(t.x1 + 0.6, t.y0, t.y1, f"{t.L*1000:.0f}")
    for s in cols:
        cv.rect(s.x - s.cx / 2, s.y - s.cy / 2, s.x + s.cx / 2, s.y + s.cy / 2, layer="COLUMNS")
        cv.text(s.label, (s.x + s.cx / 2 + 0.08, s.y + s.cy / 2 + 0.05), 0.2)
    if walls:
        seen = set()
        for w in walls:
            key = tuple(round(v, 3) for v in (w["x1"], w["y1"], w["x2"], w["y2"]))
            if key in seen or key[2:] + key[:2] in seen:
                continue
            seen.add(key)
            L = math.hypot(w["x2"] - w["x1"], w["y2"] - w["y1"])
            if L < 1e-6:
                continue
            ox, oy = -(w["y2"] - w["y1"]) / L * w["t"] / 2, (w["x2"] - w["x1"]) / L * w["t"] / 2
            cv.polyline([(w["x1"] + ox, w["y1"] + oy), (w["x2"] + ox, w["y2"] + oy),
                         (w["x2"] - ox, w["y2"] - oy), (w["x1"] - ox, w["y1"] - oy)], closed=True, layer="WALLS")
    else:
        for s in wall_pts:
            cv.circle((s.x, s.y), 0.06, layer="COLUMNS")
    cv.dim_horiz(x0, x1, y0 - 1.4, f"{(x1 - x0)*1000:.0f}")
    cv.dim_vert(x0 - 1.4, y0, y1, f"{(y1 - y0)*1000:.0f}")

    # thickening schedule (text table) right of the plan
    tx, ty = x1 + 3.0, y1
    cv.text("THICKENING SCHEDULE", (tx, ty), 0.3)
    hdr = "MARK   SOFFIT X-RANGE (m)   Y-RANGE (m)    SIZE (m)       COLUMNS"
    cv.text(hdr, (tx, ty - 0.5), 0.18)
    for i, t in enumerate(thick):
        cv.text(f"{t.name:<6} {t.x0:7.2f} - {t.x1:6.2f}     {t.y0:6.2f} - {t.y1:6.2f}   {t.W:5.2f} x {t.L:5.2f}   "
                f"{', '.join(t.columns)}", (tx, ty - 0.85 - 0.35 * i), 0.18)
    notes = [
        f"1. Raft {h*1000:.0f} mm, C{int(mat.fck)}; thickenings are {dh*1000:.0f} mm downstands below the raft soffit, 45 deg sides.",
        f"2. Cover {mat.c_nom_mm:.0f} mm on {50} mm blinding. Raft meshes per BBS marks MAT-01..10.",
        "3. Thickening bottom bars (marks Sx-01/02) at the downstand soffit, cranked up the 45 deg sides,",
        "   lapped 45 phi with the raft bottom mesh. Raft bottom mesh runs through unchanged.",
        "4. Thickenings sized for punching (EN 1992-1-1 6.4); see calculation report section 6.",
        "5. Basement walls drawn from the ETABS model." if walls else "5. Wall base points shown as dots.",
    ]
    for i, n in enumerate(notes):
        cv.text(n, (tx, ty - 1.2 - 0.35 * len(thick) - 0.35 * i), 0.16)

    # ---------------- SECTION A-A ----------------
    if section_y is None:
        section_y = max(cols, key=lambda s: s.P_uls).y if cols else 0.5 * (y0 + y1)
    cv.line((x0 - 0.5, section_y), (x1 + 0.5, section_y), layer="DIMENSIONS")
    cv.text("A", (x0 - 0.9, section_y - 0.1), 0.35)
    cv.text("A", (x1 + 0.6, section_y - 0.1), 0.35)
    sy = y0 - 6.0           # top of raft in the section view
    cv.text(f"SECTION A-A  (y = {section_y:.2f} m)", (x0, sy + 1.6), 0.4)
    cut = sorted([t for t in thick if t.y0 - dh <= section_y <= t.y1 + dh], key=lambda t: t.x0)
    # soffit profile with downstands
    pts = [(x0, sy - h)]
    for t in cut:
        pts += [(t.x0 - dh, sy - h), (t.x0, sy - h - dh), (t.x1, sy - h - dh), (t.x1 + dh, sy - h)]
    pts += [(x1, sy - h), (x1, sy), (x0, sy)]
    cv.polyline(pts, closed=True)
    # blinding
    bl = [(p[0], p[1] - 0.05) for p in pts[:-2]]
    cv.polyline(bl, layer="BLINDING")
    # meshes
    cv.line((x0 + cov, sy - cov), (x1 - cov, sy - cov), layer="REBAR_MAIN")                   # top
    cv.line((x0 + cov, sy - h + cov), (x1 - cov, sy - h + cov), layer="REBAR_MAIN")           # raft bottom
    for t in cut:                                                                               # cranked bars
        lap = _lap_length_mm(raft.peak_bot_x.bar_dia_mm) / 1000.0
        yb, yr = sy - h - dh + cov, sy - h + cov + 0.04
        cv.polyline([(t.x0 - dh - lap, yr), (t.x0 - dh + 0.02, yr), (t.x0 + 0.05, yb), (t.x1 - 0.05, yb),
                     (t.x1 + dh - 0.02, yr), (t.x1 + dh + lap, yr)], layer="REBAR_DIST")
        cv.text(f"{t.name}-01 {raft.peak_bot_x.layout_str}", (t.x0, yb - 0.45), 0.18)
        cv.dim_vert(t.x1 + dh + 0.3, sy - h - dh, sy, f"{h_head*1000:.0f}")
    cv.dim_vert(x0 - 0.6, sy - h, sy, f"{h*1000:.0f}")
    cv.text(f"T: {raft.base_mesh_top_x.layout_str} / {raft.base_mesh_top_y.layout_str}", (x0 + 0.3, sy + 0.15), 0.18)
    cv.text(f"B: {raft.base_mesh_bot_x.layout_str} / {raft.base_mesh_bot_y.layout_str}", (x0 + 0.3, sy - h + 0.15), 0.18)
    for s in cols:
        if abs(s.y - section_y) <= s.cy / 2 + 0.01:
            cv.rect(s.x - s.cx / 2, sy, s.x + s.cx / 2, sy + 1.0, layer="COLUMNS")
            cv.text(s.label, (s.x - 0.25, sy + 1.1), 0.2)

    # ---------------- DETAIL 1 (x4) ----------------
    k = 4.0
    ox, oy = x1 + 3.0, sy
    cv.text("DETAIL 1 - THICKENING EDGE (scale x4)", (ox, oy + 1.6), 0.35)
    L = 1.6
    prof = [(ox, oy - k * h), (ox + k * 0.6, oy - k * h), (ox + k * (0.6 + dh), oy - k * h - k * dh),
            (ox + k * L, oy - k * h - k * dh), (ox + k * L, oy), (ox, oy)]
    cv.polyline(prof, closed=True)
    cv.polyline([(p[0], p[1] - k * 0.05) for p in prof[:4]], layer="BLINDING")
    yb = oy - k * (h + dh - cov)
    yr = oy - k * (h - cov)
    lap = _lap_length_mm(raft.peak_bot_x.bar_dia_mm) / 1000.0
    cv.line((ox + k * cov, yr), (ox + k * L, yr), layer="REBAR_MAIN")
    cv.polyline([(ox + k * max(cov, 0.6 - lap), yr + 0.15), (ox + k * 0.62, yr + 0.15), (ox + k * (0.6 + dh + 0.05), yb),
                 (ox + k * L, yb)], layer="REBAR_DIST")
    cv.line((ox + k * cov, oy - k * cov), (ox + k * L, oy - k * cov), layer="REBAR_MAIN")
    cv.text("raft bottom mesh (continuous)", (ox + k * 0.9, yr + 0.25), 0.16)
    cv.text(f"cranked bar, lap {lap*1000:.0f} = 45 phi", (ox + 0.1, yr + 0.5), 0.16)
    cv.text("45 deg", (ox + k * (0.6 + dh / 2) + 0.15, oy - k * (h + dh / 2)), 0.16)
    cv.text(f"cover {mat.c_nom_mm:.0f}, blinding 50", (ox + k * 0.9, yb - 0.55), 0.16)
    cv.dim_vert(ox + k * L + 0.4, oy - k * (h + dh), oy - k * h, f"{dh*1000:.0f}")
    cv.dim_vert(ox + k * L + 0.4, oy - k * h, oy, f"{h*1000:.0f}")
    return cv.to_bytes()
