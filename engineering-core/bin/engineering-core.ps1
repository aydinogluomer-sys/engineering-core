$python = $env:ENGINEERING_CORE_PYTHON
if (-not $python -or $python -notmatch '^[A-Za-z]:[\\/]' -or
    [IO.Path]::GetExtension($python) -ne '.exe') {
    [Console]::Error.WriteLine('ENGINEERING_CORE_PYTHON must name an absolute, trusted Python executable')
    exit 2
}
if (-not [IO.File]::Exists($python)) {
    [Console]::Error.WriteLine('Configured Python executable is unavailable')
    exit 5
}
$entrypoint = Join-Path (Split-Path -Parent $PSScriptRoot) 'runtime/cli.py'
& $python -I $entrypoint @args
exit $LASTEXITCODE
