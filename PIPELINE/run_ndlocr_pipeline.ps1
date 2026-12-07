$Base = Split-Path -Parent $PSScriptRoot
$Python = if ($env:PIPELINE_PYTHON) { $env:PIPELINE_PYTHON } else { Join-Path $Base '.venv\Scripts\python.exe' }
if (!(Test-Path -LiteralPath $Python -PathType Leaf)) {
    [Console]::Error.WriteLine("Pipeline Python not found: $Python")
    exit 1
}

$OriginalEncoding = [Console]::OutputEncoding
try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    & $Python -X utf8 -u (Join-Path $PSScriptRoot 'pipeline_windows.py') @args
    $Code = $LASTEXITCODE
} finally {
    [Console]::OutputEncoding = $OriginalEncoding
}
exit $Code
