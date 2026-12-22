import re
_ADB33_TRAN_FINAL_BIAS_SPECS = (
    (
        '.save v(vocm) v(voutn) v(voutp) v(vinp) v(vinn) v(reset)',
        '.save v(vocm) v(voutn) v(voutp) v(vinp) v(vinn) v(reset) v(vdd) v(vss) i(vdd)',
        (
            'echo alb_final_bias_begin tran-zero $curplot $curplotname\n'
            'print v(vss)[0]\n'
            'print v(vdd)[0]\n'
            'print v(voutp)[0]\n'
            'print v(voutn)[0]\n'
            'print i(vdd)[0]\n'
            'print time[0]\n'
            'echo alb_final_bias_end\n'
        ),
    ),
    (
        '.save v(routn) v(routp) v(vocm) v(voutn) v(voutp)',
        '.save v(routn) v(routp) v(vocm) v(voutn) v(voutp) v(vdd) v(vss) i(vdd)',
        (
            'echo alb_final_bias_begin tran-zero $curplot $curplotname\n'
            'print v(vss)[0]\n'
            'print v(vdd)[0]\n'
            'print v(voutp)[0]\n'
            'print v(voutn)[0]\n'
            'print i(vdd)[0]\n'
            'print v(routp)[0]\n'
            'print v(routn)[0]\n'
            'print time[0]\n'
            'echo alb_final_bias_end\n'
        ),
    ),
)
_ADB33_NODESET_BLOCK_RE = re.compile(
    r'(?:^\.nodeset v\([a-z0-9_$.:-]+\)=[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?\n)+(?=\.control\n)',
    re.MULTILINE | re.ASCII,
)


def strip_instrumentation(source):
    """Canonicalize exact `native_adb33_bias`-injected `.nodeset`/readout lines on pure-`.tran` decks.

    Strips ONLY the exact instrumentation emitted by `native_adb33_bias.add_nodes` +
    `native_adb33_final_bias.final_readout` for `adb33` pure-`.tran` benches (`reset`,
    `cmfb_recovery`), leaving all netlist elements, parameters, options, stimuli, and
    non-`adb33` `.nodeset` directives untouched.
    """
    for orig_save, patched_save, readout_block in _ADB33_TRAN_FINAL_BIAS_SPECS:
        if source.count(readout_block) == 1 and source.count(patched_save) == 1:
            cleaned = source.replace(readout_block, '', 1).replace(patched_save, orig_save, 1)
            cleaned = _ADB33_NODESET_BLOCK_RE.sub('', cleaned, count=1)
            return cleaned
    return source
