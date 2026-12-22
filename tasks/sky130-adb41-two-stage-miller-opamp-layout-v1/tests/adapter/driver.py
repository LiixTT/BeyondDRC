import re


def _inject_adb41_noopiter(source: str) -> str:
    """Ensure `noopiter` is present on top-level `.options` for adb41 OP/AC decks.

    Direct Newton-Raphson without `noopiter` can skip dynamic gmin stepping into a
    spurious out-of-rail DC root (`-1080 V` / `-122 mW`) under both Sparse and KLU.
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
        if not in_ctrl and re.match(r"^\.options?\b", low):
            if re.search(r"\bnoopiter\b", ln, re.I):
                patched += 1
                out.append(ln)
            else:
                updated = re.sub(
                    r"^(\s*\.options?\s+(?:(?:klu|sparse)\s+)?)",
                    r"\1noopiter ",
                    ln,
                    count=1,
                    flags=re.I,
                )
                patched += 1
                out.append(updated)
            continue
        out.append(ln)
    if patched == 0:
        raise ValueError("Unreviewed native adb41 options structure")
    return "".join(out)


def patch_driver(tree):
    return tree


def patch_deck(deck, text):
    if deck.name in ("tb_op_ac.spi", "tb_cmrr.spi", "tb_psrr.spi"):
        text = _inject_adb41_noopiter(text)
    return text
