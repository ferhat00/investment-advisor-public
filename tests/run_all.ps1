# Run the full test battery (Windows). Pass -Offline to skip the two live spot-checks.
param([switch]$Offline)
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PYTHONIOENCODING = "utf-8"
python "$here\test_math.py"
$math = $LASTEXITCODE
python "$here\test_indicators.py"
$indicators = $LASTEXITCODE
python "$here\test_limits_gate.py"
$gate = $LASTEXITCODE
python "$here\test_verdicts.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_run_pack.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_pack_validate.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_digest.py"
if ($LASTEXITCODE -ne 0) { $fail = 1 }
python "$here\test_edgar_insiders.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_gates.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_pit_facts.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_decisions.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_prior_context.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_lessons.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_roster.py"
python "$here\test_models.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_changed_paths.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_contract.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_broker_guard.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_seat_write_guard.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_build_agents.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_launcher.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_run_trace.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_ledgers.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_cluster_stress.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_scorecard.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_book_attribution.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_holdings_review.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_fill_tags.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_portfolio_perf.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_policy.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_escalation.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_working_orders.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_universe_screen.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_data_layer.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_free_sources.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
python "$here\test_price_fallback.py"
if ($LASTEXITCODE -ne 0) { $gate = 1 }
if ($Offline) { python "$here\smoke_cli.py" --offline } else { python "$here\smoke_cli.py" }
$smoke = $LASTEXITCODE
if (($math -ne 0) -or ($indicators -ne 0) -or ($gate -ne 0) -or ($smoke -ne 0)) { Write-Output "TESTS FAILED (math=$math indicators=$indicators gate=$gate smoke=$smoke)"; exit 1 }
Write-Output "ALL TESTS PASSED"
