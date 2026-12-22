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
    return tree


def patch_deck(deck, text):
    return text
