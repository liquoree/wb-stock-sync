param(
    [ValidateSet('Check', 'Preflight', 'Run', 'Monitor', 'Diagnose', 'Prepare', 'Reconcile', 'Fulfill', 'Watch')]
    [string]$Action = 'Check',
    [string]$StocksFile = (Join-Path $env:USERPROFILE 'Downloads/stocks (2).csv'),
    [string]$MarkingFile = (Join-Path $env:USERPROFILE 'Downloads/коды_маркировки.txt')
)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
$expectedHash = '00cc9e36538957695026e1121bf458254cb5f515c9c4e268a92e3c38034255f3'
$actualHash = (Get-FileHash -LiteralPath $StocksFile -Algorithm SHA256).Hash.ToLowerInvariant()
if ($actualHash -ne $expectedHash) {
    throw 'CSV does not match the round-two employer file. Original file must remain unchanged.'
}
$env:ROUND_TWO = 'true'
$env:ROUND_TWO_STOCKS_SHA256 = $expectedHash
$env:STOCKS_FILE_PATH = $StocksFile
$env:MARKING_FILE_PATH = $MarkingFile
$env:MODE = 'once'
$env:DRY_RUN = 'true'
if ($Action -eq 'Check') {
    uv run --locked wb-stock-sync
    exit $LASTEXITCODE
}
if ($Action -eq 'Monitor') {
    uv run --locked wb-stock-sync --mode monitor
    exit $LASTEXITCODE
}
if (-not $env:WB_TOKEN) {
    $secureToken = Read-Host 'WB training API token' -AsSecureString
    $tokenPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
    try {
        $env:WB_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($tokenPointer)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($tokenPointer)
    }
}
if ($Action -eq 'Preflight') {
    uv run --locked wb-stock-sync --preflight
    exit $LASTEXITCODE
}
if ($Action -in @('Diagnose', 'Prepare', 'Reconcile', 'Fulfill', 'Watch')) {
    $env:DRY_RUN = 'false'
    uv run --locked python -m wb_stock_sync.maintenance ($Action.ToLowerInvariant())
    exit $LASTEXITCODE
}
$env:MODE = 'periodic'
$env:DRY_RUN = 'false'
Write-Host 'LIVE ROUND TWO: do not stop this process after the first Khimki stock write.'
uv run --locked wb-stock-sync
exit $LASTEXITCODE
