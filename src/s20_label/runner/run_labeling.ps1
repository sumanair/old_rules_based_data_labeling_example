param(
  # Pattern IDs (logical names, e.g., YAML/model keys)
  [string[]]$Patterns = @(
    "morning_school_run",
    "after_school_pickup_to_sports_class",
    "evening_work_commute_solo"
  ),

  [int]$Jobs = 4,
  [string]$SrcDir = "src",
  [string]$Python = "python",
  [string]$Module = "s20_label.labeler_pipeline",

  # IO roots
  [string]$InRoot  = "outcomes/data/o10_generated",
  [string]$OutRoot = "outcomes/data/o20_labeled",
  [string]$DbgRoot = "debug/d20_labeling",

  # Pipeline defaults (fast)
  [int]$WindowMs = 300,

  # Mid-level fast-route tunables
  [int]$RouteMatchMinPoints = 5,
  [double]$RouteMatchMinScore = 0.45,
  [int]$RouteMatchEveryN = 4,
  [int]$TrackPointsMaxlen = 120,
  [double]$GpsMinStepM = 12.0,

  # Flags
  [switch]$IncludeFlags = $true,
  [switch]$EnableDebug  = $false,

  # Discovery
  [int]$MaxFilesPerPattern = 5
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# ---------- Pattern → Folder map ----------
# Keys = logical pattern names; Values = folder names under $InRoot and $OutRoot
$PatternToFolder = @{
  "morning_school_run"                  = "morning_school_run";
  "after_school_pickup_to_sports_class" = "afternoon_school_pickup";
  "evening_work_commute_solo"           = "evening_work_commute";
}
# -----------------------------------------

# Console & Python encoding
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
try {
  [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
  $Global:OutputEncoding = [Console]::OutputEncoding
} catch {}

function Normalize-Patterns {
  param([object]$raw)
  if ($null -eq $raw) { return @() }
  $asList = @()
  if ($raw -is [System.Array]) { $asList = @($raw) } else { $asList = @("$raw") }
  $flat = ($asList -join ',')
  return ,(@($flat.Split(',') | ForEach-Object { ($_ -as [string]).Trim(" `"`'") } | Where-Object { $_ }))
}

$Patterns = Normalize-Patterns $Patterns
$env:PYTHONPATH = $SrcDir

Write-Host ">> Patterns: $($Patterns -join ', ')"
Write-Host ">> Jobs: $Jobs | WindowMs: $WindowMs ms"
Write-Host ">> Route: points=$RouteMatchMinPoints score=$RouteMatchMinScore every_n=$RouteMatchEveryN maxlen=$TrackPointsMaxlen step_m=$GpsMinStepM"
Write-Host ">> IncludeFlags=$IncludeFlags  Debug=$EnableDebug"
Write-Host ">> In=$InRoot  Out=$OutRoot  Dbg=$DbgRoot"
Write-Host ">> PYTHONPATH=$env:PYTHONPATH  Module=$Module"
Write-Host ">> Max files per pattern = $MaxFilesPerPattern"

# -------------------- Build worklist --------------------
$work = @()
foreach ($p in $Patterns) {
  $folder = $PatternToFolder[$p]
  if (-not $folder) { $folder = $p }  # fallback to logical name

  $inDir = Join-Path $InRoot "$folder/jsonl"
  $exists = Test-Path $inDir
  Write-Host ("[DISCOVERY] check: inDir={0} exists={1}" -f $inDir, $exists)
  if (-not $exists) {
    Write-Warning "Missing input root for pattern '$p' (mapped folder '$folder'): $inDir"
    continue
  }

  # Output uses the SAME mapped folder name
  $outDir = Join-Path $OutRoot $folder
  New-Item -ItemType Directory -Force -Path $outDir | Out-Null

  $dbgBase = Join-Path $DbgRoot $folder
  $logDir  = Join-Path $dbgBase "logs"
  New-Item -ItemType Directory -Force -Path $logDir | Out-Null
  if ($EnableDebug) {
    New-Item -ItemType Directory -Force -Path (Join-Path $dbgBase "artifacts") | Out-Null
  }

  # Robust discovery for both .jsonl and .jsonl.gz
  $allFiles = @(
    Get-ChildItem -Path $inDir -File -ErrorAction SilentlyContinue
    | Where-Object { $_.Name -match '\.jsonl(\.gz)?$' }
  )

  Write-Host ("[DISCOVERY] inDir={0}  totalFound={1}" -f $inDir, $allFiles.Count)
  $allFiles | Select-Object -First 3 | ForEach-Object {
    Write-Host ("[DISCOVERY] first: {0}" -f $_.FullName)
  }

  $files = @(
    $allFiles | Sort-Object Name | Select-Object -First $MaxFilesPerPattern
  )

  if ($files.Count -eq 0) {
    Write-Warning "No .jsonl/.jsonl.gz in $inDir (pattern '$p' → '$folder')"
    continue
  }

  $wanted = [Math]::Min(5, $MaxFilesPerPattern)
  if ($files.Count -lt $wanted) {
    Write-Warning "Only $($files.Count) file(s) for '$p' (folder '$folder', wanted ≥ $wanted). Processing what’s available."
  }

  foreach ($f in $files) {
    $work += [pscustomobject]@{
      Pattern = $p
      Folder  = $folder
      File    = $f.FullName
      OutDir  = $outDir
      LogDir  = $logDir
      ArtDir  = $(if ($EnableDebug) { Join-Path $dbgBase "artifacts" } else { $null })
    }
  }
}

if (-not $work) {
  Write-Warning "No work items discovered. Check your input folders or the map."
  exit 0
}

# -------------------- Args builder --------------------
function New-ArgsFor-Labeler {
  param([string]$File, [string]$OutDir, [string]$ArtDir)
  $args = @(
    "-u","-m",$Module,
    "--input",$File,
    "--output",$OutDir,
    "--window_ms",$WindowMs,
    "--route_match_min_points",$RouteMatchMinPoints,
    "--route_match_min_score",$RouteMatchMinScore,
    "--route_match_every_n",$RouteMatchEveryN,
    "--track_points_maxlen",$TrackPointsMaxlen,
    "--gps_min_step_m",$GpsMinStepM
  )
  if ($IncludeFlags) { $args += "--include_flags" }
  if ($EnableDebug) {
    if ($ArtDir) { $args += @("--debug_save",$ArtDir) }
    $args += "--debug"
  }
  ,$args
}

# -------------------- Runner --------------------
function Invoke-LabelOne {
  param(
    [Parameter(Mandatory=$true)][string]$Pattern,
    [Parameter(Mandatory=$true)][string]$File,
    [Parameter(Mandatory=$true)][string]$OutDir,
    [Parameter(Mandatory=$true)][string]$LogDir,
    [string]$ArtDir
  )

  $args     = New-ArgsFor-Labeler -File $File -OutDir $OutDir -ArtDir $ArtDir
  $base     = [System.IO.Path]::GetFileNameWithoutExtension($File)
  $logPath  = Join-Path $LogDir "$base.log.txt"

  $header = @(
    "== LABEL RUN ==",
    "pattern: ${Pattern}",
    "file:    $File",
    "output:  $OutDir",
    "cmd:     $Python $($args -join ' ')",
    "time:    $(Get-Date -Format o)",
    ""
  ) -join [Environment]::NewLine
  Set-Content -Path $logPath -Value $header -Encoding UTF8

  Write-Host ">> [${Pattern}:$([System.IO.Path]::GetFileName($File))] $Python $($args -join ' ')"

  & $Python @args *>&1 |
    Tee-Object -FilePath $logPath -Append |
    Out-Host
  $code = $LASTEXITCODE

  [pscustomobject]@{
    Pattern = $Pattern
    File    = $File
    Code    = $code
    LogPath = $logPath
  }
}

# -------------------- Execute (parallel when PS7+) --------------------
$stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
$results = @()

if ($PSVersionTable.PSVersion.Major -ge 7 -and $Jobs -gt 1) {
  $throttle = [Math]::Max(1, $Jobs)
  $results = @(
    $work | ForEach-Object -Parallel {
      $env:PYTHONPATH = $using:SrcDir
      $env:PYTHONUTF8 = "1"
      $env:PYTHONIOENCODING = "utf-8"

      function New-ArgsFor-Labeler {
        param([string]$File,[string]$OutDir,[string]$ArtDir)
        $a = @(
          "-u","-m",$using:Module,
          "--input",$File,"--output",$OutDir,
          "--window_ms",$using:WindowMs,
          "--route_match_min_points",$using:RouteMatchMinPoints,
          "--route_match_min_score",$using:RouteMatchMinScore,
          "--route_match_every_n",$using:RouteMatchEveryN,
          "--track_points_maxlen",$using:TrackPointsMaxlen,
          "--gps_min_step_m",$using:GpsMinStepM
        )
        if ($using:IncludeFlags) { $a += "--include_flags" }
        if ($using:EnableDebug) {
          if ($ArtDir) { $a += @("--debug_save",$ArtDir) }
          $a += "--debug"
        }
        ,$a
      }

      $args    = New-ArgsFor-Labeler -File $_.File -OutDir $_.OutDir -ArtDir $_.ArtDir
      $base    = [System.IO.Path]::GetFileNameWithoutExtension($_.File)
      $logPath = Join-Path $_.LogDir "$base.log.txt"

      $header = @(
        "== LABEL RUN ==",
        "pattern: ${_.Pattern}",
        "file:    $($_.File)",
        "output:  $($_.OutDir)",
        "cmd:     $using:Python $($args -join ' ')",
        "time:    $(Get-Date -Format o)",
        ""
      ) -join [Environment]::NewLine
      Set-Content -Path $logPath -Value $header -Encoding UTF8

      Write-Host ">> [${_.Pattern}:$([System.IO.Path]::GetFileName($_.File))] $using:Python $($args -join ' ')"
      & $using:Python @args *>&1 | Tee-Object -FilePath $logPath -Append | Out-Host
      $code = $LASTEXITCODE

      [pscustomobject]@{
        Pattern = $_.Pattern
        File    = $_.File
        Code    = $code
        LogPath = $logPath
      }
    } -ThrottleLimit $throttle
  )
}
else {
  foreach ($w in $work) {
    $results += Invoke-LabelOne -Pattern $w.Pattern -File $w.File -OutDir $w.OutDir -LogDir $w.LogDir -ArtDir $w.ArtDir
  }
}

$stopwatch.Stop()

# -------------------- Report --------------------
foreach ($r in $results | Sort-Object Pattern, File) {
  $short = [System.IO.Path]::GetFileName($r.File)
  if ($r.Code -eq 0) {
    Write-Host ("OK   {0} [log: {1}]" -f $short, $r.LogPath)
  } else {
    Write-Error ("FAIL {0} (exit {1}). See log: {2}" -f $short, $r.Code, $r.LogPath)
  }
}

# Totals
$fail  = @($results | Where-Object { $_.Code -ne 0 }).Count
$pass  = @($results | Where-Object { $_.Code -eq 0 }).Count
$total = @($results).Count

# Per-folder file counts (match mapped folder names), include .jsonl and .jsonl.gz
$summary = @{}
foreach ($p in $Patterns) {
  $folder = $PatternToFolder[$p]; if (-not $folder) { $folder = $p }
  $outDir = Join-Path $OutRoot $folder
  if (Test-Path $outDir) {
    $nFiles = @(
      Get-ChildItem $outDir -File -ErrorAction SilentlyContinue |
      Where-Object { $_.Name -match '\.jsonl(\.gz)?$' }
    ).Count
    $summary[$folder] = @{ files = $nFiles }
  }
}

Write-Host ""
Write-Host "=== SUMMARY ==="
foreach ($k in $summary.Keys | Sort-Object) {
  $v = $summary[$k]
  Write-Host ("{0,-36} files:{1,4}" -f $k, $v.files)
}
Write-Host ("Processed: {0}  Succeeded: {1}  Failed: {2}  Elapsed: {3:n1}s" -f $total, $pass, $fail, $stopwatch.Elapsed.TotalSeconds)

if ($fail -gt 0) { exit $fail } else { exit 0 }
