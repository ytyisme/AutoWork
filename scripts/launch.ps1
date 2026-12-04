# ASCII, UTF-8 BOM, CRLF. Windows PowerShell 5.1 reads a no-BOM file with the
# ANSI code page. Do not add non-ASCII text. PowerShell 7 is not required.
# Uses an existing interpreter only. Does not install Python or change PATH.
$ErrorActionPreference = "Stop"
Set-Location (Resolve-Path (Join-Path $PSScriptRoot ".."))
$env:AUTOWORK_HOST = "127.0.0.1"
$launchArgs = $args

function Test-StoreAlias([string]$Path) {
    return $Path -match '(?i)\\WindowsApps\\'
}

function Test-PythonExe([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path)) { return $false }
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    $full = [System.IO.Path]::GetFullPath($Path)
    if (Test-StoreAlias $full) { return $false }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $full
    $psi.Arguments = '-c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"'
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    try { [void]$proc.Start() } catch { return $false }
    if (-not $proc.WaitForExit(8000)) {
        try { $proc.Kill() } catch {}
        return $false
    }
    return $proc.ExitCode -eq 0
}

function Get-PythonVersion([string]$Path) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Path
    $psi.Arguments = '-c "import sys; print(''{0}.{1}.{2}''.format(*sys.version_info[:3]))"'
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    try { [void]$proc.Start() } catch { return $null }
    if (-not $proc.WaitForExit(8000)) {
        try { $proc.Kill() } catch {}
        return $null
    }
    $text = $proc.StandardOutput.ReadToEnd().Trim()
    try { return [version]$text } catch { return $null }
}

$chosen = $null
if ($env:AUTOWORK_PYTHON) {
    if (-not (Test-PythonExe $env:AUTOWORK_PYTHON)) {
        Write-Host "AUTOWORK_PYTHON is not Python 3.11+: $env:AUTOWORK_PYTHON"
        exit 1
    }
    $chosen = [System.IO.Path]::GetFullPath($env:AUTOWORK_PYTHON)
}

if (-not $chosen) {
    $roots = @()
    if ($env:APPDATA) { $roots += (Join-Path $env:APPDATA "uv\python") }
    if ($env:LOCALAPPDATA) { $roots += (Join-Path $env:LOCALAPPDATA "uv\python") }
    $best = $null
    $bestVer = $null
    foreach ($root in $roots) {
        if (-not (Test-Path -LiteralPath $root)) { continue }
        Get-ChildItem -LiteralPath $root -Directory -Filter "cpython-*-windows-*" -ErrorAction SilentlyContinue | ForEach-Object {
            $exe = Join-Path $_.FullName "python.exe"
            if (-not (Test-PythonExe $exe)) { return }
            $ver = Get-PythonVersion $exe
            if (-not $ver) { return }
            $replace = $false
            if ($null -eq $script:bestVer) { $replace = $true }
            elseif ($ver -gt $script:bestVer) { $replace = $true }
            if ($replace) {
                $script:best = $exe
                $script:bestVer = $ver
            }
        }
    }
    $chosen = $script:best
}

if (-not $chosen) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and (Test-PythonExe $cmd.Source)) { $chosen = $cmd.Source }
}

if (-not $chosen) {
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py -and -not (Test-StoreAlias $py.Source)) {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $py.Source
        $psi.Arguments = '-3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"'
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $proc = New-Object System.Diagnostics.Process
        $proc.StartInfo = $psi
        $ok = $false
        try { [void]$proc.Start(); $ok = $proc.WaitForExit(8000) } catch { $ok = $false }
        if ($ok -and $proc.ExitCode -eq 0) {
            & $py.Source -3 -m autowork @launchArgs
            exit $LASTEXITCODE
        }
        if (-not $ok) { try { $proc.Kill() } catch {} }
    }
}

if (-not $chosen) {
    Write-Host "No Python 3.11+ was found."
    Write-Host "Set AUTOWORK_PYTHON to an existing python.exe."
    Write-Host "Example: $env:APPDATA\uv\python\cpython-3.15.2-windows-x86_64-none\python.exe"
    Write-Host "AutoWork does not install Python and does not change PATH."
    exit 1
}

& $chosen -m autowork @launchArgs
exit $LASTEXITCODE
