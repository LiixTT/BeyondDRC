"""BeyondDRC Stage-2 (L2) 5-Channel Physical Stress Evaluator."""
from .evaluator import evaluate_single_layout, evaluate_stage2
from .scoring import (
    aggregate_stress_win,
    compare_to_reference,
    reduce_channel_metrics,
    resolve_stage1_pass,
    validate_reference_payload,
    validate_stage2_record,
)

__all__ = [
    "evaluate_single_layout",
    "evaluate_stage2",
    "compare_to_reference",
    "reduce_channel_metrics",
    "resolve_stage1_pass",
    "validate_reference_payload",
    "validate_stage2_record",
    "aggregate_stress_win",
]
