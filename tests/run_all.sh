#!/bin/sh
# Run the full test battery (POSIX). Pass --offline to skip the two live spot-checks.
here="$(cd "$(dirname "$0")" && pwd)"
# tools/py picks the repo .venv (or the main checkout's from a worktree), else python3 on PATH.
py() { sh "$here/../tools/py" "$@"; }
export PYTHONIOENCODING=utf-8
fail=0
py "$here/test_math.py" || fail=1
py "$here/test_indicators.py" || fail=1
py "$here/test_limits_gate.py" || fail=1
py "$here/test_verdicts.py" || fail=1
py "$here/test_run_pack.py" || fail=1
py "$here/test_pack_validate.py" || fail=1
py "$here/test_digest.py" || fail=1
py "$here/test_edgar_insiders.py" || fail=1
py "$here/test_gates.py" || fail=1
py "$here/test_pit_facts.py" || fail=1
py "$here/test_decisions.py" || fail=1
py "$here/test_prior_context.py" || fail=1
py "$here/test_lessons.py" || fail=1
py "$here/test_roster.py" || fail=1
py "$here/test_models.py" || fail=1
py "$here/test_changed_paths.py" || fail=1
py "$here/test_contract.py" || fail=1
py "$here/test_broker_guard.py" || fail=1
py "$here/test_seat_write_guard.py" || fail=1
py "$here/test_build_agents.py" || fail=1
python3 "$here/test_launcher.py" || fail=1
py "$here/test_run_trace.py" || fail=1
py "$here/test_ledgers.py" || fail=1
py "$here/test_commodity_coffee.py" || fail=1
py "$here/test_cluster_stress.py" || fail=1
py "$here/test_scorecard.py" || fail=1
py "$here/test_book_attribution.py" || fail=1
py "$here/test_holdings_review.py" || fail=1
py "$here/test_fill_tags.py" || fail=1
py "$here/test_policy.py" || fail=1
py "$here/test_portfolio_perf.py" || fail=1
py "$here/test_escalation.py" || fail=1
py "$here/test_working_orders.py" || fail=1
py "$here/test_universe_screen.py" || fail=1
py "$here/test_data_layer.py" || fail=1
py "$here/test_free_sources.py" || fail=1
py "$here/test_price_fallback.py" || fail=1
py "$here/smoke_cli.py" "$@" || fail=1
[ "$fail" -eq 0 ] && echo "ALL TESTS PASSED" || { echo "TESTS FAILED"; exit 1; }
