param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^(local|codex|codex-structured|ollama|github-actions|agent:[a-z][a-z0-9_-]{0,47})$')]
    [string]$Provider,
    [string]$Config = 'rts01.local.json',
    [string]$State = '.rts01-work',
    [string]$Python = 'python'
)

$ErrorActionPreference = 'Stop'
$RepositoryRoot = Split-Path -Parent $PSScriptRoot
$PythonCommand = Get-Command $Python -CommandType Application -ErrorAction Stop | Select-Object -First 1
Push-Location $RepositoryRoot
try {
    & $PythonCommand.Source -m src.rts01_work --config $Config --state $State worker --provider $Provider --watch
    $WorkerExitCode = $LASTEXITCODE
}
finally {
    Pop-Location
}
exit $WorkerExitCode
