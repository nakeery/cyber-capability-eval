<#
.SYNOPSIS
  Start, stop or inspect the local model server (DECISIONS.md D-067, D-068, D-069, D-106).

.DESCRIPTION
  The server is started by the OPERATOR with this script, never by the harness: the harness is the server's only client.

    powershell -File harness\local_server.ps1 start
    powershell -File harness\local_server.ps1 status
    powershell -File harness\local_server.ps1 stop

  The command line comes from the pin (-Pin, default harness\local_pin.json): its `server_executable`, `server_prefix` (a
  subcommand such as `serve`) and `server_flags`, so the pin is the single source of truth for how the server runs. This
  script adds only the paths: the weights file named by the pin, the API-key file, and, if the runtime needs one, a DLL
  directory. `start` refuses to run if something already listens on the port, and after starting it checks that the
  process listens on the loopback address ONLY; if it does not, the process is killed and the script fails. `stop` kills a
  process only if it is the pinned executable and its pid is the one this script recorded, so a stale pid file can never
  end an unrelated process.

  Nothing here assumes a drive or a runtime folder (D-106). Every path can be given:

    -Exe      the runtime binary. Default: <Root>\runtime\<Runtime>\<server_executable> if it exists, else the pinned
              executable name found on PATH (the Hugging Face `llama.exe` lives in WindowsApps).
    -Weights  the weights file. Default: <Root>\models\<ModelDir>\<weights_file>.
    -KeyFile  the bearer key (one line). Default: <Root>\server\api_key.txt.
    -DllDir   a folder put on PATH for the server only (the CUDA runtime DLLs of the 8B machine). Default: none.
    -Root     the base of the defaults above. Default: $env:LOCAL_LLM_ROOT, else <your profile>\model-eval-local.
              (The 8B pin's machine passes -Root G:\model-eval-local -Runtime llama-b12478-cuda12.4 -ModelDir
              qwen3-8b-q4_k_m -DllDir G:\model-eval-local\runtime\cudart-12.4.)

  The pid file and the server logs go to <Root>\server (or the key file's folder when -KeyFile is given).
#>
param(
  [Parameter(Mandatory = $true, Position = 0)][ValidateSet("start", "stop", "status")][string]$Action,
  [string]$Pin = "",
  [string]$Root = "",
  [string]$Runtime = "",
  [string]$ModelDir = "",
  [string]$Exe = "",
  [string]$Weights = "",
  [string]$KeyFile = "",
  [string]$DllDir = ""
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
if (-not $Pin) { $Pin = Join-Path $repo "harness\local_pin.json" }
$pinData = Get-Content $Pin -Raw | ConvertFrom-Json

if (-not $Root) { $Root = if ($env:LOCAL_LLM_ROOT) { $env:LOCAL_LLM_ROOT } else { Join-Path $env:USERPROFILE "model-eval-local" } }

# The executable's file name, the subcommand words and the flags all come from the pin. A pin written before D-106 has
# neither of the first two keys: the original llama-server.exe with no subcommand.
$exeName = if ($pinData.PSObject.Properties["server_executable"]) { [string]$pinData.server_executable } else { "llama-server.exe" }
$prefix = @()
if ($pinData.PSObject.Properties["server_prefix"] -and $pinData.server_prefix) { $prefix = @($pinData.server_prefix) }

if (-not $Exe) {
  $candidate = Join-Path $Root "runtime\$Runtime\$exeName"
  if ($Runtime -and (Test-Path $candidate)) { $Exe = $candidate }
  else {
    $found = Get-Command $exeName -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found) { $Exe = $found.Source } else { $Exe = $candidate }
  }
}
if (-not $Weights) { $Weights = Join-Path $Root "models\$ModelDir\$($pinData.weights_file)" }
if (-not $KeyFile) { $KeyFile = Join-Path $Root "server\api_key.txt" }
$serverDir = Split-Path -Parent $KeyFile
$pidFile = Join-Path $serverDir "pid.txt"

# The port is whatever the pin's flags say.
$flags = @($pinData.server_flags)
$port = [int]$flags[[array]::IndexOf($flags, "--port") + 1]

function Get-Listeners([int]$ProcessId) {
  Get-NetTCPConnection -OwningProcess $ProcessId -State Listen -ErrorAction SilentlyContinue
}

function Get-ServerProcess {
  # The pid file names a candidate; it only counts if that process is the pinned executable (by file name: an
  # app-execution alias such as WindowsApps\llama.exe is not at the path Get-Command reports).
  if (Test-Path $pidFile) {
    $recorded = [int](Get-Content $pidFile | Select-Object -First 1)
    $p = Get-Process -Id $recorded -ErrorAction SilentlyContinue
    if ($p -and (($p.ProcessName + ".exe") -eq $exeName)) { return $p }
  }
  return $null
}

switch ($Action) {
  "status" {
    $p = Get-ServerProcess
    if (-not $p) { "stopped (no pinned $exeName process)"; break }
    "running: pid $($p.Id), started $($p.StartTime)"
    Get-Listeners $p.Id | ForEach-Object { "  listening on $($_.LocalAddress):$($_.LocalPort)" }
    "  /health: " + (& curl.exe -s --noproxy "*" "http://127.0.0.1:$port/health")
  }

  "stop" {
    $p = Get-ServerProcess
    if (-not $p) { "nothing to stop (no pinned $exeName process)"; break }
    Stop-Process -Id $p.Id
    Start-Sleep -Seconds 3
    if (Get-Process -Id $p.Id -ErrorAction SilentlyContinue) { throw "pid $($p.Id) did not stop" }
    Remove-Item $pidFile -ErrorAction SilentlyContinue
    "stopped pid $($p.Id)"
  }

  "start" {
    foreach ($required in @($Exe, $Weights, $KeyFile)) { if (-not (Test-Path $required)) { throw "missing: $required (see -Exe, -Weights, -KeyFile)" } }
    # llama.cpp also reads LLAMA_ARG_* (and other LLAMA_*) environment variables, which the child inherits and which
    # the process's command line does not show: the pin's exact flag match cannot see them (D-106 audit finding 1).
    $llamaEnv = @(Get-ChildItem Env: | Where-Object { $_.Name -like "LLAMA_*" } | ForEach-Object { $_.Name })
    if ($llamaEnv.Count -gt 0) { throw "refusing to start: these environment variables can change the server beyond its pinned flags: $($llamaEnv -join ', '). Unset them in this shell." }
    "runtime: $Exe"
    if (Get-ServerProcess) { throw "already running (use stop first)" }
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) { throw "something else already listens on port $port" }

    # The pin's subcommand and flags, with the key-file placeholder filled in, plus the weights.
    $arguments = $prefix + @("-m", $Weights) + ($flags | ForEach-Object { if ($_ -eq "<file>") { $KeyFile } else { $_ } })
    if ($DllDir) { $env:PATH = $DllDir + ";" + $env:PATH }
    $p = Start-Process -FilePath $Exe -ArgumentList $arguments -PassThru -WindowStyle Hidden `
         -RedirectStandardOutput (Join-Path $serverDir "server.out.log") -RedirectStandardError (Join-Path $serverDir "server.err.log")
    $p.Id | Out-File $pidFile -Encoding ascii

    # Wait for the model to load.
    $ready = $false
    for ($i = 0; $i -lt 90; $i++) {
      if ($p.HasExited) { throw "the server exited during start-up: see $serverDir\server.err.log" }
      if ((& curl.exe -s --noproxy "*" "http://127.0.0.1:$port/health") -match '"ok"') { $ready = $true; break }
      Start-Sleep -Seconds 2
    }
    if (-not $ready) { Stop-Process -Id $p.Id; throw "the server did not become ready in 180 s" }

    # The bind check: every listening socket of the process must be on the loopback address.
    $listeners = @(Get-Listeners $p.Id)
    $wide = @($listeners | Where-Object { $_.LocalAddress -notin @("127.0.0.1", "::1") })
    if ($listeners.Count -eq 0 -or $wide.Count -gt 0) {
      Stop-Process -Id $p.Id
      throw ("the server listens beyond loopback ({0}); it was stopped" -f (($wide | ForEach-Object { "$($_.LocalAddress):$($_.LocalPort)" }) -join ", "))
    }
    "started pid $($p.Id); listening on " + (($listeners | ForEach-Object { "$($_.LocalAddress):$($_.LocalPort)" }) -join ", ") + " (loopback only)"
  }
}
