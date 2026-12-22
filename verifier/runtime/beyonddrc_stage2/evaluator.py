"""Unified Frozen Paper-Final Stage-2 (L2) 5-Channel Physical Stress Evaluator.

Evaluates a single SKY130 analog layout GDS across the 5 frozen physical stress
channels of BeyondDRC in one unified pass (sharing one PEX extraction, one
extraction-to-GDS device binding with order-preserving L1 parity, and one
UNBCSM nominal baseline warm-up):

  1. Via Redundancy (Via): Tarjan topological BEOL single-via bridge cuts N_sv
     (mcon..via4; FEOL licon1 is reported separately as a non-scored diagnostic
     `feol_licon1_spof`), p_open = 0.01, S_via = 0.99 ** N_sv.
  2. Electromigration (EM): Multi-corner active current envelope + GDS
     Kirchhoff resistive mesh + SKY130 90 C TLEF limits + exact Black 125 C
     derating (~0.374122), S_EM = exp(-1 / m_EM^2).
  3. Substrate Coupling (Sub3D): 7-layer 3D FVM (1,000,000-node mesh budget)
     with zero-conductance N-well/p-sub DC isolation, 4-side 5 um outside
     midpoint surface +/-100 uA injection, |dV_body| <= 0.25 V clamp. Uses
     OP/AC/DC bench scope (`skip_tran=True`) on OP/AC/DC-eligible circuits by
     default to match the frozen paper protocol (`--full-tran-sub3d` opts into
     full transient Sub3D).
  4. Process Gradient (Grad3): 3 uV/um MOS/BJT + 5e-7/um Res (R_RATIO=1/6 V^-1)
     + 2e-7/um Cap (C_RATIO=1/15 V^-1) across +/-X, +/-Y (adb06 TT-only).
  5. Well Proximity Effect (WPE): 4-direction BSIM4 SCA projected-edge
     area-average integral kernel, k_well = 10 mV*um^2, V_{G,int} = V_{G,ext} - dV_th.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import asdict
import gc
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from typing import Any

from . import scoring

GRAD3_V_PER_UM = 3e-6
R_RATIO = 1.0 / 6.0
C_RATIO = 1.0 / 15.0
WPE_1X_AMPLITUDE = 0.01
DIRECTIONS = ("+X", "-X", "+Y", "-Y")
STRICT_SPARSE_PINNED_SLUGS = frozenset({"adb06", "adb25", "adb41"})

_SPARSE_SIM_RUNTIME_PATCH = """

# BEYONDDRC_FORCE_SPARSE_BEGIN
def resolve_pinned_solver(*args, **kwargs):
    return 'sparse'

def _effective_allows_klu(*args, **kwargs):
    return False
# BEYONDDRC_FORCE_SPARSE_END
"""

_SPARSE_CASES_PATCH = """

# BEYONDDRC_FORCE_SPARSE_BEGIN
def native_allows_klu(*args, **kwargs):
    return False
# BEYONDDRC_FORCE_SPARSE_END
"""


_SPARSE_SCOPE_LOCK = threading.Lock()
_SPARSE_SCOPE_DEPTH = 0
_SPARSE_SCOPE_ORIG: dict[str, Any] = {}


@contextmanager
def _strict_sparse_solver_scope():
    """Temporarily force Sparse solver in parent process and private driver copies, restoring on exit.

    Uses a mutex-protected reference count so overlapping concurrent scopes in the
    same process restore the true original solver hooks only when the last active
    scope exits.
    """
    global _SPARSE_SCOPE_DEPTH
    from . import native_adapter_cases as nac
    from . import sim_runtime as sr

    with _SPARSE_SCOPE_LOCK:
        if _SPARSE_SCOPE_DEPTH == 0:
            orig_sr_install_hook = sr.install_native_hook
            _SPARSE_SCOPE_ORIG.clear()
            _SPARSE_SCOPE_ORIG.update({
                "nac_allows_klu": nac.native_allows_klu,
                "sr_allows_klu": sr.native_allows_klu,
                "sr_eff_allows_klu": sr._effective_allows_klu,
                "sr_resolve_pinned": sr.resolve_pinned_solver,
                "sr_install_hook": orig_sr_install_hook,
            })

            def _sparse_install_native_hook(driver):
                hooked = orig_sr_install_hook(driver)
                driver_path = Path(driver)
                rt_copy = driver_path.with_name("alb_sim_runtime.py")
                if rt_copy.is_file():
                    txt = rt_copy.read_text(encoding="utf-8")
                    if "BEYONDDRC_FORCE_SPARSE_BEGIN" not in txt:
                        rt_copy.write_text(txt + _SPARSE_SIM_RUNTIME_PATCH, encoding="utf-8")
                cases_copy = driver_path.with_name("alb_native_cases.py")
                if cases_copy.is_file():
                    txt = cases_copy.read_text(encoding="utf-8")
                    if "BEYONDDRC_FORCE_SPARSE_BEGIN" not in txt:
                        cases_copy.write_text(txt + _SPARSE_CASES_PATCH, encoding="utf-8")
                amp_copy = driver_path.with_name("alb_native_amplifiers.py")
                if amp_copy.is_file():
                    txt = amp_copy.read_text(encoding="utf-8")
                    if "preferred_solver = 'klu'" in txt:
                        amp_copy.write_text(
                            txt.replace("preferred_solver = 'klu'", "preferred_solver = 'sparse'"),
                            encoding="utf-8",
                        )
                return hooked

            nac.native_allows_klu = lambda *a, **kw: False
            sr.native_allows_klu = lambda *a, **kw: False
            sr._effective_allows_klu = lambda *a, **kw: False
            sr.resolve_pinned_solver = lambda *a, **kw: "sparse"
            sr.install_native_hook = _sparse_install_native_hook
        _SPARSE_SCOPE_DEPTH += 1
    try:
        yield
    finally:
        with _SPARSE_SCOPE_LOCK:
            _SPARSE_SCOPE_DEPTH -= 1
            if _SPARSE_SCOPE_DEPTH == 0:
                nac.native_allows_klu = _SPARSE_SCOPE_ORIG["nac_allows_klu"]
                sr.native_allows_klu = _SPARSE_SCOPE_ORIG["sr_allows_klu"]
                sr._effective_allows_klu = _SPARSE_SCOPE_ORIG["sr_eff_allows_klu"]
                sr.resolve_pinned_solver = _SPARSE_SCOPE_ORIG["sr_resolve_pinned"]
                sr.install_native_hook = _SPARSE_SCOPE_ORIG["sr_install_hook"]
                _SPARSE_SCOPE_ORIG.clear()


_EM_INTEGRITY_MARKERS = (
    "sha256 mismatch",
    "sha256 does not match",
    "hash mismatch",
    "checksum",
    "terminal identities differ",
    "conflicting em extraction bundles",
    "captured em deck changed",
)


def _em_integrity_error_reason(em_payload: dict[str, Any] | None) -> str | None:
    """Return an error reason if an EM result reports evidence/hash tampering."""
    if not isinstance(em_payload, dict):
        return None
    candidates: list[str] = []
    for key in ("terminal_binding_provenance", "branch_geometry_provenance"):
        prov = em_payload.get(key)
        if isinstance(prov, dict) and prov.get("status") == "fail_closed" and prov.get("reason"):
            candidates.append(str(prov["reason"]))
    if em_payload.get("terminal_binding_error"):
        candidates.append(str(em_payload["terminal_binding_error"]))
    if em_payload.get("status") != "measured" and em_payload.get("reason"):
        candidates.append(str(em_payload["reason"]))
    for msg in candidates:
        low = msg.lower()
        if any(tok in low for tok in _EM_INTEGRITY_MARKERS):
            return msg
    return None


def _build_stage2_summary(rec: dict[str, Any]) -> dict[str, Any]:
    """Construct the canonical 25-field stage2_summary.json payload from a stage2_result dict."""
    eff_cmp = rec.get("vs_reference") or {}
    channels = rec.get("channels") or {}
    ch_statuses = rec.get("channel_statuses")
    if not isinstance(ch_statuses, dict):
        ch_statuses = {
            c: (channels.get(c) or {}).get("status", "fail_closed")
            for c in ("Via", "EM", "Sub3D", "Grad3", "WPE")
        }
    return {
        "schema": "beyonddrc.stage2.summary.v1",
        "task_id": rec.get("task_id"),
        "circuit": rec.get("circuit"),
        "gds_sha256": rec.get("gds_sha256"),
        "status": rec.get("status"),
        "error": rec.get("error"),
        "stage1_pass": rec.get("stage1_pass"),
        "candidate_stage1_pass": rec.get("candidate_stage1_pass"),
        "channel_statuses": ch_statuses,
        "N_sv": rec.get("N_sv"),
        "feol_licon1_spof": rec.get("feol_licon1_spof"),
        "S_via": rec.get("S_via"),
        "em_90c_margin": rec.get("em_90c_margin"),
        "em_125c_margin": rec.get("em_125c_margin"),
        "S_em_90c": rec.get("S_em_90c"),
        "Sub3D_s": (channels.get("Sub3D") or {}).get("s"),
        "Grad3_s": (channels.get("Grad3") or {}).get("s"),
        "WPE_s": (channels.get("WPE") or {}).get("s"),
        "area_um2": rec.get("area_um2"),
        "area_ratio_vs_reference": eff_cmp.get("area_ratio_vs_reference"),
        "stress_win_score": eff_cmp.get("stress_win_score"),
        "stress_win_pct": eff_cmp.get("stress_win_pct"),
        "overall_outcome": eff_cmp.get("overall_outcome"),
        "channel_outcomes": eff_cmp.get("channel_outcomes"),
        "wall_sec": rec.get("wall_sec"),
    }


def _fallback_error_result(
    *,
    task_id: str,
    slug: str,
    gds_path: Path,
    gds_sha: str | None,
    contract_sha: str,
    error_msg: str,
    wall_sec: float,
    stage1_pass: bool | None = None,
    rcx_sha: str | None = None,
    bound_rcx_sha: str | None = None,
    solver_mode: str | None = None,
    full_tran_sub3d: bool = False,
    sub3d_actual_pitch_um: float | None = None,
    corner_scope: str | None = None,
    corners: list[str] | None = None,
    area_um2: float | None = None,
    wall_breakdown: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Build a guaranteed JSON-serializable pure-primitive status='error' Stage-2 record."""
    empty_field = {"status": "fail_closed", "s": None, "retention": None, "metrics": {}}
    safe_area = float(area_um2) if scoring._is_finite_number(area_um2) else None
    safe_pitch = float(sub3d_actual_pitch_um) if scoring._is_finite_number(sub3d_actual_pitch_um) else None
    safe_wall = float(wall_sec) if scoring._is_finite_number(wall_sec) else 0.0
    safe_wb = {
        str(k): float(v)
        for k, v in (wall_breakdown or {}).items()
        if scoring._is_finite_number(v)
    }
    rec: dict[str, Any] = {
        "schema": "beyonddrc.stage2.v1",
        "task_id": str(task_id),
        "circuit": str(slug),
        "gds_path": str(gds_path),
        "gds_sha256": str(gds_sha) if gds_sha is not None else None,
        "contract_sha256": str(contract_sha),
        "rcx_sha256": str(rcx_sha) if rcx_sha is not None else None,
        "bound_rcx_sha256": str(bound_rcx_sha) if bound_rcx_sha is not None else None,
        "solver_mode": str(solver_mode) if solver_mode is not None else None,
        "sub3d_full_tran": bool(full_tran_sub3d),
        "sub3d_actual_pitch_um": safe_pitch,
        "corner_scope": str(corner_scope) if corner_scope is not None else None,
        "corners": [str(c) for c in (corners or [])],
        "area_um2": safe_area,
        "status": "error",
        "channel_statuses": {k: "fail_closed" for k in scoring.REQUIRED_CHANNELS},
        "N_sv": None,
        "N_sv_by_layer": {},
        "feol_licon1_spof": None,
        "S_via": None,
        "em_90c_margin": None,
        "em_125c_margin": None,
        "S_em_90c": None,
        "S_em_125c": None,
        "channels": {
            "Via": {"status": "fail_closed", "N_sv": None},
            "EM": {"status": "fail_closed", "em_90c_margin": None},
            "Sub3D": dict(empty_field),
            "Grad3": dict(empty_field),
            "WPE": dict(empty_field),
        },
        "error": str(error_msg),
        "wall_sec": round(safe_wall, 3),
        "wall_breakdown": safe_wb,
    }
    if stage1_pass is not None:
        rec["stage1_pass"] = bool(stage1_pass)
        rec["candidate_stage1_pass"] = bool(stage1_pass)
        rec["vs_reference"] = None
    return rec


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _calibrate_passive_rc_axes(
    grad_axes: dict[str, dict[str, dict[str, float]]],
) -> dict[str, dict[str, dict[str, float]]]:
    """Apply foundry-calibrated passive R/C gradient ratios (1/6 V^-1, 1/15 V^-1)."""
    out = {}
    for ax_name, dev_map in grad_axes.items():
        new_map = {}
        for dname, fields in dev_map.items():
            nf = dict(fields)
            if "fractional_r" in nf:
                nf["fractional_r"] = float(nf["fractional_r"]) * R_RATIO
            if "fractional_c" in nf:
                nf["fractional_c"] = float(nf["fractional_c"]) * C_RATIO
            new_map[dname] = nf
        out[ax_name] = new_map
    return out


def _build_stage2_plan(context: dict[str, Any]) -> dict[str, Any]:
    """Build the automatic physical stress plan for the 5 frozen channels."""
    from .native_adapter_plans import build_plan
    from .native_device_geometry import bind_extraction, preserve_l1_semantics
    from .native_perturbation_adapter import digest, spatial_coefficients, substrate_members
    from .native_physical_plan import (
        automatic_execution_inputs,
        extraction_inputs,
        official_passive_sources,
    )
    from .external_probe_common import sha256
    from .physical_acquisition import substrate
    from .runtime_helpers import write_json
    from .substrate_thermal_pde_probe import SUBSTRATE_DC_MODEL_VERSION
    from .uncertainty_common import contract_top_cell, load_regions
    from .wpe_sensitivity_probe import (
        GEOMETRY_MODEL as WPE_GEOMETRY_MODEL,
        bind_channels,
        gds_channels,
    )

    task, out = context["task"], context["out"]
    top_cell = context.get("top_cell") or contract_top_cell(task)
    native = build_plan(task, include_skewed=False)
    rcx, ext, res_ext, evidence = extraction_inputs(context)
    bound = bind_extraction(context["gds"], rcx, ext, res_ext, evidence, top_cell=top_cell)
    if Path(rcx).resolve() != Path(context["rcx"]).resolve():
        bound["netlist"], bound["bindings"], bound["l1_parity"] = preserve_l1_semantics(
            Path(context["rcx"]).read_text(), bound["netlist"], bound["bindings"]
        )
        bound["netlist_sha256"] = sha256(bound["netlist"].encode())
    bindings = bound["bindings"]
    bound_path = out / "bound-native-rcx.spice"
    bound_path.write_text(bound["netlist"], encoding="utf-8")
    serial = {name: {k: v for k, v in row.items() if k != "polygon"} for name, row in bindings.items()}
    write_json(
        out / "native-device-bindings.json",
        {**{k: v for k, v in bound.items() if k not in ("bindings", "netlist")}, "devices": serial},
        overwrite=True,
    )

    members = {
        f"{kind}:{axis}": spatial_coefficients(bindings, kind, axis)
        for kind in ("mos", "res", "cap", "bjt")
        for axis in ("x", "y", "xx", "yy", "xy")
        if any(b["kind"] == kind for b in bindings.values())
    }
    wpe = bind_channels(gds_channels(context["gds"], top=top_cell)["channels"], bindings)
    if wpe:
        members["wpe"] = {name: {"vth_v": value} for name, value in wpe.items()}

    dbu, regions = load_regions(context["gds"], top=top_cell)

    substrate_folder = out / "bound-substrate"
    substrate_folder.mkdir(exist_ok=True)
    sub_context = {
        **context,
        "top_cell": top_cell,
        "out": substrate_folder,
        "geometry": (dbu, regions),
        "channels": [{**row, "instance": name} for name, row in bindings.items() if row["kind"] == "mos"],
    }
    sub_result = None
    substrate_fields = {}
    body = {}
    substrate_plan_error = None
    try:
        sub_result = substrate(sub_context)
        substrate_fields = json.loads((substrate_folder / "substrate_fields.json").read_text(encoding="utf-8"))
        body = substrate_members(substrate_fields, {name: b for name, b in bindings.items() if b["kind"] == "mos"})
    except ValueError as exc:
        # Legitimate geometry/mesh-identity or node-budget abstention; fatal errors (e.g. MemoryError) propagate.
        substrate_plan_error = str(exc)

    execution_context = {
        **context,
        "top_cell": top_cell,
        "source": {**evidence, "rcx_path": str(bound_path), "rcx_sha256": digest(bound_path)},
    }
    if substrate_plan_error is not None:
        execution_context["substrate_3d_plan_error"] = substrate_plan_error
    execution = automatic_execution_inputs(execution_context, bound_path, native, bindings, substrate_fields)
    if execution.get("em_extraction"):
        execution["em_extraction"]["derivation"] = {
            "source_rcx_path": str(rcx),
            "source_rcx_sha256": digest(rcx),
            "binding_receipt_path": str(out / "native-device-bindings.json"),
            "binding_receipt_sha256": digest(out / "native-device-bindings.json"),
            "method": "bind_extraction exact physical recognition; order-preserving L1 parity",
        }

    plan = {
        "task_id": task.name,
        "gds_sha256": digest(context["gds"]),
        "rcx_sha256": digest(context["rcx"]),
        "bound_rcx": str(bound_path),
        "bound_rcx_sha256": digest(bound_path),
        "native_plan": native,
        "wpe_geometry_model": WPE_GEOMETRY_MODEL,
        **({"top_cell": top_cell} if top_cell else {}),
        "families": {"spatial_mismatch": members, "substrate_3d": body},
        "substrate_dc_model": substrate_fields.get("substrate_dc_model", SUBSTRATE_DC_MODEL_VERSION),
        "substrate_dc_actual_pitch_um": (
            sub_result.get("actual_pitch_um")
            if isinstance(sub_result, dict) and sub_result.get("actual_pitch_um") is not None
            else substrate_fields.get("actual_pitch_um", substrate_fields.get("pitch_um"))
        ),
        **({"substrate_3d_plan_error": substrate_plan_error} if substrate_plan_error is not None else {}),
        "pdk_sources": official_passive_sources(bindings, context.get("pdk_root", "/foss/pdks/sky130A")),
        "bindings": serial,
        "pdk_root": str(context.get("pdk_root", "/foss/pdks/sky130A")),
        "source": "automatic exact extraction/GDS binding (Stage-2 5-channel)",
        "electrical_verified": False,
        **execution,
    }
    write_json(out / "automatic-physical-plan.json", plan, overwrite=True)
    return plan


def _run_grad3_and_wpe1x(
    task: Path,
    text: str,
    out: Path,
    corners: list[Any],
    native_plan: dict[str, Any],
    bundle: dict[str, Any],
    bindings: dict[str, Any],
    wpe_phi: dict[str, float],
    *,
    pdk_sources: dict[str, str],
    runner: Any,
    workers: int,
    nominal_baselines: dict[str, Any],
    unbcsm: Any,
    re_eval_sb_fn: Any,
    stress_options: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run exact Grad3 (3 uV/um, R_RATIO=1/6, C_RATIO=1/15) and WPE (1x) sharing UNBCSM baselines."""
    from . import direct_electrical as de
    from . import native_perturbation_adapter as adapter
    from .sim_runtime import ordered_map
    from .wpe_sensitivity_probe import GEOMETRY_MODEL as WPE_GEOMETRY_MODEL

    lpt_corners = de._lpt_ordered_corners(corners)

    # --- 1. Process Gradient @ 3 uV/um with calibrated passive R/C ratios ---
    grad_per_corner: dict[str, Any] = {}
    origin = None
    try:
        raw_axes, origin, _ = de.coupled_spatial_gradient_members(bindings)
        grad_axes = _calibrate_passive_rc_axes(raw_axes)
        max_rc = max(
            (
                abs(v)
                for ax in grad_axes.values()
                for fields in ax.values()
                for k, v in fields.items()
                if k in ("fractional_r", "fractional_c")
            ),
            default=0.0,
        )
        grad_safe_limit = 0.5 / max_rc if max_rc else math.inf
        grad_amp = min(GRAD3_V_PER_UM, grad_safe_limit)
        grad_perts = {
            "+X": adapter.scale_perturbations(grad_axes["x"], grad_amp),
            "-X": adapter.scale_perturbations(grad_axes["x"], -grad_amp),
            "+Y": adapter.scale_perturbations(grad_axes["y"], grad_amp),
            "-Y": adapter.scale_perturbations(grad_axes["y"], -grad_amp),
        }
        grad_variants = de._emit_topology_matched_variants(text, grad_perts, pdk_sources=pdk_sources)

        def _make_grad_var(scen_label, g_mid):
            ax_k = "x" if scen_label in ("+X", "-X") else "y"
            sgn = 1.0 if scen_label.startswith("+") else -1.0
            pert = adapter.scale_perturbations(grad_axes[ax_k], sgn * float(g_mid))
            return de._emit_topology_matched_variants(text, {scen_label: pert}, pdk_sources=pdk_sources)[scen_label]

        def _eval_grad_corner(corner):
            try:
                c_bundle = adapter.applicable_bundle(bundle, native_plan, corner)
                _, g_resp = de._run_variants_with_guards(
                    task,
                    text,
                    grad_variants,
                    out / "electrical_grad3" / corner.name / "spatial_gradient_1st_3uv",
                    corner,
                    native_plan,
                    c_bundle,
                    label="Spatial gradient",
                    runner=runner,
                    alter_batch=False,
                    workers=workers,
                    skip_tran=False,
                    nominal_baselines=nominal_baselines,
                    unbcsm=unbcsm,
                    re_eval_sb_fn=re_eval_sb_fn,
                    scenario_amps={k: grad_amp for k in DIRECTIONS},
                    make_variant_at_scale=_make_grad_var,
                    stress_options=stress_options,
                    nominal_amplitudes={k: GRAD3_V_PER_UM for k in DIRECTIONS},
                    safe_amplitude=lambda g: min(g, grad_safe_limit),
                    run_variants_fn=adapter.run_native_variants,
                )
                g_resp.update(
                    origin_um=origin,
                    bench_scope="full_with_tran",
                    directions=list(DIRECTIONS),
                    corner=corner.name,
                )
                return corner.name, g_resp
            except (subprocess.TimeoutExpired, TimeoutError) as exc:
                return corner.name, {
                    "status": "timed_out", "timed_out": True, "reason": str(exc),
                    "error_type": type(exc).__name__, "corner": corner.name,
                }
            except (ValueError, de.SolverParityError) as exc:
                is_to = de._is_timeout_exception(exc)
                return corner.name, {
                    "status": "timed_out" if is_to else "fail_closed",
                    **({"timed_out": True} if is_to else {}),
                    "reason": str(exc), "error_type": type(exc).__name__, "corner": corner.name,
                }

        raw_g = dict(ordered_map(_eval_grad_corner, lpt_corners, workers))
        for c in corners:
            if c.name in raw_g:
                grad_per_corner[c.name] = raw_g[c.name]
    except ValueError as exc:
        for c in corners:
            grad_per_corner[c.name] = {
                "status": "fail_closed", "reason": str(exc),
                "error_type": type(exc).__name__, "corner": c.name,
            }

    grad_group = {
        "amplitude_v_per_um": GRAD3_V_PER_UM,
        "r_ratio_per_v": R_RATIO,
        "c_ratio_per_v": C_RATIO,
        "origin_um": origin,
        "per_corner": grad_per_corner,
    }

    # --- 2. WPE @ 1x (k_well = 10 mV*um^2) ---
    wpe_per_member: dict[str, Any] = {}
    try:
        if not wpe_phi:
            raise ValueError("Missing bound WPE channel coefficients")
        wpe_coeffs = de.wpe_unidirectional_coefficients(wpe_phi, bindings)
        wpe_perts = {"1x": adapter.scale_perturbations(wpe_coeffs, WPE_1X_AMPLITUDE)}
        wpe_variants = de._emit_topology_matched_variants(text, wpe_perts, pdk_sources=pdk_sources)

        def _make_wpe_var(scen_label, g_mid):
            pert = adapter.scale_perturbations(wpe_coeffs, float(g_mid))
            return de._emit_topology_matched_variants(text, {scen_label: pert}, pdk_sources=pdk_sources)[scen_label]

        def _eval_wpe_corner(corner):
            key = f"{corner.name}:wpe"
            try:
                c_bundle = adapter.applicable_bundle(bundle, native_plan, corner)
                _, w_resp = de._run_variants_with_guards(
                    task,
                    text,
                    wpe_variants,
                    out / "electrical_wpe" / corner.name / "wpe",
                    corner,
                    native_plan,
                    c_bundle,
                    label="WPE",
                    runner=runner,
                    alter_batch=False,
                    workers=workers,
                    skip_tran=False,
                    nominal_baselines=nominal_baselines,
                    unbcsm=unbcsm,
                    re_eval_sb_fn=re_eval_sb_fn,
                    scenario_amps={"1x": WPE_1X_AMPLITUDE},
                    make_variant_at_scale=_make_wpe_var,
                    stress_options=stress_options,
                    run_variants_fn=adapter.run_native_variants,
                )
                w_resp.update(
                    polarity_model="unidirectional_abs_vth_increase_nmos_pmos",
                    geometry_model=WPE_GEOMETRY_MODEL,
                    bench_scope="full_with_tran",
                    corner=corner.name,
                )
                return key, w_resp
            except (subprocess.TimeoutExpired, TimeoutError) as exc:
                return key, {
                    "status": "timed_out", "timed_out": True, "reason": str(exc),
                    "error_type": type(exc).__name__, "corner": corner.name,
                }
            except (ValueError, de.SolverParityError) as exc:
                is_to = de._is_timeout_exception(exc)
                return key, {
                    "status": "timed_out" if is_to else "fail_closed",
                    **({"timed_out": True} if is_to else {}),
                    "reason": str(exc), "error_type": type(exc).__name__, "corner": corner.name,
                }

        raw_w = dict(ordered_map(_eval_wpe_corner, lpt_corners, workers))
        for c in corners:
            k = f"{c.name}:wpe"
            if k in raw_w:
                wpe_per_member[k] = raw_w[k]
    except ValueError as exc:
        for c in corners:
            wpe_per_member[f"{c.name}:wpe"] = {
                "status": "fail_closed", "reason": str(exc),
                "error_type": type(exc).__name__, "corner": c.name,
            }

    wpe_group = {
        "k_well_v_um2": WPE_1X_AMPLITUDE,
        "geometry_model": WPE_GEOMETRY_MODEL,
        "per_member_corner": wpe_per_member,
    }
    return grad_group, wpe_group


def evaluate_single_layout(
    *,
    task_dir: Path,
    gds_path: Path,
    out_dir: Path,
    workers: int = 4,
    sim_timeout_sec: int = 5400,
    pdk_root: str = "/foss/pdks/sky130A",
    keep_work: bool = False,
    full_tran_sub3d: bool = False,
) -> dict[str, Any]:
    """Run the complete frozen 5-channel Stage-2 physical stress evaluation on one GDS."""
    from . import direct_electrical as de
    from . import native_perturbation_adapter as adapter
    from . import electrical_response as protocol
    from . import stress_grid
    from .native_adapter_cases import SPARSE_ONLY_TASKS
    from .physical_stress_probes import analyze_single_via_fault_tolerance
    from .runtime_helpers import extract_rcx, gds_footprint, sanitize_record
    from .sim_runtime import current_sim_slot_pool, ordered_map, resolve_cpu_budget, sim_slot_scope
    from .uncertainty_common import contract_top_cell

    task_dir = Path(task_dir).resolve()
    gds_path = Path(gds_path).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    contract_path = task_dir / "tests" / "contract.json"
    contract_json = json.loads(contract_path.read_text(encoding="utf-8"))
    task_id = str(contract_json.get("task_id") or task_dir.name)
    slug = scoring.circuit_slug(task_id)

    force_sparse = slug in STRICT_SPARSE_PINNED_SLUGS
    solver_mode = (
        "sparse_pinned"
        if force_sparse
        else ("sparse_native_only" if slug in SPARSE_ONLY_TASKS else "klu_first_unbcsm")
    )

    t_start = time.monotonic()
    gds_sha = _sha256_file(gds_path)
    contract_sha = _sha256_file(contract_path)
    bundle = protocol.load_contract(contract_path)
    specs = {s.key: s for s in bundle["specs"]}

    corners, corner_scope, _ = de._resolve_direct_corners(task_dir)
    corner_names = [c.name for c in corners]
    lpt_corners = de._lpt_ordered_corners(corners)
    stress_options = stress_grid.settings("fixed")

    work_parent = out_dir if keep_work else Path(tempfile.gettempdir())
    work_dir = Path(tempfile.mkdtemp(prefix=f"beyonddrc-s2-{slug}-", dir=str(work_parent)))

    wall_breakdown: dict[str, float] = {}
    area_row = None
    spof_res = None
    em_res = None
    grad_group: dict[str, Any] = {}
    wpe_group: dict[str, Any] = {}
    sub_group: dict[str, Any] = {}
    sub3d_actual_pitch_um: float | None = None
    rcx_sha = None
    bound_rcx_sha = None
    error_reason = None

    try:
        cpu_budget = resolve_cpu_budget(workers)
        worker_env_extra = {"ALB_SIM_TIMEOUT_SEC": str(int(sim_timeout_sec))}
        slot_ctx = sim_slot_scope(cpu_budget) if current_sim_slot_pool() is None else nullcontext()
        sparse_ctx = _strict_sparse_solver_scope() if force_sparse else nullcontext()

        with sparse_ctx, slot_ctx, adapter.native_extra_env_scope(worker_env_extra):
            top_cell = contract_top_cell(task_dir)

            # 1. Canonical manufacturing footprint
            t0 = time.monotonic()
            area_row = gds_footprint(gds_path, top_cell=top_cell)
            wall_breakdown["area_sec"] = round(time.monotonic() - t0, 3)

            # 2. Channel 1: Via Redundancy (Tarjan bridges, BEOL + FEOL licon1)
            t0 = time.monotonic()
            spof_res = analyze_single_via_fault_tolerance(gds_path, top_cell=top_cell)
            wall_breakdown["via_sec"] = round(time.monotonic() - t0, 3)

            # 3. Native RC extraction (analog-env pex --mode rc)
            t0 = time.monotonic()
            pex_dir = work_dir / "pex"
            pex_dir.mkdir(parents=True, exist_ok=True)
            rcx_path, evidence = extract_rcx(task_dir, gds_path, pex_dir)
            rcx_sha = evidence["rcx_sha256"]
            wall_breakdown["pex_sec"] = round(time.monotonic() - t0, 3)

            # 4. Physical stress plan (exact binding + order-preserving L1 parity + WPE + Sub3D FVM + EM maps)
            t0 = time.monotonic()
            plan_dir = work_dir / "eval"
            plan_dir.mkdir(parents=True, exist_ok=True)
            plan_ctx = {
                "task": task_dir,
                "gds": gds_path,
                "rcx": rcx_path,
                "out": plan_dir,
                "top_cell": top_cell,
                "source": evidence,
                "workers": cpu_budget,
                "pdk_root": pdk_root,
                "scored_only": True,
                "tt_only": (len(corners) == 1 and corners[0].name.upper() == "TT"),
                "selected_corners": corners,
                "op_ac_dc_only": de.task_supports_op_ac_dc(task_dir),
            }
            adapter_plan = _build_stage2_plan(plan_ctx)
            bound_rcx_sha = adapter_plan.get("bound_rcx_sha256")
            raw_pitch = adapter_plan.get("substrate_dc_actual_pitch_um")
            if isinstance(raw_pitch, (int, float)) and not isinstance(raw_pitch, bool) and math.isfinite(float(raw_pitch)):
                sub3d_actual_pitch_um = float(raw_pitch)
            native_plan = adapter_plan["native_plan"]
            source_path = Path(adapter_plan["bound_rcx"])
            text = source_path.read_text(encoding="utf-8")
            bindings = adapter_plan["bindings"]
            pdk_sources = adapter_plan["pdk_sources"]
            wpe_raw = {
                name: vals["vth_v"]
                for name, vals in (adapter_plan.get("families", {}).get("spatial_mismatch", {}).get("wpe") or {}).items()
            }
            substrate_body = adapter_plan.get("families", {}).get("substrate_3d") or {}
            adapter.validate_bound_l1(Path(rcx_path).read_text(encoding="utf-8"), text, bindings)
            wall_breakdown["plan_sec"] = round(time.monotonic() - t0, 3)

            # 5. UNBCSM Shared Nominal Baseline Warm-up (reused by EM, Sub3D, Grad3, WPE)
            base_runner = de._wrap_runner_with_timeout(adapter.run_native, sim_timeout_sec)
            shared_runner = adapter.make_baseline_cache_runner(base_runner, text)
            prev_runner = getattr(adapter._BASELINE_CACHE_LOCAL, "runner", None)
            adapter._BASELINE_CACHE_LOCAL.runner = shared_runner
            try:
                use_op_ac_dc = de.task_supports_op_ac_dc(task_dir)
                unbcsm = de.UNBCSMState(
                    plan_dir, corners, shared_runner=shared_runner, sim_timeout_sec=sim_timeout_sec
                )
                sb_bias_env = {}
                if task_id.startswith("sky130-adb33-"):
                    from .native_adb33_bias import bind_zero
                    sb_bias_env = bind_zero(plan_dir / "adb33-zero-references", text)

                def _run_shared_probe(sb_dir, corner):
                    with adapter.native_extra_env_scope(sb_bias_env):
                        return shared_runner(task_dir, text, sb_dir, corner, native_plan)

                def _warm_baseline(corner):
                    return de._warm_shared_baseline_with_degraded_klu_fallback(
                        corner,
                        out=plan_dir,
                        unbcsm=unbcsm,
                        shared_runner=shared_runner,
                        run_probe_fn=_run_shared_probe,
                        seed_tran_cache=use_op_ac_dc,
                        corner_bundle=adapter.applicable_bundle(bundle, native_plan, corner),
                    )

                def _re_eval_sb(corner, sb_dir, sb_receipt):
                    with adapter.native_extra_env_scope(
                        unbcsm.env_for_run(
                            receipt_path=sb_receipt, corner_name=corner.name, seed_tran_cache=use_op_ac_dc
                        )
                    ):
                        return _run_shared_probe(sb_dir, corner)

                t0 = time.monotonic()
                ordered_map(_warm_baseline, lpt_corners, min(cpu_budget, max(1, len(lpt_corners))))
                corners_needing_pre_reeval = []
                for corner in lpt_corners:
                    snap0 = unbcsm.snapshot_corner(corner.name)
                    sb_rec0 = snap0.get("sb_receipt")
                    if not isinstance(sb_rec0, dict) or not sb_rec0.get("records"):
                        continue
                    sb_sum0, sb_solvers0, _, sb_deg0 = de._summarize_provenance_records(sb_rec0["records"])
                    corner_u0 = corner.name.strip().upper()
                    has_mixed = any(len(sset) > 1 for sset in sb_solvers0.values())
                    has_deg_klu = any(
                        sb_sum0.get(k) != "sparse"
                        and (":" not in k or k.split(":", 1)[0].upper() == corner_u0)
                        for k in sb_deg0
                    )
                    if has_mixed or has_deg_klu:
                        corners_needing_pre_reeval.append((corner, snap0["epoch"], sb_rec0))
                if corners_needing_pre_reeval:
                    ordered_map(
                        lambda item: unbcsm.reconcile_variant_receipt(
                            item[0], item[2], re_eval_sb_fn=_re_eval_sb, start_epoch=item[1]
                        ),
                        corners_needing_pre_reeval,
                        min(cpu_budget, len(corners_needing_pre_reeval)),
                    )
                nominal_baselines = unbcsm.nominal_baselines
                wall_breakdown["baseline_sec"] = round(time.monotonic() - t0, 3)

                # 6. Channel 2: Electromigration (90 C SKY130 TLEF + Black 125 C derating 0.3741)
                t0 = time.monotonic()
                de_ctx = {
                    "task": task_dir,
                    "gds": gds_path,
                    "rcx": rcx_path,
                    "out": plan_dir,
                    "top_cell": top_cell,
                    "source": evidence,
                    "workers": cpu_budget,
                    "pdk_root": pdk_root,
                    "alter_batch": False,
                    "scored_only": True,
                    "stress_mode": "fixed",
                    "sim_timeout_sec": sim_timeout_sec,
                }
                try:
                    em_res = de._run_yield_lifetime_corners(
                        de_ctx,
                        text,
                        corners,
                        native_plan,
                        adapter_plan,
                        source_path,
                        shared_runner,
                        workers=cpu_budget,
                        unbcsm=unbcsm,
                        re_eval_sb_fn=_re_eval_sb,
                    )
                except (subprocess.TimeoutExpired, TimeoutError) as exc:
                    em_res = {"status": "timed_out", "reason": f"{type(exc).__name__}: {exc}"}
                except de.SolverParityError as exc:
                    # Only explicit solver-parity/timeout abstentions fail closed; corrupted capture
                    # JSON, deck checksum mismatches, and runtime errors propagate as fatal errors.
                    is_to = de._is_timeout_exception(exc)
                    em_res = {
                        "status": "timed_out" if is_to else "fail_closed",
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                em_integrity_err = _em_integrity_error_reason(em_res)
                if em_integrity_err is not None:
                    raise RuntimeError(f"EM evidence integrity error: {em_integrity_err}")
                wall_breakdown["em_sec"] = round(time.monotonic() - t0, 3)

                # 7. Channels 4 & 5: Process Gradient (3 uV/um) + WPE (1x)
                t0 = time.monotonic()
                grad_group, wpe_group = _run_grad3_and_wpe1x(
                    task_dir,
                    text,
                    plan_dir,
                    corners,
                    native_plan,
                    bundle,
                    bindings,
                    wpe_raw,
                    pdk_sources=pdk_sources,
                    runner=shared_runner,
                    workers=cpu_budget,
                    nominal_baselines=nominal_baselines,
                    unbcsm=unbcsm,
                    re_eval_sb_fn=_re_eval_sb,
                    stress_options=stress_options,
                )
                wall_breakdown["grad3_wpe_sec"] = round(time.monotonic() - t0, 3)

                # 8. Channel 3: Substrate Coupling (7-layer 3D FVM DC, +/-100 uA, 4-side)
                t0 = time.monotonic()
                if adapter_plan.get("substrate_3d_plan_error"):
                    sub_group = {
                        "status": "fail_closed",
                        "reason": str(adapter_plan["substrate_3d_plan_error"]),
                        "per_member_corner": {},
                    }
                else:
                    try:
                        sub_group = de._run_direct_substrate_dc(
                            task_dir,
                            text,
                            plan_dir,
                            corners,
                            native_plan,
                            bundle,
                            substrate_body,
                            runner=shared_runner,
                            alter_batch=False,
                            workers=cpu_budget,
                            skip_tran=(use_op_ac_dc and not full_tran_sub3d),
                            nominal_baselines=nominal_baselines,
                            actual_pitch_um=sub3d_actual_pitch_um,
                            unbcsm=unbcsm,
                            re_eval_sb_fn=_re_eval_sb,
                            stress_options=stress_options,
                        )
                    except (subprocess.TimeoutExpired, TimeoutError) as exc:
                        sub_group = {
                            "status": "timed_out",
                            "reason": f"{type(exc).__name__}: {exc}",
                            "per_member_corner": {},
                        }
                    except (ValueError, de.SolverParityError) as exc:
                        # Legitimate solver/domain abstention; fatal runtime errors propagate.
                        sub_group = {
                            "status": "fail_closed",
                            "reason": f"{type(exc).__name__}: {exc}",
                            "per_member_corner": {},
                        }
                wall_breakdown["sub3d_sec"] = round(time.monotonic() - t0, 3)
            finally:
                adapter._BASELINE_CACHE_LOCAL.runner = prev_runner
    except Exception as exc:
        error_reason = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
    finally:
        gc.collect()
        if not keep_work:
            shutil.rmtree(work_dir, ignore_errors=True)

    # Extract Via/EM metrics, reduce electrical channels, assemble payload, and verify
    # strict JSON serializability inside fatal error protection so NO post-simulation
    # exception (reduction, corner asdict(), survival math, sanitization, or encoding)
    # can ever escape uncaught or omit an explicit status="error" record.
    n_sv = None
    n_sv_by_layer: dict[str, int] = {}
    feol_licon1_spof = None
    em_status = "fail_closed"
    em_90c = None
    em_125c = None
    _empty_field = {"status": "fail_closed", "s": None, "retention": None, "metrics": {}}
    sub_reduced: dict[str, Any] = dict(_empty_field)
    grad_reduced: dict[str, Any] = dict(_empty_field)
    wpe_reduced: dict[str, Any] = dict(_empty_field)

    try:
        # Extract Via metrics (BEOL mcon..via4 scored; FEOL licon1 diagnostic only)
        spof_overall = (spof_res or {}).get("overall") or {}
        n_sv = spof_overall.get("topological_spof_cuts")
        if n_sv is None:
            n_sv = spof_overall.get("small_p_failure_slope_n_spof")
        if isinstance(spof_res, dict):
            for lname, lrow in (spof_res.get("by_cut_layer") or {}).items():
                if isinstance(lrow, dict) and "spof_single_via_bridges" in lrow:
                    n_sv_by_layer[lname] = int(lrow["spof_single_via_bridges"])
        feol_licon1_spof = (
            int(spof_overall["n_spof_feol_licon"])
            if "n_spof_feol_licon" in spof_overall and spof_overall["n_spof_feol_licon"] is not None
            else None
        )

        # Extract EM metrics (never leak residual scalar when EM is not measured)
        em_integrity_err = _em_integrity_error_reason(em_res)
        if em_integrity_err is not None and error_reason is None:
            error_reason = f"EM evidence integrity error: {em_integrity_err}"
        em_status = (em_res or {}).get("status", "fail_closed")
        raw_em_90c = (
            (em_res or {}).get("em_margin_90c", (em_res or {}).get("EM_min_margin"))
            if em_status == "measured"
            else None
        )
        em_90c = (
            float(raw_em_90c)
            if scoring._is_finite_number(raw_em_90c) and float(raw_em_90c) > 0.0
            else None
        )
        if em_status == "measured" and em_90c is None:
            em_status = "fail_closed"
        em_125c = scoring.em_125c_margin(em_90c) if em_status == "measured" else None

        # Reduce electrical stress channels (FINAL Rules A-E)
        sub_reduced = scoring.reduce_channel_metrics(slug, "Sub3D", sub_group, corner_names, specs)
        if sub3d_actual_pitch_um is not None:
            sub_reduced["actual_pitch_um"] = sub3d_actual_pitch_um
        grad_reduced = scoring.reduce_channel_metrics(slug, "Grad3", grad_group, corner_names, specs)
        wpe_reduced = scoring.reduce_channel_metrics(slug, "WPE", wpe_group, corner_names, specs)

        channel_statuses = {
            "Via": "measured" if n_sv is not None else "fail_closed",
            "EM": em_status,
            "Sub3D": sub_reduced["status"],
            "Grad3": grad_reduced["status"],
            "WPE": wpe_reduced["status"],
        }
        non_via_ok = any(
            channel_statuses[c] in ("measured", "collapsed_no_bisect")
            for c in ("EM", "Sub3D", "Grad3", "WPE")
        )
        fatal_error = (
            error_reason is not None
            or rcx_sha is None
            or bound_rcx_sha is None
            or channel_statuses["Via"] != "measured"
            or not non_via_ok
        )
        if fatal_error and error_reason is None:
            if rcx_sha is None or bound_rcx_sha is None:
                error_reason = "PEX extraction or netlist binding did not produce a bound RCX netlist"
            elif channel_statuses["Via"] != "measured":
                error_reason = "Via redundancy probe failed to produce BEOL N_sv"
            else:
                error_reason = "All post-extraction electrical stress channels (EM, Sub3D, Grad3, WPE) failed closed"

        overall_ok = (
            not fatal_error
            and channel_statuses["EM"] == "measured"
            and all(channel_statuses[c] in ("measured", "collapsed_no_bisect") for c in ("Sub3D", "Grad3", "WPE"))
        )
        run_status = "error" if fatal_error else ("complete" if overall_ok else "partial_abstention")

        s_via = scoring.via_survival(n_sv)
        s_em_90c = scoring.em_survival(em_90c) if em_status == "measured" else None
        s_em_125c = scoring.em_survival(em_125c) if em_status == "measured" else None
        corner_details = [asdict(c) for c in corners]

        payload = {
            "schema": "beyonddrc.stage2.v1",
            "task_id": task_id,
            "circuit": slug,
            "gds_path": str(gds_path),
            "gds_sha256": gds_sha,
            "contract_sha256": contract_sha,
            "rcx_sha256": rcx_sha,
            "bound_rcx_sha256": bound_rcx_sha,
            "solver_mode": solver_mode,
            "sub3d_full_tran": bool(full_tran_sub3d),
            "sub3d_actual_pitch_um": sub3d_actual_pitch_um,
            "corner_scope": corner_scope,
            "corners": corner_names,
            "corner_details": corner_details,
            "area_um2": (area_row or {}).get("area_um2"),
            "footprint": (area_row or {}).get("footprint"),
            "status": run_status,
            "channel_statuses": channel_statuses,
            "N_sv": int(n_sv) if n_sv is not None else None,
            "N_sv_by_layer": n_sv_by_layer,
            "feol_licon1_spof": feol_licon1_spof,
            "S_via": s_via,
            "em_90c_margin": em_90c if em_status == "measured" else None,
            "em_125c_margin": em_125c if em_status == "measured" else None,
            "S_em_90c": s_em_90c,
            "S_em_125c": s_em_125c,
            "channels": {
                "Via": {
                    "status": channel_statuses["Via"],
                    "scope": "beol_mcon_to_via4",
                    "N_sv": int(n_sv) if n_sv is not None else None,
                    "N_sv_by_layer": n_sv_by_layer,
                    "feol_licon1_spof": feol_licon1_spof,
                    "p_open": scoring.VIA_P_OPEN,
                    "S_via": s_via,
                },
                "EM": {
                    "status": em_status,
                    "em_90c_margin": em_90c if em_status == "measured" else None,
                    "em_125c_margin": em_125c if em_status == "measured" else None,
                    "black_125c_derating": scoring.BLACK_125C_DERATING,
                    "S_em_90c": s_em_90c,
                    "S_em_125c": s_em_125c,
                    **({"reason": (em_res or {}).get("reason")} if em_status != "measured" else {}),
                },
                "Sub3D": sub_reduced,
                "Grad3": grad_reduced,
                "WPE": wpe_reduced,
            },
            "error": error_reason,
            "wall_sec": round(time.monotonic() - t_start, 3),
            "wall_breakdown": wall_breakdown,
        }
        cleaned, _ = sanitize_record(payload)
        json.dumps(cleaned, indent=2, allow_nan=False)
        return cleaned
    except Exception as exc:
        traceback.print_exc()
        fallback_err = error_reason or f"{type(exc).__name__}: {exc}"
        return _fallback_error_result(
            task_id=task_id,
            slug=slug,
            gds_path=gds_path,
            gds_sha=gds_sha,
            contract_sha=contract_sha,
            error_msg=fallback_err,
            wall_sec=time.monotonic() - t_start,
            rcx_sha=rcx_sha,
            bound_rcx_sha=bound_rcx_sha,
            solver_mode=solver_mode,
            full_tran_sub3d=full_tran_sub3d,
            sub3d_actual_pitch_um=sub3d_actual_pitch_um,
            corner_scope=corner_scope,
            corners=corner_names,
            area_um2=(area_row or {}).get("area_um2"),
            wall_breakdown=wall_breakdown,
        )


def evaluate_stage2(
    *,
    task_dir: Path,
    gds_path: Path,
    out_dir: Path,
    workers: int = 4,
    sim_timeout_sec: int = 5400,
    pdk_root: str = "/foss/pdks/sky130A",
    reference_gds: Path | None = None,
    reference_json: Path | None = None,
    compare_reference: bool = True,
    keep_work: bool = False,
    full_tran_sub3d: bool = False,
    candidate_stage1_pass: bool = True,
    reference_stage1_pass: bool | None = None,
) -> dict[str, Any]:
    """Evaluate a candidate GDS and compare against the task's reference baseline."""
    from .runtime_helpers import sanitize_record, write_json

    t_eval_start = time.monotonic()
    task_dir = Path(task_dir).resolve()
    gds_path = Path(gds_path).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    contract_path = task_dir / "tests" / "contract.json"
    contract_json = json.loads(contract_path.read_text(encoding="utf-8"))
    expected_task_id = str(contract_json.get("task_id") or task_dir.name)
    expected_slug = scoring.circuit_slug(expected_task_id)
    expected_contract_sha256 = _sha256_file(contract_path)

    if not isinstance(candidate_stage1_pass, bool):
        raise ValueError(
            f"candidate_stage1_pass must be a boolean, got {candidate_stage1_pass!r}"
        )
    if reference_stage1_pass is not None and not isinstance(reference_stage1_pass, bool):
        raise ValueError(
            f"reference_stage1_pass must be a boolean or None, got {reference_stage1_pass!r}"
        )

    if compare_reference and reference_gds is not None and reference_json is not None:
        raise ValueError("Specify at most one of reference_gds or reference_json")

    preloaded_ref_data: dict[str, Any] | None = None
    ref_source: str | None = None
    resolved_ref_stage1_pass = True if reference_stage1_pass is None else reference_stage1_pass

    if compare_reference and reference_gds is None:
        if reference_json is not None:
            ref_path = Path(reference_json).resolve()
            if not ref_path.is_file():
                raise ValueError(f"Reference JSON file not found: {ref_path}")
            ref_source = f"json:{ref_path}"
            preloaded_ref_data = json.loads(ref_path.read_text(encoding="utf-8"))
            resolved_ref_stage1_pass = scoring._resolve_explicit_stage1_pass(
                preloaded_ref_data, reference_stage1_pass, role="reference"
            )
            scoring.validate_reference_payload(
                preloaded_ref_data,
                expected_task_id=expected_task_id,
                expected_contract_sha256=expected_contract_sha256,
                require_schema=True,
                require_measured=resolved_ref_stage1_pass,
            )
        else:
            default_ref = task_dir / "tests" / "human_stage2_baseline.json"
            if default_ref.is_file():
                ref_source = "bundled_human_reference"
                preloaded_ref_data = json.loads(default_ref.read_text(encoding="utf-8"))
                resolved_ref_stage1_pass = scoring._resolve_explicit_stage1_pass(
                    preloaded_ref_data, reference_stage1_pass, role="reference"
                )
                scoring.validate_reference_payload(
                    preloaded_ref_data,
                    expected_task_id=expected_task_id,
                    expected_contract_sha256=expected_contract_sha256,
                    require_schema=True,
                    require_measured=resolved_ref_stage1_pass,
                )

    gds_sha_hint: str | None = None
    try:
        gds_sha_hint = _sha256_file(gds_path)
    except OSError:
        gds_sha_hint = None

    candidate: dict[str, Any] | None = None
    try:
        candidate = evaluate_single_layout(
            task_dir=task_dir,
            gds_path=gds_path,
            out_dir=out_dir / "candidate_work" if keep_work else out_dir,
            workers=workers,
            sim_timeout_sec=sim_timeout_sec,
            pdk_root=pdk_root,
            keep_work=keep_work,
            full_tran_sub3d=full_tran_sub3d,
        )
        if not isinstance(candidate, dict):
            raise TypeError(f"evaluate_single_layout returned non-dict payload: {type(candidate).__name__}")

        comparison = None
        comparison_error = None
        if compare_reference:
            try:
                ref_data = preloaded_ref_data
                if reference_gds is not None:
                    ref_source = f"live_gds:{Path(reference_gds).resolve()}"
                    ref_data = evaluate_single_layout(
                        task_dir=task_dir,
                        gds_path=Path(reference_gds),
                        out_dir=out_dir / "reference_work",
                        workers=workers,
                        sim_timeout_sec=sim_timeout_sec,
                        pdk_root=pdk_root,
                        keep_work=keep_work,
                        full_tran_sub3d=full_tran_sub3d,
                    )
                    write_json(out_dir / "reference_stage2_result.json", ref_data, overwrite=True)

                if candidate.get("status") == "error":
                    # Fatal runtime errors must NEVER be turned into a 0.0% Stress-Win score.
                    comparison_error = candidate.get("error") or "Candidate evaluation failed with fatal error"
                elif ref_data is not None:
                    if ref_data.get("status") == "error":
                        comparison_error = f"Reference evaluation failed: {ref_data.get('error')}"
                    else:
                        comparison = scoring.compare_to_reference(
                            candidate,
                            ref_data,
                            candidate_stage1_pass=candidate_stage1_pass,
                            reference_stage1_pass=resolved_ref_stage1_pass,
                            expected_task_id=expected_task_id,
                            expected_contract_sha256=expected_contract_sha256,
                        )
                        comparison["reference_source"] = ref_source
            except Exception as exc:
                comparison = None
                comparison_error = f"{type(exc).__name__}: {exc}"
                traceback.print_exc()

        final_status = candidate["status"]
        final_error = candidate.get("error")
        if comparison_error is not None and final_status != "error":
            final_status = "error"
            final_error = comparison_error

        result = {
            **candidate,
            "status": final_status,
            "error": final_error,
            "stage1_pass": candidate_stage1_pass,
            "candidate_stage1_pass": candidate_stage1_pass,
            "vs_reference": None if final_status == "error" else comparison,
        }
        cleaned, _ = sanitize_record(result)
        # Strictly verify BOTH payloads serialize to valid JSON in memory BEFORE
        # committing either file to disk so we never leave a split complete/error state.
        json.dumps(cleaned, indent=2, allow_nan=False)
        summary = _build_stage2_summary(cleaned)
        cleaned_summary, _ = sanitize_record(summary)
        json.dumps(cleaned_summary, indent=2, allow_nan=False)

        write_json(out_dir / "stage2_result.json", cleaned, overwrite=True)
        write_json(out_dir / "stage2_summary.json", cleaned_summary, overwrite=True)
        return cleaned
    except Exception as exc:
        traceback.print_exc()
        err_msg = f"{type(exc).__name__}: {exc}"
        cand_dict = candidate if isinstance(candidate, dict) else {}
        err_result = _fallback_error_result(
            task_id=str(cand_dict.get("task_id") or expected_task_id),
            slug=str(cand_dict.get("circuit") or expected_slug),
            gds_path=gds_path,
            gds_sha=str(cand_dict.get("gds_sha256") or gds_sha_hint) if (cand_dict.get("gds_sha256") or gds_sha_hint) else None,
            contract_sha=expected_contract_sha256,
            error_msg=err_msg,
            wall_sec=time.monotonic() - t_eval_start,
            stage1_pass=candidate_stage1_pass,
            full_tran_sub3d=full_tran_sub3d,
            area_um2=cand_dict.get("area_um2") if scoring._is_finite_number(cand_dict.get("area_um2")) else None,
        )
        err_summary = {
            "schema": "beyonddrc.stage2.summary.v1",
            "task_id": err_result["task_id"],
            "circuit": err_result["circuit"],
            "gds_sha256": err_result["gds_sha256"],
            "status": "error",
            "error": err_result["error"],
            "stage1_pass": err_result["stage1_pass"],
            "candidate_stage1_pass": err_result["candidate_stage1_pass"],
            "channel_statuses": dict(err_result["channel_statuses"]),
            "N_sv": None,
            "feol_licon1_spof": None,
            "S_via": None,
            "em_90c_margin": None,
            "em_125c_margin": None,
            "S_em_90c": None,
            "Sub3D_s": None,
            "Grad3_s": None,
            "WPE_s": None,
            "area_um2": err_result["area_um2"],
            "area_ratio_vs_reference": None,
            "stress_win_score": None,
            "stress_win_pct": None,
            "overall_outcome": None,
            "channel_outcomes": None,
            "wall_sec": err_result["wall_sec"],
        }
        for fname, obj in (("stage2_result.json", err_result), ("stage2_summary.json", err_summary)):
            try:
                write_json(out_dir / fname, obj, overwrite=True)
            except Exception as write_exc:
                err_result["error"] = f"{err_result['error']} ({fname} write failed: {type(write_exc).__name__}: {write_exc})"
        return err_result
