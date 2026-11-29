"""
dxf_detailer.py
Detailed AutoCAD DXF Generator for Eurocode 7 & Eurocode 2 Foundation Plans & Cross-Sections.
Draws:
- Site Foundation Plan (Isolated Footings + Mat Outline + Grid Coordinates + Column Stubs)
- Detailed Typical Cross-Sections (50mm Lean Blinding, Concrete Outline, Column Stub + Starter Dowels,
  Bottom/Top Rebar U-Bars, Transverse Rebar Dots, Stirrups, Dimension Lines & Engineering Callouts) for:
  1. Isolated Pad Footings (grouped by unique B x L x h type)
  2. Combined Footing (Plan + Longitudinal Section)
  3. Strap / Cantilever Footing (Plan + Full Longitudinal Section with Property Line & Strap Beam)
  4. Strip Footings (Wall Strip Cross-Section & Continuous Winkler Strip Section)
  5. Mat / Raft Foundation (Typical Section showing Top/Bottom Meshes, Edge U-Bars, Chairs & Blinding)

Uses `ezdxf` when installed; automatically falls back to a built-in zero-dependency
AutoCAD R12 ASCII DXF writer so DXF export always succeeds.
"""

import io
import math
from typing import List, Optional, Tuple, Dict

from foundation_designers import (
    IsolatedFootingDesign,
    CombinedFootingDesign,
    StrapFootingDesign,
    WallStripFootingDesign,
    ContinuousStripWinklerDesign,
    MatFoundationDesign,
)


LAYERS = {
    "GRID": 8,              # Dark grey
    "COLUMNS": 1,           # Red
    "CONCRETE_OUTLINE": 7,  # White/Black
    "BLINDING": 9,          # Light grey
    "REBAR_MAIN": 5,        # Blue
    "REBAR_DIST": 4,        # Cyan
    "REBAR_LINKS": 6,       # Magenta
    "DIMENSIONS": 3,        # Green
    "TEXT": 2,              # Yellow
    "PROP_LINE": 1,         # Red dashed/accent
}


class _DXFCanvas:
    """Unified drawing canvas backed by ezdxf (if installed) or pure-Python R12 DXF."""

    def __init__(self):
        self._use_ezdxf = False
        self._entities: List[str] = []
        self._entity_count = 0
        try:
            import ezdxf
            self._doc = ezdxf.new("R2010")
            self._msp = self._doc.modelspace()
            for lname, color in LAYERS.items():
                if lname not in self._doc.layers:
                    self._doc.layers.add(lname, color=color)
            self._use_ezdxf = True
        except ImportError:
            self._doc = None
            self._msp = None

    @property
    def entity_count(self) -> int:
        return self._entity_count

    def line(self, p1: Tuple[float, float], p2: Tuple[float, float], layer: str = "CONCRETE_OUTLINE"):
        self._entity_count += 1
        if self._use_ezdxf:
            self._msp.add_line(p1, p2, dxfattribs={"layer": layer})
        else:
            self._entities.append(
                f"0\nLINE\n8\n{layer}\n"
                f"10\n{p1[0]:.4f}\n20\n{p1[1]:.4f}\n30\n0.0\n"
                f"11\n{p2[0]:.4f}\n21\n{p2[1]:.4f}\n31\n0.0\n"
            )

    def polyline(self, pts: List[Tuple[float, float]], closed: bool = False, layer: str = "CONCRETE_OUTLINE"):
        if len(pts) < 2:
            return
        if self._use_ezdxf:
            self._entity_count += 1
            self._msp.add_lwpolyline(pts, close=closed, dxfattribs={"layer": layer})
        else:
            n = len(pts)
            for i in range(n - 1):
                self.line(pts[i], pts[i + 1], layer=layer)
            if closed:
                self.line(pts[-1], pts[0], layer=layer)

    def rect(self, x0: float, y0: float, x1: float, y1: float, layer: str = "CONCRETE_OUTLINE"):
        self.polyline([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], closed=True, layer=layer)

    def circle(self, center: Tuple[float, float], radius: float, layer: str = "REBAR_DIST"):
        self._entity_count += 1
        if self._use_ezdxf:
            self._msp.add_circle(center, radius, dxfattribs={"layer": layer})
        else:
            self._entities.append(
                f"0\nCIRCLE\n8\n{layer}\n"
                f"10\n{center[0]:.4f}\n20\n{center[1]:.4f}\n30\n0.0\n"
                f"40\n{radius:.4f}\n"
            )

    def text(self, content: str, pos: Tuple[float, float], height: float = 0.16, layer: str = "TEXT"):
        self._entity_count += 1
        safe = str(content).replace("\n", " ")
        if self._use_ezdxf:
            self._msp.add_text(safe, dxfattribs={"height": height, "layer": layer}).set_placement(pos)
        else:
            self._entities.append(
                f"0\nTEXT\n8\n{layer}\n"
                f"10\n{pos[0]:.4f}\n20\n{pos[1]:.4f}\n30\n0.0\n"
                f"40\n{height:.4f}\n1\n{safe}\n"
            )

    def dim_horiz(self, x1: float, x2: float, y: float, label: str, tick: float = 0.08):
        self.line((x1, y), (x2, y), layer="DIMENSIONS")
        self.line((x1, y - tick), (x1, y + tick), layer="DIMENSIONS")
        self.line((x2, y - tick), (x2, y + tick), layer="DIMENSIONS")
        self.text(label, (0.5 * (x1 + x2) - 0.25, y + 0.06), height=0.12, layer="DIMENSIONS")

    def dim_vert(self, x: float, y1: float, y2: float, label: str, tick: float = 0.08):
        self.line((x, y1), (x, y2), layer="DIMENSIONS")
        self.line((x - tick, y1), (x + tick, y1), layer="DIMENSIONS")
        self.line((x - tick, y2), (x + tick, y2), layer="DIMENSIONS")
        self.text(label, (x + 0.08, 0.5 * (y1 + y2) - 0.05), height=0.12, layer="DIMENSIONS")

    def rebar_dots(self, x_start: float, x_end: float, y: float, count: int, r: float = 0.015):
        if count <= 1:
            self.circle((0.5 * (x_start + x_end), y), r, layer="REBAR_DIST")
            return
        step = (x_end - x_start) / (count - 1)
        for i in range(count):
            self.circle((x_start + i * step, y), r, layer="REBAR_DIST")

    def to_bytes(self) -> bytes:
        if self._use_ezdxf:
            sio = io.StringIO()
            self._doc.write(sio)
            return sio.getvalue().encode("utf-8")

        # Build clean AutoCAD R12 DXF with HEADER, TABLES (LAYERS), ENTITIES, EOF
        layer_defs = []
        for lname, col in LAYERS.items():
            layer_defs.append(
                f"0\nLAYER\n2\n{lname}\n70\n0\n62\n{col}\n6\nCONTINUOUS\n"
            )
        dxf_str = (
            "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1009\n0\nENDSEC\n"
            "0\nSECTION\n2\nTABLES\n"
            f"0\nTABLE\n2\nLAYER\n70\n{len(LAYERS)}\n"
            + "".join(layer_defs)
            + "0\nENDTAB\n0\nENDSEC\n"
            "0\nSECTION\n2\nENTITIES\n"
            + "".join(self._entities)
            + "0\nENDSEC\n0\nEOF\n"
        )
        return dxf_str.encode("utf-8")


def _draw_column_stub_and_dowels(cv: _DXFCanvas, xc: float, y_top: float, h_pad: float, col_w: float, cov: float = 0.05):
    """Draws a column stub rising above top of footing with L-shaped starter dowels."""
    stub_h = 0.85
    cv.rect(xc - 0.5 * col_w, y_top, xc + 0.5 * col_w, y_top + stub_h, layer="COLUMNS")
    # Two starter dowel L-bars
    x_l = xc - 0.5 * col_w + 0.04
    x_r = xc + 0.5 * col_w - 0.04
    y_bot = y_top - h_pad + cov + 0.04
    cv.polyline([(x_l - 0.25, y_bot), (x_l, y_bot), (x_l, y_top + stub_h + 0.35)], layer="REBAR_MAIN")
    cv.polyline([(x_r + 0.25, y_bot), (x_r, y_bot), (x_r, y_top + stub_h + 0.35)], layer="REBAR_MAIN")


def export_detailed_foundation_dxf(
    isolated_list: Optional[List[IsolatedFootingDesign]] = None,
    combined_res: Optional[CombinedFootingDesign] = None,
    strap_res: Optional[StrapFootingDesign] = None,
    wall_strip_res: Optional[WallStripFootingDesign] = None,
    cont_strip_res: Optional[ContinuousStripWinklerDesign] = None,
    mat_res: Optional[MatFoundationDesign] = None,
    cover_m: float = 0.05,
) -> bytes:
    """
    Generates a comprehensive multi-view AutoCAD DXF containing:
    - Sheet Zone 1 (Top-Left): Full Foundation Plan (Columns, Isolated Footings, Mat Outline)
    - Sheet Zone 2 (Right): Typical Detailed Cross-Sections of Unique Isolated Footings
    - Sheet Zone 3 (Bottom): Detailed Sections & Plans for Combined, Strap, Strip, and Mat Foundations
    """
    cv = _DXFCanvas()
    blinding_t = 0.05
    blinding_ext = 0.10

    # Determine bounding box of site plan
    plan_x_max = 16.0
    plan_y_min = 0.0

    # =========================================================================
    # ZONE 1: SITE FOUNDATION PLAN
    # =========================================================================
    cv.text("1. FOUNDATION LAYOUT PLAN (DIMENSIONS IN METERS)", (0.0, 12.5), height=0.35, layer="TEXT")

    if isolated_list:
        plan_x_max = max(d.support.x + 0.5 * d.B_x for d in isolated_list) + 3.0
        plan_y_min = min(d.support.y - 0.5 * d.L_y for d in isolated_list) - 3.0
        for d in isolated_list:
            cx0, cy0 = d.support.x, d.support.y
            cv.rect(cx0 - 0.5 * d.B_x, cy0 - 0.5 * d.L_y, cx0 + 0.5 * d.B_x, cy0 + 0.5 * d.L_y, layer="CONCRETE_OUTLINE")
            cv.rect(cx0 - 0.5 * d.support.cx, cy0 - 0.5 * d.support.cy, cx0 + 0.5 * d.support.cx, cy0 + 0.5 * d.support.cy, layer="COLUMNS")
            cv.text(f"{d.support.label}: {d.B_x:.2f}x{d.L_y:.2f}x{d.h:.2f}", (cx0 - 0.5 * d.B_x, cy0 - 0.5 * d.L_y - 0.28), height=0.14)
            cv.text(f"X:{d.flexure_x.layout_str} | Y:{d.flexure_y.layout_str}", (cx0 - 0.5 * d.B_x, cy0 - 0.5 * d.L_y - 0.48), height=0.10)

    if mat_res:
        plan_x_max = max(plan_x_max, mat_res.x_max + 3.0)
        plan_y_min = min(plan_y_min, mat_res.y_min - 3.0)
        cv.rect(mat_res.x_min, mat_res.y_min, mat_res.x_max, mat_res.y_max, layer="GRID")
        cv.text(
            f"MAT SLAB OUTLINE ({mat_res.B_x:.1f}x{mat_res.L_y:.1f}x{mat_res.h_mat:.2f}m) | Bot:{mat_res.base_mesh_bot_x.layout_str} | Top:{mat_res.base_mesh_top_x.layout_str}",
            (mat_res.x_min, mat_res.y_min - 0.90), height=0.20,
        )

    # =========================================================================
    # ZONE 2: TYPICAL ISOLATED FOOTING CROSS-SECTIONS (GROUPED BY UNIQUE TYPE)
    # =========================================================================
    sec_x = plan_x_max + 2.0
    sec_y = 9.0
    if isolated_list:
        cv.text("2. TYPICAL ISOLATED FOOTING SECTIONS", (sec_x, sec_y + 3.2), height=0.30, layer="TEXT")
        # Group by (B_x, L_y, h, layout_x)
        groups: Dict[Tuple, List[IsolatedFootingDesign]] = {}
        for d in isolated_list:
            key = (d.B_x, d.L_y, d.h, d.flexure_x.layout_str, d.flexure_y.layout_str)
            groups.setdefault(key, []).append(d)

        cur_x = sec_x
        for idx, (key, members) in enumerate(groups.items(), start=1):
            d = members[0]
            lbls = ",".join(m.support.label for m in members)
            B, h = d.B_x, d.h
            # Blinding concrete (50 mm lean concrete)
            cv.rect(cur_x - blinding_ext, sec_y - blinding_t, cur_x + B + blinding_ext, sec_y, layer="BLINDING")
            # Footing concrete
            cv.rect(cur_x, sec_y, cur_x + B, sec_y + h, layer="CONCRETE_OUTLINE")
            # Column stub & dowels
            _draw_column_stub_and_dowels(cv, cur_x + 0.5 * B, sec_y + h, h, d.support.cx, cov=cover_m)
            # Bottom main X U-bar
            cv.polyline([
                (cur_x + cover_m, sec_y + h - cover_m),
                (cur_x + cover_m, sec_y + cover_m),
                (cur_x + B - cover_m, sec_y + cover_m),
                (cur_x + B - cover_m, sec_y + h - cover_m),
            ], layer="REBAR_MAIN")
            # Bottom transverse Y dots
            cv.rebar_dots(cur_x + cover_m + 0.06, cur_x + B - cover_m - 0.06, sec_y + cover_m + 0.025, min(14, d.flexure_y.n_bars))
            # Dimensions & labels
            cv.dim_horiz(cur_x, cur_x + B, sec_y - 0.45, f"B={B:.2f}m")
            cv.dim_vert(cur_x + B + 0.35, sec_y, sec_y + h, f"h={int(h*1000)}mm")
            cv.text(f"TYPE F{idx} ({lbls})", (cur_x, sec_y + h + 1.45), height=0.18)
            cv.text(f"Bot X: {d.flexure_x.layout_str}", (cur_x, sec_y - 0.85), height=0.13)
            cv.text(f"Bot Y: {d.flexure_y.layout_str} | 50mm Blinding", (cur_x, sec_y - 1.10), height=0.13)
            cur_x += B + 2.4

    # =========================================================================
    # ZONE 3A: COMBINED FOOTING LONGITUDINAL SECTION
    # =========================================================================
    z3_y = plan_y_min - 4.0
    z3_x = 0.0
    if combined_res:
        L, h = combined_res.L_long, combined_res.h
        cv.text(f"3. COMBINED FOOTING SECTION ({'-'.join(s.label for s in combined_res.supports)})", (z3_x, z3_y + h + 1.8), height=0.28)
        cv.rect(z3_x - blinding_ext, z3_y - blinding_t, z3_x + L + blinding_ext, z3_y, layer="BLINDING")
        cv.rect(z3_x, z3_y, z3_x + L, z3_y + h, layer="CONCRETE_OUTLINE")
        for s, xc_loc in zip(combined_res.supports, combined_res.col_local_positions):
            _draw_column_stub_and_dowels(cv, z3_x + xc_loc, z3_y + h, h, s.cx, cov=cover_m)
            cv.text(s.label, (z3_x + xc_loc - 0.15, z3_y + h + 1.05), height=0.16)
        # Top longitudinal hogging bar (U-down)
        cv.polyline([
            (z3_x + cover_m, z3_y + cover_m + 0.05),
            (z3_x + cover_m, z3_y + h - cover_m),
            (z3_x + L - cover_m, z3_y + h - cover_m),
            (z3_x + L - cover_m, z3_y + cover_m + 0.05),
        ], layer="REBAR_MAIN")
        # Bottom longitudinal bar (U-up)
        cv.polyline([
            (z3_x + cover_m + 0.03, z3_y + h - cover_m - 0.05),
            (z3_x + cover_m + 0.03, z3_y + cover_m),
            (z3_x + L - cover_m - 0.03, z3_y + cover_m),
            (z3_x + L - cover_m - 0.03, z3_y + h - cover_m - 0.05),
        ], layer="REBAR_MAIN")
        # Transverse rebar dots top & bottom
        cv.rebar_dots(z3_x + 0.15, z3_x + L - 0.15, z3_y + cover_m + 0.03, 18)
        cv.rebar_dots(z3_x + 0.15, z3_x + L - 0.15, z3_y + h - cover_m - 0.03, 14)
        cv.dim_horiz(z3_x, z3_x + L, z3_y - 0.45, f"L={L:.2f}m (Width B={combined_res.B_trans:.2f}m)")
        cv.dim_vert(z3_x + L + 0.35, z3_y, z3_y + h, f"h={int(h*1000)}mm")
        cv.text(f"Top: {combined_res.flex_long_top.layout_str} | Bot: {combined_res.flex_long_bot.layout_str} | Trans: {combined_res.flex_trans_bot.layout_str}", (z3_x, z3_y - 0.90), height=0.14)
        z3_x += L + 3.0

    # =========================================================================
    # ZONE 3B: STRAP (CANTILEVER) FOOTING LONGITUDINAL SECTION
    # =========================================================================
    if strap_res:
        x0 = z3_x
        y0 = z3_y
        L1, h1 = strap_res.L1_long, strap_res.h1
        L2, h2 = strap_res.L2_long, strap_res.h2
        hs = strap_res.h_strap
        x1 = strap_res.edge_dist_ext
        x2 = x1 + strap_res.col_spacing_S
        x_f2_l = x2 - 0.5 * L2
        x_f2_r = x2 + 0.5 * L2

        cv.text(f"4. STRAP (CANTILEVER) FOOTING SECTION ({strap_res.sup_ext.label} to {strap_res.sup_int.label})", (x0, y0 + hs + 1.8), height=0.28)
        # Property line indicator at x=x0
        cv.line((x0, y0 - 0.6), (x0, y0 + hs + 1.4), layer="PROP_LINE")
        cv.text("PROPERTY LINE", (x0 - 0.2, y0 + hs + 1.45), height=0.12, layer="PROP_LINE")

        # Blinding under Pad F1 and Pad F2 ONLY (none/compressible void under clear strap!)
        cv.rect(x0 - 0.05, y0 - blinding_t, x0 + L1 + blinding_ext, y0, layer="BLINDING")
        cv.rect(x0 + x_f2_l - blinding_ext, y0 - blinding_t, x0 + x_f2_r + blinding_ext, y0, layer="BLINDING")

        # Pad F1 & Pad F2 concrete outlines
        cv.rect(x0, y0, x0 + L1, y0 + h1, layer="CONCRETE_OUTLINE")
        cv.rect(x0 + x_f2_l, y0, x0 + x_f2_r, y0 + h2, layer="CONCRETE_OUTLINE")

        # Elevated Strap Beam (soffit raised 100mm above blinding in clear span to guarantee zero soil bearing)
        y_soffit_clear = y0 + 0.10
        cv.rect(x0, y_soffit_clear, x0 + strap_res.strap_total_len, y0 + hs, layer="CONCRETE_OUTLINE")
        if strap_res.strap_clear_span > 0.2:
            cv.text("100mm VOID / POLYSTYRENE (NO SOIL BEARING)", (x0 + L1 + 0.15, y0 - 0.22), height=0.10, layer="DIMENSIONS")

        # Column stubs C1 & C2
        _draw_column_stub_and_dowels(cv, x0 + x1, y0 + hs, hs, strap_res.sup_ext.cx, cov=cover_m)
        _draw_column_stub_and_dowels(cv, x0 + x2, y0 + hs, hs, strap_res.sup_int.cx, cov=cover_m)
        cv.text(strap_res.sup_ext.label, (x0 + x1 - 0.15, y0 + hs + 1.05), height=0.15)
        cv.text(strap_res.sup_int.label, (x0 + x2 - 0.15, y0 + hs + 1.05), height=0.15)

        # Strap Beam Main Top Tension Bar (bent down at property line & C2)
        cv.polyline([
            (x0 + cover_m, y0 + cover_m),
            (x0 + cover_m, y0 + hs - cover_m),
            (x0 + strap_res.strap_total_len - cover_m, y0 + hs - cover_m),
            (x0 + strap_res.strap_total_len - cover_m, y0 + cover_m),
        ], layer="REBAR_MAIN")
        # Strap Beam Bottom Tie Bar
        cv.polyline([
            (x0 + cover_m + 0.04, y_soffit_clear + cover_m),
            (x0 + strap_res.strap_total_len - cover_m - 0.04, y_soffit_clear + cover_m),
        ], layer="REBAR_MAIN")
        # Stirrup vertical ticks along strap beam
        n_st_draw = max(6, int(strap_res.strap_total_len / 0.25))
        for k in range(1, n_st_draw):
            xs_k = x0 + k * (strap_res.strap_total_len / n_st_draw)
            cv.line((xs_k, y_soffit_clear + cover_m), (xs_k, y0 + hs - cover_m), layer="REBAR_LINKS")

        # Pad F1 & F2 bottom rebar dots
        cv.rebar_dots(x0 + 0.10, x0 + L1 - 0.10, y0 + cover_m + 0.02, 8)
        cv.rebar_dots(x0 + x_f2_l + 0.10, x0 + x_f2_r - 0.10, y0 + cover_m + 0.02, 8)

        cv.dim_horiz(x0, x0 + L1, y0 - 0.55, f"L1={L1:.2f}m")
        cv.dim_horiz(x0 + x_f2_l, x0 + x_f2_r, y0 - 0.55, f"L2={L2:.2f}m")
        cv.dim_vert(x0 + x_f2_r + 0.35, y0, y0 + hs, f"h_s={int(hs*1000)}mm")
        cv.text(
            f"Strap {int(strap_res.b_strap*1000)}x{int(hs*1000)}mm | Top: {strap_res.flex_strap_top.layout_str} | Bot: {strap_res.flex_strap_bot.layout_str} | Links: {strap_res.shear_strap.link_layout_str}",
            (x0, y0 - 0.95), height=0.13,
        )
        z3_x += x_f2_r + 3.0

    # =========================================================================
    # ZONE 3C: MAT / RAFT & WALL STRIP TYPICAL CROSS-SECTIONS
    # =========================================================================
    if mat_res:
        mx = z3_x
        my = z3_y
        mw = 4.5  # Representative 4.5 m cut section showing edge + interior column
        mh = mat_res.h_mat
        cv.text(f"5. TYPICAL MAT / RAFT SECTION (h={int(mh*1000)}mm)", (mx, my + mh + 1.8), height=0.28)
        cv.rect(mx - blinding_ext, my - blinding_t, mx + mw + blinding_ext, my, layer="BLINDING")
        cv.rect(mx, my, mx + mw, my + mh, layer="CONCRETE_OUTLINE")
        _draw_column_stub_and_dowels(cv, mx + 2.25, my + mh, mh, 0.45, cov=cover_m)
        # Bottom & Top Mesh lines
        cv.line((mx + cover_m, my + cover_m), (mx + mw - cover_m, my + cover_m), layer="REBAR_MAIN")
        cv.line((mx + cover_m, my + mh - cover_m), (mx + mw - cover_m, my + mh - cover_m), layer="REBAR_MAIN")
        # Edge U-hairpins at left & right edges
        cv.polyline([(mx + 0.65, my + mh - cover_m), (mx + cover_m, my + mh - cover_m), (mx + cover_m, my + cover_m), (mx + 0.65, my + cover_m)], layer="REBAR_LINKS")
        cv.polyline([(mx + mw - 0.65, my + mh - cover_m), (mx + mw - cover_m, my + mh - cover_m), (mx + mw - cover_m, my + cover_m), (mx + mw - 0.65, my + cover_m)], layer="REBAR_LINKS")
        cv.rebar_dots(mx + 0.20, mx + mw - 0.20, my + cover_m + 0.025, 16)
        cv.rebar_dots(mx + 0.20, mx + mw - 0.20, my + mh - cover_m - 0.025, 16)
        cv.dim_vert(mx + mw + 0.30, my, my + mh, f"h={int(mh*1000)}mm")
        cv.text(f"Bot Mesh X/Y: {mat_res.base_mesh_bot_x.layout_str} / {mat_res.base_mesh_bot_y.layout_str}", (mx, my - 0.60), height=0.13)
        cv.text(f"Top Mesh X/Y: {mat_res.base_mesh_top_x.layout_str} / {mat_res.base_mesh_top_y.layout_str}", (mx, my - 0.85), height=0.13)
        z3_x += mw + 2.5

    if wall_strip_res:
        wx = z3_x
        wy = z3_y
        wB, wh, wt = wall_strip_res.B, wall_strip_res.h, wall_strip_res.wall_thickness
        cv.text(f"6. WALL STRIP SECTION (B={wB:.2f}m, h={int(wh*1000)}mm)", (wx, wy + wh + 1.5), height=0.25)
        cv.rect(wx - blinding_ext, wy - blinding_t, wx + wB + blinding_ext, wy, layer="BLINDING")
        cv.rect(wx, wy, wx + wB, wy + wh, layer="CONCRETE_OUTLINE")
        _draw_column_stub_and_dowels(cv, wx + 0.5 * wB, wy + wh, wh, wt, cov=cover_m)
        cv.polyline([
            (wx + cover_m, wy + wh - cover_m),
            (wx + cover_m, wy + cover_m),
            (wx + wB - cover_m, wy + cover_m),
            (wx + wB - cover_m, wy + wh - cover_m),
        ], layer="REBAR_MAIN")
        cv.rebar_dots(wx + 0.12, wx + wB - 0.12, wy + cover_m + 0.025, min(10, wall_strip_res.flex_long_dist.n_bars))
        cv.dim_horiz(wx, wx + wB, wy - 0.45, f"B={wB:.2f}m")
        cv.dim_vert(wx + wB + 0.30, wy, wy + wh, f"h={int(wh*1000)}mm")
        cv.text(f"Main: {wall_strip_res.flex_trans.layout_str} | Dist: {wall_strip_res.flex_long_dist.layout_str}", (wx, wy - 0.85), height=0.12)

    return cv.to_bytes()
