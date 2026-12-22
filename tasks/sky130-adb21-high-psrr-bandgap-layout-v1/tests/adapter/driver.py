import ast


def patch_driver(tree):
    # Guard 1: detect ngspice silent TRAN_OP / pseudo-transient OP fallback
    # during adb21 bandgap temperature_op sweeps (which caused ~30x-48x false
    # temp-drift spikes when 27 C vbg jumped to a pseudo-transient root).
    # Re-solve with bounded alternate DC OP homotopy / tighter tolerances / KLU,
    # and fail closed if no clean non-TRAN_OP operating point is obtained.
    temp_op = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "temperature_op"),
        None,
    )
    if temp_op is None:
        raise ValueError("Unreviewed native adb21 temperature_op structure")
    with_nodes = [n for n in temp_op.body if isinstance(n, ast.With)]
    if len(with_nodes) != 1:
        raise ValueError("Unreviewed native adb21 temperature_op with-block structure")
    with_body = with_nodes[0].body
    run_insert_at = None
    for idx, stmt in enumerate(with_body):
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "run"
            and "_bounded_ngspice" in ast.unparse(stmt)
        ):
            run_insert_at = idx + 1
            break
    if run_insert_at is None:
        raise ValueError("Unreviewed native adb21 temperature_op ngspice call structure")
    tran_op_guard_stmts = ast.parse(
        "try:\n"
        "    import alb_solver_guards as _alb_sg\n"
        "except ImportError:\n"
        "    from beyonddrc_stage2 import solver_guards as _alb_sg\n"
        "_alb_tran_det = _alb_sg.detect_tran_op_fallback(run.stdout or '')\n"
        "if _alb_tran_det.detected:\n"
        "    _alb_orig_op_src = (folder / 'op.spi').read_text()\n"
        "    _alb_recovered = False\n"
        "    _alb_fail_notes = [f\"initial:{','.join(_alb_tran_det.reasons)}\"]\n"
        "    for _alb_label, _alb_solver, _alb_retry_src in _alb_sg.build_adb21_op_recovery_decks(_alb_orig_op_src):\n"
        "        (folder / 'seed.raw').unlink(missing_ok=True)\n"
        "        (folder / 'op.spi').write_text(_alb_retry_src)\n"
        "        _alb_retry = _bounded_ngspice(['ngspice', '-b', 'op.spi'], cwd=folder, timeout=480,\n"
        "            preferred_solver=_alb_solver)\n"
        "        _alb_retry_out = _alb_retry.stdout or ''\n"
        "        _alb_retry_det = _alb_sg.detect_tran_op_fallback(_alb_retry_out)\n"
        "        if _alb_retry.returncode or not _re.search(r'No\\. of Data Rows\\s*:\\s*1\\b', _alb_retry_out):\n"
        "            _alb_fail_notes.append(f'{_alb_label}:rc={_alb_retry.returncode}')\n"
        "            continue\n"
        "        if _alb_retry_det.detected:\n"
        "            _alb_fail_notes.append(f\"{_alb_label}:{','.join(_alb_retry_det.reasons)}\")\n"
        "            continue\n"
        "        try:\n"
        "            _alb_vref = parse_measures(_alb_retry_out)['vref']\n"
        "        except Exception:\n"
        "            _alb_fail_notes.append(f'{_alb_label}:missing_vref')\n"
        "            continue\n"
        "        if not (math.isfinite(_alb_vref) and _alb_vref > 0.0):\n"
        "            _alb_fail_notes.append(f'{_alb_label}:invalid_vref={_alb_vref}')\n"
        "            continue\n"
        "        if guesses is None and not (folder / 'seed.raw').is_file():\n"
        "            _alb_fail_notes.append(f'{_alb_label}:missing_seed_raw')\n"
        "            continue\n"
        "        run = _alb_retry\n"
        "        _alb_recovered = True\n"
        "        break\n"
        "    if not _alb_recovered:\n"
        "        (folder / 'seed.raw').unlink(missing_ok=True)\n"
        "        raise ValueError(\n"
        "            f\"TRAN_OP fallback detected in adb21 OP at {point} {temp} and recovery exhausted: {'; '.join(_alb_fail_notes)}\"\n"
        "        )\n"
    ).body
    with_body[run_insert_at:run_insert_at] = tran_op_guard_stmts
    return tree


def patch_deck(deck, text):
    return text
