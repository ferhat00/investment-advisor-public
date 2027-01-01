"""repair_consolidations: restate an unadjusted reverse split once, never twice."""
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
from common import repair_consolidations


def _frame(closes):
    idx = pd.to_datetime(["2026-01-23", "2026-01-26", "2026-01-27"])
    return pd.DataFrame({"Close": closes, "Volume": [1000.0, 1000.0, 100.0]}, index=idx)


def test_unadjusted_history_is_restated():
    out = repair_consolidations(_frame([0.64, 0.66, 6.70]), "TLO.TO")
    assert [round(x, 2) for x in out["Close"]] == [6.4, 6.6, 6.7]
    assert list(out["Volume"]) == [100.0, 100.0, 100.0]


def test_adjusted_history_and_other_names_are_untouched():
    good = _frame([6.4, 6.6, 6.7])
    assert repair_consolidations(good, "TLO.TO").equals(good)
    raw = _frame([0.64, 0.66, 6.70])
    assert repair_consolidations(raw, "LUN.TO").equals(raw)


if __name__ == "__main__":
    test_unadjusted_history_is_restated()
    test_adjusted_history_and_other_names_are_untouched()
    print("ok")
