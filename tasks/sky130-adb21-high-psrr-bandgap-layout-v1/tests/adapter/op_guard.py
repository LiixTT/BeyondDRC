def build_adb21_op_recovery_decks(deck_source: str) -> list[tuple[str, str, str]]:
    """Build ordered `(label, preferred_solver, deck_source)` recovery attempts for `adb21` OP.

    Each attempt uses real ngspice DC operating-point solving with alternate homotopy
    or tighter tolerances; callers MUST still reject any retry whose log triggers
    `detect_tran_op_fallback(...)`.
    """
    from alb_solver_guards import DEFAULT_TIGHT_TOLERANCES, inject_gminsteps_zero, inject_tight_tolerances
    gmin0_src = inject_gminsteps_zero(deck_source)
    tight_gmin0_src = inject_tight_tolerances(gmin0_src, DEFAULT_TIGHT_TOLERANCES)
    noopiter_tight_src = inject_tight_tolerances(
        inject_gminsteps_zero(deck_source, noopiter=True),
        DEFAULT_TIGHT_TOLERANCES,
    )
    return [
        ('sparse_gmin0', 'sparse', gmin0_src),
        ('sparse_tight_gmin0', 'sparse', tight_gmin0_src),
        ('klu_gmin0', 'klu', gmin0_src),
        ('sparse_noopiter_tight', 'sparse', noopiter_tight_src),
    ]
