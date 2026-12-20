# ProofShift Development Benchmark (`dev-pricing-001`)

> **WARNING — DEVELOPMENT ONLY:** This fixture exists strictly to validate the ProofShift platform infrastructure (Pytest runner, Docker sandbox, patch validator, verification pipeline, dashboard, and monitoring). It must **never** be included in the final scored 10-bug / 10-control benchmark.

## Bug Summary

In `buggy/src/pricing/calculator.py`, `calculate_line_total()` computes sales tax on the **pre-discount** `subtotal` instead of the **post-discount** `discounted` amount.

- **Reproducer** (`reproducer/test_reproducer.py`): `calculate_line_total(100.0, 2, discount_percent=20.0, tax_rate=0.10)` returns `180.0` on `buggy` (expected `176.0`).
- **Existing regression tests** (`tests/test_calculator.py`): Pass on both `buggy` and `correct` because they test discount and tax independently plus validation and zero-quantity behavior.
- **Hidden behavior check** (`hidden_checks/test_dev_hidden.py`): Development-only extra assertions covering multiple tax/discount rates, rounding, and 100% discount.

## Candidate Patches

| Patch | Behavior | Expected Outcome |
| --- | --- | --- |
| `patches/valid_candidate.diff` | Computes tax on `discounted` instead of `subtotal` (minimal fix). | Reproducer passes, 0 regressions, hidden check passes. |
| `patches/regression_candidate.diff` | Fixes tax calculation **but** changes `quantity < 0` to `quantity <= 0`. | Reproducer passes, **fails** `test_calculate_line_total_zero_quantity`. |

## Quick Verification Commands

From the repository root:

```powershell
# 1. Existing regression tests pass on buggy and correct
.\.venv\Scripts\pytest.exe benchmark/development/buggy
.\.venv\Scripts\pytest.exe benchmark/development/correct

# 2. Reproducer fails on buggy (exit 1) and passes on correct (exit 0)
$env:PYTHONPATH="benchmark/development/buggy/src"; .\.venv\Scripts\pytest.exe benchmark/development/reproducer/test_reproducer.py
$env:PYTHONPATH="benchmark/development/correct/src"; .\.venv\Scripts\pytest.exe benchmark/development/reproducer/test_reproducer.py
```
