param(
    [double]$SamplePercent,
    [string[]]$Staff,
    [string]$InputFile,
    [string]$OutputFile,
    [ValidateRange(1, 2147483647)]
    [int]$StudentsPerEnvironment
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot

$PythonExe = Join-Path `
    $ProjectRoot `
    ".venv\Scripts\python.exe"

if (-not (Test-Path $PythonExe)) {
    throw @"
Python environment not found.

Run .\setup.ps1 from the repository root.
"@
}

$Arguments = @(
    "-m"
    "workflows.population_testing.run_population_testing"
)

if (
    $PSBoundParameters.ContainsKey(
        "SamplePercent"
    )
) {
    $Arguments += @(
        "--sample-percent",
        $SamplePercent
    )
}

if ($PSBoundParameters.ContainsKey("StudentsPerEnvironment")) {
    $Arguments += @("--students-per-environment", $StudentsPerEnvironment)
}

if ($Staff) {
    $Arguments += "--staff"
    $Arguments += $Staff
}

if ($InputFile) {
    $Arguments += @(
        "--input-file",
        $InputFile
    )
}

if ($OutputFile) {
    $Arguments += @(
        "--output-file",
        $OutputFile
    )
}

Push-Location $ProjectRoot

try {
    & $PythonExe @Arguments

    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
