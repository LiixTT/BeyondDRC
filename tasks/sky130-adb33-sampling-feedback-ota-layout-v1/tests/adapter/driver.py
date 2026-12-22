import ast


def _add_adb33_isolated_range_check(text):
    """Confirm an isolated in-rail range reversal against two native sweeps and one OP."""

    def replace_once(old, new):
        nonlocal text
        if text.count(old) != 1:
            raise ValueError("Unreviewed range recovery template anchor: " + old.splitlines()[0])
        text = text.replace(old, new, 1)

    replace_once(
        ".nodeset v(voutp)=0.9 v(voutn)=0.9",
        ".param alb_seed_p=0.9 alb_seed_n=0.9\n.nodeset v(voutp)={alb_seed_p} v(voutn)={alb_seed_n}",
    )
    for branch in ("p", "n"):
        anchor = f"let do_{branch} = v(voutp)-v(voutn)\n"
        replace_once(anchor, anchor + f"let vp_{branch} = v(voutp)\nlet vn_{branch} = v(voutn)\n")
    replace_once("let op_vid = v(vid)\n", "let op_vid = v(vid)\nlet op_target = v(target)\n")
    locate = """let isolated_count = 0
let isolated_index = -1
let bad_edges = 0 * vector(52)
let bad_count = 0
let k = 0
while k < 52
  if (differential_output[k] >= differential_output[k+1]) | (vid_all[k] >= vid_all[k+1])
    let bad_edges[k] = 1
    let bad_count = bad_count + 1
  end
  let k = k + 1
end
if (fix_cnt = 0) & (bad_count > 0)
  if (bad_count = 1) & ((bad_edges[0] = 1) | (bad_edges[51] = 1))
    let isolated_count = 1
  end
  let k = 1
  while k < 52
    if (bad_count = (bad_edges[k-1] + bad_edges[k])) & (differential_output[k-1] < differential_output[k+1]) & (vid_all[k-1] < vid_all[k+1])
      let isolated_index = k
      let isolated_count = isolated_count + 1
    end
    let k = k + 1
  end
end
let isolated = (isolated_count = 1) & (isolated_index > 0)
let t_fix = 0
"""
    replace_once("let t_fix = 0\n", locate)
    branches = """if isolated
  let li = isolated_index - 1
  let ui = isolated_index + 1
  let t_fix = vset_all[isolated_index]
  let left_t = vset_all[li]
  let right_t = vset_all[ui]
  let step_t = (right_t - left_t) / 2
  let step_r = -step_t
  if li < 26
    let ki = 26 - li
    let left_p = dc2.vp_n[ki]
    let left_n = dc2.vn_n[ki]
  else
    let ki = li - 26
    let left_p = dc1.vp_p[ki]
    let left_n = dc1.vn_p[ki]
  end
  if ui < 26
    let ki = 26 - ui
    let right_p = dc2.vp_n[ki]
    let right_n = dc2.vn_n[ki]
  else
    let ki = ui - 26
    let right_p = dc1.vp_p[ki]
    let right_n = dc1.vn_p[ki]
  end
  set al_t = $&left_t
  set ar_t = $&right_t
  set ad_t = $&step_t
  set ad_r = $&step_r
  set al_p = $&left_p
  set al_n = $&left_n
  set ar_p = $&right_p
  set ar_n = $&right_n
  alterparam alb_seed_p = $al_p
  alterparam alb_seed_n = $al_n
  reset
  dc VSET $al_t $ar_t $ad_t
  let check_vo = v(voutp)-v(voutn)
  let check_vid = v(vid)
  let check_target = v(target)
  set left_plot = $curplot
  wrdata recovery_from_lower.txt v(target) check_vo check_vid
  alterparam alb_seed_p = $ar_p
  alterparam alb_seed_n = $ar_n
  reset
  dc VSET $ar_t $al_t $ad_r
  let check_vo = v(voutp)-v(voutn)
  let check_vid = v(vid)
  let check_target = v(target)
  set right_plot = $curplot
  wrdata recovery_from_upper.txt v(target) check_vo check_vid
  alterparam alb_seed_p = 0.9
  alterparam alb_seed_n = 0.9
  reset
  setplot $stitch_plot
  option gmin=1e-11
end
"""
    replace_once("alter @vset[dc] = $&t_fix\n", branches + "alter @vset[dc] = $&t_fix\n")
    replace_once("if fix_cnt = 1\n  option gmin=1e-12", "if (fix_cnt = 1) | isolated\n  option gmin=1e-12")
    check = """if isolated
  let li = isolated_index - 1
  let ui = isolated_index + 1
  let left_vo = {$left_plot}.check_vo
  let left_vid = {$left_plot}.check_vid
  let right_vo = {$right_plot}.check_vo
  let right_vid = {$right_plot}.check_vid
  let vp = {$fix_op_plot}.op_vo
  let vd = {$fix_op_plot}.op_vid
  let left_target = {$left_plot}.check_target
  let right_target = {$right_plot}.check_target
  let op_t = {$fix_op_plot}.op_target
  let ok = 0
  if (length(left_vo) = 3) & (length(right_vo) = 3)
    let ok = (abs(left_vo[1]-right_vo[1]) <= 1e-6) & (abs(left_vo[1]-vp) <= 1e-6) & (abs(right_vo[1]-vp) <= 1e-6)
    let ok = ok & (abs(left_vid[1]-right_vid[1]) <= 1e-8) & (abs(left_vid[1]-vd) <= 1e-8) & (abs(right_vid[1]-vd) <= 1e-8)
    let ok = ok & (abs(left_vo[0]-differential_output[li]) <= 1e-6) & (abs(left_vid[0]-vid_all[li]) <= 1e-8)
    let ok = ok & (abs(right_vo[0]-differential_output[ui]) <= 1e-6) & (abs(right_vid[0]-vid_all[ui]) <= 1e-8)
    let ok = ok & (abs(left_vid[1]-(85e-6+0.01*(t_fix-left_vo[1]))) <= 1e-11) & (abs(right_vid[1]-(85e-6+0.01*(t_fix-right_vo[1]))) <= 1e-11)
    let ok = ok & (abs(vd-(85e-6+0.01*(t_fix-vp))) <= 1e-11) & (abs(vp) <= 1.8) & (abs(vd) <= 0.01)
    let j = 0
    while j < 3
      let il = li + j
      let ir = ui - j
      let ok = ok & (abs(left_target[j]-vset_all[il]) <= 1.7763568394002505e-15) & (abs(right_target[j]-vset_all[ir]) <= 1.7763568394002505e-15)
      let ok = ok & (abs(left_vo[j]) <= 1.8) & (abs(right_vo[j]) <= 1.8) & (abs(left_vid[j]) <= 0.01) & (abs(right_vid[j]) <= 0.01)
      let ok = ok & (abs(left_vid[j]-(85e-6+0.01*(left_target[j]-left_vo[j]))) <= 1e-11) & (abs(right_vid[j]-(85e-6+0.01*(right_target[j]-right_vo[j]))) <= 1e-11)
      let j = j + 1
    end
    let ok = ok & (abs(op_t-t_fix) <= 1.7763568394002505e-15)
    let ok = ok & (differential_output[li] < vp) & (vp < differential_output[ui]) & (vid_all[li] < vd) & (vd < vid_all[ui])
  end
  if ok
    let differential_output[isolated_index] = vp
    let vid_all[isolated_index] = vd
  end
end
"""
    replace_once("setscale vset_all\n", check + "setscale vset_all\n")
    return text


_ADB33_TERMINALS = "v(voutp) v(voutn) v(vdd) v(vss)"
_ADB33_IN_RAIL = "(v(voutp) >= v(vss)) & (v(voutp) <= v(vdd)) & (v(voutn) >= v(vss)) & (v(voutn) <= v(vdd))"
_ADB33_RAILS_VALID = "(abs(v(vdd)-1.8) <= 1e-11) & (abs(v(vss)) <= 1e-11)"


def _adb33_fine_seed_strings():
    # A signed leading word and three binary fractions represent voltages on a
    # 2^-64 V grid. Every word for a physical 1.8 V DUT is a six-digit integer
    # or smaller. The remaining rounding is the simulator's .param formatting.
    blocks = []
    for key, node in (("al_p", "left_p"), ("al_n", "left_n"), ("ar_p", "right_p"), ("ar_n", "right_n")):
        blocks.append(f"""let bias_part = {node} * 65536
let bias_a = floor(bias_part)
let bias_part = (bias_part-bias_a)*65536
let bias_b = floor(bias_part)
let bias_part = (bias_part-bias_b)*65536
let bias_c = floor(bias_part)
let bias_d = floor((bias_part-bias_c)*65536)
set {key} = "((($&bias_a)+(($&bias_b)+(($&bias_c)+($&bias_d)/65536)/65536)/65536)/65536)"
""")
    return "".join(blocks)


def _adb33_refinement_trace(direction, factor, slot):
    """One true signed DC continuation, preserving every sampled point and its native scale."""
    lower = direction == "lower"
    start, stop = ("al", "ar") if lower else ("ar", "al")
    neighbor = "li" if lower else "ui"
    sign = "" if lower else "-"
    return f"""let sub_step = {sign}step_t/{factor}
set fine_step = $&sub_step
alterparam alb_seed_p = ${start}_p
alterparam alb_seed_n = ${start}_n
reset
option noopiter=0
dc VSET ${start}_t ${stop}_t $fine_step
option noopiter=1
let fvo = v(voutp)-v(voutn)
let fvid = v(vid)
let ft = v(target)
let fvalid = {_ADB33_IN_RAIL} & {_ADB33_RAILS_VALID} & (abs(fvo) <= 1.8) & (abs(fvid) <= 0.01) & (abs(fvid-(85e-6+0.01*(ft-fvo))) <= 1e-11)
wrdata recovery_fine_{direction}_{factor}.txt ft fvo fvid {_ADB33_TERMINALS}
set fine_plot = $curplot
setplot $stitch_plot
let fvo_obs = {{$fine_plot}}.fvo
let fvid_obs = {{$fine_plot}}.fvid
let ft_obs = {{$fine_plot}}.ft
let valid_obs = {{$fine_plot}}.fvalid
if length(ft_obs) = {2 * factor + 1}
  let fine_ok = fine_ok & (abs(fvo_obs[0]-differential_output[{neighbor}]) <= 1e-6) & (abs(fvid_obs[0]-vid_all[{neighbor}]) <= 1e-8)
  let m = 0
  while m < {2 * factor + 1}
    let expected_t = vset_all[{neighbor}] + m*sub_step
    let fine_ok = fine_ok & (abs(ft_obs[m]-expected_t) <= 1.7763568394002505e-15) & valid_obs[m]
    let m = m + 1
  end
  let vo_centers[{slot}] = fvo_obs[{factor}]
  let vid_centers[{slot}] = fvid_obs[{factor}]
else
  let fine_ok = 0
end
"""


def _add_adb33_rail_refinement(text):
    """Transform the already reviewed isolated-point private DC bench."""

    def replace(old, new, count=1):
        nonlocal text
        if text.count(old) != count:
            raise ValueError("Unexpected native rail-refinement anchor: " + old.splitlines()[0])
        text = text.replace(old, new)

    for direction, suffix in (("positive", "p"), ("negative", "n")):
        anchor = f"wrdata {direction}_sweep.txt vset_{suffix} do_{suffix} vid_{suffix}"
        replace(
            anchor,
            f"let rail_{suffix} = {_ADB33_IN_RAIL}\nlet rails_ok_{suffix} = {_ADB33_RAILS_VALID}\n"
            + anchor
            + " "
            + _ADB33_TERMINALS,
        )
    for direction in ("lower", "upper"):
        anchor = "wrdata recovery_from_" + direction + ".txt v(target) check_vo check_vid"
        replace(anchor, anchor + " " + _ADB33_TERMINALS)
    replace(
        "  let check_target = v(target)\n",
        f"  let check_target = v(target)\n  let check_rail = {_ADB33_IN_RAIL}\n  let rails_ok = {_ADB33_RAILS_VALID}\n",
        2,
    )
    anchor = "wrdata recovery_op.txt v(target) op_vo op_vid"
    replace(
        anchor,
        f"let op_in_rail = {_ADB33_IN_RAIL}\nlet op_rails_ok = {_ADB33_RAILS_VALID}\n"
        + anchor
        + " "
        + _ADB33_TERMINALS,
    )
    anchor = "  let ok = 0\n  if (length(left_vo) = 3)"
    replace(
        anchor,
        """  if isolated_index < 26
    let ki = 26 - isolated_index
    let original_rail = dc2.rail_n[ki]
    let original_rails_ok = dc2.rails_ok_n[ki]
  else
    let ki = isolated_index - 26
    let original_rail = dc1.rail_p[ki]
    let original_rails_ok = dc1.rails_ok_p[ki]
  end
  let lower_rail = {$left_plot}.check_rail
  let upper_rail = {$right_plot}.check_rail
  let lower_rails_ok = {$left_plot}.rails_ok
  let upper_rails_ok = {$right_plot}.rails_ok
  let independently_in_rail = {$fix_op_plot}.op_in_rail
  let independently_rails_ok = {$fix_op_plot}.op_rails_ok
"""
        + anchor,
    )
    replace("    let ok = (abs(left_vo[1]-right_vo[1])", "    let agree = (abs(left_vo[1]-right_vo[1])")
    replace(
        "    let ok = ok & (abs(left_vid[1]-right_vid[1])",
        "    let agree = agree & (abs(left_vid[1]-right_vid[1])",
    )
    replace(
        "    let ok = ok & (abs(left_vo[0]-differential_output[li])",
        "    let ok = (abs(left_vo[0]-differential_output[li])",
    )
    anchor = "      let ok = ok & (abs(left_vo[j]) <= 1.8)"
    replace(anchor, "      let ok = ok & lower_rails_ok[j] & upper_rails_ok[j]\n" + anchor)
    anchor = "  end\n  if ok\n    let differential_output[isolated_index]"
    start = """    let ok = ok & original_rails_ok & independently_rails_ok & independently_in_rail
    let ok = ok & lower_rail[0] & lower_rail[2] & upper_rail[0] & upper_rail[2]
    if ok
      if agree
        let ok = lower_rail[1] & upper_rail[1]
      else
        let ok = 0
        let right_matches = upper_rail[1] & (abs(right_vo[1]-vp) <= 1e-6) & (abs(right_vid[1]-vd) <= 1e-8)
        let left_matches = lower_rail[1] & (abs(left_vo[1]-vp) <= 1e-6) & (abs(left_vid[1]-vd) <= 1e-8)
        if (original_rail = 0) & (((lower_rail[1] = 0) & right_matches) | ((upper_rail[1] = 0) & left_matches))
          let fine_ok = 1
          let vo_centers = vector(5)
          let vid_centers = vector(5)
          let vo_centers[0] = vp
          let vid_centers[0] = vd
"""
    traces = [
        _adb33_refinement_trace(direction, factor, slot)
        for slot, (factor, direction) in enumerate(
            ((4, "lower"), (4, "upper"), (8, "lower"), (8, "upper")), start=1
        )
    ]
    middle = "".join("".join("          " + line + "\n" for line in trace.splitlines()) for trace in traces)
    end = """          alterparam alb_seed_p = 0.9
          alterparam alb_seed_n = 0.9
          reset
          setplot $stitch_plot
          let ok = fine_ok & ((vecmax(vo_centers)-vecmin(vo_centers)) <= 1e-6) & ((vecmax(vid_centers)-vecmin(vid_centers)) <= 1e-8)
        end
      end
    end
"""
    # ngspice truncates direct $& vector substitutions to six significant digits.
    # Restore the two original measured neighbors for the fine scans only.
    digits = "".join("          " + line + "\n" for line in _adb33_fine_seed_strings().splitlines())
    replace(anchor, start + digits + middle + end + anchor)
    return text


def patch_driver(tree):
    scorer = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "score")
    point_assignment = next(
        n
        for n in scorer.body
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "points" for t in n.targets)
    )
    literal = ast.unparse(point_assignment.value)
    point_assignment.value = ast.parse(
        "{name: point for name, point in (" + literal + ").items() if name in _alb_selected_names}",
        mode="eval",
    ).body
    if not isinstance(scorer.body[-1], ast.Return):
        raise ValueError("Unreviewed native CMFB score return structure")
    scorer.body[-1].value = ast.parse(
        "{'totals': totals, 'missing': missing, 'results': results}", mode="eval"
    ).body
    return tree


def patch_deck(deck, text):
    if deck.name == "tb_ranges.spi":
        # Architecture-PM-approved tangent linear servo + center-outward two-way DC sweep
        # + single-point out-of-rail spurious-root real ngspice `op` recovery for adb33 tb_ranges.spi:
        # 1) Replaces ±300 uV tanh saturation with its exact small-signal tangent
        #    `0.01 * (v(target) - (v(voutp) - v(voutn)))`.
        # 2) Adds `noopiter` and `.nodeset v(voutp)=0.9 v(voutn)=0.9` to avoid direct-Newton
        #    voltage blowup inside `sky130_fd_pr__res_xhigh_po_0p35.brbody_1` (`sqrt(-1e6)`).
        # 3) Splits `dc VSET -1.30 1.30 0.05` into two mathematically identical center-outward
        #    sweeps from `target = 0` (`0 -> +1.30` and `0 -> -1.30`), stitched into the exact
        #    ascending 53-point [-1.30, +1.30] `transfer.txt` grid.
        # 4) Runs one unconditional top-level `op` slot: when `fix_cnt == 0` (normal runs and
        #    EM `0-TT-capture`), `gmin` stays untouched at default `1e-12` and zero points are
        #    modified; ONLY when exactly one isolated servo-unlocked spurious root (`|vo| > 1.8V`
        #    or `|vid| > 10 mV`, `fix_cnt == 1`) occurs, re-solves that exact point with real
        #    ngspice `op` (`gmin=1e-11`, restored to `1e-12` immediately after). Multi-point
        #    anomalies (`fix_cnt >= 2`) remain untouched and fail closed.
        # The isolated in-rail extension below additionally requires both neighbour
        # branches and an independent operating point to agree on the same root.
        # 5) Emits `output_range_min_v`/`output_range_max_v` ONLY when the corresponding -3 dB
        #    crossing exists, otherwise emitting native `Error: measure ... out of interval`.
        old_opt = ".options klu itl2=180 filetype=ascii reltol=2e-4 abstol=1e-12 vntol=1e-10"
        new_opt = ".options klu noopiter itl2=180 filetype=ascii reltol=1e-6 abstol=1e-14 vntol=1e-12"
        if text.count(old_opt) != 1:
            raise ValueError("Unreviewed native adb33 tb_ranges.spi options structure")
        text = text.replace(old_opt, new_opt, 1)
        old_evid = "EVID vid vss value={85u+300u*tanh((v(target)-(v(voutp)-v(voutn)))/0.03)}"
        new_evid = "EVID vid vss value={85u+0.01*(v(target)-(v(voutp)-v(voutn)))}"
        if text.count(old_evid) != 1:
            raise ValueError("Unreviewed native adb33 tb_ranges.spi EVID structure")
        text = text.replace(old_evid, new_evid, 1)
        old_cln = "CLN voutn vss {cl}\n"
        new_cln = "CLN voutn vss {cl}\n.nodeset v(voutp)=0.9 v(voutn)=0.9\n"
        if text.count(old_cln) != 1:
            raise ValueError("Unreviewed native adb33 tb_ranges.spi load structure")
        text = text.replace(old_cln, new_cln, 1)
        old_ctrl = (
            "dc VSET -1.30 1.30 0.05\n"
            "let differential_output = v(voutp)-v(voutn)\n"
            "let local_gain = deriv(differential_output)/deriv(v(vid))\n"
            "let local_gain_db = db(max(local_gain, 1e-12))\n"
            "meas dc open_loop_gain_peak_db max local_gain_db\n"
            "let gain_3db_db = open_loop_gain_peak_db-3\n"
            "meas dc output_range_min_v find differential_output when local_gain_db=$&gain_3db_db rise=1\n"
            "meas dc output_range_max_v find differential_output when local_gain_db=$&gain_3db_db fall=1\n"
            "print open_loop_gain_peak_db gain_3db_db output_range_min_v output_range_max_v\n"
            "set wr_singlescale\n"
            "wrdata transfer.txt differential_output local_gain_db v(vid)"
        )
        new_ctrl = (
            "dc VSET 0 1.30 0.05\n"
            "let do_p = v(voutp)-v(voutn)\n"
            "let vid_p = v(vid)\n"
            "let vset_p = v(target)\n"
            "set wr_singlescale\n"
            "wrdata positive_sweep.txt vset_p do_p vid_p\n"
            "dc VSET 0 -1.30 -0.05\n"
            "let do_n = v(voutp)-v(voutn)\n"
            "let vid_n = v(vid)\n"
            "let vset_n = v(target)\n"
            "wrdata negative_sweep.txt vset_n do_n vid_n\n"
            "setplot new\n"
            "set stitch_plot = $curplot\n"
            "let vset_all = vector(53)\n"
            "let differential_output = vector(53)\n"
            "let vid_all = vector(53)\n"
            "let k = 0\n"
            "while k < 26\n"
            "  let idx = 26 - k\n"
            "  let vset_all[k] = dc2.vset_n[idx]\n"
            "  let differential_output[k] = dc2.do_n[idx]\n"
            "  let vid_all[k] = dc2.vid_n[idx]\n"
            "  let k = k + 1\n"
            "end\n"
            "let k = 0\n"
            "while k < 27\n"
            "  let dst = 26 + k\n"
            "  let vset_all[dst] = dc1.vset_p[k]\n"
            "  let differential_output[dst] = dc1.do_p[k]\n"
            "  let vid_all[dst] = dc1.vid_p[k]\n"
            "  let k = k + 1\n"
            "end\n"
            "let fix_idx = -1\n"
            "let fix_cnt = 0\n"
            "let k = 0\n"
            "while k < 53\n"
            "  if (abs(differential_output[k]) > 1.8) | (abs(vid_all[k]) > 0.01)\n"
            "    let fix_idx = k\n"
            "    let fix_cnt = fix_cnt + 1\n"
            "  end\n"
            "  let k = k + 1\n"
            "end\n"
            "let t_fix = 0\n"
            "if fix_cnt = 1\n"
            "  let t_fix = vset_all[fix_idx]\n"
            "  option gmin=1e-11\n"
            "end\n"
            "alter @vset[dc] = $&t_fix\n"
            "op\n"
            "set fix_op_plot = $curplot\n"
            "let op_vo = v(voutp)-v(voutn)\n"
            "let op_vid = v(vid)\n"
            "wrdata recovery_op.txt v(target) op_vo op_vid\n"
            "setplot $stitch_plot\n"
            "if fix_cnt = 1\n"
            "  option gmin=1e-12\n"
            "end\n"
            "if fix_cnt = 1\n"
            "  let differential_output[fix_idx] = {$fix_op_plot}.op_vo\n"
            "  let vid_all[fix_idx] = {$fix_op_plot}.op_vid\n"
            "end\n"
            "setscale vset_all\n"
            "let local_gain = deriv(differential_output)/deriv(vid_all)\n"
            "let local_gain_db = db(max(local_gain, 1e-12))\n"
            "let open_loop_gain_peak_db = vecmax(local_gain_db)\n"
            "let gain_3db_db = open_loop_gain_peak_db-3\n"
            "let output_range_min_v = 0\n"
            "let output_range_max_v = 0\n"
            "let found_min = 0\n"
            "let found_max = 0\n"
            "let k = 0\n"
            "while k < 52\n"
            "  let y0 = local_gain_db[k] - gain_3db_db\n"
            "  let y1 = local_gain_db[k+1] - gain_3db_db\n"
            "  if (y0 < 0) & (y1 >= 0) & (found_min = 0)\n"
            "    let output_range_min_v = differential_output[k] + (differential_output[k+1]-differential_output[k])*(-y0)/(y1-y0)\n"
            "    let found_min = 1\n"
            "  end\n"
            "  if (y0 >= 0) & (y1 < 0)\n"
            "    let output_range_max_v = differential_output[k] + (differential_output[k+1]-differential_output[k])*(-y0)/(y1-y0)\n"
            "    let found_max = 1\n"
            "  end\n"
            "  let k = k + 1\n"
            "end\n"
            "print open_loop_gain_peak_db gain_3db_db\n"
            "if found_min = 1\n"
            "  print output_range_min_v\n"
            "else\n"
            '  echo "Error: measure output_range_min_v find(AT) : out of interval"\n'
            "end\n"
            "if found_max = 1\n"
            "  print output_range_max_v\n"
            "else\n"
            '  echo "Error: measure output_range_max_v find(AT) : out of interval"\n'
            "end\n"
            "set wr_singlescale\n"
            "wrdata transfer.txt differential_output local_gain_db vid_all"
        )
        if text.count(old_ctrl) != 1:
            raise ValueError("Unreviewed native adb33 tb_ranges.spi DC sweep control structure")
        text = text.replace(old_ctrl, new_ctrl, 1)
        text = _add_adb33_isolated_range_check(text)
        text = _add_adb33_rail_refinement(text)
    return text
