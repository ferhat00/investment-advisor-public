"""Writes the synthetic CSVs in this folder (seeded; no real account data). Run: tools/py <this file>"""
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "..", "tools"))
import perf_store as ps  # noqa: E402

rng = np.random.default_rng(42)
days = [d for d in pd.date_range("2024-01-01", "2025-06-27") if d.weekday() < 5]
n = len(days)
b = rng.normal(0.0004, 0.009, n)
r = np.where(np.arange(n) < 260, 0.0006, -0.0004) + 1.1 * b + rng.normal(0, 0.008, n)
r[0] = np.nan
flows = {60: 1500.0, 200: -800.0}
nav, rows = 20000.0, []
for i, d in enumerate(days):
    if i:
        nav = nav * (1 + r[i]) + flows.get(i, 0.0)
    rows.append([d.strftime("%Y-%m-%d"), nav, r[i], None, None, 0, "2025-06-29T12:00:00Z"])
rows.append(["2025-06-29", nav * 1.001, 0.001, None, None, 1, "2025-06-29T12:00:00Z"])   # trailing weekend mark
NAV = ps.chain_nav(pd.DataFrame(rows, columns=ps.SCHEMAS["nav"]))
ps.write("nav", NAV, HERE)

b[0] = 0.0
lv = 100 * np.cumprod(1 + b)
q = 100 * np.cumprod(1 + 1.3 * b + rng.normal(0, 0.004, n) * (np.arange(n) > 0))
m = 100 * np.cumprod(1 + 0.6 * b)
so = np.where(np.arange(n) < 200, 5.2, 4.7)
B = pd.DataFrame({"date": [d.strftime("%Y-%m-%d") for d in days] + ["2025-06-29"]})
for c, v in (("spy_gbp", lv), ("vwrp", (lv + m) / 2), ("qqq_gbp", q), ("mix_60_40", m), ("sonia_pct", so)):
    B[c] = np.round(np.append(v, v[-1]), 6)
ps.write("benchmarks", B, HERE)

SYM = [("AAA", "ai", "USD", 0.8), ("BBB", "gold", "GBP", 1.0), ("CCC", "copper", "EUR", 0.85), ("DDD", "unclassified", "USD", 0.8),
       ("EEE", "ai", "GBP", 1.0), ("FFF", "ai", "USD", 0.8), ("GGG", "gold", "EUR", 0.85)]
fills, held, k = [], {}, 0


def fill(day, sym, side, size, price, pnl=0.0, order=None, parts=1, tax=0.0, exch="TEST"):
    global k
    tk, th, ccy, fx = next(s for s in SYM if s[0] == sym)
    for j in range(parts):
        k += 1
        net = size / parts * price
        fills.append([f"T{k:05d}", f"{day}T14:{k % 60:02d}:00Z", order or f"O{k:05d}", tk, f"{tk} <Corp> & Co", tk, th, "STK",
                      side, size / parts, price, price, ccy, net, 1.0, tax, pnl / parts, exch, "LIMIT", fx, net * fx, fx,
                      pnl / parts * fx, "2025-06-29T12:00:00Z"])


fill("2024-01-03", "DDD", "SELL", 10, 50, 75.0)                 # opened before the history: holding unknown
for i in range(90):
    d = days[5 + int(i * (n - 60) / 90)]
    s = SYM[int(rng.integers(0, 4))][0]
    size, px = float(rng.integers(5, 40)), float(np.round(rng.uniform(20, 90), 2))
    fill(d.strftime("%Y-%m-%d"), s, "BUY", size, px, order=f"B{i:04d}", parts=int(rng.integers(1, 4)))
    hold = int(rng.choice([0, 3, 12, 45, 50]))
    pnl = float(np.round(rng.normal(8, 60), 2))
    fill(days[min(5 + int(i * (n - 60) / 90) + hold, n - 1)].strftime("%Y-%m-%d"), s, "SELL", size, px, pnl,
         order=f"S{i:04d}", parts=int(rng.integers(1, 3)))
k += 1
fills.append([f"T{k:05d}", "2024-05-01T10:00:00Z", "FX1", "GBP.USD", "British pound", "", "fx", "CASH", "SELL", 100.0, 1.25, 1.25,
              "USD", 125.0, 0.0, 0.0, 0.0, "FXCONV", "MARKET", 0.8, 100.0, 0.0, 0.0, "2025-06-29T12:00:00Z"])
# Sells the broker priced at the average cost of the shares held (tests/test_portfolio_perf.py works the figures out).
# EEE: UK stamp duty is in the broker's cost. FFF: its position still carries the average, so the broker's figure is
# right. GGG: sold in two fills, bought with a French tax the broker keeps out of its cost.
for sym, sold, pnl, taxes, exch in (("EEE", 1, -43.5, (2.0, 1.0), "TEST"), ("FFF", 1, -42.0, (0.0, 0.0), "TEST"),
                                    ("GGG", 2, -43.0, (0.8, 0.32), "SBF")):
    fill("2025-06-02", sym, "BUY", 2, 100, tax=taxes[0], exch=exch)
    fill("2025-06-03", sym, "BUY", 2, 40, tax=taxes[1], exch=exch)
    fill("2025-06-20", sym, "SELL", 2, 50, pnl, order=f"AVG{sym}", parts=sold, exch=exch)
ps.write("trades", pd.DataFrame(fills, columns=ps.SCHEMAS["trades"]), HERE)

P = [["2025-06-29", "AAA", "AAA", "ai", "equity", "USD", 50, 120, 100, 4800, 800, None],
     ["2025-06-29", "BBB", "BBB", "gold", "equity", "GBP", 60, 90, 95, 5400, -300, None],
     ["2025-06-29", "CCC", "CCC", "copper", "equity", "EUR", 100, 50, 45, 4250, 425, None],
     ["2025-06-29", "EEE", "EEE", "ai", "equity", "GBP", 2, 50, 41, 100, 18, None],
     ["2025-06-29", "FFF", "FFF", "ai", "equity", "USD", 2, 50, 70.5, 80, -32.8, None],
     ["2025-06-29", "GGG", "GGG", "gold", "equity", "EUR", 2, 50, 40.5, 85, 16.15, None],
     ["2025-06-29", "CASH", "", "cash", "cash", "GBP", 3000, 1, 1, 3000, 0, None]]
tot = sum(x[9] for x in P)
P = pd.DataFrame([x[:11] + [x[9] / tot, "2025-06-29T12:00:00Z"] for x in P], columns=ps.SCHEMAS["positions"])
ps.write("positions", P, HERE)
