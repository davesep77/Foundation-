"""
html_report.py  (v3)
Single-file HTML calculation report (print to PDF from the browser) in the same layout as the
project's EC2 slab report: cover, overall status, summary of checks with utilisation bars and clauses,
items for the checking engineer, design basis, ETABS import audit, worked calculation for the
governing pad, every-load-set EC7 table, piles, and the other foundation systems.
"""

from __future__ import annotations

import datetime as _dt
import html
import math
from typing import List, Optional

from ec7_geotech import DESIGN_APPROACHES

CSS = """
:root { --ink:#1b2430; --mute:#5b6675; --line:#d8dde4; --bg:#ffffff; --panel:#f5f7fa; --accent:#1f4e78;
  --ok:#1e7d46; --okbg:#e3f4ea; --warn:#a56300; --warnbg:#fff2dc; --bad:#b3261e; --badbg:#fde7e5; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--ink); font:13px/1.5 "Segoe UI", Arial, sans-serif; }
.page { max-width:1000px; margin:0 auto; padding:24px 16px 60px; }
header.cover { border-bottom:3px solid var(--accent); padding-bottom:14px; margin-bottom:18px; }
header.cover h1 { margin:0 0 4px; font-size:24px; color:var(--accent); }
.sub { color:var(--mute); }
.meta { display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:6px 18px; margin-top:12px; }
.meta div b { display:block; font-size:11px; color:var(--mute); font-weight:600; text-transform:uppercase; letter-spacing:.04em; }
.status { display:flex; gap:12px; align-items:center; flex-wrap:wrap; padding:12px 14px; border-radius:6px; margin:14px 0; font-weight:600; }
.status.ok { background:var(--okbg); color:var(--ok); } .status.bad { background:var(--badbg); color:var(--bad); }
.status .big { font-size:20px; }
h2 { font-size:17px; color:var(--accent); border-bottom:1px solid var(--line); padding-bottom:4px; margin:28px 0 10px; }
h3 { font-size:14px; margin:18px 0 6px; }
.wrap { overflow-x:auto; }
table { width:100%; border-collapse:collapse; margin:6px 0 12px; }
th, td { border:1px solid var(--line); padding:5px 8px; text-align:left; vertical-align:top; }
th { background:var(--accent); color:#fff; font-weight:600; }
tbody tr:nth-child(even) td { background:var(--panel); }
table.compact td, table.compact th { padding:3px 6px; font-size:12px; }
table.calc td { background:#fff !important; }
table.calc .sym { width:16%; font-weight:600; }
table.calc .expr { color:var(--mute); }
table.calc .res { width:20%; font-weight:600; white-space:nowrap; }
table.calc .cl { width:13%; color:var(--mute); font-size:11px; white-space:nowrap; }
.badge { display:inline-block; padding:1px 7px; border-radius:10px; font-size:11px; font-weight:700; }
.badge.ok { background:var(--okbg); color:var(--ok); } .badge.bad { background:var(--badbg); color:var(--bad); }
.badge.warn { background:var(--warnbg); color:var(--warn); }
.ubar { display:inline-block; position:relative; width:110px; height:9px; background:var(--panel); border:1px solid var(--line); border-radius:5px; vertical-align:middle; overflow:hidden; }
.ufill { height:100%; } .ufill.ok { background:var(--ok); } .ufill.warn { background:var(--warn); } .ufill.bad { background:var(--bad); }
.ulim { position:absolute; top:0; bottom:0; left:66.7%; width:2px; background:var(--ink); }
.unum { margin-left:6px; font-weight:700; } .unum.ok { color:var(--ok); } .unum.warn { color:var(--warn); } .unum.bad { color:var(--bad); }
details { border:1px solid var(--line); border-radius:6px; margin:6px 0; padding:4px 10px; }
details summary { cursor:pointer; padding:4px 0; }
ul.issues { list-style:none; padding:0; }
ul.issues li { padding:6px 10px; margin:4px 0; border-left:4px solid; border-radius:3px; }
ul.issues li.critical { border-color:var(--bad); background:var(--badbg); }
ul.issues li.warning { border-color:var(--warn); background:var(--warnbg); }
ul.issues li.info { border-color:var(--accent); background:var(--panel); }
.sev { font-weight:700; font-size:11px; margin-right:8px; }
.sign { display:grid; grid-template-columns:repeat(3,1fr); gap:16px; margin-top:30px; }
.sign div { border-top:1px solid var(--ink); padding-top:4px; color:var(--mute); }
.foot { margin-top:18px; color:var(--mute); font-size:11px; }
@media print { .page { max-width:none; padding:0; } details { break-inside:avoid; } h2 { break-after:avoid; } }
"""


def _e(x) -> str:
    return html.escape(str(x))


def _ubar(u: float) -> str:
    u = float(u) if u is not None and not (isinstance(u, float) and math.isnan(u)) else 0.0
    cls = "ok" if u < 0.9 else ("warn" if u <= 1.0 else "bad")
    w = max(0.0, min(100.0, u / 1.5 * 100.0))
    txt = f"{u:.2f}" if u < 99 else ">99"
    return (f'<div class="ubar"><div class="ufill {cls}" style="width:{w:.0f}%"></div><div class="ulim"></div></div>'
            f'<span class="unum {cls}">{txt}</span>')


def _badge(ok: bool, text: Optional[str] = None) -> str:
    return f'<span class="badge {"ok" if ok else "bad"}">{_e(text or ("PASS" if ok else "FAIL"))}</span>'


def _table(headers: List[str], rows: List[List], cls: str = "") -> str:
    h = "".join(f"<th>{_e(x)}</th>" for x in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="wrap"><table class="{cls}"><thead><tr>{h}</tr></thead><tbody>{body}</tbody></table></div>'


def _calc(rows: List[tuple]) -> str:
    body = "".join(
        f'<tr><td class="sym">{s}</td><td class="expr">{e}</td><td class="res">{r}</td><td class="cl">{c}</td></tr>'
        for s, e, r, c in rows)
    return f'<div class="wrap"><table class="calc"><tbody>{body}</tbody></table></div>'


def build_html_report(
    project: dict,
    supports: list,
    soil,
    mat,
    design_approach: str,
    import_report=None,
    isolated_list: Optional[list] = None,
    combined_res=None,
    strap_res=None,
    wall_strip_res=None,
    cont_strip_res=None,
    mat_res=None,
    pile_list: Optional[list] = None,
    pile_layers: Optional[list] = None,
    pile_spec=None,
    extra_sections: Optional[list] = None,
    total_steel_t: Optional[float] = None,
) -> str:
    """extra_sections: [(title, html, [[check, clause, util, ok], ...]), ...] appended as sections 6+."""
    summary: List[list] = []       # [check, clause, util, ok]
    issues: List[tuple] = []       # (severity, text)

    # ---------------- Issues from data ----------------
    if import_report is not None:
        for m in import_report.messages:
            issues.append(("warning", f"Import: {m}"))
        issues.append(("info", f"Import: {import_report.source} — {import_report.n_joints} supports, "
                               f"{import_report.n_cases} load sets/cases, {import_report.n_rows} reaction rows. "
                               f"Units: {', '.join(f'{k} [{v}]' for k, v in import_report.units.items()) or 'kN, m'}."))
    types_present = sorted({c.ctype for s in supports for c in s.combos})
    if supports and supports[0].combos and "ULS_A2" not in types_present and design_approach == "DA1":
        issues.append(("warning", "No ULS_A2 (1.0G+1.3Q) load sets: DA1-C2 actions approximated from SLS x1.15 and A1/1.35. "
                                  "Build EC combinations from ETABS load cases for exact A2 actions."))
    if supports and supports[0].combos and "G" not in types_present:
        issues.append(("warning", "No permanent-only (G) load set: sliding resistance uses V_fav = 0.7 P. Provide a 1.0G set."))
    upl = [s for s in supports if s.P_min < 0]
    if upl:
        issues.append(("warning", "Tension at supports " + ", ".join(f"{s.label} ({s.P_min:.0f} kN, {s.P_min_combo})" for s in upl[:8])
                       + (" …" if len(upl) > 8 else "") + ": UPL checked (EN 1997-1 2.4.7.4, γG,stb=0.90); top steel provided."))
    if isolated_list:
        tot_area = sum(d.B_x * d.L_y for d in isolated_list)
        xs = [s.x for s in supports]; ys = [s.y for s in supports]
        bld = max(1.0, (max(xs) - min(xs) + 1.0) * (max(ys) - min(ys) + 1.0))
        cov = 100.0 * tot_area / bld
        if cov > 50:
            issues.append(("warning", f"Isolated footings cover {cov:.0f}% of the building footprint (> 50%): a raft is usually more economical (guide Table 4)."))
        overl = _overlaps(isolated_list)
        if overl:
            issues.append(("critical", "Overlapping isolated footings: " + ", ".join(f"{a}/{b}" for a, b in overl[:8])
                           + ". Use combined / strip footings or a raft for these columns."))
    issues.append(("info", "All partial factors are EN 1997-1 Annex A / EN 1992-1-1 recommended values. Check the National Annex (NDPs)."))

    # ---------------- Isolated footings ----------------
    iso_html = ""
    if isolated_list:
        rows = []
        for d in isolated_list:
            g = d.geotech
            u_b, u_s = g.bearing_ratio, g.sliding_ratio
            u_flex = max(d.flexure_x.As_calc_mm2 / max(d.flexure_x.As_prov_mm2, 1), d.flexure_y.As_calc_mm2 / max(d.flexure_y.As_prov_mm2, 1))
            u_sh = max(d.shear_x.ratio, d.shear_y.ratio)
            rows.append([_e(d.support.label), f"{d.B_x:.2f} × {d.L_y:.2f} × {d.h:.2f}", _ubar(u_b), _ubar(u_s),
                         _ubar(g.upl_ratio), f"{g.settlement_mm:.1f}", _e(d.flexure_x.layout_str), _e(d.flexure_y.layout_str),
                         _e(d.flexure_top.layout_str) if d.flexure_top else "–",
                         _ubar(u_flex), _ubar(u_sh), _ubar(d.punching.ratio), _e(g.governing_set or g.approach_combo),
                         _badge(d.status == "PASS", d.status)])
        iso_html = _table(["Col", "B × L × h (m)", "Bearing", "Sliding", "UPL", "s (mm)", "Bottom X", "Bottom Y", "Top",
                           "Flexure", "1-way V", "Punching", "Governing set", "Status"], rows, "compact")
        worst = max(isolated_list, key=lambda d: d.geotech.bearing_ratio)
        summary.append([f"Pad bearing (gov. {worst.support.label})", "EN 1997-1 6.5.2, Annex D", worst.geotech.bearing_ratio, worst.geotech.bearing_ok])
        ws = max(isolated_list, key=lambda d: d.geotech.sliding_ratio)
        summary.append([f"Pad sliding (gov. {ws.support.label})", "EN 1997-1 6.5.3", ws.geotech.sliding_ratio, ws.geotech.sliding_ok])
        wu = max(isolated_list, key=lambda d: d.geotech.upl_ratio)
        if wu.geotech.upl_ratio > 0:
            summary.append([f"Pad uplift UPL (gov. {wu.support.label})", "EN 1997-1 2.4.7.4", wu.geotech.upl_ratio, wu.geotech.upl_ok])
        wst = max(isolated_list, key=lambda d: d.geotech.settlement_mm)
        summary.append([f"Pad settlement (gov. {wst.support.label})", "EN 1997-1 6.6, Annex F",
                        wst.geotech.settlement_mm / max(soil.settlement_limit_mm, 1e-6), wst.geotech.settlement_ok])
        wp = max(isolated_list, key=lambda d: d.punching.ratio)
        summary.append([f"Pad punching (gov. {wp.support.label})", "EN 1992-1-1 6.4.4(2)", wp.punching.ratio, wp.punching.punching_ok])
        wv = max(isolated_list, key=lambda d: max(d.shear_x.ratio, d.shear_y.ratio))
        summary.append([f"Pad one-way shear (gov. {wv.support.label})", "EN 1992-1-1 6.2.2", max(wv.shear_x.ratio, wv.shear_y.ratio),
                        wv.shear_x.shear_ok_without_links and wv.shear_y.shear_ok_without_links])
        iso_html += _worked_pad(worst, soil, mat, design_approach)

    # ---------------- Other spread systems ----------------
    other_html = ""
    if combined_res is not None:
        c = combined_res
        summary.append([f"Combined footing ({'+'.join(s.label for s in c.supports)}) bearing", "EN 1997-1 6.5.2", c.geotech.bearing_ratio, c.geotech.bearing_ok])
        summary.append(["Combined footing one-way shear", "EN 1992-1-1 6.2", c.one_way_shear.ratio, c.one_way_shear.shear_ok_without_links])
        other_html += "<h3>Combined footing</h3>" + _calc([
            ("Columns", " + ".join(s.label for s in c.supports), f"{c.L_long:.2f} × {c.B_trans:.2f} × {c.h:.2f} m", "–"),
            ("Bearing", f"q<sub>Ed</sub> = {c.geotech.q_ed_uniform:.0f} kPa vs q<sub>Rd</sub> = {c.geotech.q_rd:.0f} kPa ({_e(c.geotech.governing_set or c.geotech.approach_combo)})", _ubar(c.geotech.bearing_ratio), "6.5.2"),
            ("Long. top / bottom", f"{_e(c.flex_long_top.layout_str)} / {_e(c.flex_long_bot.layout_str)}", f"M = {c.flex_long_top.M_ed_kNm:.0f} / {c.flex_long_bot.M_ed_kNm:.0f} kNm", "6.1"),
            ("Transverse bottom", _e(c.flex_trans_bot.layout_str), f"{c.flex_trans_bot.M_ed_kNm:.0f} kNm/m", "6.1"),
            ("Shear", _e(c.one_way_shear.link_layout_str), _ubar(c.one_way_shear.ratio), "6.2"),
        ])
    if strap_res is not None:
        s = strap_res
        summary.append([f"Strap footing {s.sup_ext.label}-{s.sup_int.label} F1 bearing", "EN 1997-1 6.5.2", s.geo_pad1.bearing_ratio, s.geo_pad1.bearing_ok])
        summary.append([f"Strap footing F2 bearing / uplift", "EN 1997-1 6.5.2", s.geo_pad2.bearing_ratio, s.geo_pad2.bearing_ok and s.uplift_ok])
        other_html += "<h3>Strap (cantilever) footing</h3>" + _calc([
            ("Pad F1", f"{s.L1_long:.2f} × {s.B1_trans:.2f} × {s.h1:.2f} m, R1,ULS = {s.R1_uls:.0f} kN", _ubar(s.geo_pad1.bearing_ratio), "6.5.2"),
            ("Pad F2", f"{s.L2_long:.2f} × {s.B2_trans:.2f} × {s.h2:.2f} m, R2,ULS = {s.R2_uls:.0f} kN", _ubar(s.geo_pad2.bearing_ratio), "6.5.2"),
            ("Strap beam", f"{s.b_strap*1000:.0f} × {s.h_strap*1000:.0f} mm, top {_e(s.flex_strap_top.layout_str)}, links {_e(s.shear_strap.link_layout_str)}", _ubar(s.shear_strap.ratio), "6.1, 6.2"),
        ])
    if cont_strip_res is not None:
        s = cont_strip_res
        u = ((s.q_max_sls_kPa - soil.q_relief_kPa) / soil.q_allow_sls) if soil.analysis_type == "direct_allowable" else s.max_settlement_mm / max(soil.settlement_limit_mm, 1)
        summary.append(["Continuous strip (Winkler) settlement / pressure", "EN 1997-1 6.6", u, s.status == "PASS"])
        other_html += "<h3>Continuous strip footing (beam on Winkler springs)</h3>" + _calc([
            ("Size", f"{s.L_total:.1f} × {s.B_width:.2f} × {s.h_depth:.2f} m", f"q<sub>max,SLS</sub> = {s.q_max_sls_kPa:.0f} kPa", "6.5"),
            ("Long. steel", f"top {_e(s.flex_long_top.layout_str)}, bottom {_e(s.flex_long_bot.layout_str)}", f"s<sub>max</sub> = {s.max_settlement_mm:.1f} mm", "6.1"),
        ])
    if wall_strip_res is not None:
        w = wall_strip_res
        summary.append(["Wall strip bearing", "EN 1997-1 6.5.2", w.geotech.bearing_ratio, w.geotech.bearing_ok])
    if mat_res is not None:
        m = mat_res
        summary.append(["Raft bearing ULS (rigid check)", "EN 1997-1 6.5.2", m.geotech_rigid.bearing_ratio, m.geotech_rigid.bearing_ok])
        if soil.analysis_type == "direct_allowable":
            u_net = (m.max_q_sls_kPa - soil.q_relief_kPa) / soil.q_allow_sls
            summary.append([f"Raft peak NET contact pressure SLS ({m.max_q_sls_kPa:.0f} − {soil.q_relief_kPa:.0f} kPa)",
                            "EN 1997-1 6.6, geotech report", u_net, u_net <= 1.0])
        wpm = max(m.punching_results.items(), key=lambda kv: kv[1].ratio) if m.punching_results else None
        if wpm:
            summary.append([f"Raft punching (gov. {wpm[0]})", "EN 1992-1-1 6.4.4", wpm[1].ratio, wpm[1].punching_ok])
        summary.append(["Raft max settlement (FEM)", "EN 1997-1 6.6", m.max_settlement_mm / 50.0, m.max_settlement_mm <= 50.0])
        other_html += "<h3>Raft (2D plate on Winkler springs)</h3>" + _calc([
            ("Size", f"{m.B_x:.1f} × {m.L_y:.1f} × {m.h_mat:.2f} m", f"{m.concrete_vol_m3:.0f} m³", "–"),
            ("SLS pressure", f"min / max = {m.min_q_sls_kPa:.0f} / {m.max_q_sls_kPa:.0f} kPa", "no uplift" if m.min_q_sls_kPa >= -1 else "UPLIFT", "6.5"),
            ("Settlement", f"max / differential = {m.max_settlement_mm:.1f} / {m.diff_settlement_mm:.1f} mm", "", "Annex H"),
            ("Bottom mesh X / Y", f"{_e(m.base_mesh_bot_x.layout_str)} / {_e(m.base_mesh_bot_y.layout_str)}", f"peak {m.peak_bot_x.M_ed_kNm:.0f} kNm/m", "6.1"),
            ("Top mesh X / Y", f"{_e(m.base_mesh_top_x.layout_str)} / {_e(m.base_mesh_top_y.layout_str)}", f"peak {m.peak_top_x.M_ed_kNm:.0f} kNm/m", "6.1"),
        ])

    # ---------------- Piles ----------------
    pile_html = ""
    if pile_list:
        p0 = pile_list[0]
        sp = p0.spec
        cp = p0.capacity
        pile_html += _calc([
            ("Pile", f"{_e(sp.pile_type)} Ø{sp.D*1000:.0f} mm, L = {sp.L:.1f} m below cap, cap underside {sp.cap_depth:.1f} m", "", "7.1"),
            ("R<sub>b,cal</sub> / R<sub>s,cal</sub>", "ground model (α / β method)" if not sp.profile_results else f"{len(sp.profile_results)} profile results",
             f"{cp.Rb_cal:.0f} / {cp.Rs_cal:.0f} kN", "7.6.2.3"),
            ("ξ<sub>3</sub> / ξ<sub>4</sub>", f"n = {max(sp.n_profiles, len(sp.profile_results) or 1)}{' , stiff structure /1.1' if sp.stiff_structure else ''}",
             f"{cp.xi_mean:.2f} / {cp.xi_min:.2f}", "Table A.10"),
            ("R<sub>c,k</sub>", f"R<sub>b,k</sub> + R<sub>s,k</sub> = {cp.Rb_k:.0f} + {cp.Rs_k:.0f} ({_e(cp.governs)})", f"{cp.Rc_k:.0f} kN", "Eq. 7.8"),
            ("N<sub>Rd</sub> structural", "EN 1992-1-1 2.3.4.2 reduced Ø, k<sub>f</sub> = 1.1 cast in place",
             f"{p0.N_Rd_struct:.0f} kN", "EC2 2.4.2.5"),
        ])
        if cp.layer_rows:
            pile_html += _table(["Layer", "Type", "From (m)", "To (m)", "R_s (kN)", "q_b (kPa)", "R_b (kN)"],
                                [[_e(r["Layer"]), _e(r["Type"]), f'{r["From (m)"]:.2f}', f'{r["To (m)"]:.2f}', f'{r["Rs (kN)"]:.0f}',
                                  f'{r.get("qb (kPa)", 0):.0f}' if "qb (kPa)" in r else "–", f'{r.get("Rb (kN)", 0):.0f}' if "Rb (kN)" in r else "–"]
                                 for r in cp.layer_rows], "compact")
        rows = []
        for d in pile_list:
            rows.append([_e(d.support.label), str(d.n_piles), f"{d.cap_Bx:.2f} × {d.cap_Ly:.2f} × {d.cap_h:.2f}",
                         f"{d.N_Ed_max:.0f}", f"{max(0.0, d.N_t_max):.0f}", _ubar(d.util_geo), _ubar(d.util_struct),
                         _e(d.flex_x.layout_str), _e(d.flex_y.layout_str), _ubar(d.shear.ratio), _ubar(d.punching.ratio),
                         _e(d.governing), _badge(d.status == "PASS", d.status)])
        pile_html += _table(["Col", "n", "Cap B × L × h (m)", "N_max (kN)", "T_max (kN)", "GEO", "STR pile", "Cap X", "Cap Y",
                             "Cap shear", "Punching", "Governing", "Status"], rows, "compact")
        wg = max(pile_list, key=lambda d: d.util_geo)
        summary.append([f"Pile axial GEO (gov. {wg.support.label})", "EN 1997-1 7.6.2 / 7.6.3", wg.util_geo, wg.util_geo <= 1.0])
        ws_ = max(pile_list, key=lambda d: d.util_struct)
        summary.append([f"Pile structural (gov. {ws_.support.label})", "EN 1992-1-1 6.1, 2.3.4.2", ws_.util_struct, ws_.util_struct <= 1.0])
        wc = max(pile_list, key=lambda d: max(d.shear.ratio, d.punching.ratio))
        summary.append([f"Pile cap shear / punching (gov. {wc.support.label})", "EN 1992-1-1 6.2.2(6), 6.4", max(wc.shear.ratio, wc.punching.ratio),
                        wc.shear.shear_ok_without_links and wc.punching.punching_ok])
        notes = sorted({n for d in pile_list for n in d.notes})
        for n in notes:
            issues.append(("warning", f"Piles: {n}"))
        issues.append(("info", "Piles: group settlement (equivalent raft) and lateral capacity (Cl. 7.7) are not computed; verify separately."))

    extra_html = ""
    for i, (title, sec_html, sec_summary) in enumerate(extra_sections or [], start=6):
        extra_html += f"<h2>{i}. {_e(title)}</h2>" + sec_html
        summary.extend(sec_summary)

    # ---------------- Assemble ----------------
    n_fail = sum(1 for r in summary if not r[3])
    n_crit = sum(1 for s, _ in issues if s == "critical") + n_fail
    overall_ok = n_crit == 0
    steel_t = 0.0
    if isolated_list:
        steel_t += sum(d.steel_weight_kg for d in isolated_list) / 1000.0
    if pile_list:
        steel_t += sum(d.steel_kg for d in pile_list) / 1000.0
    if mat_res is not None:
        steel_t += mat_res.steel_weight_kg / 1000.0
    if total_steel_t is not None:
        steel_t = total_steel_t
    today = _dt.date.today().isoformat()
    meta = "".join(f"<div><b>{_e(k)}</b>{_e(v)}</div>" for k, v in [
        ("Project", project.get("project", "-")), ("Job no.", project.get("job", "-")), ("Client", project.get("client", "-")),
        ("Element", "Foundations"), ("Revision", project.get("rev", "P01")), ("Date", project.get("date", today))])
    sum_rows = [[_e(c), _e(cl), _ubar(u), _badge(ok)] for c, cl, u, ok in summary]
    iss = "".join(f'<li class="{s}"><span class="sev">{s.upper()}</span>{_e(t) if "<" not in t else t}</li>' for s, t in issues)

    pf_rows = []
    for pf in DESIGN_APPROACHES.get(design_approach, []):
        pf_rows.append([_e(pf.name), f"{pf.gamma_G_unfav:.2f} / {pf.gamma_Q_unfav:.2f}", f"{pf.gamma_phi:.2f}", f"{pf.gamma_c:.2f}",
                        f"{pf.gamma_cu:.2f}", f"{pf.gamma_Rv:.2f}", f"{pf.gamma_Rh:.2f}"])
    basis = _table(["Parameter", "Value", "Reference"], [
        ["Geotechnical design", f"EN 1997-1:2004, {design_approach}", "2.4.7.3.4"],
        ["Structural design", f"EN 1992-1-1:2004, α<sub>cc</sub> = {mat.alpha_cc:.2f}, γ<sub>c</sub> / γ<sub>s</sub> = {mat.gamma_c:.2f} / {mat.gamma_s:.2f}", "2.4.2.4"],
        ["Concrete", f"{_e(mat.concrete_class)}: f<sub>ck</sub> = {mat.fck:.0f} MPa, f<sub>cd</sub> = {mat.fcd:.2f} MPa, f<sub>ctm</sub> = {mat.fctm:.1f} MPa", "Table 3.1"],
        ["Reinforcement", f"{_e(mat.steel_grade)}: f<sub>yd</sub> = {mat.fyd:.1f} MPa", "3.2.7"],
        ["Nominal cover", f"{mat.c_nom_mm:.0f} mm", "4.4.1.3(4)"],
        ["Ground model (spread)", _e(_soil_text(soil)), "EN 1997-2"],
        ["Groundwater / embedment", f"z<sub>w</sub> = {soil.zw:.1f} m, D<sub>f</sub> = {soil.df:.2f} m", "2.4.6.1"],
        ["Settlement limit", f"{soil.settlement_limit_mm:.0f} mm", "Annex H"],
    ])
    pf_tab = _table(["Factor set", "γG / γQ (unfav.)", "γφ'", "γc'", "γcu", "γR;v", "γR;h"], pf_rows, "compact")

    audit_rows = []
    by_type = {}
    for s in supports:
        for c in s.combos:
            by_type.setdefault(c.ctype, set()).add(c.name)
    for t, names in sorted(by_type.items()):
        audit_rows.append([_e(t), str(len(names)), _e(", ".join(sorted(names))[:300])])
    tot_sls = sum(s.P_sls for s in supports)
    tot_uls = sum(s.P_uls for s in supports)
    audit = _table(["Load-set type", "Count", "Names"], audit_rows, "compact") if audit_rows else ""
    audit += _calc([
        ("Supports", f"{len(supports)} base joints", "", "–"),
        ("ΣP<sub>SLS</sub> (governing)", "sum of max SLS reactions", f"{tot_sls:,.0f} kN", "–"),
        ("ΣP<sub>ULS</sub> (governing)", "sum of max ULS reactions", f"{tot_uls:,.0f} kN", "–"),
        ("Sign convention", "P = ETABS F<sub>Z</sub> reaction (down on footing); e<sub>x</sub> = −M<sub>Y,react</sub>/P, e<sub>y</sub> = M<sub>X,react</sub>/P", "", "–"),
    ])
    sup_rows = [[_e(s.label), _e(s.joint_id), f"{s.x:.2f}", f"{s.y:.2f}", f"{s.cx*1000:.0f}×{s.cy*1000:.0f}",
                 f"{s.P_sls:.0f}", f"{s.P_uls:.0f}", f"{s.P_min:.0f}", f"{s.Mx_uls:.0f} / {s.My_uls:.0f}", str(len(s.combos))] for s in supports]
    audit += "<details><summary>Support table (all base joints)</summary>" + _table(
        ["Label", "Joint", "X (m)", "Y (m)", "Column (mm)", "P_SLS", "P_ULS", "P_min", "Mx / My ULS", "Sets"], sup_rows, "compact") + "</details>"

    status_cls = "ok" if overall_ok else "bad"
    status_txt = "✔ OVERALL: PASS" if overall_ok else "✖ OVERALL: CHECK"
    n_warn = sum(1 for s, _ in issues if s in ("warning", "info"))
    body = f"""
<header class="cover">
  <h1>Foundation Design — Geotechnical &amp; Structural Calculations</h1>
  <div class="sub">EN 1997-1:2004 ({_e(design_approach)}) · EN 1992-1-1:2004 · loads from CSI ETABS base reactions</div>
  <div class="meta">{meta}</div>
</header>
<div class="status {status_cls}"><span class="big">{status_txt}</span>
  <span>{n_crit} critical item(s) · {n_warn} warning/info item(s) · {steel_t:.2f} t reinforcement</span></div>
<h2>0. Summary of checks</h2>
{_table(["Check", "Clause", "Utilisation", "Result"], sum_rows)}
<h3>0.1 Items for the checking engineer</h3>
<ul class="issues">{iss}</ul>
<h2>1. Design basis</h2>
{basis}
<h3>1.1 EN 1997-1 Annex A partial factors used</h3>
{pf_tab}
<h2>2. ETABS import &amp; load audit</h2>
{audit}
{"<h2>3. Isolated pad footings</h2>" + iso_html if iso_html else ""}
{"<h2>4. Combined, strap, strip &amp; raft foundations</h2>" + other_html if other_html else ""}
{"<h2>5. Pile foundations (EN 1997-1 Section 7)</h2>" + pile_html if pile_html else ""}
{extra_html}
<div class="sign"><div>Designed:</div><div>Checked:</div><div>Approved:</div></div>
<div class="foot">Generated {today} from ETABS base reactions. Results depend on the exported forces and the ground model;
the engineer of record must verify the analysis model, load combinations, National Annex values and all items in §0.1 before issue.</div>
"""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Foundation Calculations</title><style>{CSS}</style></head><body><div class="page">{body}</div></body></html>"""


def _soil_text(soil) -> str:
    if soil.analysis_type == "undrained":
        return f"undrained: c_u,k = {soil.cu_k:.0f} kPa, γ = {soil.gamma:.1f} kN/m³"
    if soil.analysis_type == "direct_allowable":
        if soil.q_relief_kPa > 0:
            return (f"allowable NET bearing q_allow = {soil.q_allow_sls:.0f} kPa above an excavation relief of {soil.q_relief_kPa:.0f} kPa; "
                    f"ULS q_Rd = {soil.q_ult_factor:.2f} q_allow / γR;v + {soil.q_relief_kPa:.0f} kPa")
        return f"presumed bearing: q_allow,SLS = {soil.q_allow_sls:.0f} kPa (× {soil.q_ult_factor:.2f} at ULS)"
    cv = f", φ'cv = {soil.phi_cv_k:.1f}°" if soil.phi_cv_k > 0 else ""
    return f"drained: φ'k = {soil.phi_k:.1f}°{cv}, c'k = {soil.c_k:.1f} kPa, γ = {soil.gamma:.1f} kN/m³"


def _overlaps(iso_list) -> list:
    out = []
    for i, a in enumerate(iso_list):
        for b in iso_list[i + 1:]:
            if (abs(a.support.x - b.support.x) < 0.5 * (a.B_x + b.B_x) - 1e-6 and
                    abs(a.support.y - b.support.y) < 0.5 * (a.L_y + b.L_y) - 1e-6):
                out.append((a.support.label, b.support.label))
    return out


def _worked_pad(d, soil, mat, da) -> str:
    """Formula-substituted calculation for the governing pad (bearing per Annex D + punching)."""
    g = d.geotech
    chk = max(g.checks, key=lambda k: k.bearing_ratio) if g.checks else None
    s = d.support
    rows = [
        ("Column", f"{_e(s.label)} (joint {_e(s.joint_id)}), {s.cx*1000:.0f} × {s.cy*1000:.0f} mm at ({s.x:.2f}, {s.y:.2f})", "", "–"),
        ("Footing", "B × L × h", f"{d.B_x:.2f} × {d.L_y:.2f} × {d.h:.2f} m", "–"),
        ("W<sub>k</sub>", f"B·L·(h·25 + (D<sub>f</sub>−h)·γ) = {d.B_x:.2f}·{d.L_y:.2f}·({d.h:.2f}·25 + {max(0, soil.df-d.h):.2f}·{soil.gamma:.1f})",
         f"{g.details.get('W_self_k', 0):.1f} kN", "6.5.2.1"),
    ]
    if chk:
        f = chk.factors or {}
        rows += [
            ("Governing set", f"{_e(chk.load_set)} under {_e(chk.approach)}", "", "2.4.7.3.4"),
            ("V<sub>d</sub>, H<sub>d</sub>", "P + γ<sub>G</sub>·W<sub>k</sub>, √(H<sub>x</sub>² + H<sub>y</sub>²)", f"{chk.V_d:.1f} kN, {chk.H_d:.1f} kN", "6.5.2.1"),
            ("e<sub>x</sub>, e<sub>y</sub>", "(|M| + |H|·h) / V<sub>d</sub>", f"{chk.e_x:.3f}, {chk.e_y:.3f} m", "6.5.4"),
            ("B', L'", f"B − 2e<sub>x</sub>, L − 2e<sub>y</sub>", f"{chk.B_eff:.3f} × {chk.L_eff:.3f} m", "Eq. D.1"),
        ]
        if "N_q" in f:
            rows += [
                ("φ'<sub>d</sub>, c'<sub>d</sub>", "tan⁻¹(tan φ'<sub>k</sub>/γ<sub>φ'</sub>), c'<sub>k</sub>/γ<sub>c'</sub>", f"{f['phi_d_deg']:.2f}°, {f['c_d']:.1f} kPa", "Table A.4"),
                ("N<sub>q</sub>, N<sub>c</sub>, N<sub>γ</sub>", "e<sup>π tanφ</sup>tan²(45+φ/2), (N<sub>q</sub>−1)cotφ, 2(N<sub>q</sub>−1)tanφ",
                 f"{f['N_q']:.2f}, {f['N_c']:.2f}, {f['N_gamma']:.2f}", "D.4"),
                ("s<sub>q</sub>, s<sub>γ</sub>, s<sub>c</sub>", "1+(B'/L')sinφ, 1−0.3B'/L', (s<sub>q</sub>N<sub>q</sub>−1)/(N<sub>q</sub>−1)",
                 f"{f['s_q']:.3f}, {f['s_gamma']:.3f}, {f['s_c']:.3f}", "D.4"),
                ("i<sub>q</sub>, i<sub>γ</sub>, i<sub>c</sub>", "(1 − H/(V + A'c'cotφ))<sup>m</sup>, …<sup>m+1</sup>", f"{f['i_q']:.3f}, {f['i_gamma']:.3f}, {f['i_c']:.3f}", "D.4"),
                ("q', γ'", "effective overburden at base, effective weight below base", f"{f['q_prime']:.1f} kPa, {f['gamma_eff']:.1f} kN/m³", "D.4"),
                ("R/A'", "c'N<sub>c</sub>s<sub>c</sub>i<sub>c</sub> + q'N<sub>q</sub>s<sub>q</sub>i<sub>q</sub> + ½γ'B'N<sub>γ</sub>s<sub>γ</sub>i<sub>γ</sub>", f"{f['q_ult']:.1f} kPa", "Eq. D.2"),
            ]
        elif "cu_d" in f:
            rows += [("R/A'", f"(π+2)c<sub>u,d</sub>s<sub>c</sub>i<sub>c</sub> + q = (π+2)·{f['cu_d']:.1f}·{f['s_c']:.3f}·{f['i_c']:.3f} + {f['q_prime']:.1f}",
                      f"{f['q_ult']:.1f} kPa", "Eq. D.1")]
        rows += [
            ("q<sub>Rd</sub>", "(R/A') / γ<sub>R;v</sub>", f"{chk.q_rd:.1f} kPa", "Table A.5"),
            ("q<sub>Ed</sub>", "V<sub>d</sub> / A'", f"{chk.q_ed:.1f} kPa", "6.5.2.1"),
            ("Bearing", f"q<sub>Ed</sub> / q<sub>Rd</sub> = {chk.q_ed:.1f} / {chk.q_rd:.1f}", _ubar(chk.bearing_ratio), "Eq. 6.1"),
            ("Sliding", f"H<sub>d</sub> / R<sub>d</sub> = {chk.H_d:.1f} / {chk.R_slide:.1f}", _ubar(chk.sliding_ratio), "Eq. 6.2"),
        ]
    p = d.punching
    rows += [
        ("d<sub>avg</sub>", f"h − c<sub>nom</sub> − φ", f"{d.d_avg*1000:.0f} mm", "6.4.2"),
        ("Punching u<sub>0</sub>", f"β·V/(u<sub>0</sub>d) = {p.v_ed_u0_MPa:.2f} vs v<sub>Rd,max</sub> = {p.v_rd_max_MPa:.2f} MPa (β = {p.beta:.2f})",
         _ubar(p.v_ed_u0_MPa / max(p.v_rd_max_MPa, 1e-6)), "6.4.5(3)"),
        ("Punching a = " + f"{p.critical_a_over_d:.1f}d", f"V<sub>Ed,red</sub> = {p.V_ed_red_kN:.0f} kN, v<sub>Ed</sub> = {p.v_ed_crit_MPa:.3f} vs v<sub>Rd</sub>·2d/a = {p.v_rd_crit_MPa:.3f} MPa",
         _ubar(p.v_ed_crit_MPa / max(p.v_rd_crit_MPa, 1e-6)), "6.4.4(2)"),
        ("Flexure X", f"M<sub>Ed</sub> = {d.flexure_x.M_ed_kNm:.1f} kNm, A<sub>s,req</sub> = {d.flexure_x.As_req_mm2:.0f} mm²", _e(d.flexure_x.layout_str), "6.1, 9.2.1.1"),
        ("Flexure Y", f"M<sub>Ed</sub> = {d.flexure_y.M_ed_kNm:.1f} kNm, A<sub>s,req</sub> = {d.flexure_y.As_req_mm2:.0f} mm²", _e(d.flexure_y.layout_str), "6.1, 9.2.1.1"),
    ]
    out = f"<h3>3.1 Worked calculation — governing pad {_e(s.label)}</h3>" + _calc(rows)
    if g.checks:
        crow = [[_e(k.load_set), _e(k.set_type), _e(k.approach), f"{k.V_d:.0f}", f"{k.H_d:.0f}", f"{k.B_eff:.2f}×{k.L_eff:.2f}",
                 f"{k.q_ed:.0f}" if k.q_ed < 1e8 else "–", f"{k.q_rd:.0f}", _ubar(k.bearing_ratio), _ubar(k.sliding_ratio),
                 _ubar(k.upl_ratio), _e(k.note)] for k in g.checks]
        out += (f"<details><summary>3.2 Every ETABS load set checked for {_e(s.label)} ({len(g.checks)} checks)</summary>"
                + _table(["Load set", "Type", "Approach", "V_d", "H_d", "B'×L'", "q_Ed", "q_Rd", "Bearing", "Sliding", "UPL", "Note"],
                         crow, "compact") + "</details>")
    return out
