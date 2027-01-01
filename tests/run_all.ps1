# Run the full test battery (Windows). Pass -Offline to skip the two live spot-checks.
# tests/run_all.py finds the test files.
param([switch]$Offline)
$runner = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "run_all.py"
if ($Offline) { python $runner --offline } else { python $runner }
exit $LASTEXITCODE
