"""Unit tests for tools/limits_gate.py — the offline PR gate on the canonical standing limits.
Fully offline; no network, no IBKR.

Run: python tests/test_limits_gate.py   (exit 0 = all pass; one line per test)
 or: python -m pytest tests/test_limits_gate.py
"""
import codecs
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import limits_gate as lg  # noqa: E402
import portfolio_context as pc  # noqa: E402

NAV = 100000.0


def snap(cash, **gbp):
    """A portfolio_context-shaped snapshot: nav 100k GBP, cash, rows of {ticker: gbp}.
    Carries deliberately WRONG stored gates to prove the gate recomputes from rows."""
    rows = [{"ticker": t.replace("_", "."), "gbp": v, "cluster": "stale"} for t, v in gbp.items()]
    return {"nav": NAV, "cash": cash, "rows": rows,
            "cash_rule": {"gate": "PASS"}, "ai_cluster_rule": {"gate": "PASS"},
            "gold_sleeve_rule": {"gate": "PASS"}}


def ev(s):
    return lg.evaluate(lg.holdings_from_snapshot(s))


def status(result, gate):
    return next(g for g in result if g["gate"] == gate)


# In band: cash 10%, gold 10% (SGLN 7k bullion 70%), AI 30% (NVDA), CRWD not AI.
GOOD = snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=30000.0, CRWD=10000.0, RHM=40000.0)


def test_pass_in_band():
    r = lg.compare(ev(GOOD), ev(GOOD))
    assert all(g["status"] == "pass" and not g["fail"] for g in r), r
    e = ev(GOOD)
    assert abs(e["cash_pct"] - 0.10) < 1e-9 and abs(e["gold_pct"] - 0.10) < 1e-9
    assert abs(e["bullion_share"] - 0.70) < 1e-9 and abs(e["ai_pct"] - 0.30) < 1e-9


def test_new_breach_fails():
    # Proposal buys 25k more NVDA out of RHM: AI 55% > 50% cap.
    prop = snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=55000.0, CRWD=10000.0, RHM=15000.0)
    r = lg.compare(ev(GOOD), ev(prop))
    g = status(r, "ai_ceiling")
    assert g["status"] == "new_breach" and g["fail"], g
    assert abs(g["proposal_distance"] - 0.05) < 1e-9
    assert sum(x["fail"] for x in r) == 1


def test_new_cash_floor_and_bullion_breach():
    # Spends cash to 3% and sells SGLN into miners: cash floor + bullion share both newly breached.
    prop = snap(3000.0, SGLN=3000.0, AEM=7000.0, NVDA=30000.0, CRWD=10000.0, RHM=47000.0)
    r = lg.compare(ev(GOOD), ev(prop))
    assert status(r, "cash_floor")["status"] == "new_breach"
    assert status(r, "gold_bullion")["status"] == "new_breach"
    assert status(r, "gold_floor")["status"] == "pass"


def test_worsened_breach_fails():
    base = snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=55000.0, RHM=25000.0)   # AI 55%
    prop = snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=60000.0, RHM=20000.0)   # AI 60%
    g = status(lg.compare(ev(base), ev(prop)), "ai_ceiling")
    assert g["status"] == "worsened" and g["fail"], g


def test_preexisting_unchanged_breach_passes():
    # Gold sleeve 59% bullion on both sides (the 2026-10-22 book shape); proposal trims AI only.
    base = snap(10000.0, SGLN=5900.0, AEM=4100.0, NVDA=48000.0, RHM=32000.0)
    prop = snap(17000.0, SGLN=5900.0, AEM=4100.0, NVDA=41000.0, RHM=32000.0)
    r = lg.compare(ev(base), ev(prop))
    g = status(r, "gold_bullion")
    assert g["status"] == "preexisting" and not g["fail"], g
    assert not any(x["fail"] for x in r)


def test_preexisting_improved_breach_passes():
    base = snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=60000.0, RHM=20000.0)   # AI 60%
    prop = snap(15000.0, SGLN=7000.0, AEM=3000.0, NVDA=55000.0, RHM=20000.0)   # AI 55%
    g = status(lg.compare(ev(base), ev(prop)), "ai_ceiling")
    assert g["status"] == "preexisting" and not g["fail"], g


def test_tolerance_absorbs_rounding():
    base = snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=60000.0, RHM=20000.0)
    prop = snap(9995.0, SGLN=7000.0, AEM=3000.0, NVDA=60005.0, RHM=20000.0)    # +0.5bp
    assert status(lg.compare(ev(base), ev(prop)), "ai_ceiling")["status"] == "preexisting"
    edge = snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=50005.0, RHM=30000.0)   # 0.5bp over cap
    assert status(lg.compare(ev(GOOD), ev(edge)), "ai_ceiling")["status"] == "within_tolerance"


def test_no_baseline_every_breach_is_new():
    prop = snap(2000.0, AEM=4000.0, NVDA=80000.0, RHM=14000.0)
    r = lg.compare(None, ev(prop))
    fails = {g["gate"] for g in r if g["fail"]}
    assert fails == {"cash_floor", "gold_floor", "gold_bullion", "ai_ceiling"}, fails


def test_parity_with_portfolio_context_build():
    """The gate must read exactly what portfolio_context.build() reports for the same pull."""
    fxr = {"GBP": 1.0, "USD": 0.75}
    raw = {
        "as_of": "2026-10-20",
        "summary": {"net_liquidation": NAV, "total_cash_value": 2000.0, "currency": "GBP",
                    "gross_position_value": 0.0, "leverage": 0.0, "initial_margin": 0.0},
        "balances": [{"currency": c, "exchange_rate": r, "net_liquidation_value": 0.0}
                     for c, r in fxr.items()]
        + [{"currency": "BASE", "exchange_rate": 1.0, "net_liquidation_value": NAV}],
        "positions": [{"contract_description": d, "currency": c, "market_value": mv,
                       "average_price": 10.0, "position": 1, "market_price": 10.0,
                       "unrealized_pnl": 0.0}
                      for d, c, mv in [("AEM", "USD", 4000.0), ("NVDA", "USD", 80000.0),
                                       ("SGLN @LSEETF", "GBP", 1000.0)]],
        "performance_twr": {"cps": {}, "nav_peak_ytd": NAV, "nav_peak_ytd_date": "2026-10-01",
                            "nav_now": NAV},
    }
    ctx = pc.build(raw)
    e = lg.evaluate(lg.holdings_from_snapshot(raw))
    e2 = lg.evaluate(lg.holdings_from_snapshot(ctx))
    for x in (e, e2):
        assert x["gate"]["cash_floor"] == ctx["cash_rule"]["floor_gate"]
        assert x["gate"]["cash_ceiling"] == ctx["cash_rule"]["ceiling_gate"]
        assert x["gate"]["ai_floor"] == ctx["ai_cluster_rule"]["floor_gate"]
        assert x["gate"]["ai_ceiling"] == ctx["ai_cluster_rule"]["ceiling_gate"]
        assert x["gate"]["gold_floor"] == ctx["gold_sleeve_rule"]["floor_gate"]
        assert x["gate"]["gold_ceiling"] == ctx["gold_sleeve_rule"]["size_gate"]
        assert x["gate"]["gold_bullion"] == ctx["gold_sleeve_rule"]["bullion_gate"]
        assert abs(x["ai_pct"] - ctx["ai_cluster_rule"]["pct_nav"]) < 1e-6


def test_stale_stored_gates_ignored():
    s = snap(2000.0, NVDA=98000.0)    # stored gates all say PASS; real book breaches
    e = ev(s)
    assert e["gate"]["cash_floor"] == "BREACH" and e["gate"]["ai_ceiling"] == "BREACH"


def _raw_book():
    fxr = {"GBP": 1.0, "USD": 0.75}
    return {
        "as_of": "2026-10-20",
        "summary": {"net_liquidation": NAV, "total_cash_value": 10000.0, "currency": "GBP",
                    "gross_position_value": 0.0, "leverage": 0.0, "initial_margin": 0.0},
        "balances": [{"currency": c, "exchange_rate": r, "net_liquidation_value": 0.0}
                     for c, r in fxr.items()]
        + [{"currency": "BASE", "exchange_rate": 1.0, "net_liquidation_value": NAV}],
        "positions": [{"contract_description": d, "currency": c, "market_value": mv,
                       "average_price": 10.0, "position": 1, "market_price": 10.0, "unrealized_pnl": 0.0}
                      for d, c, mv in [("AEM", "GBP", 3000.0), ("NVDA", "GBP", 30000.0),
                                       ("SGLN @LSEETF", "GBP", 7000.0), ("RHM", "GBP", 50000.0)]],
        "performance_twr": {"cps": {}, "nav_peak_ytd": NAV, "nav_peak_ytd_date": "2026-10-01", "nav_now": NAV},
    }


def test_load_pre_trade_fallback():
    """ibkr_raw.json is tried first, then portfolio_context.json; a broken raw falls through."""
    raw = _raw_book()
    ctx = pc.build(raw)
    real = lg.git_show

    def fake(files):
        return lambda rev, path: files.get(path.rsplit("/", 1)[-1])
    try:
        lg.git_show = fake({"ibkr_raw.json": raw})
        h_raw, p_raw = lg.load_pre_trade("HEAD", "2026-10-20-X")
        lg.git_show = fake({"portfolio_context.json": ctx})
        h_ctx, p_ctx = lg.load_pre_trade("HEAD", "2026-10-20-X")
        lg.git_show = fake({"ibkr_raw.json": {"summary": {}, "positions": [], "balances": []},
                            "portfolio_context.json": ctx})
        h_fall, p_fall = lg.load_pre_trade("HEAD", "2026-10-20-X")
        lg.git_show = fake({})
        none = lg.load_pre_trade("HEAD", "2026-10-20-X")
    finally:
        lg.git_show = real
    assert p_raw.endswith("ibkr_raw.json") and p_ctx.endswith("portfolio_context.json")
    assert p_fall.endswith("portfolio_context.json"), p_fall
    key = lambda h: sorted((r["ticker"], round(r["gbp"], 2)) for r in h["rows"])  # noqa: E731
    assert key(h_raw) == key(h_ctx) == key(h_fall) and h_ctx["nav"] == h_raw["nav"]
    assert lg.evaluate(h_raw) == lg.evaluate(h_ctx)
    assert none == (None, None)


def test_pending_reading_is_informational():
    # The taxonomy has no pending entries now (AMD was classified into the AI cluster), so a
    # fictitious pending name is injected: not counted toward AI, but shown both ways.
    real_pending, real_ok = pc.PENDING, pc.UNCLASSIFIED_OK
    try:
        pc.PENDING = {"PNDX": {"ticker": "PNDX", "question": "Is PNDX an AI name?"}}
        pc.UNCLASSIFIED_OK = frozenset(real_ok | {"PNDX"})   # keep the classification gate out of this test
        assert "PNDX" in pc.PENDING and "PNDX" not in pc.CLUSTER
        e = ev(snap(10000.0, NVDA=45000.0, PNDX=8000.0, SGLN=7000.0, AEM=3000.0, RHM=27000.0))
        assert abs(e["ai_pct"] - 0.45) < 1e-9 and abs(e["ai_pct_incl_pending"] - 0.53) < 1e-9
        assert e["ai_cap_breached_incl_pending"] is True and e["ai_pending_names"] == ["PNDX"] and e["pending_note"]
        assert e["gate"]["ai_ceiling"] == "PASS"          # no gate changes
        assert not any(g["fail"] for g in lg.compare(ev(GOOD), e))
        q = ev(GOOD)
        assert q["ai_pending_names"] == [] and q["ai_cap_breached_incl_pending"] is False
        assert abs(q["ai_pct_incl_pending"] - q["ai_pct"]) < 1e-9
        md = lg.render_markdown([{"run": "r", "proposal": "p", "mode": "proposal", "baseline": "b",
                                  "baseline_kind": "x",
                                  "readings": {**e, "bullion_share": .7, "gold_pct": .1}, "gates": []}])
        assert "Info only (not gated)" in md and "PNDX" in md
    finally:
        pc.PENDING, pc.UNCLASSIFIED_OK = real_pending, real_ok


# --- git-level: the `pr` subcommand on a throwaway repo ---------------------------------------

def _w(repo, rel, obj):
    p = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f)


def _git(repo, *a):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *a],
                   cwd=repo, check=True, capture_output=True)


def _gate(repo, *extra):
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "limits_gate.py"), "pr",
                        "--base", "main", *extra], cwd=repo, capture_output=True, text=True,
                       encoding="utf-8", errors="replace",
                       env={**os.environ, "GITHUB_STEP_SUMMARY": "", "PYTHONIOENCODING": "utf-8"})
    assert "Traceback" not in (r.stderr or ""), r.stderr
    assert r.stdout is not None, "gate produced no stdout"
    return r


def test_pr_mode_end_to_end():
    repo = tempfile.mkdtemp(prefix="limits_gate_")
    try:
        _git(repo, "init", "-q", "-b", "main")
        _w(repo, "theses/2099-10-01-PORTFOLIO/portfolio_context.json", GOOD)
        _w(repo, "README.md", {})
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base")

        # 1) PR adds a run with a pre-trade book and a proposal that newly breaches AI -> exit 1
        _git(repo, "checkout", "-qb", "pr1")
        _w(repo, "theses/2099-10-05-PORTFOLIO/portfolio_context.json", GOOD)
        _w(repo, "theses/2099-10-05-PORTFOLIO/portfolio_context_posttrade.json",
           snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=55000.0, RHM=25000.0))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "pr1")
        r = _gate(repo)
        assert r.returncode == 1 and "new_breach" in r.stdout and "pre_trade_same_run" in r.stdout, r.stdout

        # 2) PR whose proposal keeps a pre-existing bullion breach unchanged -> exit 0
        _git(repo, "checkout", "-q", "main")
        bad = snap(10000.0, SGLN=5900.0, AEM=4100.0, NVDA=48000.0, RHM=32000.0)
        _w(repo, "theses/2099-10-01-PORTFOLIO/portfolio_context.json", bad)
        _git(repo, "commit", "-qam", "base book with bullion breach")
        _git(repo, "checkout", "-qb", "pr2")
        _w(repo, "theses/2099-10-06-BE/portfolio_context_posttrade.json",
           snap(17000.0, SGLN=5900.0, AEM=4100.0, NVDA=41000.0, RHM=32000.0))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "pr2")
        r = _gate(repo)
        assert r.returncode == 0 and "latest_base_book" in r.stdout and "preexisting" in r.stdout, r.stdout

        # 3) snapshot-only run (no proposal): informational by default, gated on request
        _git(repo, "checkout", "-q", "main")
        _git(repo, "checkout", "-qb", "pr3")
        _w(repo, "theses/2099-10-07-NVDA/portfolio_context.json",
           snap(10000.0, SGLN=5900.0, AEM=4100.0, NVDA=60000.0, RHM=20000.0))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "pr3")
        r = _gate(repo)
        assert r.returncode == 0 and "informational" in r.stdout, r.stdout
        r = _gate(repo, "--gate-snapshots")
        assert r.returncode == 1 and "new_breach" in r.stdout, r.stdout

        # 4) a PR that touches no snapshot passes trivially
        _git(repo, "checkout", "-q", "main")
        _git(repo, "checkout", "-qb", "pr4")
        _w(repo, "theses/2026-10-08-X/THESIS.json", {"x": 1})
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "pr4")
        r = _gate(repo)
        assert r.returncode == 0 and "Nothing to gate" in r.stdout, r.stdout
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def test_pr_mode_without_raw_dump():
    """Raw broker dumps are untracked: base and head hold ONLY portfolio_context.json, and the gate
    must still evaluate and name a baseline."""
    repo = tempfile.mkdtemp(prefix="limits_gate_")
    try:
        _git(repo, "init", "-q", "-b", "main")
        _w(repo, "theses/2099-10-01-PORTFOLIO/portfolio_context.json", GOOD)
        _w(repo, "README.md", {})
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base")
        _git(repo, "checkout", "-qb", "pr")
        _w(repo, "theses/2099-10-05-PORTFOLIO/portfolio_context.json", GOOD)
        _w(repo, "theses/2099-10-05-PORTFOLIO/portfolio_context_posttrade.json",
           snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=55000.0, RHM=25000.0))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "pr")
        assert not os.path.exists(os.path.join(repo, "theses", "2099-10-05-PORTFOLIO", "ibkr_raw.json"))
        r = _gate(repo)
        assert r.returncode == 1 and "new_breach" in r.stdout, r.stdout
        assert "pre_trade_same_run" in r.stdout and "portfolio_context.json" in r.stdout, r.stdout
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def test_bom_and_garbage_snapshots():
    bom = codecs.BOM_UTF8 + json.dumps(GOOD).encode("utf-8")
    assert lg.parse_json_bytes(bom)["nav"] == NAV
    try:
        lg.parse_json_bytes(b"not json {")
        raise AssertionError("garbage parsed")
    except lg.BadSnapshot:
        pass
    # load_pre_trade: a garbage raw dump falls through to the next candidate, all-garbage -> (None, None)
    real = lg.git_show

    def boom(rev, path):
        if path.endswith("ibkr_raw.json"):
            raise lg.BadSnapshot("bad")
        return GOOD if path.endswith("portfolio_context.json") else None
    try:
        lg.git_show = boom
        h, path = lg.load_pre_trade("HEAD", "2026-10-20-X")
        assert path.endswith("portfolio_context.json") and h["nav"] == NAV
        lg.git_show = lambda rev, path: (_ for _ in ()).throw(lg.BadSnapshot("bad"))
        assert lg.load_pre_trade("HEAD", "2026-10-20-X") == (None, None)
    finally:
        lg.git_show = real


def test_pr_mode_bom_and_garbage_end_to_end():
    repo = tempfile.mkdtemp(prefix="limits_gate_")
    try:
        _git(repo, "init", "-q", "-b", "main")
        _w(repo, "README.md", {})
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base")
        _git(repo, "checkout", "-qb", "pr")
        d = os.path.join(repo, "theses", "2026-10-05-BOM")
        os.makedirs(d)
        with open(os.path.join(d, "portfolio_context.json"), "wb") as f:
            f.write(codecs.BOM_UTF8 + json.dumps(GOOD).encode("utf-8"))
        d2 = os.path.join(repo, "theses", "2026-10-06-BAD")
        os.makedirs(d2)
        with open(os.path.join(d2, "portfolio_context_posttrade.json"), "wb") as f:
            f.write(b"{ garbage")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "pr")
        r = _gate(repo)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "2026-10-05-BOM" in r.stdout and "unreadable" in r.stdout, r.stdout
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def test_taxonomy_is_the_single_source():
    tax = pc.load_taxonomy()
    assert set(tax["ai_cluster"]["members"]) == set(pc.AI_CLUSTER)
    assert all(pc.CLUSTER[t] == pc.AI_KEY for t in tax["ai_cluster"]["members"])
    assert pc.CLUSTER_CAPS == tax["caps"] and pc.CLUSTER_FLOORS == tax["floors"]
    assert pc.CASH_LIMITS == tax["cash_limits"] and pc.GOLD_MIN_BULLION == tax["gold_min_bullion"]
    assert pc.UNCLASSIFIED_OK == set(tax["unclassified_ok"])
    assert "CRWD" not in pc.AI_CLUSTER and pc.CLUSTER["CRWD"] == "software_cyber"
    assert len(tax["sha"]) == 12 and pc.TAXONOMY["sha"] == tax["sha"]
    for grp in ("ai_cluster", "bullion", "clusters", "memory_basket"):
        assert tax[grp].get("decided_by"), f"{grp} has no decided_by"


def test_unclassified_and_pending_are_reported():
    real_pending = pc.PENDING
    try:
        pc.PENDING = {"PNDX": {"ticker": "PNDX", "question": "Is PNDX an AI name?"}}
        rep = pc.classification_report(["NVDA", "SGLN", "PNDX", "ZZZZ", "PNDX"])
        assert rep["unclassified"] == ["PNDX", "ZZZZ"], rep
        assert [p["ticker"] for p in rep["pending"]] == ["PNDX"] and "AI" in rep["pending"][0]["question"]
        assert pc.classification_report(["NVDA", "SGLN"]) == {"unclassified": [], "pending": []}
        # pending is NOT a silent reclassification: PNDX does not count toward the AI ceiling
        assert pc.CLUSTER.get("PNDX") is None
    finally:
        pc.PENDING = real_pending
    # the owner has classified AMD (taxonomy v2): it is an AI member, nothing is pending
    assert pc.CLUSTER["AMD"] == pc.AI_KEY and "AMD" not in pc.PENDING
    # the owner has classified ANT and HPE as AI members and HMCD with the EM ETFs
    assert pc.CLUSTER["ANT"] == pc.CLUSTER["HPE"] == pc.AI_KEY and pc.CLUSTER["HMCD"] == "em_etf"


def test_snapshot_info():
    live = pc.snapshot_info("2026-11-12", now="2026-11-12")
    assert live == {"taken": "2026-11-12", "source": "live", "age_days": 0, "stale": False}, live
    assert pc.snapshot_info("2026-11-11", now="2026-11-12")["stale"] is False
    old = pc.snapshot_info("2026-11-09", now="2026-11-12")
    assert old["stale"] and old["age_days"] == 3 and "3 days old" in old["banner"], old
    cp = pc.snapshot_info("2026-11-12", copied_from="2099-11-11-KO", now="2026-11-12")
    assert cp["stale"] and cp["source"] == "copied_from:2099-11-11-KO" and "copied" in cp["banner"], cp
    assert pc.snapshot_info(None, now="2026-11-12")["stale"] is True


def test_gate_notes_a_stale_snapshot():
    run = "2026-11-12-PEP"
    assert lg.snapshot_staleness({"as_of": "2026-11-12"}, run) is None
    assert lg.snapshot_staleness({"as_of": "2026-11-11"}, run) is None
    assert "3 days older" in lg.snapshot_staleness({"as_of": "2026-11-09"}, run)
    note = lg.snapshot_staleness({"as_of": "2026-11-12", "snapshot": {"source": "copied_from:2099-11-11-KO"}}, run)
    assert "copied from 2099-11-11-KO" in note
    assert lg.snapshot_staleness(None, run) is None and lg.snapshot_staleness({}, "NVDA-smoketest") is None
    md = lg.render_markdown([{"run": run, "proposal": "p.json", "mode": "proposal", "baseline": "b", "baseline_kind": "x",
                              "stale_note": "book snapshot dated 2026-11-09 is 3 days older than the run",
                              "readings": {"cash_pct": .1, "gold_pct": .1, "bullion_share": .7, "ai_pct": .3}, "gates": []}])
    assert "STALE" in md and "Re-pull positions" in md


# --- classification gate + advisory policy readings (G-08 / G-05) -------------------------------

GILT = "XXGOV 1.5 Jan15'31 IBCID000000001"      # invented: the public copy's whitelist is empty
FAKE_POLICY = {"rules": {"max_lines": {"value": 30}, "min_position_pct_nav": {"value": 1.0}}, "sha": "abc123abc123"}


def rows_snap(cash, rows):
    """Like snap() but tickers are taken verbatim (the gilt string has spaces and an apostrophe)."""
    return {"nav": NAV, "cash": cash, "rows": [{"ticker": t, "gbp": v} for t, v in rows]}


def whitelisting(name, fn):
    real = pc.UNCLASSIFIED_OK
    try:
        pc.UNCLASSIFIED_OK = frozenset({name})
        return fn()
    finally:
        pc.UNCLASSIFIED_OK = real


def with_policy(loader, fn):
    real = lg.policy.load_policy
    try:
        lg.policy.load_policy = loader
        return fn()
    finally:
        lg.policy.load_policy = real


# GOOD with RHM trimmed by 500 to fund a 500 GBP line (0.5% of NAV) in a ticker no cluster knows.
UNCL = snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=30000.0, CRWD=10000.0, RHM=39500.0, ZZZZ=500.0)


def test_classification_breach_on_unplaced_held_name():
    assert "ZZZZ" not in pc.CLUSTER and "ZZZZ" not in pc.UNCLASSIFIED_OK
    e = ev(UNCL)
    assert e["gate"]["classification"] == "BREACH"
    assert e["classification"] == {"unclassified": ["ZZZZ"], "whitelisted": [], "unclassified_pct": 0.005}, e["classification"]
    assert abs(e["distance"]["classification"] - 0.005) < 1e-9


def test_classification_whitelisted_gilt_passes():
    held = rows_snap(10000.0, [("SGLN", 7000.0), ("AEM", 3000.0), ("NVDA", 30000.0), (GILT, 5000.0)])
    e = whitelisting(GILT, lambda: ev(held))
    assert e["gate"]["classification"] == "PASS"
    assert e["classification"] == {"unclassified": [], "whitelisted": [GILT], "unclassified_pct": 0.0}, e["classification"]
    assert e["distance"]["classification"] == 0.0


def test_classification_all_classified_passes():
    e = ev(GOOD)
    assert e["gate"]["classification"] == "PASS"
    assert e["classification"] == {"unclassified": [], "whitelisted": [], "unclassified_pct": 0.0}
    # the owner's v2 placements are classified, not unclassified
    e2 = ev(snap(10000.0, CSH2=1000.0, HLN=1000.0, ITKY=1000.0, SEML=1000.0))
    assert e2["classification"]["unclassified"] == [] and e2["gate"]["classification"] == "PASS"


def test_classification_zero_value_row_is_not_held():
    e = ev(snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=30000.0, ZZZZ=0.0))
    assert e["gate"]["classification"] == "PASS" and e["classification"]["unclassified"] == []


def test_compare_classification_new_name_fails():
    r = lg.compare(ev(GOOD), ev(UNCL))
    g = status(r, "classification")
    assert g["status"] == "new_breach" and g["fail"], g
    assert g["names"] == ["ZZZZ"] and g["new_names"] == ["ZZZZ"], g
    assert abs(g["proposal_distance"] - 0.005) < 1e-9 and g["baseline_distance"] == 0.0
    assert sum(x["fail"] for x in r) == 1


def test_compare_classification_drift_does_not_fail():
    bigger = snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=30000.0, CRWD=10000.0, RHM=37500.0, ZZZZ=2500.0)
    g = status(lg.compare(ev(UNCL), ev(bigger)), "classification")
    assert g["status"] == "preexisting" and not g["fail"], g
    assert g["names"] == ["ZZZZ"] and g["new_names"] == [], g
    assert g["proposal_distance"] > g["baseline_distance"]          # larger share, still not a failure
    assert not any(x["fail"] for x in lg.compare(ev(UNCL), ev(bigger)))
    # dropping the name entirely passes
    assert status(lg.compare(ev(UNCL), ev(GOOD)), "classification")["status"] == "pass"


def test_compare_classification_second_new_name_fails():
    two = snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=30000.0, CRWD=10000.0, RHM=39000.0, ZZZZ=500.0, YYYY=500.0)
    g = status(lg.compare(ev(UNCL), ev(two)), "classification")
    assert g["status"] == "new_breach" and g["fail"], g
    assert g["names"] == ["YYYY", "ZZZZ"] and g["new_names"] == ["YYYY"], g


def test_compare_classification_no_baseline_is_new():
    g = status(lg.compare(None, ev(UNCL)), "classification")
    assert g["status"] == "new_breach" and g["fail"] and g["new_names"] == ["ZZZZ"], g
    assert g["baseline_distance"] is None
    assert status(lg.compare(None, ev(GOOD)), "classification")["status"] == "pass"


def test_amd_counts_toward_ai():
    assert pc.CLUSTER["AMD"] == pc.AI_KEY
    e = ev(snap(10000.0, SGLN=7000.0, AEM=3000.0, NVDA=30000.0, AMD=8000.0, RHM=32000.0))
    assert abs(e["ai_pct"] - 0.38) < 1e-9, e["ai_pct"]               # 30k NVDA + 8k AMD of 100k
    assert e["classification"]["unclassified"] == [] and e["ai_pending_names"] == []


def test_policy_advisory_readings():
    e = with_policy(lambda: dict(FAKE_POLICY), lambda: ev(UNCL))
    adv = e["policy_advisory"]
    assert adv["file"] == "config/policy.json" and adv["sha"] == "abc123abc123" and "error" not in adv
    # 6 held lines vs max 30; only ZZZZ (500 / 100000 = 0.5%) is under the 1% minimum
    assert adv["lines"] == {"value": 6, "max": 30, "gate": "PASS", "headroom": 24}, adv["lines"]
    assert adv["sub_minimum"]["count"] == 1 and adv["sub_minimum"]["min_pct_nav"] == 1.0
    assert adv["sub_minimum"]["names"] == [{"ticker": "ZZZZ", "weight_pct": 0.5}] and adv["sub_minimum"]["gate"] == "BREACH"
    # the real file loads and reads too
    real = ev(GOOD)["policy_advisory"]
    assert real["file"] == "config/policy.json" and real.get("sha") and "error" not in real, real
    assert real["lines"]["value"] == 5


def test_policy_advisory_breach_is_not_gated():
    # 31 classified lines (3 canonical + 28 others at 1500): the advisory line count breaches, no gate fails
    others = [t for t, c in pc.CLUSTER.items() if c not in (pc.AI_KEY, "gold")][:28]
    assert len(others) == 28
    rows = [("SGLN", 7000.0), ("AEM", 3000.0), ("NVDA", 30000.0)] + [(t, 1500.0) for t in others]
    big = rows_snap(10000.0, rows)
    e = with_policy(lambda: dict(FAKE_POLICY), lambda: ev(big))
    assert e["policy_advisory"]["lines"] == {"value": 31, "max": 30, "gate": "BREACH", "headroom": -1}
    assert e["policy_advisory"]["sub_minimum"]["count"] == 0
    r = lg.compare(ev(GOOD), e)
    assert not any(g["fail"] for g in r), r
    assert {g["gate"] for g in r} == set(lg.GATES) and "policy_advisory" not in lg.GATES
    md = lg.render_markdown([{"run": "r", "proposal": "p", "mode": "proposal", "baseline": "b", "baseline_kind": "x",
                              "readings": e, "gates": r}])
    assert "Advisory (config/policy.json, not gated)" in md and "31 lines vs maximum 30 (BREACH)" in md
    assert "PASS" in md.splitlines()[0]


def test_policy_advisory_error_never_crashes():
    def boom():
        raise FileNotFoundError("no policy here")
    e = with_policy(boom, lambda: ev(GOOD))
    assert e["policy_advisory"] == {"file": "config/policy.json", "error": "FileNotFoundError: no policy here"}
    assert e["gate"]["cash_floor"] == "PASS"
    assert not any(g["fail"] for g in lg.compare(ev(GOOD), e))
    md = lg.render_markdown([{"run": "r", "proposal": "p", "mode": "proposal", "baseline": "b", "baseline_kind": "x",
                              "readings": e, "gates": lg.compare(ev(GOOD), e)}])
    assert "unavailable (FileNotFoundError: no policy here)" in md
    # a reading that raises (not just the loader) is contained too
    real = lg.policy.book_readings
    try:
        lg.policy.book_readings = lambda *a, **k: 1 / 0
        e2 = with_policy(lambda: dict(FAKE_POLICY), lambda: ev(GOOD))
    finally:
        lg.policy.book_readings = real
    assert e2["policy_advisory"]["error"].startswith("ZeroDivisionError")


def test_render_and_check_cli_show_classification():
    r = lg.compare(ev(GOOD), ev(UNCL))
    md = lg.render_markdown([{"run": "r", "proposal": "p", "mode": "proposal", "baseline": "b", "baseline_kind": "x",
                              "readings": ev(UNCL), "gates": r}])
    assert "Limits gate: FAIL" in md and "ZZZZ" in md and "classification" in md and "new vs baseline: ZZZZ" in md
    assert "0.50% of NAV" in md
    wl = whitelisting(GILT, lambda: ev(rows_snap(10000.0, [("NVDA", 30000.0), (GILT, 5000.0)])))
    md2 = lg.render_markdown([{"run": "r", "proposal": "p", "mode": "proposal", "baseline": "b", "baseline_kind": "x",
                               "readings": wl, "gates": lg.compare(None, wl)}])
    assert "Whitelisted unclassified" in md2 and GILT in md2 and "Unclassified held names" not in md2
    d = tempfile.mkdtemp(prefix="limits_gate_")
    try:
        path = os.path.join(d, "snap.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(UNCL, f)
        out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "limits_gate.py"), "check", path],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        assert out.returncode == 0 and "Traceback" not in out.stderr, out.stderr
        got = json.loads(out.stdout)
        assert got["classification"]["unclassified"] == ["ZZZZ"] and got["gate"]["classification"] == "BREACH"
        assert got["policy_advisory"]["file"] == "config/policy.json" and "lines" in got["policy_advisory"]
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_pr_mode_fails_on_new_unclassified_name():
    repo = tempfile.mkdtemp(prefix="limits_gate_")
    try:
        _git(repo, "init", "-q", "-b", "main")
        _w(repo, "theses/2099-10-01-PORTFOLIO/portfolio_context.json", GOOD)
        _w(repo, "README.md", {})
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base")
        _git(repo, "checkout", "-qb", "pr")
        _w(repo, "theses/2026-10-05-X/portfolio_context.json", GOOD)
        _w(repo, "theses/2026-10-05-X/portfolio_context_posttrade.json", UNCL)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "pr")
        r = _gate(repo)
        assert r.returncode == 1 and "ZZZZ" in r.stdout and "classification" in r.stdout, r.stdout
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def test_cli_no_args_is_usage_not_traceback():
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "limits_gate.py")],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    assert r.returncode == 2 and "Traceback" not in r.stderr and "usage" in r.stderr


if __name__ == "__main__":
    failures = []
    for name, fn in sorted((k, v) for k, v in globals().items() if k.startswith("test_")):
        try:
            fn()
            print(f"ok    {name}")
        except AssertionError as e:
            print(f"FAIL  {name}  {str(e)[:300]}")
            failures.append(name)
    print(f"\n{len(failures)} failure(s)")
    sys.exit(1 if failures else 0)
