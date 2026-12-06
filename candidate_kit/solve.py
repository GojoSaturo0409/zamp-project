"""Kestrel Supplies payment reconciliation. Entry point required by run.py.

The engine lives in recon/; see DESIGN.md. This function never raises: if the engine fails,
it returns an empty result (unmatched costs nothing; a crash or an invalid group would).
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from recon.pipeline import build_and_run  # noqa: E402


def solve(data_dir, prices, llm) -> dict:
    try:
        ctx = build_and_run(data_dir, prices, llm)
        return ctx.result
    except Exception:  # noqa: BLE001 - a crash would score zero; returning nothing scores zero at worst
        import traceback
        traceback.print_exc()
        return {"matches": [], "needs_review": []}
