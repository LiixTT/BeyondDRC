import ast


def patch_driver(tree):
    runner = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_case")
    cleanups = [node for node in ast.walk(runner) if isinstance(node, ast.Try) and node.finalbody]
    if len(cleanups) != 1:
        raise ValueError("Unreviewed native case cleanup structure")
    # Only the final deletion is disabled; initial/fallback stale-file
    # cleanup remains intact. Each case receives a new private directory.
    cleanup = cleanups[0]
    cleanup.finalbody = [node for node in cleanup.finalbody if not isinstance(node, ast.For)] or [ast.Pass()]
    # ngspice-47 lowercases `.control` redirection targets (`listing r > <path>`).
    # Rewrite the absolute path `{flat}` to relative `{flat.name}` (`dut.runnable.cir`)
    # since `run_ngspice` executes with `cwd=folder` (`flat.parent`), preventing
    # uppercase parent directories (e.g. `TT@1.8V@27C` / `TT`) from failing expansion.
    expander = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "expanded_source"), None
    )
    if expander is None:
        raise ValueError("Unreviewed native adb36 expanded_source structure")
    patched_listing = 0
    for node in ast.walk(expander):
        if isinstance(node, ast.JoinedStr):
            for idx, val in enumerate(node.values):
                if (
                    isinstance(val, ast.FormattedValue)
                    and isinstance(val.value, ast.Name)
                    and val.value.id == "flat"
                    and idx > 0
                    and isinstance(node.values[idx - 1], ast.Constant)
                    and isinstance(node.values[idx - 1].value, str)
                    and "listing r >" in node.values[idx - 1].value
                ):
                    val.value = ast.Attribute(
                        value=ast.Name(id="flat", ctx=ast.Load()),
                        attr="name",
                        ctx=ast.Load(),
                    )
                    patched_listing += 1
    if patched_listing != 1:
        raise ValueError("Unreviewed native adb36 listing redirection structure")
    # ngspice Sparse dynamic gmin stepping on adb36's 181-point independent DC
    # sweep can occasionally land on a spurious non-physical BSIM root strictly
    # outside the [0, VDD] supply rails (e.g. voutp=1.88V, voutn=-0.71V).
    # Retry only such out-of-rail points with source stepping (`gminsteps=0`)
    # without using any acceptance threshold or touching in-rail points.
    dc_sweep = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "independent_dc_sweep"),
        None,
    )
    if dc_sweep is None:
        raise ValueError("Unreviewed native adb36 independent_dc_sweep structure")
    solve_fn = next(
        (n for n in dc_sweep.body if isinstance(n, ast.FunctionDef) and n.name == "solve"),
        None,
    )
    if solve_fn is None:
        raise ValueError("Unreviewed native adb36 independent_dc_sweep solve structure")
    try_nodes = [n for n in solve_fn.body if isinstance(n, ast.Try)]
    if len(try_nodes) != 1:
        raise ValueError("Unreviewed native adb36 independent_dc_sweep try structure")
    try_body = try_nodes[0].body
    insert_at = None
    for idx, stmt in enumerate(try_body):
        if isinstance(stmt, ast.If) and "non-finite independent DC solve" in ast.unparse(stmt):
            insert_at = idx + 1
            break
    if insert_at is None:
        raise ValueError("Unreviewed native adb36 independent_dc_sweep finite-check structure")
    retry_stmts = ast.parse(
        "_alb_vdd_lines = [line.strip() for line in point_source.splitlines() if re.match(r'(?i)^\\s*vdd\\b', line)]\n"
        "if len(_alb_vdd_lines) != 1:\n"
        "    raise ValueError('Missing or ambiguous VDD supply in adb36 DC deck')\n"
        "_alb_vdd_line_m = re.fullmatch(r'(?i)VDD\\s+vdd\\s+vss\\s+(?:DC\\s+)?(\\S+)(?:\\s+AC\\s+\\S+)?', _alb_vdd_lines[0])\n"
        "if not _alb_vdd_line_m:\n"
        "    raise ValueError(f'Invalid VDD supply syntax in adb36 DC deck: {_alb_vdd_lines[0]}')\n"
        "_alb_vdd_tok = re.fullmatch(r'(?i)([+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:e[+-]?\\d+)?)(meg|[tgkmunpf])?v?', _alb_vdd_line_m.group(1))\n"
        "if not _alb_vdd_tok:\n"
        "    raise ValueError(f'Invalid VDD supply token in adb36 DC deck: {_alb_vdd_line_m.group(1)}')\n"
        "_alb_vdd_scale = {'t': 1e12, 'g': 1e9, 'meg': 1e6, 'k': 1e3, 'm': 1e-3, 'u': 1e-6, 'n': 1e-9, 'p': 1e-12, 'f': 1e-15}.get((_alb_vdd_tok.group(2) or '').lower(), 1.0)\n"
        "_alb_vdd = float(_alb_vdd_tok.group(1)) * _alb_vdd_scale\n"
        "if not math.isfinite(_alb_vdd) or _alb_vdd <= 0.0:\n"
        "    raise ValueError(f'Non-positive or non-finite VDD supply in adb36 DC deck: {_alb_vdd_line_m.group(1)}')\n"
        "if not (-0.01 <= vp <= _alb_vdd + 0.01 and -0.01 <= vn <= _alb_vdd + 0.01):\n"
        "    _alb_retry_src = re.sub(r'(?m)^\\.op\\s*$', '.options gminsteps=0\\n.op', point_source, count=1)\n"
        "    deck.write_text(_alb_retry_src)\n"
        "    raw.unlink(missing_ok=True)\n"
        "    with log.open('w') as stream:\n"
        "        proc = run_ngspice(['ngspice', '-b', '-r', str(raw), str(deck)], cwd=point_work,\n"
        "            preferred_solver='sparse', text=True,\n"
        "            stdout=stream, stderr=subprocess.STDOUT, env=environment, check=False, timeout=180)\n"
        "    if proc.returncode or not raw.is_file():\n"
        "        raise ValueError(f'independent DC source-step retry failed at command {command:g}')\n"
        "    op = plot(parse_raw(raw), 'Operating Point')\n"
        "    vp, vn = op.vector('v(voutp)')[0].real, op.vector('v(voutn)')[0].real\n"
        "    if not all(math.isfinite(x) for x in (vp, vn)):\n"
        "        raise ValueError(f'non-finite independent DC source-step retry at command {command:g}')\n"
    ).body
    try_body[insert_at:insert_at] = retry_stmts
    # Guard 2: detect isolated in-rail multi-root common-mode branch jumps
    # across the 181-point independent DC sweep and cross-check each jumped
    # point under both sparse(gminsteps=0) and tight(gminsteps=0). Recover
    # only when both solvers agree tightly on the continuous neighbor branch;
    # preserve confirmed real circuit defects and fail closed on contested roots.
    pool_insert_at = None
    for idx, stmt in enumerate(dc_sweep.body):
        if isinstance(stmt, ast.With) and "pool.map(solve, range(count))" in ast.unparse(stmt):
            pool_insert_at = idx + 1
            break
    if pool_insert_at is None:
        raise ValueError("Unreviewed native adb36 independent_dc_sweep pool structure")
    branch_guard_stmts = ast.parse(
        "try:\n"
        "    import alb_solver_guards as _alb_sg\n"
        "except ImportError:\n"
        "    from beyonddrc_stage2 import solver_guards as _alb_sg\n"
        "_alb_sweep_vdd = _alb_sg.parse_vdd_supply(source)\n"
        "_alb_jumps = _alb_sg.detect_dc_branch_jumps(records, vdd=_alb_sweep_vdd, check_diff_reversal=False)\n"
        "if 0 < len(_alb_jumps) <= 4:\n"
        "    _alb_recovery_report = []\n"
        "    for _alb_anom in _alb_jumps:\n"
        "        _alb_j = _alb_anom['index']\n"
        "        _alb_cmd = float(records[_alb_j]['command_v'])\n"
        "        _alb_pt_src = re.sub(r'(?m)^VERR err0 vss .*$', f'VERR err0 vss {_alb_cmd:.12g}', source)\n"
        "        _alb_pt_src = re.sub(r'(?m)^\\.dc VERR .*$', '.op', _alb_pt_src)\n"
        "        _alb_pt_src = _alb_pt_src.replace('.options klu', '.options sparse')\n"
        "        _alb_hints = f'.nodeset v(voutp)={0.9 + _alb_cmd / 2:.12g} v(voutn)={0.9 - _alb_cmd / 2:.12g} v(vinp)=0.9 v(vinn)=0.9'\n"
        "        _alb_pt_src = re.sub(r'(?m)^(\\.temp .*)$', lambda m: m[1] + '\\n' + _alb_hints, _alb_pt_src)\n"
        "        _alb_gmin0_src = _alb_sg.inject_gminsteps_zero(_alb_pt_src)\n"
        "        _alb_tight_gmin0_src = _alb_sg.inject_tight_tolerances(_alb_gmin0_src)\n"
        "        _alb_candidates = {}\n"
        "        for _alb_tag, _alb_cand_src in (('sparse_gmin0', _alb_gmin0_src), ('tight_gmin0', _alb_tight_gmin0_src)):\n"
        "            _alb_cwork = work / f'dc-{index:03d}-{_alb_j:03d}-{_alb_tag}'\n"
        "            _alb_cwork.mkdir(parents=True, exist_ok=True)\n"
        "            _alb_cdeck = _alb_cwork / f'{index:03d}_swing_op_{_alb_j:03d}_{_alb_tag}.spi'\n"
        "            _alb_craw, _alb_clog = _alb_cdeck.with_suffix('.raw'), _alb_cdeck.with_suffix('.log')\n"
        "            _alb_cdeck.write_text(_alb_cand_src)\n"
        "            try:\n"
        "                with _alb_clog.open('w') as _alb_stream:\n"
        "                    _alb_proc = run_ngspice(['ngspice', '-b', '-r', str(_alb_craw), str(_alb_cdeck)],\n"
        "                        cwd=_alb_cwork, preferred_solver='sparse', text=True,\n"
        "                        stdout=_alb_stream, stderr=subprocess.STDOUT, env=environment, check=False, timeout=180)\n"
        "                _alb_log_txt = _alb_clog.read_text(errors='replace') if _alb_clog.is_file() else ''\n"
        "                _alb_tran = _alb_sg.detect_tran_op_fallback(_alb_log_txt)\n"
        "                if _alb_proc.returncode or not _alb_craw.is_file():\n"
        "                    _alb_candidates[_alb_tag] = {'ok': False, 'returncode': _alb_proc.returncode, 'tran_op': _alb_tran.detected}\n"
        "                else:\n"
        "                    _alb_op = plot(parse_raw(_alb_craw), 'Operating Point')\n"
        "                    _alb_vp = _alb_op.vector('v(voutp)')[0].real\n"
        "                    _alb_vn = _alb_op.vector('v(voutn)')[0].real\n"
        "                    _alb_candidates[_alb_tag] = {\n"
        "                        'ok': all(math.isfinite(x) for x in (_alb_vp, _alb_vn)),\n"
        "                        'voutp_v': _alb_vp, 'voutn_v': _alb_vn,\n"
        "                        'returncode': _alb_proc.returncode, 'tran_op': _alb_tran.detected,\n"
        "                    }\n"
        "            finally:\n"
        "                for _alb_item in (_alb_cdeck, _alb_craw, _alb_clog):\n"
        "                    if _alb_item.is_file():\n"
        "                        (evidence / _alb_item.name).write_bytes(_alb_item.read_bytes())\n"
        "                        _alb_item.unlink()\n"
        "        _alb_decision = _alb_sg.evaluate_dc_point_recovery(\n"
        "            records[_alb_j], _alb_candidates['sparse_gmin0'], _alb_candidates['tight_gmin0'],\n"
        "            neighbor_cm_mid=_alb_anom['neighbor_cm_mid'],\n"
        "            neighbor_cm_span=_alb_anom['neighbor_cm_span'],\n"
        "            vdd=_alb_sweep_vdd,\n"
        "        )\n"
        "        _alb_recovery_report.append({\n"
        "            'point': _alb_j, 'command_v': _alb_cmd, 'anomaly': _alb_anom,\n"
        "            'candidates': _alb_candidates, 'decision': _alb_decision,\n"
        "        })\n"
        "        if _alb_decision['status'] == 'recovered':\n"
        "            _alb_prev = dict(records[_alb_j])\n"
        "            records[_alb_j] = {\n"
        "                **records[_alb_j],\n"
        "                'voutp_v': _alb_decision['voutp_v'], 'voutn_v': _alb_decision['voutn_v'],\n"
        "                'raw_before_recovery': {'voutp_v': _alb_prev['voutp_v'], 'voutn_v': _alb_prev['voutn_v']},\n"
        "                'branch_jump_recovered': True,\n"
        "            }\n"
        "            (evidence / f'point-{_alb_j:03d}.json').write_text(json.dumps(records[_alb_j], indent=2) + '\\n')\n"
        "        elif _alb_decision['status'] == 'contested_fail_closed':\n"
        "            (evidence / 'branch-jump-recovery.json').write_text(json.dumps(_alb_recovery_report, indent=2) + '\\n')\n"
        "            raise ValueError(\n"
        "                f\"Contested multi-root DC branch jump at point {_alb_j} (command={_alb_cmd:g}V): {_alb_decision['reason']}\"\n"
        "            )\n"
        "    (evidence / 'branch-jump-recovery.json').write_text(json.dumps(_alb_recovery_report, indent=2) + '\\n')\n"
    ).body
    dc_sweep.body[pool_insert_at:pool_insert_at] = branch_guard_stmts
    return tree


def patch_deck(deck, text):
    return text
