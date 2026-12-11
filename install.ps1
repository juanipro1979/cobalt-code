<#
  Cobalt - instalador para Windows.

  Con un solo comando (PowerShell):
    irm https://raw.githubusercontent.com/juanipro1979/cobalt-code/main/install | iex

  Desde una copia del codigo:
    powershell -ExecutionPolicy Bypass -File .\install.ps1              instala o actualiza
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Dev         instalacion editable (ves tus cambios al instante)
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall   desinstala (conserva ~/.cobalt: config, memoria, skills)

  Que hace:
    1. Busca Python 3.9+ (si no esta, ofrece instalarlo con winget).
    2. Crea un entorno virtual aislado en ~/.cobalt/venv (no toca tu Python global) e instala Cobalt ahi.
    3. Deja los comandos cobalt y mi-code en ~/.cobalt/bin y agrega esa carpeta a tu PATH de usuario.
    4. Crea ~/.cobalt/.env, ~/.cobalt/mcp.json y ~/.cobalt/skills si no existen.

  Variables opcionales: COBALT_HOME (carpeta, por defecto ~/.cobalt), COBALT_REPO, COBALT_REF,
  COBALT_SOURCE (de donde instalar: carpeta, .zip o URL) y COBALT_NO_PATH=1 (no tocar el PATH).
#>
param(
    [switch]$Dev,
    [switch]$Uninstall,
    [switch]$NoPath,
    [string]$Prefix = ""
)

function Invoke-CobaltInstaller {
    param([bool]$Dev, [bool]$Uninstall, [bool]$NoPath, [string]$Prefix, [string]$ScriptDir, [bool]$FromFile)

    # Todo vive dentro de esta funcion: si se ejecuta con "irm | iex" no cambia nada de tu sesion.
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
    $Names  = @("cobalt", "mi-code")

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
        Write-Host "  instalador de Cobalt para Windows" -ForegroundColor DarkCyan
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
        # Avisa a Windows que cambio el entorno, para que las terminales nuevas vean el PATH actualizado.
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
        Write-Warn "No encontre Python 3.9 o superior."
        try {
            $answer = Read-Host "  Instalo Python 3.12 con winget (solo para tu usuario)? [S/n]"
        } catch { return $false }
        if ($answer -and $answer -notmatch '^(s|si|y|yes)$') { return $false }
        Write-Step "Instalando Python 3.12 con winget"
        & winget install --exact --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
        Update-SessionPath
        return $true
    }

    function Invoke-Checked([string]$Exe, [string[]]$Arguments, [string]$What) {
        & $Exe @Arguments | Out-Host  # a la pantalla, no al valor de retorno de la funcion
        if ($LASTEXITCODE -ne 0) { throw "$What fallo (codigo $LASTEXITCODE)." }
    }

    Show-Banner

    # ------------------------------------------------------------ desinstalar
    if ($Uninstall) {
        Write-Step "Desinstalando Cobalt de $Prefix"
        if (Test-Path $Venv)   { Remove-Item -Recurse -Force $Venv;   Write-Ok "Entorno virtual eliminado" }
        if (Test-Path $BinDir) { Remove-Item -Recurse -Force $BinDir; Write-Ok "Comandos eliminados" }
        if (-not $NoPath) {
            if (Remove-FromUserPath $BinDir) { Write-Ok "Quitado del PATH de usuario" }
        }
        Write-Host ""
        Write-Ok "Listo. Se conservaron tu configuracion, memoria y skills en $Prefix (borralo a mano si queres)."
        return $true
    }

    # ------------------------------------------------------------ instalar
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
        if ($Dev -and -not $isLocal) { throw "-Dev necesita correr install.ps1 desde una copia local del codigo." }

        Write-Step "Buscando Python 3.9 o superior"
        $python = Find-Python
        if ($null -eq $python -and (Install-PythonWithWinget)) { $python = Find-Python }
        if ($null -eq $python) {
            throw "No encontre Python 3.9+. Instalalo desde https://www.python.org/downloads/ (marca 'Add python.exe to PATH') y volve a correr el instalador."
        }
        Write-Ok ("Python {0} ({1})" -f $python.Version, $python.Exe)

        New-Item -ItemType Directory -Force -Path $Prefix | Out-Null
        $venvOk = $false
        if (Test-Path $VenvPy) {
            & $VenvPy -m pip --version *> $null
            $venvOk = ($LASTEXITCODE -eq 0)
            if (-not $venvOk) { Write-Warn "El entorno virtual existente esta danado: lo recreo"; Remove-Item -Recurse -Force $Venv }
        }
        if ($venvOk) {
            Write-Ok "Entorno virtual existente: $Venv"
        } else {
            Write-Step "Creando entorno virtual en $Venv"
            $venvArgs = @($python.Args) + @("-m", "venv", $Venv)
            Invoke-Checked $python.Exe $venvArgs "La creacion del entorno virtual"
        }

        Write-Step "Actualizando pip"
        Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade", "pip") "La actualizacion de pip"

        if ($Source -match '^https?://') {
            Write-Step "Descargando Cobalt desde $Source"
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
            Write-Step "Instalando Cobalt en modo editable desde $Source"
            Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-e", $Source) "La instalacion"
        } else {
            Write-Step "Instalando Cobalt y sus dependencias"
            Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade", "--force-reinstall", "--no-deps", $Source) "La instalacion"
            Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "--disable-pip-version-check", $Source) "La instalacion de dependencias"
        }
        Write-Ok "Paquete instalado"

        Write-Step "Creando los comandos en $BinDir"
        New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
        foreach ($name in $Names) {
            $exe = Join-Path $Venv "Scripts\$name.exe"
            if (-not (Test-Path $exe)) { throw "No se genero $exe" }
            Copy-Item -Force $exe (Join-Path $BinDir "$name.exe")
        }
        Write-Ok "cobalt.exe y mi-code.exe listos"

        $previousHome = $env:COBALT_HOME
        $env:COBALT_HOME = $Prefix
        try {
            & $VenvPy -m cobalt_code.firstrun | ForEach-Object { Write-Ok $_ }
        } finally { $env:COBALT_HOME = $previousHome }

        if (-not $NoPath) {
            if (Add-ToUserPath $BinDir) {
                Write-Ok "Agregado al PATH de usuario: $BinDir"
            } else {
                Write-Ok "$BinDir ya estaba en el PATH"
            }
            if (-not (Test-PathEntry $env:Path $BinDir)) { $env:Path = "$BinDir;$env:Path" }
        }

        Write-Host ""
        Write-Host "  Cobalt instalado." -ForegroundColor Blue
        if ($FromFile) {
            Write-Host "  Abri una terminal nueva y escribi:  cobalt" -ForegroundColor White
        } else {
            Write-Host "  Escribi:  cobalt" -ForegroundColor White
        }
        Write-Host ("  Configura tus API keys en:  " + (Join-Path $Prefix ".env")) -ForegroundColor DarkGray
        if ($Prefix -ne $DefaultPrefix -and $env:COBALT_HOME -ne $Prefix) {
            Write-Warn "Usaste otra carpeta: defini COBALT_HOME=$Prefix para que Cobalt la encuentre."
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
# "exit" solo cuando se corre como archivo: con "irm | iex" cerraria tu ventana de PowerShell.
if ($PSCommandPath -and -not ($cobaltResult.Count -gt 0 -and $cobaltResult[-1] -eq $true)) { exit 1 }
