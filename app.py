"""
app.py
Eurocode 7 (EN 1997-1) & Eurocode 2 (EN 1992-1-1) ETABS Foundation Design Suite (v3).
Supports:
- Isolated, Combined, Strap (Cantilever), Strip (Wall & Winkler FEM), and Mat (2D Mindlin FEM)
- Automated BS 8666 / EC2 Bar Bending Schedule (BBS)
- Detailed Plans & Cross-Sections AutoCAD DXF Generator
Launch with: streamlit run app.py
"""

import streamlit as st
import pandas as pd
import numpy as np
import plotly.graph_objects as go
import plotly.express as px

import io
import os
import tempfile

from etabs_extractor import (
    ETABSExtractor, SupportLoad, generate_sample_etabs_data, load_reaction_table,
    aggregate_support_loads, build_eurocode_combinations, infer_case_role, ComboFactors,
    COMBO_TYPES, LOAD_ROLES, ImportReport, write_sample_etabs_export,
)
from pile_designer import PileSpec, SoilLayer, design_pile_cap, pile_capacity, default_ground_model
from html_report import build_html_report
from raft_thickening import design_thickenings, thickening_report_section
from raft_detailer import export_raft_dxf, generate_raft_bbs
from etabs_extractor import walls_from_text_model
from ec7_geotech import SoilParameters
from ec2_concrete import ConcreteMaterials, CONCRETE_CLASSES, STEEL_GRADES
from foundation_designers import (
    design_isolated_footing,
    design_combined_footing,
    design_strap_footing,
    design_wall_strip_footing,
    design_continuous_strip_footing,
    design_mat_foundation,
)
from bbs_generator import (
    generate_bbs_isolated,
    generate_bbs_combined,
    generate_bbs_strap,
    generate_bbs_strip,
    generate_bbs_mat,
    build_bbs_dataframe,
)
from report_exporter import export_excel_report, export_foundation_dxf

st.set_page_config(
    page_title="EC7 + EC2 ETABS Foundation Design Suite v3",
    page_icon="🏗️",
    layout="wide",
)

st.title("Eurocode 7 & Eurocode 2 — ETABS foundation design suite (v3)")
st.caption(
    "Automated CSI ETABS Base Reaction Extraction, Geotechnical/Structural Design "
    "(**Isolated, Combined, Strap, Strip, 2D FEM Raft & Piles**) checked for **every ETABS load combination**, "
    "BBS, DXF sections and a clause-referenced HTML calculation report"
)

# -----------------------------------------------------------------------------
# Session State Initialization
# -----------------------------------------------------------------------------
RESULT_KEYS = ("isolated_results", "combined_res", "strap_res", "wall_strip_res", "cont_strip_res",
               "mat_res", "pile_results", "active_bbs_rows", "thick_res")


def set_dataset(df, label: str, rep=None, keep_import: bool = False) -> None:
    """Stores a raw reaction table, rebuilds supports and clears stale design results."""
    st.session_state.df_raw = df
    if not keep_import:
        st.session_state.df_import = df
    st.session_state.supports = aggregate_support_loads(df)
    st.session_state.data_source_label = label
    if rep is not None:
        st.session_state.import_report = rep
    for k in RESULT_KEYS:
        st.session_state.pop(k, None)


if "df_raw" not in st.session_state:
    df_s, _ = generate_sample_etabs_data()
    set_dataset(df_s, "Sample G+4 RC frame model (12 columns)",
                ImportReport(source="Built-in sample", n_rows=len(df_s), n_joints=12, n_cases=df_s["Combo"].nunique()))

# -----------------------------------------------------------------------------
# Sidebar: Data Source, EC7 Soil, EC2 Concrete Parameters
# -----------------------------------------------------------------------------
with st.sidebar:
    st.header("1. ETABS Data Source")
    import importlib.util
    import platform
    LIVE_OK = platform.system() == "Windows"
    modes = ["Built-in Sample ETABS Model", "Upload ETABS Excel / CSV"]
    if LIVE_OK:
        modes.insert(1, "Live CSI ETABS COM Connection")
    src_mode = st.radio("Select Input Mode", modes)
    if not LIVE_OK:
        with st.expander("Live ETABS connection (local PC only)", icon=":material/info:"):
            st.markdown(
                "The live link uses Windows COM, so it only works when the app runs on the same Windows PC as "
                "ETABS. This web version runs on a Linux server. To get your model in here:\n\n"
                "1. On your PC, with the model open and analysed in ETABS, run "
                "`python etabs_bridge.py` (from the GitHub repo; needs `pip install comtypes pandas openpyxl`).\n"
                "2. Upload the Excel file it writes, using **Upload ETABS Excel / CSV**.\n\n"
                "Raft on soil springs (no supports)? Add `--raft-story \"1st Basement\"`. "
                "Or run the full app locally with `run_app.bat`.")
    elif importlib.util.find_spec("comtypes") is None:
        st.warning("Live ETABS link needs the comtypes package: run  pip install comtypes  and restart the app.")

    if src_mode == "Live CSI ETABS COM Connection":
        model_path_opt = st.text_input("Optional .edb path (leave blank to attach to open ETABS)", "")
        if st.button("🔌 Connect & Fetch Combos"):
            ext = ETABSExtractor()
            ok, msg = ext.connect(model_path_opt.strip() or None)
            if ok:
                st.success(msg)
                st.session_state.etabs_ext = ext
                st.session_state.etabs_combos = ext.get_load_combinations()
            else:
                st.error(msg)

        if "etabs_combos" in st.session_state and st.session_state.etabs_combos:
            combos = st.session_state.etabs_combos
            sls_sel = st.multiselect("SLS Combinations", combos, default=[c for c in combos if "SLS" in c.upper() or "SERV" in c.upper()][:2])
            uls_sel = st.multiselect("ULS Combinations", combos, default=[c for c in combos if "ULS" in c.upper() or "1.35" in c.upper() or "COMB" in c.upper()][:4])
            if st.button("📥 Extract Base Reactions from ETABS"):
                with st.spinner("Extracting joint coordinates, column sizes & base reactions..."):
                    df_ext, sups_ext = st.session_state.etabs_ext.extract_base_reactions(sls_sel, uls_sel)
                    set_dataset(df_ext, f"Live ETABS ({len(sups_ext)} supports)",
                                ImportReport(source="Live ETABS (COM)", n_rows=len(df_ext),
                                             n_joints=len(sups_ext), n_cases=df_ext["Combo"].nunique()))
                    st.success(f"Extracted {len(sups_ext)} base supports ({len(df_ext)} reaction rows).")

    elif src_mode == "Upload ETABS Excel / CSV":
        st.caption("ETABS: Display > Show Tables > Joint Reactions (+ Point Object Connectivity, "
                   "Column Object Connectivity, Frame Assignments - Section Properties, Concrete Rectangular) "
                   "> File > Export to Excel. A flat CSV also works.")
        up = st.file_uploader("ETABS table export (.xlsx / .csv / .txt)", type=["xlsx", "xls", "csv", "txt"])
        if up is not None:
            sig = f"{up.name}:{up.size}"
            if st.session_state.get("upload_sig") != sig:
                try:
                    df_u, rep_u = load_reaction_table(up)
                    st.session_state.upload_sig = sig
                    set_dataset(df_u, f"Uploaded: {up.name}", rep_u)
                except Exception as exc:
                    st.error(f"Could not read {up.name}: {exc}")
            if st.session_state.get("upload_sig") == sig:
                st.success(f"Loaded {len(st.session_state.supports)} supports. Review load sets in the ETABS data tab.")
        _tmp = os.path.join(tempfile.gettempdir(), "sample_etabs_export.xlsx")
        if not os.path.exists(_tmp):
            write_sample_etabs_export(_tmp)
        with open(_tmp, "rb") as fh:
            st.download_button("Sample ETABS export (.xlsx)", fh.read(), file_name="sample_etabs_export.xlsx",
                               icon=":material/download:")

    else:
        if st.button("Reset to sample G+4 model", icon=":material/restart_alt:"):
            df_s, _ = generate_sample_etabs_data()
            set_dataset(df_s, "Sample G+4 RC frame model (12 columns)",
                        ImportReport(source="Built-in sample", n_rows=len(df_s), n_joints=12, n_cases=df_s["Combo"].nunique()))

    st.divider()
    st.header("2. Eurocode 7 (EN 1997-1) Soil")
    design_approach = st.selectbox("Design Approach", ["DA1", "DA2", "DA3"], index=0)
    analysis_type = st.selectbox("Bearing Analysis Mode", ["drained", "undrained", "direct_allowable"], index=0)

    c1, c2 = st.columns(2)
    phi_k = c1.number_input("phi'_k (deg)", 10.0, 45.0, 30.0, 0.5)
    c_k = c2.number_input("c'_k (kPa)", 0.0, 200.0, 5.0, 1.0)
    cu_k = c1.number_input("cu_k (kPa)", 10.0, 400.0, 110.0, 5.0)
    q_allow = c2.number_input("q_allow SLS (kPa)", 50.0, 1000.0, 200.0, 10.0)
    q_relief = c1.number_input("Excavation relief (kPa)", 0.0, 500.0, 0.0, 5.0,
                               help="If the geotechnical report gives a NET allowable pressure: overburden removed at founding level. "
                                    "Net contact pressure = gross - relief is compared with q_allow.")
    q_ultf = c2.number_input("q_ult / q_allow at ULS", 1.0, 5.0, 1.5, 0.05,
                             help="Direct-allowable mode: q_Rd = factor x q_allow / gamma_R;v + relief. E.g. 3.0/1.4 = 2.14 for an allowable with FS 3.")
    gamma_s = c1.number_input("gamma (kN/m3)", 14.0, 24.0, 19.0, 0.5)
    df_m = c2.number_input("Embedment Df (m)", 0.5, 6.0, 1.5, 0.1)
    zw_m = c1.number_input("Water Table zw (m)", 0.0, 30.0, 10.0, 0.5)
    ks_val = c2.number_input("Subgrade ks (kN/m3)", 2000.0, 150000.0, 25000.0, 1000.0)
    em_val = c1.number_input("Soil Em (kPa)", 2000.0, 200000.0, 25000.0, 1000.0)
    sett_lim = c2.number_input("Max Sett (mm)", 10.0, 100.0, 25.0, 5.0)
    basement = c2.toggle("Basement above (no backfill)", value=False, help="Raft under a basement: no soil weight above the slab.")
    phi_cv = c1.number_input("phi'_cv sliding (deg)", 0.0, 40.0, 0.0, 0.5, help="Critical-state angle for base sliding (6.5.3). 0 = use phi'_k.")

    soil = SoilParameters(
        analysis_type=analysis_type, phi_k=phi_k, c_k=c_k, cu_k=cu_k,
        gamma=gamma_s, gamma_sat=gamma_s + 1.0, df=df_m, zw=zw_m,
        e_m=em_val, ks=ks_val, q_allow_sls=q_allow, settlement_limit_mm=sett_lim, phi_cv_k=phi_cv,
        q_relief_kPa=q_relief, q_ult_factor=q_ultf,
        backfill_above=not basement,
    )

    st.divider()
    st.header("3. Eurocode 2 (EN 1992-1-1) Materials")
    conc_cls = st.selectbox("Concrete Class", list(CONCRETE_CLASSES.keys()), index=1)
    steel_grd = st.selectbox("Steel Grade", list(STEEL_GRADES.keys()), index=3)
    c3, c4 = st.columns(2)
    alpha_cc = c3.number_input("alpha_cc", 0.80, 1.00, 0.85, 0.05)
    c_nom = c4.number_input("Cover c_nom (mm)", 30.0, 75.0, 50.0, 5.0)
    pref_bar = st.selectbox("Preferred Bar Dia (mm)", [12, 14, 16, 20, 25], index=2)

    mat = ConcreteMaterials(
        concrete_class=conc_cls, steel_grade=steel_grd,
        alpha_cc=alpha_cc, c_nom_mm=c_nom, preferred_bar_mm=pref_bar,
    )

supports: list[SupportLoad] = st.session_state.supports
labels_all = [s.label for s in supports if s.kind == "column"] or [s.label for s in supports]

# -----------------------------------------------------------------------------
# Main Workspace Tabs
# -----------------------------------------------------------------------------
tab_data, tab_iso, tab_comb, tab_strap, tab_strip, tab_mat, tab_pile, tab_bbs, tab_export = st.tabs([
    ":material/table: ETABS data",
    "Isolated",
    "Combined",
    "Strap",
    "Strip",
    "Raft (2D FEM)",
    "Piles",
    "Bar bending schedule",
    ":material/download: Export & report",
])

# =============================================================================
# TAB 1: ETABS MODEL DATA
# =============================================================================
with tab_data:
    st.subheader(f"Active Dataset: {st.session_state.data_source_label}")
    df_sup = pd.DataFrame([{
        "Label": s.label, "Joint": s.joint_id, "X (m)": s.x, "Y (m)": s.y,
        "cx (m)": s.cx, "cy (m)": s.cy,
        "P_SLS (kN)": round(s.P_sls, 1), "Mx_SLS": round(s.Mx_sls, 1), "My_SLS": round(s.My_sls, 1),
        "P_ULS (kN)": round(s.P_uls, 1), "Mx_ULS": round(s.Mx_uls, 1), "My_ULS": round(s.My_uls, 1),
        "Hx_ULS": round(s.Hx_uls, 1), "Hy_ULS": round(s.Hy_uls, 1),
    } for s in supports])

    col_a, col_b = st.columns([1.2, 1.0])
    with col_a:
        st.dataframe(df_sup, width="stretch", height=380)
    with col_b:
        fig_plan = px.scatter(
            df_sup, x="X (m)", y="Y (m)", size="P_ULS (kN)", color="P_ULS (kN)",
            text="Label", color_continuous_scale="Viridis",
            title="ETABS Base Column Layout & ULS Axial Loads (kN)",
        )
        fig_plan.update_traces(textposition="top center")
        fig_plan.update_yaxes(scaleanchor="x", scaleratio=1)
        st.plotly_chart(fig_plan, width="stretch")

    rep_i = st.session_state.get("import_report")
    if rep_i is not None:
        with st.container(border=True):
            st.markdown(f"**Import audit** — {rep_i.source}: {rep_i.n_joints} supports, {rep_i.n_cases} load sets/cases, "
                        f"{rep_i.n_rows} rows; coordinates {rep_i.coords_joined}/{rep_i.n_joints}, "
                        f"column sizes {rep_i.sections_joined}/{rep_i.n_joints}.")
            if rep_i.units:
                st.caption("Units converted to kN / m from: " + ", ".join(f"{k} [{v}]" for k, v in rep_i.units.items()))
            for m in rep_i.messages:
                st.warning(m)
    uplift = [s for s in supports if s.P_min < 0]
    if uplift:
        st.warning("Tension (uplift) at: " + ", ".join(f"{s.label} {s.P_min:.0f} kN" for s in uplift)
                   + ". UPL is checked and top steel is designed for these pads.", title="Uplift detected")

    df_imp = st.session_state.get("df_import", st.session_state.df_raw)
    st.subheader("Load sets: classify ETABS combinations")
    st.caption("Every set is checked on its own. SLS = characteristic, ULS_A1 = 1.35G+1.5Q type (DA1-C1/DA2/DA3), "
               "ULS_A2 = 1.0G+1.3Q (DA1-C2), ULS_SEIS = seismic, G = permanent only (sliding/uplift), IGNORE = skip.")
    cur = st.session_state.df_raw
    combo_tab = (cur.groupby("Combo", sort=False).agg(CaseType=("CaseType", "first"), ComboType=("ComboType", "first"),
                                                     Max_P_kN=("FZ_kN", "max")).reset_index())
    edited_types = st.data_editor(
        combo_tab, key="combo_type_editor", hide_index=True, disabled=["Combo", "CaseType", "Max_P_kN"],
        column_config={"ComboType": st.column_config.SelectboxColumn("Type", options=COMBO_TYPES, required=True),
                       "Max_P_kN": st.column_config.NumberColumn("Max P (kN)", format="%.0f")},
    )
    if st.button("Apply load-set types", icon=":material/check:"):
        mapping = dict(zip(edited_types["Combo"], edited_types["ComboType"]))
        new_df = cur.copy()
        new_df["ComboType"] = new_df["Combo"].map(mapping).fillna(new_df["ComboType"])
        set_dataset(new_df, st.session_state.data_source_label, keep_import=True)
        st.rerun()

    raw_cases = df_imp[df_imp["CaseType"].astype(str).str.replace(" ", "").str.upper().str.contains("LINSTATIC|LINRESPSPEC|NONSTATIC")]["Combo"].unique()
    with st.expander("Build Eurocode combinations from ETABS load cases (EN 1990 / EN 1997-1 Annex A)",
                     expanded=len(raw_cases) > 0):
        if len(raw_cases) == 0:
            st.info("No raw load cases (LinStatic / response spectrum) in this dataset.")
        else:
            roles_df = pd.DataFrame({"Case": raw_cases, "Role": [infer_case_role(c) for c in raw_cases]})
            roles_ed = st.data_editor(roles_df, key="role_editor", hide_index=True, disabled=["Case"],
                                      column_config={"Role": st.column_config.SelectboxColumn("Role", options=LOAD_ROLES, required=True)})
            f1, f2, f3, f4 = st.columns(4)
            psi0q = f1.number_input("psi0 imposed", 0.0, 1.0, 0.7, 0.1)
            psi2q = f2.number_input("psi2 imposed (seismic / QP)", 0.0, 1.0, 0.3, 0.1)
            psi0w = f3.number_input("psi0 wind", 0.0, 1.0, 0.6, 0.1)
            use_ab = f4.toggle("Use 6.10a / 6.10b", value=False)
            if st.button("Build combinations", type="primary", icon=":material/build:"):
                roles = dict(zip(roles_ed["Case"], roles_ed["Role"]))
                built = build_eurocode_combinations(df_imp, roles, ComboFactors(psi0_Q=psi0q, psi2_Q=psi2q, psi0_W=psi0w, use_6_10ab=use_ab))
                rep_b = st.session_state.get("import_report")
                if rep_b is not None:
                    rep_b.messages = [m for m in rep_b.messages if "raw load cases" not in m]
                    rep_b.messages.append(f"Eurocode combinations built from load cases: {roles}.")
                set_dataset(built, st.session_state.data_source_label, keep_import=True)
                st.rerun()

# =============================================================================
# TAB 2: ISOLATED FOOTINGS
# =============================================================================
with tab_iso:
    st.subheader("Isolated Pad Footing Auto-Sizing (EN 1997-1 + EN 1992-1-1)")
    ci1, ci2, ci3 = st.columns(3)
    iso_min_h = ci1.number_input("Min Footing Depth h (m)", 0.25, 1.20, 0.35, 0.05)
    iso_sq = ci2.checkbox("Prefer Square Footings (B = L)", value=True)
    run_iso = ci3.button("⚙️ Design All Isolated Footings", type="primary")

    iso_sups = [s for s in supports if s.kind == "column"]
    if run_iso or ("isolated_results" not in st.session_state and len(supports) <= 40):
        with st.spinner(f"Checking {len(iso_sups)} columns for every load set..."):
            st.session_state.isolated_results = [
                design_isolated_footing(s, soil, mat, design_approach, min_depth_m=iso_min_h, prefer_square=iso_sq)
                for s in iso_sups
            ]
    if "isolated_results" not in st.session_state:
        st.info("Large model: press the design button to run isolated footings (columns only).")
        st.session_state.isolated_results = []

    iso_list = st.session_state.isolated_results
    tot_vol = sum(d.concrete_vol_m3 for d in iso_list)
    tot_steel = sum(d.steel_weight_kg for d in iso_list)
    tot_area = sum(d.B_x * d.L_y for d in iso_list)
    bldg_area = max(1.0, (max(s.x for s in supports) - min(s.x for s in supports)) * (max(s.y for s in supports) - min(s.y for s in supports)))
    cov_pct = 100.0 * tot_area / bldg_area

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Total Concrete", f"{tot_vol:.2f} m³")
    m2.metric("Total Steel (Est.)", f"{tot_steel:.0f} kg")
    m3.metric("Footprint Coverage", f"{cov_pct:.1f}%", delta="Consider Mat if >50%" if cov_pct > 50 else "OK for Isolated")
    m4.metric("Pass Rate", f"{sum(d.status=='PASS' for d in iso_list)} / {len(iso_list)}")

    iso_df = pd.DataFrame([{
        "Col": d.support.label,
        "B_x (m)": d.B_x, "L_y (m)": d.L_y, "h (m)": d.h,
        "EC7 Combo": d.geotech.approach_combo,
        "q_Ed (kPa)": round(d.geotech.q_ed_uniform, 1),
        "q_Rd (kPa)": round(d.geotech.q_rd, 1),
        "Bearing Util": round(d.geotech.bearing_ratio, 3),
        "Sett (mm)": round(d.geotech.settlement_mm, 1),
        "Sliding Util": round(d.geotech.sliding_ratio, 3),
        "UPL Util": round(d.geotech.upl_ratio, 3),
        "Governing set": d.geotech.governing_set,
        "Top steel": d.flexure_top.layout_str if d.flexure_top else "-",
        "Bot Steel X": d.flexure_x.layout_str,
        "Bot Steel Y": d.flexure_y.layout_str,
        "1-Way Util": round(max(d.shear_x.ratio, d.shear_y.ratio), 3),
        "Punch Util": f"{d.punching.ratio:.3f} (a={d.punching.critical_a_over_d:.1f}d)",
        "Conc (m3)": d.concrete_vol_m3,
        "Steel (kg)": d.steel_weight_kg,
        "Status": d.status,
    } for d in iso_list])
    st.dataframe(iso_df, width="stretch")
    pick = st.selectbox("Show every EC7 load-set check for column", [d.support.label for d in iso_list], key="iso_detail_col")
    det = next((d for d in iso_list if d.support.label == pick), None)
    if det is not None and det.geotech.checks:
        st.dataframe(pd.DataFrame([{
            "Load set": k.load_set, "Type": k.set_type, "Approach": k.approach, "V_d (kN)": round(k.V_d, 1),
            "H_d (kN)": round(k.H_d, 1), "B' x L' (m)": f"{k.B_eff:.2f} x {k.L_eff:.2f}",
            "q_Ed (kPa)": round(k.q_ed, 1) if k.q_ed < 1e8 else None, "q_Rd (kPa)": round(k.q_rd, 1),
            "Bearing": round(k.bearing_ratio, 3), "Sliding": round(k.sliding_ratio, 3), "UPL": round(k.upl_ratio, 3),
            "OK": k.ok, "Note": k.note} for k in det.geotech.checks]), hide_index=True)

    fig_iso = go.Figure()
    for d in iso_list:
        x0, y0 = d.support.x - 0.5 * d.B_x, d.support.y - 0.5 * d.L_y
        x1, y1 = d.support.x + 0.5 * d.B_x, d.support.y + 0.5 * d.L_y
        color = "rgba(46, 134, 193, 0.35)" if d.status == "PASS" else "rgba(231, 76, 60, 0.45)"
        fig_iso.add_shape(type="rect", x0=x0, y0=y0, x1=x1, y1=y1, fillcolor=color, line=dict(color="#1B365D", width=2))
        fig_iso.add_annotation(x=d.support.x, y=d.support.y, text=f"<b>{d.support.label}</b><br>{d.B_x:.1f}x{d.L_y:.1f}x{d.h:.2f}", showarrow=False, font=dict(size=10))
    fig_iso.update_xaxes(title="X (m)")
    fig_iso.update_yaxes(title="Y (m)", scaleanchor="x", scaleratio=1)
    fig_iso.update_layout(title="Isolated Footings Footprint Plan", height=440)
    st.plotly_chart(fig_iso, width="stretch")

# =============================================================================
# TAB 3: COMBINED FOOTINGS
# =============================================================================
with tab_comb:
    st.subheader("Combined Footing Design (2+ Collinear Columns)")
    default_pair = labels_all[:2] if len(labels_all) >= 2 else labels_all
    cc1, cc2, cc3 = st.columns([2, 1, 1])
    sel_comb_labels = cc1.multiselect("Select Collinear Columns to Combine", labels_all, default=default_pair)
    use_prop_line = cc2.checkbox("Restrict Left Edge (Property Line)", value=False)
    left_lim = cc3.number_input("Max Left Overhang (m)", 0.20, 2.00, 0.30, 0.05, disabled=not use_prop_line)

    if len(sel_comb_labels) >= 2:
        sel_sups = [s for s in supports if s.label in sel_comb_labels]
        comb_res = design_combined_footing(
            sel_sups, soil, mat, design_approach,
            left_edge_limit_m=left_lim if use_prop_line else None,
        )
        st.session_state.combined_res = comb_res

        k1, k2, k3, k4, k5 = st.columns(5)
        k1.metric("Dimensions (L × B × h)", f"{comb_res.L_long:.2f} × {comb_res.B_trans:.2f} × {comb_res.h:.2f} m")
        k2.metric("EC7 Bearing Util", f"{comb_res.geotech.bearing_ratio:.3f}", f"q_Rd={comb_res.geotech.q_rd:.0f} kPa")
        k3.metric("Long. Top Rebar", comb_res.flex_long_top.layout_str)
        k4.metric("Long. Bot Rebar", comb_res.flex_long_bot.layout_str)
        k5.metric("Status", comb_res.status)

        st.write(
            f"**Transverse Bottom Rebar:** `{comb_res.flex_trans_bot.layout_str}` | "
            f"**One-Way Shear Util:** `{comb_res.one_way_shear.ratio:.3f}` ({comb_res.one_way_shear.link_layout_str}) | "
            f"**Concrete:** `{comb_res.concrete_vol_m3:.2f} m³` | **Est. Steel:** `{comb_res.steel_weight_kg:.0f} kg`"
        )

        pc1, pc2 = st.columns(2)
        fig_v = go.Figure(go.Scatter(x=comb_res.x_stations, y=comb_res.V_uls_diagram, fill="tozeroy", name="V_Ed (kN)"))
        fig_v.update_layout(title="Combined Footing — ULS Shear Force Diagram (kN)", xaxis_title="x (m)", yaxis_title="V_Ed (kN)", height=320)
        pc1.plotly_chart(fig_v, width="stretch")

        fig_m = go.Figure(go.Scatter(x=comb_res.x_stations, y=comb_res.M_uls_diagram, fill="tozeroy", line=dict(color="firebrick"), name="M_Ed (kNm)"))
        fig_m.update_layout(title="Combined Footing — ULS Bending Moment (+Bot / -Top Tension)", xaxis_title="x (m)", yaxis_title="M_Ed (kN·m)", height=320)
        pc2.plotly_chart(fig_m, width="stretch")
    else:
        st.info("Select at least 2 collinear columns above to design a combined footing.")

# =============================================================================
# TAB 4: STRAP (CANTILEVER) FOOTING
# =============================================================================
with tab_strap:
    st.subheader("Strap (Cantilever) Footing — Property-Line Column + Rigid Tie Beam")
    if len(supports) >= 2:
        sc1, sc2, sc3, sc4 = st.columns(4)
        ext_lbl = sc1.selectbox("Exterior (Property-Line) Column C1", labels_all, index=0)
        int_choices = [l for l in labels_all if l != ext_lbl]
        int_lbl = sc2.selectbox("Interior (Balancing) Column C2", int_choices, index=0)
        edge_off = sc3.number_input("C1 Center to Property Line (m)", 0.15, 1.50, 0.25, 0.05)
        strap_w = sc4.number_input("Strap Beam Width b_s (m)", 0.35, 1.20, 0.45, 0.05)

        sup_ext = next(s for s in supports if s.label == ext_lbl)
        sup_int = next(s for s in supports if s.label == int_lbl)
        sr = design_strap_footing(
            sup_ext, sup_int, soil, mat, design_approach,
            edge_dist_ext_m=edge_off, strap_width_m=strap_w,
        )
        st.session_state.strap_res = sr

        r1, r2, r3, r4, r5 = st.columns(5)
        r1.metric("Exterior Pad F1 (L1×B1×h1)", f"{sr.L1_long:.2f}×{sr.B1_trans:.2f}×{sr.h1:.2f} m", f"R1_SLS={sr.R1_sls:.0f} kN")
        r2.metric("Interior Pad F2 (L2×B2×h2)", f"{sr.L2_long:.2f}×{sr.B2_trans:.2f}×{sr.h2:.2f} m", f"R2_SLS={sr.R2_sls:.0f} kN")
        r3.metric("Strap Beam (b_s × h_s)", f"{int(sr.b_strap*1000)} × {int(sr.h_strap*1000)} mm", f"Clear={sr.strap_clear_span:.2f} m")
        r4.metric("Strap Top / Bot Steel", sr.flex_strap_top.layout_str, f"Bot: {sr.flex_strap_bot.layout_str}")
        r5.metric("Status", sr.status, "No Uplift" if sr.uplift_ok else "CHECK UPLIFT!")

        st.write(
            f"**Column Spacing S:** `{sr.col_spacing_S:.2f} m` | **Eccentricity e:** `{sr.eccentricity_e:.2f} m` | "
            f"**Strap Links:** `{sr.shear_strap.link_layout_str}` | "
            f"**Pad F1 Rebar (Trans / Long):** `{sr.flex_pad1_trans.layout_str}` / `{sr.flex_pad1_long.layout_str}` | "
            f"**Pad F2 Rebar:** `{sr.flex_pad2_trans.layout_str}` / `{sr.flex_pad2_long.layout_str}` | "
            f"**Concrete:** `{sr.concrete_vol_m3:.2f} m³` | **Est. Steel:** `{sr.steel_weight_kg:.0f} kg`"
        )

        sp1, sp2 = st.columns(2)
        fig_sv = go.Figure(go.Scatter(x=sr.x_stations, y=sr.V_uls_diagram, fill="tozeroy", name="V_Ed (kN)"))
        fig_sv.update_layout(title="Strap Footing — ULS Shear Force Diagram (kN)", xaxis_title="Distance from Property Line x (m)", yaxis_title="V_Ed (kN)", height=320)
        sp1.plotly_chart(fig_sv, width="stretch")

        fig_sm = go.Figure(go.Scatter(x=sr.x_stations, y=sr.M_uls_diagram, fill="tozeroy", line=dict(color="crimson"), name="M_Ed (kNm)"))
        fig_sm.update_layout(title="Strap Footing — ULS Bending Moment (-ve = Top Tension in Strap)", xaxis_title="Distance from Property Line x (m)", yaxis_title="M_Ed (kN·m)", height=320)
        sp2.plotly_chart(fig_sm, width="stretch")
    else:
        st.info("At least 2 columns are needed for a strap footing.")

# =============================================================================
# TAB 5: STRIP FOOTINGS (WALL STRIP & MULTI-COLUMN WINKLER BEAM)
# =============================================================================
with tab_strip:
    st.subheader("Strip Footing Design")
    strip_mode = st.radio("Strip Footing Type", ["Multi-Column Continuous Strip (Winkler FEM)", "Continuous Wall Strip (per meter run)"], horizontal=True)

    if strip_mode == "Multi-Column Continuous Strip (Winkler FEM)":
        y_vals = sorted(list({round(s.y, 2) for s in supports if s.label in labels_all}))
        default_line = [s.label for s in supports if s.label in labels_all and abs(s.y - y_vals[0]) < 0.25] if y_vals else []
        sel_strip_labels = st.multiselect("Select Columns Along Strip Axis", labels_all, default=default_line)
        oh_strip = st.slider("End Overhang Beyond Outer Columns (m)", 0.4, 2.0, 0.75, 0.05)

        if len(sel_strip_labels) >= 2:
            sups_st = [s for s in supports if s.label in sel_strip_labels]
            st_res = design_continuous_strip_footing(sups_st, soil, mat, design_approach, overhang_m=oh_strip)
            st.session_state.cont_strip_res = st_res

            s1, s2, s3, s4, s5 = st.columns(5)
            s1.metric("Strip Size (L × B × h)", f"{st_res.L_total:.1f} × {st_res.B_width:.2f} × {st_res.h_depth:.2f} m")
            s2.metric("Max q_SLS / Sett", f"{st_res.q_max_sls_kPa:.1f} kPa | {st_res.max_settlement_mm:.1f} mm")
            s3.metric("Long. Top Rebar", st_res.flex_long_top.layout_str)
            s4.metric("Long. Bot Rebar", st_res.flex_long_bot.layout_str)
            s5.metric("Status", st_res.status)

            sp1, sp2 = st.columns(2)
            fig_sq = go.Figure(go.Scatter(x=st_res.x_nodes, y=st_res.q_sls_kPa, name="SLS Pressure", fill="tozeroy"))
            fig_sq.update_layout(title="Winkler Strip — SLS Soil Bearing Pressure (kPa)", xaxis_title="x (m)", yaxis_title="q_SLS (kPa)", height=320)
            sp1.plotly_chart(fig_sq, width="stretch")

            fig_sm = go.Figure(go.Scatter(x=st_res.x_nodes, y=st_res.M_uls_kNm, name="M_Ed", fill="tozeroy", line=dict(color="darkorange")))
            fig_sm.update_layout(title="Winkler Strip — ULS Bending Moment (+Bot / -Top)", xaxis_title="x (m)", yaxis_title="M_Ed (kN·m)", height=320)
            sp2.plotly_chart(fig_sm, width="stretch")
    else:
        w1, w2, w3, w4, w5 = st.columns(5)
        p_sls_w = w1.number_input("Wall P_SLS (kN/m)", 20.0, 2000.0, 220.0, 10.0)
        p_uls_w = w2.number_input("Wall P_ULS (kN/m)", 20.0, 3000.0, 310.0, 10.0)
        m_uls_w = w3.number_input("Wall M_ULS (kNm/m)", 0.0, 500.0, 18.0, 2.0)
        h_uls_w = w4.number_input("Wall H_ULS (kN/m)", 0.0, 200.0, 12.0, 2.0)
        t_wall = w5.number_input("Wall Thickness (m)", 0.15, 0.60, 0.25, 0.05)

        w_res = design_wall_strip_footing(
            p_sls_w, p_uls_w, m_uls_w / 1.4, m_uls_w, h_uls_w, t_wall, soil, mat, design_approach
        )
        st.session_state.wall_strip_res = w_res
        wm1, wm2, wm3, wm4 = st.columns(4)
        wm1.metric("Wall Strip B × h", f"{w_res.B:.2f} m × {w_res.h:.2f} m")
        wm2.metric("EC7 Bearing Util", f"{w_res.geotech.bearing_ratio:.3f}", f"q_Rd={w_res.geotech.q_rd:.0f} kPa")
        wm3.metric("Main Transverse Steel", w_res.flex_trans.layout_str)
        wm4.metric("Long. Distribution Steel", w_res.flex_long_dist.layout_str)

# =============================================================================
# TAB 6: MAT / RAFT FOUNDATION (2D MINDLIN WINKLER FEM)
# =============================================================================
with tab_mat:
    st.subheader("Mat / Raft Foundation — 2D Mindlin-Reissner Plate on Winkler Springs FEM")
    mc1, mc2, mc3, mc4 = st.columns(4)
    mat_oh = mc1.number_input("Mat Edge Overhang (m)", 0.3, 3.0, 1.0, 0.1)
    mat_min_h = mc2.number_input("Min Mat Thickness (m)", 0.35, 2.50, 0.55, 0.05)
    mat_mesh = mc3.slider("FEM Mesh Divisions (Nx)", 12, 24, 18, 2)
    run_mat = mc4.button("Run raft FEM & design", type="primary", icon=":material/play_arrow:")
    with st.expander("Real raft outline (optional, overrides the overhang)"):
        use_ext = st.toggle("Use outline below", value=False, key="raft_use_ext")
        e1, e2, e3, e4 = st.columns(4)
        ext = (e1.number_input("x min (m)", value=min(s.x for s in supports) - 1.0, key="rx0"),
               e2.number_input("x max (m)", value=max(s.x for s in supports) + 1.0, key="rx1"),
               e3.number_input("y min (m)", value=min(s.y for s in supports) - 1.0, key="ry0"),
               e4.number_input("y max (m)", value=max(s.y for s in supports) + 1.0, key="ry1"))
        mat_hmax = st.number_input("Max thickness for auto-sizing (m)", 0.5, 3.0, 2.0, 0.05,
                                   help="Set equal to the minimum to check a fixed thickness.")

    if run_mat or ("mat_res" not in st.session_state and len(supports) <= 40):
        with st.spinner("Solving the plate on Winkler springs for the governing load sets and checking punching..."):
            st.session_state.mat_res = design_mat_foundation(
                supports, soil, mat, design_approach,
                overhang_m=mat_oh, min_depth_m=mat_min_h, max_depth_m=max(mat_hmax, mat_min_h), mesh_div=mat_mesh,
                extents=ext if use_ext else None,
            )

    mr = st.session_state.get("mat_res")
    if mr is None:
        st.info("Large model: set the raft outline and press Run raft FEM & design.")
    if mr is not None:
        mm1, mm2, mm3, mm4, mm5 = st.columns(5)
        mm1.metric("Mat Size (B × L × h)", f"{mr.B_x:.1f} × {mr.L_y:.1f} × {mr.h_mat:.2f} m")
        mm2.metric("SLS Pressure (Min / Max)", f"{mr.min_q_sls_kPa:.0f} / {mr.max_q_sls_kPa:.0f} kPa")
        mm3.metric("Max / Diff Settlement", f"{mr.max_settlement_mm:.1f} / {mr.diff_settlement_mm:.1f} mm")
        mm4.metric("Concrete / Est. Steel", f"{mr.concrete_vol_m3:.1f} m³ | {mr.steel_weight_kg/1000:.2f} t")
        mm5.metric("Overall Status", mr.status)

        st.dataframe(pd.DataFrame([
            {"Layer": "Bottom X", "Base Mesh": mr.base_mesh_bot_x.layout_str, "Peak Strip": mr.peak_bot_x.layout_str, "Peak M_WA (kNm/m)": round(mr.peak_bot_x.M_ed_kNm, 1)},
            {"Layer": "Bottom Y", "Base Mesh": mr.base_mesh_bot_y.layout_str, "Peak Strip": mr.peak_bot_y.layout_str, "Peak M_WA (kNm/m)": round(mr.peak_bot_y.M_ed_kNm, 1)},
            {"Layer": "Top X",    "Base Mesh": mr.base_mesh_top_x.layout_str, "Peak Strip": mr.peak_top_x.layout_str, "Peak M_WA (kNm/m)": round(mr.peak_top_x.M_ed_kNm, 1)},
            {"Layer": "Top Y",    "Base Mesh": mr.base_mesh_top_y.layout_str, "Peak Strip": mr.peak_top_y.layout_str, "Peak M_WA (kNm/m)": round(mr.peak_top_y.M_ed_kNm, 1)},
        ]), width="stretch")

        contour_choice = st.selectbox(
            "Select 2D FEM Contour Map",
            ["SLS Soil Bearing Pressure q_SLS (kPa)", "SLS Settlement w (mm)", "Wood-Armer Bottom Moment Mx_bot (kNm/m)", "Wood-Armer Top Moment Mx_top (kNm/m)"],
        )
        field_map = {
            "SLS Soil Bearing Pressure q_SLS (kPa)": (mr.q_sls_kPa, "YlOrRd"),
            "SLS Settlement w (mm)": (mr.w_sls_mm, "Blues"),
            "Wood-Armer Bottom Moment Mx_bot (kNm/m)": (mr.Mx_bot_wa, "Plasma"),
            "Wood-Armer Top Moment Mx_top (kNm/m)": (mr.Mx_top_wa, "Viridis"),
        }
        z_data, cscale = field_map[contour_choice]
        fig_mat = go.Figure(data=go.Contour(
            x=mr.X_grid[0, :], y=mr.Y_grid[:, 0], z=z_data,
            colorscale=cscale, contours=dict(showlabels=True),
        ))
        fig_mat.add_trace(go.Scatter(
            x=[s.x for s in mr.supports], y=[s.y for s in mr.supports],
            mode="markers+text", text=[s.label for s in mr.supports],
            textposition="top center", marker=dict(size=9, color="black", symbol="square"),
            name="Columns",
        ))
        fig_mat.update_yaxes(scaleanchor="x", scaleratio=1)
        fig_mat.update_layout(title=contour_choice, xaxis_title="X (m)", yaxis_title="Y (m)", height=460)
        st.plotly_chart(fig_mat, width="stretch")

        # ---------------- local thickenings, walls, raft drawings & BBS ----------------
        st.subheader("Local thickenings under heavy columns")
        th1, th2, th3, th4 = st.columns(4, vertical_alignment="bottom")
        h_head = th1.number_input("Thickening total depth (m)", float(mr.h_mat) + 0.05, 3.0,
                                  round(float(mr.h_mat) + 0.30, 2), 0.05, key="h_head")
        trig = th2.number_input("Thicken when punching util >", 0.5, 1.0, 0.95, 0.05, key="th_trig")
        gap = th3.number_input("Merge into strip if gap < (m)", 0.0, 10.0, 2.5, 0.5, key="th_gap")
        if th4.button("Size thickenings", icon=":material/layers:", key="th_run"):
            st.session_state.thick_res = design_thickenings(mr, supports, mat, h_head, trigger=trig, merge_gap=gap)
        td = st.session_state.get("thick_res")
        if td is not None and td.h_slab == mr.h_mat:
            if not td.checks:
                st.success("No column needs a thickening at this raft thickness.")
            else:
                k1, k2, k3 = st.columns(3)
                k1.metric("Thickened columns", len(td.checks))
                k2.metric("Extra concrete", f"{td.extra_concrete_m3:.1f} m³")
                k3.metric("All punching checks", "PASS" if td.ok else "CHECK")
                st.dataframe(pd.DataFrame([{"Zone": t.name, "Columns": ", ".join(t.columns),
                                            "x (m)": f"{t.x0:.2f} – {t.x1:.2f}", "y (m)": f"{t.y0:.2f} – {t.y1:.2f}",
                                            "Size (m)": f"{t.W:.2f} x {t.L:.2f}", "Concrete (m³)": round(t.volume, 1)}
                                           for t in td.thickenings]), hide_index=True)
                st.dataframe(pd.DataFrame([{"Column": r.label, "Zone": td.zones[r.label], "l_H (m)": r.l_H,
                                            "u0": round(r.u0_ratio, 2), "Inside": round(r.inner_ratio, 2),
                                            "Beyond": round(r.outer_ratio, 2), "Plain slab": round(r.ratio_without, 2),
                                            "OK": r.ok} for r in td.checks]), hide_index=True)
        with st.expander("Wall outlines for the drawing (ETABS text model)"):
            et_up = st.file_uploader("ETABS text model (.$et / .e2k)", type=["$et", "e2k", "et"], key="et_up")
            et_story = st.text_input("Storey whose walls stand on the raft", "1st Basement", key="et_story")
            if et_up is not None and st.button("Read walls", key="et_read"):
                tmp = os.path.join(tempfile.gettempdir(), "uploaded_model.e2k")
                with open(tmp, "wb") as fh:
                    fh.write(et_up.getvalue())
                st.session_state.raft_walls = walls_from_text_model(tmp, et_story)
            if st.session_state.get("raft_walls"):
                st.caption(f"{len(st.session_state.raft_walls)} wall panels loaded for the drawing.")

# =============================================================================
# TAB: PILE FOUNDATIONS (EN 1997-1 SECTION 7)
# =============================================================================
with tab_pile:
    st.subheader("Pile foundations & pile caps (EN 1997-1 Section 7 + EN 1992-1-1)")
    st.caption("Ground model below, depths from ground level. Clay: alpha-method (q_s = alpha c_u, q_b = 9 c_u). "
               "Sand: beta-method (q_s = K_s sigma'_v tan delta, q_b = N_q sigma'_v). Caps are sized per column.")
    if "pile_layers_df" not in st.session_state:
        st.session_state.pile_layers_df = pd.DataFrame([vars(l) for l in default_ground_model()])
    layers_ed = st.data_editor(
        st.session_state.pile_layers_df, key="pile_layers_editor", num_rows="dynamic", hide_index=True,
        column_config={"kind": st.column_config.SelectboxColumn("kind", options=["clay", "sand"], required=True)},
    )
    p1, p2, p3, p4, p5, p6 = st.columns(6)
    pile_type = p1.selectbox("Pile type", ["bored", "CFA", "driven"])
    pile_D = p2.number_input("Diameter D (m)", 0.3, 2.5, 0.6, 0.05)
    pile_L = p3.number_input("Length L (m)", 3.0, 60.0, 14.0, 0.5)
    cap_d = p4.number_input("Cap underside depth (m)", 0.5, 6.0, 1.5, 0.1)
    zw_p = p5.number_input("GWT depth (m)", 0.0, 50.0, 2.0, 0.5)
    n_prof = p6.number_input("Ground profiles n", 1, 10, 1, 1, help="Boreholes / CPTs: sets xi3 / xi4 (Table A.10)")
    q1, q2, q3 = st.columns(3)
    stiff = q1.toggle("Stiff structure (xi / 1.1)", value=False)
    pile_fck = q2.number_input("Pile fck (MPa)", 20.0, 50.0, 30.0, 5.0)
    rho_p = q3.number_input("Pile steel ratio", 0.004, 0.04, 0.005, 0.001, format="%.3f")
    with st.expander("Use measured / calculated profile results instead of the ground model"):
        st.caption("One row per borehole / CPT profile: R_b,cal and R_s,cal (kN). Leave empty to use the ground model.")
        prof_ed = st.data_editor(pd.DataFrame({"Rb_cal_kN": pd.Series(dtype=float), "Rs_cal_kN": pd.Series(dtype=float)}),
                                 key="pile_profiles_editor", num_rows="dynamic", hide_index=True)
    if st.button("Design piles for all columns", type="primary", icon=":material/construction:"):
        layer_objs = []
        for _, r in layers_ed.dropna(subset=["thickness"]).iterrows():
            kw = {k: r[k] for k in layers_ed.columns if k in SoilLayer.__dataclass_fields__ and pd.notna(r[k])}
            layer_objs.append(SoilLayer(**kw))
        profiles = [(float(a), float(b)) for a, b in zip(prof_ed["Rb_cal_kN"], prof_ed["Rs_cal_kN"]) if pd.notna(a) and pd.notna(b)]
        spec = PileSpec(pile_type=pile_type, D=pile_D, L=pile_L, cap_depth=cap_d, zw=zw_p, n_profiles=int(n_prof),
                        stiff_structure=stiff, fck=pile_fck, rho_long=rho_p, profile_results=profiles)
        with st.spinner("Checking every column for every ULS load set..."):
            st.session_state.pile_results = [design_pile_cap(s, layer_objs, spec, mat, design_approach) for s in supports]
            st.session_state.pile_layers = layer_objs
            st.session_state.pile_spec = spec

    pres = st.session_state.get("pile_results")
    if pres:
        cp = pres[0].capacity
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("R_c,k single pile", f"{cp.Rc_k:,.0f} kN", help=cp.governs)
        k2.metric("Total piles", f"{sum(d.n_piles for d in pres)}")
        k3.metric("Concrete caps + piles", f"{sum(d.concrete_cap_m3 + d.concrete_piles_m3 for d in pres):,.1f} m³")
        k4.metric("Pass rate", f"{sum(d.status == 'PASS' for d in pres)} / {len(pres)}")
        st.dataframe(pd.DataFrame([{
            "Col": d.support.label, "Piles": d.n_piles, "Cap (m)": f"{d.cap_Bx:.2f} x {d.cap_Ly:.2f} x {d.cap_h:.2f}",
            "N_max (kN)": round(d.N_Ed_max, 0), "Tension max (kN)": round(d.N_t_max, 0),
            "GEO util": round(d.util_geo, 3), "STR util": round(d.util_struct, 3),
            "Cap X": d.flex_x.layout_str, "Cap Y": d.flex_y.layout_str,
            "Shear util": round(d.shear.ratio, 3), "Punching util": round(d.punching.ratio, 3),
            "Governing": d.governing, "Status": d.status} for d in pres]), hide_index=True)
        if cp.z.size:
            fig_p = go.Figure(go.Scatter(x=cp.Rs_z, y=-cp.z, name="Cumulative shaft R_s"))
            fig_p.update_layout(title="Calculated shaft resistance vs depth (characteristic, unfactored)",
                                xaxis_title="R_s,cal (kN)", yaxis_title="Depth (m)", height=360)
            st.plotly_chart(fig_p, width="stretch")
        notes = sorted({n for d in pres for n in d.notes})
        for n in notes:
            st.info(n)

# =============================================================================
# TAB 7: BAR BENDING SCHEDULE (BS 8666 / ISO 3766 / EC2)
# =============================================================================
with tab_bbs:
    st.subheader("Automated Bar Bending Schedule (BS 8666 / EN 1992-1-1)")
    bbs_scope = st.multiselect(
        "Include Foundation Systems in BBS",
        ["Isolated Footings", "Combined Footing", "Strap Footing", "Strip Footings", "Mat Foundation"],
        default=["Isolated Footings", "Strap Footing", "Mat Foundation"],
    )

    bbs_rows = []
    if "Isolated Footings" in bbs_scope and "isolated_results" in st.session_state:
        bbs_rows.extend(generate_bbs_isolated(st.session_state.isolated_results, mat))
    if "Combined Footing" in bbs_scope and "combined_res" in st.session_state:
        bbs_rows.extend(generate_bbs_combined(st.session_state.combined_res, mat))
    if "Strap Footing" in bbs_scope and "strap_res" in st.session_state:
        bbs_rows.extend(generate_bbs_strap(st.session_state.strap_res, mat))
    if "Strip Footings" in bbs_scope:
        bbs_rows.extend(generate_bbs_strip(
            mat,
            st.session_state.get("wall_strip_res"),
            st.session_state.get("cont_strip_res"),
        ))
    if "Mat Foundation" in bbs_scope and "mat_res" in st.session_state:
        bbs_rows.extend(generate_bbs_mat(st.session_state.mat_res, mat))

    st.session_state.active_bbs_rows = bbs_rows
    df_bbs, df_sum = build_bbs_dataframe(bbs_rows)

    if not df_bbs.empty:
        bm1, bm2, bm3 = st.columns(3)
        net_kg = df_bbs["Total Wt (kg)"].sum()
        bm1.metric("Total Scheduled Line Items", len(df_bbs))
        bm2.metric("Net Rebar Weight", f"{net_kg:,.1f} kg ({net_kg/1000:.2f} t)")
        bm3.metric("Order Weight (+5% Waste)", f"{net_kg*1.05:,.1f} kg ({net_kg*1.05/1000:.2f} t)")

        bc1, bc2 = st.columns([1.2, 1.0])
        with bc1:
            st.markdown("**Diameter-Wise Order Summary:**")
            st.dataframe(df_sum, width="stretch")
        with bc2:
            fig_bbs = px.bar(
                df_sum, x="Dia (mm)", y="Total Wt +5% Waste (kg)",
                text_auto=".0f", title="Rebar Procurement Weight by Diameter (kg)",
            )
            fig_bbs.update_xaxes(type="category")
            st.plotly_chart(fig_bbs, width="stretch")

        st.markdown("**Full Itemized Bar Bending Schedule (Shape Codes: `00` Straight, `11` L-bar, `21` U-bar, `51` Link):**")
        st.dataframe(df_bbs, width="stretch", height=400)
        st.download_button(
            "📄 Download Bar Bending Schedule (.csv)",
            data=df_bbs.to_csv(index=False).encode("utf-8"),
            file_name="EC7_Foundation_BBS.csv",
            mime="text/csv",
        )
    else:
        st.info("Design at least one foundation type in the tabs above and select it in the BBS scope selector.")

# =============================================================================
# TAB 8: EXPORT EXCEL REPORT & DETAILED CAD DXF
# =============================================================================
with tab_export:
    st.subheader("Download Full Excel Calculation + BBS (.xlsx) & Detailed CAD Sections (.dxf)")
    iso_r = st.session_state.get("isolated_results")
    comb_r = st.session_state.get("combined_res")
    strap_r = st.session_state.get("strap_res")
    wall_r = st.session_state.get("wall_strip_res")
    cont_r = st.session_state.get("cont_strip_res")
    mat_r = st.session_state.get("mat_res")
    active_bbs = st.session_state.get("active_bbs_rows")

    xlsx_bytes = export_excel_report(
        supports, soil, mat, design_approach,
        isolated_list=iso_r, combined_res=comb_r, strap_res=strap_r,
        wall_strip_res=wall_r, cont_strip_res=cont_r, mat_res=mat_r,
        bbs_rows=active_bbs if active_bbs else None,
    )
    st.download_button(
        label="📊 Download Full Eurocode 7/2 Excel Report + Formula BBS + Chart (.xlsx)",
        data=xlsx_bytes,
        file_name="EC7_EC2_ETABS_Foundation_Design_Report_v2.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        type="primary",
    )

    st.divider()
    st.subheader("Calculation report (HTML, print to PDF from the browser)")
    m1c, m2c, m3c, m4c = st.columns(4)
    proj = {"project": m1c.text_input("Project", "Project"), "job": m2c.text_input("Job no.", "-"),
            "client": m3c.text_input("Client", "-"), "rev": m4c.text_input("Revision", "P01")}
    td_x = st.session_state.get("thick_res")
    td_ok = td_x is not None and mat_r is not None and td_x.h_slab == mat_r.h_mat and td_x.checks
    html_doc = build_html_report(
        proj, supports, soil, mat, design_approach, st.session_state.get("import_report"),
        isolated_list=iso_r, combined_res=comb_r, strap_res=strap_r, wall_strip_res=wall_r,
        cont_strip_res=cont_r, mat_res=mat_r, pile_list=st.session_state.get("pile_results"),
        pile_layers=st.session_state.get("pile_layers"), pile_spec=st.session_state.get("pile_spec"),
        extra_sections=[thickening_report_section(td_x)] if td_ok else None,
    )
    st.download_button("Download calculation report (.html)", html_doc.encode("utf-8"),
                       file_name="Foundation_Calculation_Report.html", mime="text/html", type="primary",
                       icon=":material/description:")

    if mat_r is not None:
        st.subheader("Raft drawing & bar bending schedule (incl. thickenings)")
        thick_x = td_x.thickenings if td_ok else []
        hh = td_x.h_head if td_ok else mat_r.h_mat
        rc1, rc2 = st.columns(2)
        rc1.download_button("Raft plan + sections (.dxf)",
                            export_raft_dxf(mat_r, supports, thick_x, mat, hh, walls=st.session_state.get("raft_walls")),
                            file_name="Raft_Plan_Sections.dxf", mime="application/dxf", icon=":material/architecture:")
        df_rb, df_rs = build_bbs_dataframe(generate_raft_bbs(mat_r, mat, thick_x, hh))
        xb = io.BytesIO()
        with pd.ExcelWriter(xb, engine="openpyxl") as xw:
            df_rb.to_excel(xw, sheet_name="Bar Bending Schedule", index=False)
            df_rs.to_excel(xw, sheet_name="Summary by diameter", index=False)
        rc2.download_button(f"Raft BBS (.xlsx, {df_rb['Total Wt (kg)'].sum()/1000:.2f} t)", xb.getvalue(),
                            file_name="Raft_BBS.xlsx", icon=":material/table:")

    dxf_bytes = export_foundation_dxf(
        isolated_list=iso_r, combined_res=comb_r, strap_res=strap_r,
        wall_strip_res=wall_r, cont_strip_res=cont_r, mat_res=mat_r,
        cover_m=mat.c_nom_mm / 1000.0,
    )
    st.download_button(
        label="📐 Download AutoCAD Plans & Detailed Cross-Sections (.dxf)",
        data=dxf_bytes,
        file_name="EC7_Foundation_Plans_and_Sections_v2.dxf",
        mime="application/dxf",
    )
