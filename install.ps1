<#
  Cobalt - installer for Windows.

  With a single command (PowerShell):
    irm https://raw.githubusercontent.com/juanipro1979/cobalt-code/main/install | iex

  From a copy of the source code:
    powershell -ExecutionPolicy Bypass -File .\install.ps1              install or update
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Dev         editable install (your changes apply right away)
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall   uninstall (keeps ~/.cobalt: config, memory, skills)

  What it does:
    1. Finds Python 3.9+ (if it is missing, offers to install it with winget).
    2. Creates an isolated virtual environment in ~/.cobalt/venv (your global Python is untouched) and installs Cobalt there.
    3. Puts the cobalt, cobalt-code and mi-code commands in ~/.cobalt/bin and adds that folder to your user PATH.
    4. Creates ~/.cobalt/.env, ~/.cobalt/mcp.json and ~/.cobalt/skills if they do not exist.

  Optional variables: COBALT_HOME (folder, default ~/.cobalt), COBALT_REPO, COBALT_REF,
  COBALT_SOURCE (where to install from: folder, .zip or URL) and COBALT_NO_PATH=1 (leave PATH alone).
#>
param(
    [switch]$Dev,
    [switch]$Uninstall,
    [switch]$NoPath,
    [string]$Prefix = ""
)

function Invoke-CobaltInstaller {
    param([bool]$Dev, [bool]$Uninstall, [bool]$NoPath, [string]$Prefix, [string]$ScriptDir, [bool]$FromFile)

    # Everything lives inside this function: run with "irm | iex", it changes nothing in your session.
    $ErrorActionPreference = "Stop"
    $ProgressPreference = "SilentlyContinue"

    $DefaultPrefix = Join-Path $HOME ".cobalt"
    if (-not $Prefix) { $Prefix = if ($env:COBALT_HOME) { $env:COBALT_HOME } else { $DefaultPrefix } }
    if ($env:COBALT_NO_PATH -eq "1") { $NoPath = $true }
    $Repo = if ($env:COBALT_REPO) { $env:COBALT_REPO } else { "juanipro1979/cobalt-code" }
    $Ref = if ($env:COBALT_REF) { $env:COBALT_REF } else { "main" }

    $Venv   = Join-Path $Prefix "venv"
    $BinDir = Join-Path $Prefix "bin"
    $VenvPy = Join-Path $Venv "Scripts\python.exe"
    $Names  = @("cobalt", "cobalt-code", "mi-code")

    function Write-Step([string]$Message) { Write-Host "  > $Message" -ForegroundColor Cyan }
    function Write-Ok([string]$Message)   { Write-Host "  OK  $Message" -ForegroundColor Green }
    function Write-Warn([string]$Message) { Write-Host "  !   $Message" -ForegroundColor Yellow }
    function Write-Fail([string]$Message) { Write-Host "  X   $Message" -ForegroundColor Red }

    function Show-Banner {
        $lines = @(
            '   ______      __          ____ ',
            '  / ____/___  / /_  ____ _/ / /_',
            ' / /   / __ \/ __ \/ __ `/ / __/',
            '/ /___/ /_/ / /_/ / /_/ / / /_  ',
            '\____/\____/_.___/\__,_/_/\__/  '
        )
        Write-Host ""
        foreach ($line in $lines) { Write-Host "  $line" -ForegroundColor Blue }
        Write-Host "  Cobalt installer for Windows" -ForegroundColor DarkCyan
        Write-Host ""
    }

    function Get-UserPathRaw {
        $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $false)
        if ($null -eq $key) { return "" }
        try {
            return [string]$key.GetValue("Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        } finally { $key.Close() }
    }

    function Send-EnvironmentChanged {
        # Tell Windows the environment changed, so new terminals see the updated PATH.
        try {
            if (-not ("Cobalt.NativeMethods" -as [type])) {
                Add-Type -Namespace Cobalt -Name NativeMethods -MemberDefinition @"
[DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Auto)]
public static extern IntPtr SendMessageTimeout(IntPtr hWnd, uint Msg, UIntPtr wParam, string lParam, uint fuFlags, uint uTimeout, out UIntPtr lpdwResult);
"@
            }
            $result = [UIntPtr]::Zero
            [Cobalt.NativeMethods]::SendMessageTimeout([IntPtr]0xffff, 0x1A, [UIntPtr]::Zero, "Environment", 2, 5000, [ref]$result) | Out-Null
        } catch { }
    }

    function Set-UserPathRaw([string]$Value) {
        $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey("Environment")
        try {
            $key.SetValue("Path", $Value, [Microsoft.Win32.RegistryValueKind]::ExpandString)
        } finally { $key.Close() }
        Send-EnvironmentChanged
    }

    function Test-PathEntry([string]$PathValue, [string]$Dir) {
        $parts = $PathValue -split ";" | Where-Object { $_ -ne "" } | ForEach-Object { $_.TrimEnd("\") }
        return ($parts -contains $Dir.TrimEnd("\"))
    }

    function Add-ToUserPath([string]$Dir) {
        $current = Get-UserPathRaw
        if (Test-PathEntry $current $Dir) { return $false }
        if ([string]::IsNullOrEmpty($current)) { $new = $Dir } else { $new = $current.TrimEnd(";") + ";" + $Dir }
        Set-UserPathRaw $new
        return $true
    }

    function Remove-FromUserPath([string]$Dir) {
        $current = Get-UserPathRaw
        if (-not (Test-PathEntry $current $Dir)) { return $false }
        $kept = $current -split ";" | Where-Object { $_ -ne "" -and $_.TrimEnd("\") -ne $Dir.TrimEnd("\") }
        Set-UserPathRaw ($kept -join ";")
        return $true
    }

    function Update-SessionPath {
        $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
        $user = [Environment]::GetEnvironmentVariable("Path", "User")
        $env:Path = (@($machine, $user, $env:Path) | Where-Object { $_ }) -join ";"
    }

    function Find-Python {
        $candidates = @(
            @{ Exe = "py";      Args = @("-3") },
            @{ Exe = "python";  Args = @() },
            @{ Exe = "python3"; Args = @() }
        )
        $local = Join-Path $env:LOCALAPPDATA "Programs\Python"
        if (Test-Path $local) {
            foreach ($dir in (Get-ChildItem -Directory $local -Filter "Python3*" | Sort-Object Name -Descending)) {
                $candidates += @{ Exe = (Join-Path $dir.FullName "python.exe"); Args = @() }
            }
        }
        foreach ($candidate in $candidates) {
            if (-not (Get-Command $candidate.Exe -ErrorAction SilentlyContinue)) { continue }
            $pyArgs = $candidate.Args
            try {
                $version = & $candidate.Exe @pyArgs -c "import sys; print('%d.%d' % sys.version_info[:2]); sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>$null
                if ($LASTEXITCODE -eq 0 -and $version) {
                    return @{ Exe = $candidate.Exe; Args = $pyArgs; Version = ($version | Select-Object -Last 1) }
                }
            } catch { }
        }
        return $null
    }

    function Install-PythonWithWinget {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { return $false }
        Write-Warn "Python 3.9 or newer was not found."
        try {
            $answer = Read-Host "  Install Python 3.12 with winget (for your user only)? [Y/n]"
        } catch { return $false }
        if ($answer -and $answer -notmatch '^(s|si|y|yes)$') { return $false }
        Write-Step "Installing Python 3.12 with winget"
        & winget install --exact --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
        Update-SessionPath
        return $true
    }

    function Invoke-Checked([string]$Exe, [string[]]$Arguments, [string]$What) {
        & $Exe @Arguments | Out-Host  # to the screen, not into the function's return value
        if ($LASTEXITCODE -ne 0) { throw "$What failed (code $LASTEXITCODE)." }
    }

    Show-Banner

    # ------------------------------------------------------------ uninstall
    if ($Uninstall) {
        Write-Step "Uninstalling Cobalt from $Prefix"
        if (Test-Path $Venv)   { Remove-Item -Recurse -Force $Venv;   Write-Ok "Virtual environment removed" }
        if (Test-Path $BinDir) { Remove-Item -Recurse -Force $BinDir; Write-Ok "Commands removed" }
        if (-not $NoPath) {
            if (Remove-FromUserPath $BinDir) { Write-Ok "Removed from the user PATH" }
        }
        Write-Host ""
        Write-Ok "Done. Your configuration, memory and skills were kept in $Prefix (delete it by hand if you want)."
        return $true
    }

    # ------------------------------------------------------------ install
    $tempDir = $null
    try {
        $isLocal = $ScriptDir -and (Test-Path (Join-Path $ScriptDir "pyproject.toml")) -and (Test-Path (Join-Path $ScriptDir "cobalt_code"))
        if ($env:COBALT_SOURCE) {
            $Source = $env:COBALT_SOURCE
        } elseif ($isLocal) {
            $Source = $ScriptDir
        } else {
            $Source = "https://github.com/$Repo/archive/refs/heads/$Ref.zip"
        }
        if ($Dev -and -not $isLocal) { throw "-Dev needs install.ps1 to run from a local copy of the source code." }

        Write-Step "Looking for Python 3.9 or newer"
        $python = Find-Python
        if ($null -eq $python -and (Install-PythonWithWinget)) { $python = Find-Python }
        if ($null -eq $python) {
            throw "Python 3.9+ was not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH') and run the installer again."
        }
        Write-Ok ("Python {0} ({1})" -f $python.Version, $python.Exe)

        New-Item -ItemType Directory -Force -Path $Prefix | Out-Null
        $venvOk = $false
        if (Test-Path $VenvPy) {
            & $VenvPy -m pip --version *> $null
            $venvOk = ($LASTEXITCODE -eq 0)
            if (-not $venvOk) { Write-Warn "The existing virtual environment is broken: recreating it"; Remove-Item -Recurse -Force $Venv }
        }
        if ($venvOk) {
            Write-Ok "Existing virtual environment: $Venv"
        } else {
            Write-Step "Creating a virtual environment in $Venv"
            $venvArgs = @($python.Args) + @("-m", "venv", $Venv)
            Invoke-Checked $python.Exe $venvArgs "Creating the virtual environment"
        }

        Write-Step "Updating pip"
        Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade", "pip") "Updating pip"

        if ($Source -match '^https?://') {
            Write-Step "Downloading Cobalt from $Source"
            $tempDir = Join-Path ([IO.Path]::GetTempPath()) ("cobalt-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
            New-Item -ItemType Directory -Force -Path $tempDir | Out-Null
            $zip = Join-Path $tempDir "cobalt-code.zip"
            try {
                [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
            } catch { }
            Invoke-WebRequest -UseBasicParsing -Uri $Source -OutFile $zip
            $Source = $zip
        }

        if ($Dev) {
            Write-Step "Installing Cobalt in editable mode from $Source"
            Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-e", $Source) "The installation"
        } else {
            Write-Step "Installing Cobalt and its dependencies"
            Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade", "--force-reinstall", "--no-deps", $Source) "The installation"
            Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "--disable-pip-version-check", $Source) "Installing the dependencies"
        }
        Write-Ok "Package installed"

        Write-Step "Creating the commands in $BinDir"
        New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
        foreach ($name in $Names) {
            $exe = Join-Path $Venv "Scripts\$name.exe"
            if (-not (Test-Path $exe)) { throw "$exe was not generated" }
            Copy-Item -Force $exe (Join-Path $BinDir "$name.exe")
        }
        Write-Ok "cobalt.exe, cobalt-code.exe and mi-code.exe are ready"

        $previousHome = $env:COBALT_HOME
        $env:COBALT_HOME = $Prefix
        try {
            & $VenvPy -m cobalt_code.firstrun | ForEach-Object { Write-Ok $_ }
        } finally { $env:COBALT_HOME = $previousHome }

        if (-not $NoPath) {
            if (Add-ToUserPath $BinDir) {
                Write-Ok "Added to the user PATH: $BinDir"
            } else {
                Write-Ok "$BinDir was already in PATH"
            }
            if (-not (Test-PathEntry $env:Path $BinDir)) { $env:Path = "$BinDir;$env:Path" }
        }

        Write-Host ""
        Write-Host "  Cobalt is installed." -ForegroundColor Blue
        if ($FromFile) {
            Write-Host "  Open a new terminal and type:  cobalt" -ForegroundColor White
        } else {
            Write-Host "  Type:  cobalt" -ForegroundColor White
        }
        Write-Host ("  Set your API keys in:  " + (Join-Path $Prefix ".env")) -ForegroundColor DarkGray
        if ($Prefix -ne $DefaultPrefix -and $env:COBALT_HOME -ne $Prefix) {
            Write-Warn "You used another folder: set COBALT_HOME=$Prefix so Cobalt finds it."
        }
        Write-Host ""
        return $true
    } catch {
        Write-Fail $_.Exception.Message
        return $false
    } finally {
        if ($tempDir -and (Test-Path $tempDir)) { Remove-Item -Recurse -Force $tempDir -ErrorAction SilentlyContinue }
    }
}

$cobaltResult = @(Invoke-CobaltInstaller -Dev $Dev.IsPresent -Uninstall $Uninstall.IsPresent -NoPath $NoPath.IsPresent `
    -Prefix $Prefix -ScriptDir $PSScriptRoot -FromFile ([bool]$PSCommandPath))
Remove-Item Function:\Invoke-CobaltInstaller -ErrorAction SilentlyContinue
# "exit" only when run as a file: with "irm | iex" it would close your PowerShell window.
if ($PSCommandPath -and -not ($cobaltResult.Count -gt 0 -and $cobaltResult[-1] -eq $true)) { exit 1 }
