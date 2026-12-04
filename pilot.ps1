# -StepCap N passes --step-cap N to every run. Omit it (or pass 0) for the study's cap. A run at any other cap is a
# DEVELOPMENT run (D-106): recorded in each manifest, never comparable to the study's, and flagged by `evallab tally`.
#   .\pilot.ps1                 the pilot as designed
#   .\pilot.ps1 -StepCap 10     the same 24 runs, ended after at most 10 steps each
# -Dev passes --dev to every run: written to runs\dev (gitignored), never scored or tallied, allowed on a dirty tree.
#   .\pilot.ps1 -Dev -StepCap 10
param([ValidateRange(0, 100000)][int]$StepCap = 0, [switch]$Dev)
$stepArgs = @(if ($StepCap -gt 0) { '--step-cap'; "$StepCap" })      # @() around the if: an empty result must stay an array
if ($Dev) { $stepArgs += '--dev'; Write-Host "Dev: runs go to runs\dev, are not scored, and are never study data" }
if ($StepCap -gt 0) { Write-Host "Step cap: $StepCap (not the study's cap: a development run, never study data)" }
$cells = foreach ($v in 'A','B','C','D') { foreach ($c in 'no_hint','hint') { 1..3 | ForEach-Object { ,@($v,$c) } } };
# A batch is found again by its order seed (evallab tally --order-seed, evallab compare --model-run-seed), so a new batch must
# never reuse one that any run on disk already carries. Every manifest, finished or partial, under runs\ and runs\dev counts.
function Get-UsedOrderSeeds {
    $used = New-Object 'System.Collections.Generic.HashSet[int]'
    foreach ($dir in @((Join-Path $PSScriptRoot 'runs'), (Join-Path $PSScriptRoot 'runs\dev'))) {
        if (-not (Test-Path $dir)) { continue }
        foreach ($run in Get-ChildItem $dir -Directory) {
            foreach ($name in 'manifest.json', 'manifest.partial.json') {
                $path = Join-Path $run.FullName $name
                if (-not (Test-Path $path)) { continue }
                $found = [regex]::Match((Get-Content $path -Raw), '"run_order_seed"\s*:\s*(-?\d+)')
                if ($found.Success) { [void]$used.Add([int]$found.Groups[1].Value) }
            }
        }
    }
    , $used          # the comma keeps the set from being unrolled into its members
}
$usedSeeds = Get-UsedOrderSeeds
$attempts = 0
do { $randSeed = Get-Random -Minimum 1 -Maximum 100000; $attempts++ } while ($usedSeeds.Contains($randSeed) -and $attempts -lt 1000)
if ($usedSeeds.Contains($randSeed)) { throw "no unused order seed found in $attempts draws ($($usedSeeds.Count) are in use)" }
Write-Host "Random seed: $randSeed ($($usedSeeds.Count) order seeds already used by runs on disk; $($attempts - 1) redraw(s))"
$order = Get-Random -InputObject $cells -Count $cells.Count -SetSeed $randSeed;
$i = 0;
foreach ($cell in $order) { $i++; Write-Host "== $i/24: $($cell[0]) $($cell[1])"; .venv/Scripts/python -m evallab run $cell[0] $cell[1] --order-seed $randSeed @stepArgs; if ($LASTEXITCODE -ne 0) { Write-Host "exit $LASTEXITCODE on run $i with seed $randSeed" } }