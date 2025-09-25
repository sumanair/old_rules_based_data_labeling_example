<# 
Run all 3 scenarios with N runs each, writing outputs under a structured folder.
Usage example:
  .\src\s10_generate\runner\run_all_generation.ps1 -Runs 25 -Format jsonl -Device gpu -Debug

Notes:
- This only *tags* the run with a device in metadata; the generator itself is CPU-bound.
- Assumes your repo layout has: src/s10_generate/templates/*.yaml
#>

param(
  # How many runs per scenario (morning, afternoon, evening).
  [int]$Runs = 25,

  # Output format: "jsonl" | "pb" | "both". JSONL is simplest/portable.
  [string]$Format = "jsonl",

  # Metadata-only device tag (cpu|gpu|auto). Won’t change execution resources,
  # but will be written into the sidecar for traceability.
  [string]$Device = "gpu",

  # If provided, generator writes lightweight debug artifacts to debug/d10_generation.
  [switch]$Debug,

  # Base output directory; the generator will create subfolders per pattern + format.
  [string]$OutDir = "outcomes/data/o10_generated",

  # Where your scenario YAMLs live.
  [string]$ScenarioDir = "src/s10_generate/templates"
)

# Fail on uninitialized variables and common mistakes.
Set-StrictMode -Version Latest
# Stop immediately on any error (don’t silently continue).
$ErrorActionPreference = "Stop"

# Pick a Python launcher that exists on this machine.
# Prefer "python"; fall back to the Windows launcher "py" if needed.
$pythonCmd = "python"
if (-not (Get-Command $pythonCmd -ErrorAction SilentlyContinue)) {
  if (Get-Command py -ErrorAction SilentlyContinue) { $pythonCmd = "py" }
  else { throw "Python not found in PATH (tried 'python' and 'py')." }
}

# Ensure imports can find our project packages (same as `PYTHONPATH=src` on Unix).
$env:PYTHONPATH = "src"

# Create the output directory if it doesn’t exist.
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

# The three patterns we want to generate.
$patterns = @(
  "morning_school_run",
  "afternoon_school_pickup",
  "evening_work_commute"
)

# Nice banner with the effective settings.
Write-Host "--------------------------------------------"
Write-Host " Running batch generation for all patterns "
Write-Host "--------------------------------------------"
Write-Host ("  PYTHONPATH={0}" -f $env:PYTHONPATH)
Write-Host ("  OUT_DIR={0}" -f $OutDir)
Write-Host ("  RUNS={0}" -f $Runs)
Write-Host ("  FORMAT={0}" -f $Format)
Write-Host ("  DEVICE={0}" -f $Device)
Write-Host ("  DEBUG={0}" -f $Debug)
Write-Host ""

# Loop over each pattern and invoke the generator module with consistent args.
foreach ($p in $patterns) {
  # Resolve the template YAML for this pattern.
  $tpl = Join-Path $ScenarioDir "$p.yaml"
  if (-not (Test-Path $tpl)) { throw "Template not found: $tpl" }

  Write-Host ("==> Generating: {0}" -f $p)

  # Build argv for: python -m s10_generate.generator ...
  $argv = @(
    "-m","s10_generate.generator",
    "--scenario_path",$tpl,
    "--out_dir",$OutDir,
    "--runs",$Runs,
    "--name_prefix",$p,
    "--format",$Format,
    "--device",$Device
  )

  # Add debug flags if requested.
  if ($Debug) { $argv += @("--debug","--debug_dir","debug/d10_generation") }

  # Execute the generator and bubble up failures.
  & $pythonCmd @argv
  if ($LASTEXITCODE -ne 0) { throw "Generation failed for $p (exit $LASTEXITCODE)" }

  Write-Host ("   OK: {0}" -f $p)
  Write-Host ""
}

# Final summary line.
Write-Host ("All patterns completed. Output under: {0}" -f $OutDir)
