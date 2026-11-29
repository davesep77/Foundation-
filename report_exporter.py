"""
report_exporter.py
Exports complete Eurocode 7 + Eurocode 2 Foundation Design Schedules, BoQ,
Formula-Driven Bar Bending Schedule (BBS) with Diameter Summary Chart (.xlsx),
and Detailed Plans & Cross-Sections AutoCAD Drawing (.dxf).
"""

import io
from typing import List, Optional
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.chart import BarChart, Reference

from etabs_extractor import SupportLoad
from ec7_geotech import SoilParameters
from ec2_concrete import ConcreteMaterials
from foundation_designers import (
    IsolatedFootingDesign,
    CombinedFootingDesign,
    StrapFootingDesign,
    WallStripFootingDesign,
    ContinuousStripWinklerDesign,
    MatFoundationDesign,
)
from bbs_generator import (
    BBSRow,
    generate_bbs_isolated,
    generate_bbs_combined,
    generate_bbs_strap,
    generate_bbs_strip,
    generate_bbs_mat,
    build_bbs_dataframe,
)
from dxf_detailer import export_detailed_foundation_dxf


HEADER_FILL = PatternFill("solid", fgColor="1B365D")
SUBHEADER_FILL = PatternFill("solid", fgColor="D9E2EC")
TOTAL_FILL = PatternFill("solid", fgColor="E8EEF5")
PASS_FILL = PatternFill("solid", fgColor="D4EDDA")
FAIL_FILL = PatternFill("solid", fgColor="F8D7DA")
ZEBRA_FILL = PatternFill("solid", fgColor="F7F9FC")

HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
TITLE_FONT = Font(name="Calibri", size=14, bold=True, color="1B365D")
BOLD_FONT = Font(name="Calibri", size=10, bold=True)
NORMAL_FONT = Font(name="Calibri", size=10)
PASS_FONT = Font(name="Calibri", size=10, bold=True, color="155724")
FAIL_FONT = Font(name="Calibri", size=10, bold=True, color="721C24")

THIN_SIDE = Side(style="thin", color="CCCCCC")
THIN_BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE)


def _style_table(ws, header_row: int, max_row: int, max_col: int, status_col: Optional[int] = None, has_total_row: bool = False):
    for c in range(1, max_col + 1):
        cell = ws.cell(row=header_row, column=c)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = THIN_BORDER

    for r in range(header_row + 1, max_row + 1):
        is_tot = has_total_row and (r == max_row)
        for c in range(1, max_col + 1):
            cell = ws.cell(row=r, column=c)
            cell.font = BOLD_FONT if is_tot else NORMAL_FONT
            cell.border = THIN_BORDER
            cell.alignment = Alignment(horizontal="center" if c > 1 else "left", vertical="center")
            if is_tot:
                cell.fill = TOTAL_FILL
            elif (r - header_row) % 2 == 0:
                cell.fill = ZEBRA_FILL
            if status_col and c == status_col and not is_tot:
                val = str(cell.value).upper()
                if "PASS" in val:
                    cell.fill = PASS_FILL
                    cell.font = PASS_FONT
                else:
                    cell.fill = FAIL_FILL
                    cell.font = FAIL_FONT

    ws.freeze_panes = ws.cell(row=header_row + 1, column=2)
    for c in range(1, max_col + 1):
        col_letter = get_column_letter(c)
        max_len = max(
            len(str(ws.cell(row=r, column=c).value or ""))
            for r in range(header_row, max_row + 1)
        )
        ws.column_dimensions[col_letter].width = min(40, max(11, max_len + 3))


def collect_all_bbs_rows(
    mat: ConcreteMaterials,
    isolated_list: Optional[List[IsolatedFootingDesign]] = None,
    combined_res: Optional[CombinedFootingDesign] = None,
    strap_res: Optional[StrapFootingDesign] = None,
    wall_strip_res: Optional[WallStripFootingDesign] = None,
    cont_strip_res: Optional[ContinuousStripWinklerDesign] = None,
    mat_res: Optional[MatFoundationDesign] = None,
) -> List[BBSRow]:
    rows: List[BBSRow] = []
    if isolated_list:
        rows.extend(generate_bbs_isolated(isolated_list, mat))
    if combined_res:
        rows.extend(generate_bbs_combined(combined_res, mat))
    if strap_res:
        rows.extend(generate_bbs_strap(strap_res, mat))
    if wall_strip_res or cont_strip_res:
        rows.extend(generate_bbs_strip(mat, wall_strip_res, cont_strip_res))
    if mat_res:
        rows.extend(generate_bbs_mat(mat_res, mat))
    return rows


def export_excel_report(
    supports: List[SupportLoad],
    soil: SoilParameters,
    mat: ConcreteMaterials,
    design_approach: str,
    isolated_list: Optional[List[IsolatedFootingDesign]] = None,
    combined_res: Optional[CombinedFootingDesign] = None,
    strap_res: Optional[StrapFootingDesign] = None,
    wall_strip_res: Optional[WallStripFootingDesign] = None,
    cont_strip_res: Optional[ContinuousStripWinklerDesign] = None,
    mat_res: Optional[MatFoundationDesign] = None,
    bbs_rows: Optional[List[BBSRow]] = None,
) -> bytes:
    """Builds a multi-sheet Eurocode 7 & 2 Foundation Design Report + Formula-Driven BBS (.xlsx)."""
    wb = openpyxl.Workbook()

    # -------------------------------------------------------------------------
    # Sheet 1: Design Criteria & BoQ Summary
    # -------------------------------------------------------------------------
    ws0 = wb.active
    ws0.title = "Criteria & BoQ"
    ws0["A1"] = "EUROCODE 7 (EN 1997-1) & EUROCODE 2 (EN 1992-1-1) FOUNDATION DESIGN REPORT (v2)"
    ws0["A1"].font = TITLE_FONT

    criteria_rows = [
        ("Parameter", "Value", "Units / Code Reference"),
        ("EC7 Design Approach", design_approach, "EN 1997-1 Annex A"),
        ("Geotechnical Mode", soil.analysis_type, "Drained / Undrained / Direct Allowable"),
        ("Soil Friction Angle phi'_k / Cohesion c'_k", f"{soil.phi_k} deg / {soil.c_k} kPa", "EN 1997-1 Annex D"),
        ("Soil Undrained Strength cu_k", f"{soil.cu_k} kPa", "EN 1997-1 Annex D.3"),
        ("Soil Unit Weight / Embedment Df / GWT zw", f"{soil.gamma} kN/m3 | Df={soil.df} m | zw={soil.zw} m", "Site Geotech"),
        ("Subgrade Modulus ks / Elastic Modulus Em", f"{soil.ks} kN/m3 | Em={soil.e_m} kPa", "Winkler / Annex F"),
        ("Direct Allowable Bearing q_allow (SLS)", f"{soil.q_allow_sls} kPa", "If Direct Allowable Mode"),
        ("Concrete Grade / fck / fcd", f"{mat.concrete_class} (fck={mat.fck} MPa, fcd={mat.fcd:.2f} MPa)", "EN 1992-1-1 Table 3.1"),
        ("Steel Grade / fyk / fyd", f"{mat.steel_grade} (fyk={mat.fyk} MPa, fyd={mat.fyd:.2f} MPa)", "EN 1992-1-1 Sec 3.2"),
        ("Nominal Concrete Cover c_nom", f"{mat.c_nom_mm} mm", "EN 1992-1-1 Sec 4.4"),
    ]
    for idx, row in enumerate(criteria_rows, start=3):
        for c, val in enumerate(row, start=1):
            ws0.cell(row=idx, column=c, value=val)
    _style_table(ws0, 3, 3 + len(criteria_rows) - 1, 3)

    boq_start = 3 + len(criteria_rows) + 2
    ws0.cell(row=boq_start - 1, column=1, value="BILL OF QUANTITIES (BoQ) SUMMARY BY FOUNDATION OPTION").font = TITLE_FONT
    boq_headers = ["Foundation System Option", "Count / Dimensions", "Concrete Volume (m3)", "Formwork Area (m2)", "Est. Rebar Weight (kg)", "Steel Ratio (kg/m3)", "Status"]
    for c, h in enumerate(boq_headers, start=1):
        ws0.cell(row=boq_start, column=c, value=h)

    r_cur = boq_start + 1
    def _add_boq_row(name, dims, vc, fa, sw, st):
        nonlocal r_cur
        ws0.cell(row=r_cur, column=1, value=name)
        ws0.cell(row=r_cur, column=2, value=dims)
        ws0.cell(row=r_cur, column=3, value=round(vc, 2))
        ws0.cell(row=r_cur, column=4, value=round(fa, 2))
        ws0.cell(row=r_cur, column=5, value=round(sw, 1))
        ws0.cell(row=r_cur, column=6, value=f"=IF(C{r_cur}>0,ROUND(E{r_cur}/C{r_cur},1),0)")
        ws0.cell(row=r_cur, column=7, value=st)
        r_cur += 1

    if isolated_list:
        _add_boq_row(
            "Isolated Pad Footings (All Columns)", f"{len(isolated_list)} footings",
            sum(x.concrete_vol_m3 for x in isolated_list),
            sum(x.formwork_area_m2 for x in isolated_list),
            sum(x.steel_weight_kg for x in isolated_list),
            "PASS" if all(x.status == "PASS" for x in isolated_list) else "CHECK",
        )
    if combined_res:
        _add_boq_row(
            f"Combined Footing ({', '.join(s.label for s in combined_res.supports)})",
            f"{combined_res.L_long:.2f} x {combined_res.B_trans:.2f} x {combined_res.h:.2f} m",
            combined_res.concrete_vol_m3, combined_res.formwork_area_m2, combined_res.steel_weight_kg, combined_res.status,
        )
    if strap_res:
        _add_boq_row(
            f"Strap / Cantilever Footing ({strap_res.sup_ext.label}-{strap_res.sup_int.label})",
            f"F1:{strap_res.L1_long:.1f}x{strap_res.B1_trans:.1f} | F2:{strap_res.L2_long:.1f}x{strap_res.B2_trans:.1f} | Strap {int(strap_res.b_strap*1000)}x{int(strap_res.h_strap*1000)}",
            strap_res.concrete_vol_m3, strap_res.formwork_area_m2, strap_res.steel_weight_kg, strap_res.status,
        )
    if wall_strip_res:
        _add_boq_row(
            "Wall Strip Footing (per 1.0 m run)", f"B={wall_strip_res.B:.2f} m, h={wall_strip_res.h:.2f} m",
            wall_strip_res.concrete_vol_per_m, 2.0 * wall_strip_res.h, wall_strip_res.steel_kg_per_m, wall_strip_res.status,
        )
    if cont_strip_res:
        _add_boq_row(
            f"Continuous Strip Footing ({len(cont_strip_res.supports)} cols)",
            f"{cont_strip_res.L_total:.2f} x {cont_strip_res.B_width:.2f} x {cont_strip_res.h_depth:.2f} m",
            cont_strip_res.concrete_vol_m3, cont_strip_res.formwork_area_m2, cont_strip_res.steel_weight_kg, cont_strip_res.status,
        )
    if mat_res:
        _add_boq_row(
            "Mat / Raft Foundation (Full Footprint)",
            f"{mat_res.B_x:.2f} x {mat_res.L_y:.2f} x {mat_res.h_mat:.2f} m",
            mat_res.concrete_vol_m3, mat_res.formwork_area_m2, mat_res.steel_weight_kg, mat_res.status,
        )

    if r_cur > boq_start + 1:
        _style_table(ws0, boq_start, r_cur - 1, len(boq_headers), status_col=7)

    # -------------------------------------------------------------------------
    # Sheet 2: ETABS Support Reactions
    # -------------------------------------------------------------------------
    ws1 = wb.create_sheet("ETABS Reactions")
    ws1["A1"] = "EXTRACTED ETABS BASE SUPPORT REACTIONS (GOVERNING SLS & ULS)"
    ws1["A1"].font = TITLE_FONT
    r_headers = [
        "Label", "Joint ID", "X (m)", "Y (m)", "Col cx (m)", "Col cy (m)",
        "SLS Combo", "P_SLS (kN)", "Mx_SLS (kNm)", "My_SLS (kNm)",
        "ULS Combo", "P_ULS (kN)", "Mx_ULS (kNm)", "My_ULS (kNm)", "Hx_ULS (kN)", "Hy_ULS (kN)"
    ]
    for c, h in enumerate(r_headers, start=1):
        ws1.cell(row=3, column=c, value=h)
    for idx, s in enumerate(supports, start=4):
        vals = [
            s.label, s.joint_id, s.x, s.y, s.cx, s.cy,
            s.sls_combo, round(s.P_sls, 2), round(s.Mx_sls, 2), round(s.My_sls, 2),
            s.uls_combo, round(s.P_uls, 2), round(s.Mx_uls, 2), round(s.My_uls, 2),
            round(s.Hx_uls, 2), round(s.Hy_uls, 2),
        ]
        for c, v in enumerate(vals, start=1):
            ws1.cell(row=idx, column=c, value=v)
    _style_table(ws1, 3, 3 + len(supports), len(r_headers))

    # -------------------------------------------------------------------------
    # Sheet 3: Isolated Footings Schedule
    # -------------------------------------------------------------------------
    if isolated_list:
        ws2 = wb.create_sheet("Isolated Footings")
        ws2["A1"] = "ISOLATED PAD FOOTING DESIGN SCHEDULE (EN 1997-1 & EN 1992-1-1)"
        ws2["A1"].font = TITLE_FONT
        iso_h = [
            "Column", "B_x (m)", "L_y (m)", "h (m)", "Governing EC7",
            "q_Ed (kPa)", "q_Rd (kPa)", "Bearing Util", "Sliding Util", "Sett (mm)",
            "Bottom Steel X", "Bottom Steel Y", "1-Way Shear Max Util", "Punching Util (a/d)",
            "Concrete (m3)", "Steel (kg)", "Status"
        ]
        for c, h in enumerate(iso_h, start=1):
            ws2.cell(row=3, column=c, value=h)
        for idx, d in enumerate(isolated_list, start=4):
            vals = [
                d.support.label, d.B_x, d.L_y, d.h, d.geotech.approach_combo,
                round(d.geotech.q_ed_uniform, 1), round(d.geotech.q_rd, 1),
                round(d.geotech.bearing_ratio, 3), round(d.geotech.sliding_ratio, 3),
                round(d.geotech.settlement_mm, 2),
                d.flexure_x.layout_str, d.flexure_y.layout_str,
                round(max(d.shear_x.ratio, d.shear_y.ratio), 3),
                f"{d.punching.ratio:.3f} (a={d.punching.critical_a_over_d:.1f}d)",
                d.concrete_vol_m3, d.steel_weight_kg, d.status,
            ]
            for c, v in enumerate(vals, start=1):
                ws2.cell(row=idx, column=c, value=v)
        tot_r = 4 + len(isolated_list)
        ws2.cell(row=tot_r, column=1, value="TOTAL")
        ws2.cell(row=tot_r, column=15, value=f"=SUM(O4:O{tot_r-1})")
        ws2.cell(row=tot_r, column=16, value=f"=SUM(P4:P{tot_r-1})")
        _style_table(ws2, 3, tot_r, len(iso_h), status_col=17, has_total_row=True)

    # -------------------------------------------------------------------------
    # Sheet 4: Combined, Strap & Strip Footings
    # -------------------------------------------------------------------------
    if combined_res or strap_res or cont_strip_res or wall_strip_res:
        ws3 = wb.create_sheet("Combined Strap & Strip")
        ws3["A1"] = "COMBINED, STRAP (CANTILEVER) & STRIP FOOTING DESIGN SUMMARY"
        ws3["A1"].font = TITLE_FONT
        cs_h = ["Type", "Dimensions", "Max q_SLS / q_Rd (kPa)", "Top Rebar", "Bottom Rebar", "Transverse Rebar", "Shear / Links", "Max Punching Util", "Concrete (m3)", "Steel (kg)", "Status"]
        for c, h in enumerate(cs_h, start=1):
            ws3.cell(row=3, column=c, value=h)
        row_i = 4
        if combined_res:
            max_p = max((p.ratio for p in combined_res.punching_results.values()), default=0.0)
            vals = [
                f"Combined ({','.join(s.label for s in combined_res.supports)})",
                f"{combined_res.L_long:.2f} x {combined_res.B_trans:.2f} x {combined_res.h:.2f} m",
                f"{combined_res.geotech.q_max_trapezoid:.1f} / {combined_res.geotech.q_rd:.1f}",
                combined_res.flex_long_top.layout_str, combined_res.flex_long_bot.layout_str,
                combined_res.flex_trans_bot.layout_str,
                f"Util={combined_res.one_way_shear.ratio:.2f} | {combined_res.one_way_shear.link_layout_str}",
                round(max_p, 3), combined_res.concrete_vol_m3, combined_res.steel_weight_kg, combined_res.status,
            ]
            for c, v in enumerate(vals, start=1):
                ws3.cell(row=row_i, column=c, value=v)
            row_i += 1
        if strap_res:
            vals = [
                f"Strap ({strap_res.sup_ext.label}-{strap_res.sup_int.label})",
                f"F1:{strap_res.L1_long:.1f}x{strap_res.B1_trans:.1f}x{strap_res.h1:.2f} | F2:{strap_res.L2_long:.1f}x{strap_res.B2_trans:.1f}x{strap_res.h2:.2f} | Beam:{strap_res.b_strap:.2f}x{strap_res.h_strap:.2f}",
                f"F1:{strap_res.geo_pad1.q_max_trapezoid:.0f}/{strap_res.geo_pad1.q_rd:.0f} | F2:{strap_res.geo_pad2.q_max_trapezoid:.0f}/{strap_res.geo_pad2.q_rd:.0f}",
                f"Strap Top: {strap_res.flex_strap_top.layout_str}",
                f"Strap Bot: {strap_res.flex_strap_bot.layout_str}",
                f"F1:{strap_res.flex_pad1_trans.layout_str} | F2:{strap_res.flex_pad2_trans.layout_str}",
                f"Strap Links: {strap_res.shear_strap.link_layout_str}",
                round(max(strap_res.punch_pad1.ratio, strap_res.punch_pad2.ratio), 3),
                strap_res.concrete_vol_m3, strap_res.steel_weight_kg, strap_res.status,
            ]
            for c, v in enumerate(vals, start=1):
                ws3.cell(row=row_i, column=c, value=v)
            row_i += 1
        if cont_strip_res:
            max_p = max((p.ratio for p in cont_strip_res.punching_results.values()), default=0.0)
            vals = [
                f"Winkler Strip ({','.join(s.label for s in cont_strip_res.supports)})",
                f"{cont_strip_res.L_total:.2f} x {cont_strip_res.B_width:.2f} x {cont_strip_res.h_depth:.2f} m",
                f"{cont_strip_res.q_max_sls_kPa:.1f} / {cont_strip_res.q_rd_uls_kPa:.1f}",
                cont_strip_res.flex_long_top.layout_str, cont_strip_res.flex_long_bot.layout_str,
                cont_strip_res.flex_trans_bot.layout_str,
                f"Util={cont_strip_res.one_way_shear.ratio:.2f} | {cont_strip_res.one_way_shear.link_layout_str}",
                round(max_p, 3), cont_strip_res.concrete_vol_m3, cont_strip_res.steel_weight_kg, cont_strip_res.status,
            ]
            for c, v in enumerate(vals, start=1):
                ws3.cell(row=row_i, column=c, value=v)
            row_i += 1
        if wall_strip_res:
            vals = [
                "Wall Strip (per 1.0 m)",
                f"1.00 x {wall_strip_res.B:.2f} x {wall_strip_res.h:.2f} m",
                f"{wall_strip_res.geotech.q_max_trapezoid:.1f} / {wall_strip_res.geotech.q_rd:.1f}",
                "N/A", wall_strip_res.flex_long_dist.layout_str, wall_strip_res.flex_trans.layout_str,
                f"Util={wall_strip_res.one_way_shear.ratio:.2f}",
                "N/A", wall_strip_res.concrete_vol_per_m, wall_strip_res.steel_kg_per_m, wall_strip_res.status,
            ]
            for c, v in enumerate(vals, start=1):
                ws3.cell(row=row_i, column=c, value=v)
            row_i += 1
        _style_table(ws3, 3, row_i - 1, len(cs_h), status_col=11)

    # -------------------------------------------------------------------------
    # Sheet 5: Mat / Raft Foundation
    # -------------------------------------------------------------------------
    if mat_res:
        ws4 = wb.create_sheet("Mat Foundation")
        ws4["A1"] = "MAT / RAFT FOUNDATION DESIGN (2D MINDLIN WINKLER FEM + WOOD-ARMER)"
        ws4["A1"].font = TITLE_FONT
        mat_rows = [
            ("Item", "Design Value", "Check / Notes"),
            ("Mat Plan Dimensions (B_x x L_y)", f"{mat_res.B_x:.2f} m x {mat_res.L_y:.2f} m", f"Area = {mat_res.B_x*mat_res.L_y:.2f} m2"),
            ("Mat Slab Thickness h_mat", f"{mat_res.h_mat:.2f} m ({int(mat_res.h_mat*1000)} mm)", "Auto-sized for EC2 Punching Shear"),
            ("Rigid EC7 Bearing Utilization", f"{mat_res.geotech_rigid.bearing_ratio:.3f}", f"q_Ed={mat_res.geotech_rigid.q_ed_uniform:.1f} vs q_Rd={mat_res.geotech_rigid.q_rd:.1f} kPa"),
            ("2D FEM Soil Bearing Pressure (SLS)", f"Min={mat_res.min_q_sls_kPa:.1f} / Max={mat_res.max_q_sls_kPa:.1f} kPa", "No Uplift" if mat_res.min_q_sls_kPa >= 0 else "UPLIFT DETECTED"),
            ("2D FEM Settlement (SLS)", f"Max={mat_res.max_settlement_mm:.2f} mm | Diff={mat_res.diff_settlement_mm:.2f} mm", f"Limit = {soil.settlement_limit_mm} mm"),
            ("Bottom Base Mesh X / Peak Strip X", f"{mat_res.base_mesh_bot_x.layout_str}  |  Peak: {mat_res.peak_bot_x.layout_str}", f"Max M_x,bot = {mat_res.peak_bot_x.M_ed_kNm:.1f} kNm/m"),
            ("Bottom Base Mesh Y / Peak Strip Y", f"{mat_res.base_mesh_bot_y.layout_str}  |  Peak: {mat_res.peak_bot_y.layout_str}", f"Max M_y,bot = {mat_res.peak_bot_y.M_ed_kNm:.1f} kNm/m"),
            ("Top Base Mesh X / Peak Strip X", f"{mat_res.base_mesh_top_x.layout_str}  |  Peak: {mat_res.peak_top_x.layout_str}", f"Max M_x,top = {mat_res.peak_top_x.M_ed_kNm:.1f} kNm/m"),
            ("Top Base Mesh Y / Peak Strip Y", f"{mat_res.base_mesh_top_y.layout_str}  |  Peak: {mat_res.peak_top_y.layout_str}", f"Max M_y,top = {mat_res.peak_top_y.M_ed_kNm:.1f} kNm/m"),
            ("Concrete Volume / Est. Rebar Weight", f"{mat_res.concrete_vol_m3:.2f} m3  |  {mat_res.steel_weight_kg:.1f} kg", f"{mat_res.steel_weight_kg/max(mat_res.concrete_vol_m3,0.1):.1f} kg/m3"),
        ]
        for idx, row in enumerate(mat_rows, start=3):
            for c, v in enumerate(row, start=1):
                ws4.cell(row=idx, column=c, value=v)
        _style_table(ws4, 3, 3 + len(mat_rows) - 1, 3)

        p_start = 3 + len(mat_rows) + 2
        ws4.cell(row=p_start - 1, column=1, value="MAT PUNCHING SHEAR VERIFICATION AT EVERY COLUMN (EN 1992-1-1 §6.4.4)").font = BOLD_FONT
        p_h = ["Column", "V_Ed (kN)", "beta", "v_Ed,u0 (MPa)", "v_Rd,max (MPa)", "Crit a/d", "v_Ed,crit (MPa)", "v_Rd,crit (MPa)", "Util Ratio", "Status"]
        for c, h in enumerate(p_h, start=1):
            ws4.cell(row=p_start, column=c, value=h)
        for idx, (lbl, pr) in enumerate(mat_res.punching_results.items(), start=p_start + 1):
            vals = [
                lbl, round(pr.V_ed_total_kN, 1), round(pr.beta, 2),
                round(pr.v_ed_u0_MPa, 2), round(pr.v_rd_max_MPa, 2),
                round(pr.critical_a_over_d, 1),
                round(pr.v_ed_crit_MPa, 3), round(pr.v_rd_crit_MPa, 3),
                round(pr.ratio, 3), "PASS" if pr.punching_ok else "FAIL",
            ]
            for c, v in enumerate(vals, start=1):
                ws4.cell(row=idx, column=c, value=v)
        _style_table(ws4, p_start, p_start + len(mat_res.punching_results), len(p_h), status_col=10)

    # -------------------------------------------------------------------------
    # Sheet 6: Bar Bending Schedule (BBS) with Live Excel Formulas & Chart
    # -------------------------------------------------------------------------
    if bbs_rows is None:
        bbs_rows = collect_all_bbs_rows(
            mat, isolated_list, combined_res, strap_res, wall_strip_res, cont_strip_res, mat_res
        )

    if bbs_rows:
        ws5 = wb.create_sheet("Bar Bending Schedule")
        ws5["A1"] = "BAR BENDING SCHEDULE (BBS) — BS 8666 / ISO 3766 / EN 1992-1-1"
        ws5["A1"].font = TITLE_FONT
        bbs_h = [
            "Member", "Bar Mark", "Type/Size", "Dia (mm)", "Shape Code",
            "No. Mbr", "Bars/Mbr", "Total Bars", "A (mm)", "B (mm)", "C (mm)",
            "Cut Len (mm)", "Total Len (m)", "Unit Wt (kg/m)", "Total Wt (kg)", "Location / Notes"
        ]
        for c, h in enumerate(bbs_h, start=1):
            ws5.cell(row=3, column=c, value=h)

        for idx, r in enumerate(bbs_rows, start=4):
            ws5.cell(row=idx, column=1, value=r.member)
            ws5.cell(row=idx, column=2, value=r.bar_mark)
            ws5.cell(row=idx, column=3, value=r.steel_type)
            ws5.cell(row=idx, column=4, value=r.dia_mm)
            ws5.cell(row=idx, column=5, value=r.shape_code)
            ws5.cell(row=idx, column=6, value=r.n_members)
            ws5.cell(row=idx, column=7, value=r.bars_per_member)
            ws5.cell(row=idx, column=8, value=f"=F{idx}*G{idx}")
            ws5.cell(row=idx, column=9, value=r.dim_A_mm)
            ws5.cell(row=idx, column=10, value=r.dim_B_mm)
            ws5.cell(row=idx, column=11, value=r.dim_C_mm)
            ws5.cell(row=idx, column=12, value=r.cut_length_mm)
            ws5.cell(row=idx, column=13, value=f"=ROUND(H{idx}*L{idx}/1000,2)")
            ws5.cell(row=idx, column=14, value=r.unit_mass_kg_m)
            ws5.cell(row=idx, column=15, value=f"=ROUND(M{idx}*N{idx},2)")
            ws5.cell(row=idx, column=16, value=r.location_notes)

        last_bbs = 3 + len(bbs_rows)
        tot_bbs = last_bbs + 1
        ws5.cell(row=tot_bbs, column=1, value="TOTAL (ALL SCHEDULED MEMBERS)")
        ws5.cell(row=tot_bbs, column=8, value=f"=SUM(H4:H{last_bbs})")
        ws5.cell(row=tot_bbs, column=13, value=f"=SUM(M4:M{last_bbs})")
        ws5.cell(row=tot_bbs, column=15, value=f"=SUM(O4:O{last_bbs})")
        _style_table(ws5, 3, tot_bbs, len(bbs_h), has_total_row=True)

        # Diameter-wise Summary Table using SUMIF formulas
        _, sum_df = build_bbs_dataframe(bbs_rows)
        s_start = tot_bbs + 3
        ws5.cell(row=s_start - 1, column=1, value="REINFORCEMENT WEIGHT SUMMARY BY BAR DIAMETER").font = TITLE_FONT
        sum_h = ["Bar Dia (mm)", "Total Bars", "Total Length (m)", "Net Weight (kg)", "Weight +5% Waste (kg)", "Order Tonnage (t)"]
        for c, h in enumerate(sum_h, start=1):
            ws5.cell(row=s_start, column=c, value=h)

        for j, (_, srow) in enumerate(sum_df.iterrows(), start=s_start + 1):
            dia = int(srow["Dia (mm)"])
            ws5.cell(row=j, column=1, value=dia)
            ws5.cell(row=j, column=2, value=f"=SUMIF($D$4:$D${last_bbs},A{j},$H$4:$H${last_bbs})")
            ws5.cell(row=j, column=3, value=f"=ROUND(SUMIF($D$4:$D${last_bbs},A{j},$M$4:$M${last_bbs}),2)")
            ws5.cell(row=j, column=4, value=f"=ROUND(SUMIF($D$4:$D${last_bbs},A{j},$O$4:$O${last_bbs}),2)")
            ws5.cell(row=j, column=5, value=f"=ROUND(D{j}*1.05,2)")
            ws5.cell(row=j, column=6, value=f"=ROUND(E{j}/1000,3)")

        s_tot = s_start + len(sum_df) + 1
        ws5.cell(row=s_tot, column=1, value="GRAND TOTAL")
        ws5.cell(row=s_tot, column=2, value=f"=SUM(B{s_start+1}:B{s_tot-1})")
        ws5.cell(row=s_tot, column=3, value=f"=SUM(C{s_start+1}:C{s_tot-1})")
        ws5.cell(row=s_tot, column=4, value=f"=SUM(D{s_start+1}:D{s_tot-1})")
        ws5.cell(row=s_tot, column=5, value=f"=SUM(E{s_start+1}:E{s_tot-1})")
        ws5.cell(row=s_tot, column=6, value=f"=SUM(F{s_start+1}:F{s_tot-1})")
        _style_table(ws5, s_start, s_tot, len(sum_h), has_total_row=True)

        # Embed Bar Chart of Rebar Weight by Diameter
        if len(sum_df) >= 1:
            chart = BarChart()
            chart.type = "col"
            chart.title = "Scheduled Rebar Weight by Diameter (kg, incl. 5% waste)"
            chart.y_axis.title = "Weight (kg)"
            chart.x_axis.title = "Bar Diameter (mm)"
            data_ref = Reference(ws5, min_col=5, min_row=s_start, max_row=s_tot - 1)
            cats_ref = Reference(ws5, min_col=1, min_row=s_start + 1, max_row=s_tot - 1)
            chart.add_data(data_ref, titles_from_data=True)
            chart.set_categories(cats_ref)
            chart.legend = None
            chart.width = 16
            chart.height = 9
            ws5.add_chart(chart, f"H{s_start}")

    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def export_foundation_dxf(
    isolated_list: Optional[List[IsolatedFootingDesign]] = None,
    combined_res: Optional[CombinedFootingDesign] = None,
    strap_res: Optional[StrapFootingDesign] = None,
    wall_strip_res: Optional[WallStripFootingDesign] = None,
    cont_strip_res: Optional[ContinuousStripWinklerDesign] = None,
    mat_res: Optional[MatFoundationDesign] = None,
    cover_m: float = 0.05,
) -> bytes:
    """Wrapper invoking detailed plans & cross-sections AutoCAD DXF generator."""
    return export_detailed_foundation_dxf(
        isolated_list=isolated_list,
        combined_res=combined_res,
        strap_res=strap_res,
        wall_strip_res=wall_strip_res,
        cont_strip_res=cont_strip_res,
        mat_res=mat_res,
        cover_m=cover_m,
    )
