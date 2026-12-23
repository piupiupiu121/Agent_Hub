param(
    [Parameter(Position=0)]
    [ValidateSet('start','stop','restart','status','logs','doctor','verify','backup','restore')]
    [string]$Action = 'status',
    [ValidateRange(1,1000)]
    [int]$Lines = 50,
    [string]$Archive,
    [string]$Destination
)
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Missing backend virtual environment. Run uv sync --frozen in backend first.'
}
$options = @($Action, '--lines', $Lines)
if ($Archive) { $options += @('--archive', $Archive) }
if ($Destination) { $options += @('--destination', $Destination) }
& $python (Join-Path $PSScriptRoot 'service.py') @options
exit $LASTEXITCODE
