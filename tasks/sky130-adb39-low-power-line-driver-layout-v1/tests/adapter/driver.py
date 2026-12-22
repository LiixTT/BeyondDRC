import ast, re


def _tighten_adb39_thd_reltol(source: str) -> str:
    """Replace `reltol=...` with `reltol=1e-4` in-place on adb39 `tb_thd.spi` `.options`.

    Replaces the existing `reltol=` token rather than appending a second `reltol=`
    (which ngspice ignores), eliminating single-step Sparse + Gear-2 crossover NR
    excursions at `reltol=2e-4`.
    """
    lines = source.splitlines(keepends=True)
    in_ctrl = False
    patched = 0
    out = []
    for ln in lines:
        low = ln.strip().lower()
        if re.match(r"^\.control\b", low):
            in_ctrl = True
            out.append(ln)
            continue
        if re.match(r"^\.endc\b", low):
            in_ctrl = False
            out.append(ln)
            continue
        if not in_ctrl and re.match(r"^\.options?\b", low) and re.search(r"\breltol\s*=", ln, re.I):
            updated = re.sub(r"\breltol\s*=\s*[^\s]+", "reltol=1e-4", ln, flags=re.I)
            patched += 1
            out.append(updated)
            continue
        out.append(ln)
    if patched == 0:
        raise ValueError("Unreviewed native adb39 tb_thd.spi reltol options structure")
    return "".join(out)


def patch_driver(tree):
    # adb39's `run_thd_group` synthesizes its own `.control` block (dropping
    # tb_thd.spi's `.control`) and runs via `run_spice` with an inline init
    # string lacking `numdgt`. Inject `set numdgt=14` directly into `ctrl`
    # so the 400u endpoint prints as 4.0000000000000e-04 instead of 1-ULP-short
    # 3.99999999999999965e-04 (`times[-1] < 4e-4`), which drops `fundamental_v`.
    thd_group = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_thd_group"), None
    )
    if thd_group is None:
        raise ValueError("Unreviewed native adb39 run_thd_group structure")
    patched_ctrl = 0
    for stmt in thd_group.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "ctrl"
            and isinstance(stmt.value, ast.List)
        ):
            stmt.value.elts.append(ast.Constant(value="set numdgt=14"))
            patched_ctrl += 1
    if patched_ctrl != 1:
        raise ValueError("Unreviewed native adb39 run_thd_group ctrl structure")
    return tree


def patch_deck(deck, text):
    if deck.name == "tb_thd.spi":
        text = _tighten_adb39_thd_reltol(text)
    return text
