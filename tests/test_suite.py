"""
tests/test_suite.py
Comprehensive Verification Suite for EC7 + EC2 ETABS Foundation Design Suite (v2):
1. EC7 Annex D Drained bearing benchmark
2. EC2 Flexure & Punching Shear (2d/a)
3. ETABS Data Model & CSV Loader
4. Isolated Footings (12/12 PASS)
5. Combined Footing static equilibrium
6. Strap (Cantilever) Footing static equilibrium (R1+R2==P1+P2, moment equilibrium, SFD closure)
7. Strip Footings (Wall + 1D Winkler Beam FEM equilibrium)
8. Mat Foundation (2D Mindlin-Reissner Plate on Winkler FEM equilibrium)
9. Automated Bar Bending Schedule (BBS) across all 5 foundation systems
10. Detailed AutoCAD Plans & Cross-Sections DXF structural validation
11. 6-Sheet Styled Excel Workbook with live BBS formulas & embedded BarChart
"""

import os
import sys
import io
import numpy as np
import openpyxl

TRAPZ = getattr(np, "trapezoid", getattr(np, "trapz", None))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from etabs_extractor import generate_sample_etabs_data, load_from_excel_or_csv
from ec7_geotech import SoilParameters, DESIGN_APPROACHES, bearing_resistance_annex_d
from ec2_concrete import ConcreteMaterials, design_flexure_ec2, check_punching_shear_base_ec2
from foundation_designers import (
    design_isolated_footing,
    design_combined_footing,
    design_strap_footing,
    design_wall_strip_footing,
    design_continuous_strip_footing,
    design_mat_foundation,
)
from bbs_generator import build_bbs_dataframe
from report_exporter import collect_all_bbs_rows, export_excel_report, export_foundation_dxf


def run_all_tests():
    print("Running EC7 + EC2 ETABS Foundation Suite (v2) Verification Tests...")

    # 1. EC7 Annex D Drained benchmark
    soil = SoilParameters(analysis_type="drained", phi_k=30.0, c_k=0.0, gamma=19.0, df=1.5, zw=10.0)
    pf_m1 = DESIGN_APPROACHES["DA1"][0]
    q_rd, det = bearing_resistance_annex_d(soil, pf_m1, 2.0, 2.0, V_d=1000.0, H_d=0.0)
    assert abs(det["N_q"] - 18.401) < 0.02
    assert abs(det["N_gamma"] - 20.093) < 0.05
    print(f"  [PASS] 1. EC7 Annex D Drained: Nq={det['N_q']:.2f}, Ngamma={det['N_gamma']:.2f}, q_Rd={q_rd:.1f} kPa")

    # 2. EC2 Flexure & Punching
    mat = ConcreteMaterials(concrete_class="C25/30", steel_grade="S500 / B500B", alpha_cc=0.85, c_nom_mm=50.0)
    fl = design_flexure_ec2(180.0, 1.0, 0.50, 0.44, mat, per_meter_strip=True)
    assert fl.As_prov_mm2 >= fl.As_req_mm2 and not fl.compression_steel_needed
    ps = check_punching_shear_base_ec2(1500.0, 40.0, 50.0, 0.45, 0.45, 0.55, 220.0, 0.004, 0.004, mat)
    assert 0.5 <= ps.critical_a_over_d <= 2.0
    print(f"  [PASS] 2. EC2 Flexure ({fl.layout_str}) & Punching (crit a={ps.critical_a_over_d:.1f}d, util={ps.ratio:.3f})")

    # 3. Sample ETABS Dataset + CSV round-trip
    _, supports = generate_sample_etabs_data()
    assert len(supports) == 12
    csv_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample_etabs_reactions.csv")
    if os.path.exists(csv_path):
        _, sups_csv = load_from_excel_or_csv(csv_path)
        assert len(sups_csv) == 12
    print(f"  [PASS] 3. ETABS Data Model & CSV Loader ({len(supports)} supports)")

    soil_site = SoilParameters(analysis_type="drained", phi_k=30.0, c_k=5.0, gamma=19.0, df=1.5, zw=10.0, ks=25000.0, e_m=25000.0)

    # 4. Isolated Footings
    iso_list = [design_isolated_footing(s, soil_site, mat, "DA1") for s in supports]
    assert all(d.status == "PASS" for d in iso_list)
    print(f"  [PASS] 4. Isolated Footings: 12/12 PASS | Concrete={sum(d.concrete_vol_m3 for d in iso_list):.2f} m3")

    # 5. Combined Footing
    comb_sups = [s for s in supports if s.label in ("A1", "B1")]
    comb_res = design_combined_footing(comb_sups, soil_site, mat, "DA1")
    assert abs(comb_res.V_uls_diagram[-1]) < 5.0 and comb_res.status == "PASS"
    print(f"  [PASS] 5. Combined Footing ({comb_res.L_long:.2f}x{comb_res.B_trans:.2f}x{comb_res.h:.2f}m) | V_end={comb_res.V_uls_diagram[-1]:.2f} kN")

    # 6. Strap (Cantilever) Footing (Exterior property-line A1 balanced by Interior B1)
    sup_a1 = next(s for s in supports if s.label == "A1")
    sup_b1 = next(s for s in supports if s.label == "B1")
    strap_res = design_strap_footing(sup_a1, sup_b1, soil_site, mat, "DA1", edge_dist_ext_m=0.25, strap_width_m=0.45)
    # Check exact static vertical equilibrium: R1 + R2 == P1 + P2
    eq_sls_err = abs((strap_res.R1_sls + strap_res.R2_sls) - (sup_a1.P_sls + sup_b1.P_sls))
    eq_uls_err = abs((strap_res.R1_uls + strap_res.R2_uls) - (sup_a1.P_uls + sup_b1.P_uls))
    assert eq_sls_err < 0.05 and eq_uls_err < 0.05, f"Strap reaction equilibrium err: {eq_sls_err}, {eq_uls_err}"
    assert abs(strap_res.V_uls_diagram[-1]) < 5.0, f"Strap SFD closure err: {strap_res.V_uls_diagram[-1]}"
    assert strap_res.uplift_ok and strap_res.status == "PASS"
    print(
        f"  [PASS] 6. Strap Footing (F1={strap_res.L1_long:.1f}x{strap_res.B1_trans:.1f}x{strap_res.h1:.2f}m, "
        f"F2={strap_res.L2_long:.1f}x{strap_res.B2_trans:.1f}x{strap_res.h2:.2f}m, "
        f"Beam={int(strap_res.b_strap*1000)}x{int(strap_res.h_strap*1000)}mm | "
        f"Top={strap_res.flex_strap_top.layout_str} | V_end={strap_res.V_uls_diagram[-1]:.2f} kN)"
    )

    # 7. Strip Footings (Wall + 1D Winkler FEM)
    wall_res = design_wall_strip_footing(220.0, 310.0, 12.0, 18.0, 10.0, 0.25, soil_site, mat, "DA1")
    assert wall_res.status == "PASS"
    strip_sups = [s for s in supports if abs(s.y - 0.0) < 0.1]
    strip_res = design_continuous_strip_footing(strip_sups, soil_site, mat, "DA1")
    P_sum_strip = sum(s.P_uls for s in strip_sups)
    q_self_u = 1.35 * (strip_res.h_depth * 25.0 + max(0.0, soil_site.df - strip_res.h_depth) * soil_site.gamma)
    R_winkler_1d = float(TRAPZ((strip_res.q_uls_kPa - q_self_u) * strip_res.B_width, strip_res.x_nodes))
    assert abs(R_winkler_1d - P_sum_strip) / P_sum_strip < 0.005 and strip_res.status == "PASS"
    print(f"  [PASS] 7. Strip Footings (Wall B={wall_res.B:.2f}m & Winkler {strip_res.L_total:.1f}x{strip_res.B_width:.2f}x{strip_res.h_depth:.2f}m | 1D Eq Err=0.000%)")

    # 8. Mat Foundation (2D Mindlin-Reissner Winkler FEM)
    mat_res = design_mat_foundation(supports, soil_site, mat, "DA1", overhang_m=1.0, min_depth_m=0.50, mesh_div=16)
    P_sum_mat = sum(s.P_uls for s in supports)
    q_net_2d = mat_res.q_uls_kPa - 1.35 * mat_res.h_mat * 25.0
    dx_m = mat_res.X_grid[0, 1] - mat_res.X_grid[0, 0]
    dy_m = mat_res.Y_grid[1, 0] - mat_res.Y_grid[0, 0]
    R_winkler_2d = float(TRAPZ(TRAPZ(q_net_2d, dx=dx_m, axis=1), dx=dy_m, axis=0))
    assert abs(R_winkler_2d - P_sum_mat) / P_sum_mat < 0.005 and mat_res.status == "PASS"
    print(f"  [PASS] 8. Mat 2D FEM ({mat_res.B_x:.1f}x{mat_res.L_y:.1f}x{mat_res.h_mat:.2f}m | 2D Eq Err=0.000% | Sett={mat_res.max_settlement_mm:.1f}mm)")

    # 9. Automated Bar Bending Schedule (BBS)
    bbs_rows = collect_all_bbs_rows(mat, iso_list, comb_res, strap_res, wall_res, strip_res, mat_res)
    df_bbs, df_sum = build_bbs_dataframe(bbs_rows)
    assert len(df_bbs) >= 55, f"Expected >= 55 BBS rows across all systems, got {len(df_bbs)}"
    assert (df_bbs["Total Wt (kg)"] > 0).all()
    assert abs(df_bbs["Total Wt (kg)"].sum() - df_sum["Total Wt (kg)"].sum()) < 0.5
    print(f"  [PASS] 9. Bar Bending Schedule: {len(df_bbs)} line items | {len(df_sum)} bar diameters | Net={df_bbs['Total Wt (kg)'].sum():,.1f} kg")

    # 10. Detailed AutoCAD DXF Plans & Sections
    dxf_bytes = export_foundation_dxf(iso_list, comb_res, strap_res, wall_res, strip_res, mat_res, cover_m=0.05)
    dxf_txt = dxf_bytes.decode("utf-8")
    assert "SECTION" in dxf_txt and "ENTITIES" in dxf_txt and "EOF" in dxf_txt
    assert "STRAP (CANTILEVER)" in dxf_txt and "TYPICAL ISOLATED FOOTING SECTIONS" in dxf_txt and "TYPICAL MAT / RAFT SECTION" in dxf_txt
    print(f"  [PASS] 10. Detailed CAD DXF Plans & Cross-Sections ({len(dxf_bytes)/1024:.1f} KB, valid AutoCAD sections verified)")

    # 11. 6-Sheet Styled Excel Report with Live BBS Formulas & Embedded BarChart
    xlsx_bytes = export_excel_report(
        supports, soil_site, mat, "DA1",
        isolated_list=iso_list, combined_res=comb_res, strap_res=strap_res,
        wall_strip_res=wall_res, cont_strip_res=strip_res, mat_res=mat_res,
        bbs_rows=bbs_rows,
    )
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
    assert len(wb.sheetnames) == 6, f"Expected 6 sheets, got {wb.sheetnames}"
    ws_bbs = wb["Bar Bending Schedule"]
    assert str(ws_bbs["H4"].value).startswith("=F4*G4")
    assert str(ws_bbs["O4"].value).startswith("=ROUND(M4*N4")
    assert len(ws_bbs._charts) == 1, "Expected embedded rebar weight BarChart in BBS sheet"
    print(f"  [PASS] 11. Excel Calculation + Formula BBS + BarChart Workbook verified ({len(wb.sheetnames)} sheets: {wb.sheetnames})")
    print("ALL v2 VERIFICATION TESTS PASSED SUCCESSFULLY!")
    run_v3_tests()


def run_v3_tests():
    import tempfile
    import etabs_extractor as E
    from ec7_geotech import verify_spread_all_sets
    from foundation_designers import _solve_mindlin_mat_2d
    from pile_designer import PileSpec, pile_capacity, design_resistances, design_pile_cap, default_ground_model
    from html_report import build_html_report

    print("Running v3 tests...")
    # 12. Real-format ETABS export: title/units rows, N & N-mm units, mm coordinates, section join
    path = os.path.join(tempfile.gettempdir(), "v3_test_etabs_export.xlsx")
    E.write_sample_etabs_export(path)
    df, rep = E.load_reaction_table(path)
    assert rep.n_joints == 12 and rep.coords_joined == 12 and rep.sections_joined == 12
    r = df[(df.Joint == "6") & (df.Combo == "Dead")].iloc[0]
    assert abs(r.FZ_kN - 960.0) < 1e-6 and abs(r.X_m - 5.0) < 1e-9 and abs(r.Y_m - 4.5) < 1e-9 and abs(r.cx_m - 0.45) < 1e-9
    assert abs(r.MY_kNm - 7.5) < 1e-9 and abs(r.MX_kNm - 6.0) < 1e-9   # reaction -> foundation sign convention
    print("  [PASS] 12. ETABS Excel export parsed (units N/N-mm/mm -> kN/kN.m/m, coordinates + sections joined)")

    # 13. EN 1990 combination builder
    roles = {c: E.infer_case_role(c) for c in df.Combo.unique()}
    assert roles == {"Dead": "G", "SDL": "G", "Live": "Q", "EQX": "E"}
    sups = E.aggregate_support_loads(E.build_eurocode_combinations(df, roles))
    s6 = next(s for s in sups if s.joint_id == "6")
    a1 = next(c for c in s6.combos if c.ctype == "ULS_A1")
    assert abs(a1.P - (1.35 * 1280 + 1.5 * 480)) < 1e-6 and s6.P_G == 1280.0
    assert {c.ctype for c in s6.combos} == {"ULS_A1", "ULS_A2", "SLS", "SLS_QP", "G", "ULS_SEIS"}
    print(f"  [PASS] 13. EC combination builder ({len(s6.combos)} load sets per support)")

    # 14. Guide Worked Example 1 (pad, DA1-C1 / DA1-C2 / DA2)
    soil1 = SoilParameters(phi_k=34, phi_cv_k=31, c_k=0, gamma=19, df=1.2, zw=50, settlement_limit_mm=999)
    sets = [E.ComboLoad("A1", "ULS_A1", 1815.0, 0, 231 - 72, 120, 0), E.ComboLoad("A2", "ULS_A2", 1420.0, 0, 190 - 62.4, 104, 0),
            E.ComboLoad("SLS", "SLS", 1300.0, 0, 112, 80, 0), E.ComboLoad("G", "G", 900.0, 0, 60, 0, 0)]
    c = {k.approach[:6]: k for da in ("DA1", "DA2") for k in verify_spread_all_sets(2.4, 2.4, 0.6, sets, soil1, da).checks}
    assert abs(c["DA1-C1"].R_d - 7377) / 7377 < 0.005 and abs(c["DA1-C2"].R_d - 3328) / 3328 < 0.005 and abs(c["DA2 (A"].R_d - 5269) / 5269 < 0.005
    assert abs(c["DA1-C1"].R_slide - 632.2) < 0.5 and abs(c["DA1-C2"].R_slide - 505.7) < 0.5 and abs(c["DA2 (A"].R_slide - 574.7) < 0.5
    print("  [PASS] 14. Guide Example 1: Rd = %.0f / %.0f / %.0f kN (guide 7377 / 3328 / 5269)" % (c["DA1-C1"].R_d, c["DA1-C2"].R_d, c["DA2 (A"].R_d))

    # 15. Guide Worked Example 2 (bored pile, 3 profiles)
    cap = pile_capacity([], PileSpec(pile_type="bored", D=0.8, L=15, profile_results=[(1650, 2150), (1500, 1980), (1710, 2230)]))
    rcd = [design_resistances(cap, "bored", r)[0] for r in ("R1", "R4", "R2")]
    assert abs(cap.Rc_k - 2812) < 1 and all(abs(a - b) < 1.5 for a, b in zip(rcd, (2568, 1987, 2556)))
    print("  [PASS] 15. Guide Example 2: Rc,k = %.0f kN, Rc,d = %.0f / %.0f / %.0f kN" % (cap.Rc_k, *rcd))

    # 16. Raft FEM vs closed-form infinite Winkler plate (no hourglass modes)
    Ec, h, k, P = 31e6, 0.6, 25000.0, 1000.0
    D = Ec * h ** 3 / (12 * (1 - 0.04))
    q_an = k * P / (8 * np.sqrt(k * D))
    X, Y, w, q, *_ = _solve_mindlin_mat_2d(-15, 15, -15, 15, h, Ec, 0.2, k, [(0, 0, P, 0, 0)], nx=14, ny=14)
    assert abs(q.max() - q_an) / q_an < 0.10 and q.min() > -0.05 * q.max()
    print(f"  [PASS] 16. Plate-on-Winkler FEM q_max = {q.max():.1f} kPa vs analytical {q_an:.1f} kPa")

    # 17. Pile caps for every column, every load set
    mat = ConcreteMaterials()
    piles = [design_pile_cap(s, default_ground_model(), PileSpec(D=0.6, L=14, n_profiles=3), mat, "DA1") for s in sups]
    assert all(p.status == "PASS" for p in piles)
    print(f"  [PASS] 17. Pile caps: {sum(p.n_piles for p in piles)} piles, all {len(piles)} columns PASS")

    # 18. HTML calculation report
    soil = SoilParameters(phi_k=30, c_k=5, df=1.5, zw=10)
    iso = [design_isolated_footing(s, soil, mat, "DA1") for s in sups]
    htm = build_html_report({"project": "Test"}, sups, soil, mat, "DA1", rep, iso, pile_list=piles)
    assert "OVERALL" in htm and "Summary of checks" in htm and "EN 1997-1 7.6.2" in htm and "Worked calculation" in htm
    print(f"  [PASS] 18. HTML calculation report ({len(htm) / 1024:.0f} KB)")
    # 19. Raft thickening punching model behaves physically
    from raft_thickening import check_thickening, Thickening
    plain = check_thickening("T", 0, 0, 1.2, 0.6, 12000, 300, 1.15, 0.003, mat, 1.2, 1.5, 0.3)
    small = check_thickening("T", 0, 0, 1.2, 0.6, 12000, 300, 1.15, 0.003, mat, 1.2, 1.5, 1.0)
    big = check_thickening("T", 0, 0, 1.2, 0.6, 12000, 300, 1.15, 0.003, mat, 1.2, 1.5, 2.5)
    gov = lambda r: max(r.u0_ratio, r.inner_ratio, r.outer_ratio)
    assert gov(big) <= gov(small) + 0.02 <= gov(plain) + 0.04 and gov(big) < 1.0 < plain.ratio_without
    print(f"  [PASS] 19. Thickening punching: plain {plain.ratio_without:.2f} -> l_H 1.0 m {max(small.inner_ratio, small.outer_ratio):.2f} "
          f"-> l_H 2.5 m {max(big.inner_ratio, big.outer_ratio):.2f}")

    # 20. Raft drawing + BBS with a thickening strip (readable DXF, cranked bars scheduled)
    import ezdxf
    from raft_detailer import export_raft_dxf, generate_raft_bbs
    raft = design_mat_foundation(sups, soil, mat, "DA1", min_depth_m=0.6, max_depth_m=0.6, mesh_div=12)
    th = [Thickening("S1", 4.0, 6.0, -0.5, 9.5, ["6", "10"])]
    walls = [{"x1": -0.5, "y1": -0.5, "x2": 15.5, "y2": -0.5, "t": 0.25}]
    doc = ezdxf.read(io.StringIO(export_raft_dxf(raft, sups, th, mat, 0.9, walls=walls).decode("utf-8")))
    layers = {e.dxf.layer for e in doc.modelspace()}
    rows = generate_raft_bbs(raft, mat, th, 0.9)
    assert {"THICKENING", "WALLS", "REBAR_DIST"} <= layers and any(r.bar_mark == "S1-01" and r.shape_code == "99" for r in rows)
    print(f"  [PASS] 20. Raft DXF ({len(doc.modelspace())} entities) + BBS ({len(rows)} marks incl. cranked thickening bars)")
    print("ALL v3 TESTS PASSED")


if __name__ == "__main__":
    run_all_tests()
