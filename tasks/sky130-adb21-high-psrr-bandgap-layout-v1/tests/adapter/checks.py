from pathlib import Path
import json
_ADB21_PURE_DC_OP_DECKS = frozenset({'op.spi', 'tb_bandgap_op.spi'})
_ADB21_PURE_DC_OP_LOGS = frozenset({'op.log', 'tb_bandgap_op.log'})


def detect_op_fallback(output, logs):
    """Return `[(rel_log_path, reasons), ...]` for accepted `adb21` DC OP logs that fell back to TRAN_OP.

    Scopes strictly to pure DC OP decks (`op.spi` / `tb_bandgap_op.spi`) and never
    flags `tb_bandgap_ac.spi` (which intentionally configures `optran`) or `.tran` decks.
    """
    from beyonddrc_stage2 import solver_guards
    output = Path(output)
    ledger_decks = {}
    flagged = []
    for path in logs:
        log_path = Path(path)
        is_op_log = False
        if log_path.parent.name == 'solver_logs':
            ledger = log_path.parent / 'attempts.jsonl'
            if ledger not in ledger_decks:
                deck_map = {}
                if ledger.is_file():
                    for raw_ln in ledger.read_text(errors='replace').splitlines():
                        st = raw_ln.strip()
                        if not st:
                            continue
                        try:
                            row = json.loads(st)
                        except ValueError:
                            continue
                        aid = row.get('attempt_id')
                        deck_val = row.get('deck')
                        if isinstance(aid, str) and isinstance(deck_val, str):
                            deck_map[aid] = Path(deck_val).name.lower()
                ledger_decks[ledger] = deck_map
            deck_name = ledger_decks[ledger].get(log_path.stem, '')
            is_op_log = deck_name in _ADB21_PURE_DC_OP_DECKS
        else:
            is_op_log = log_path.name.lower() in _ADB21_PURE_DC_OP_LOGS
        if not is_op_log:
            continue
        det = solver_guards.detect_tran_op_fallback(
            log_path.read_text(errors='replace'),
            allow_recovered_gmin=True,
        )
        if det.detected:
            try:
                rel = str(log_path.relative_to(output))
            except ValueError:
                rel = str(log_path)
            flagged.append((rel, list(det.reasons)))
    return flagged
