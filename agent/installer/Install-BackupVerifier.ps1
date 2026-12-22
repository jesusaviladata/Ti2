[CmdletBinding()]
param(
    # Carpeta LOCAL de este servidor que se comparte como destino de respaldos.
    [string]$Root = "",
    # Quita el comprobador. No toca los respaldos.
    [switch]$Uninstall,
    # Muestra lo que haria sin cambiar nada.
    [switch]$DryRun
)

# Se ejecuta en el SERVIDOR DE RESPALDOS. Registra una tarea programada que corre
# Watch-BackupVerification.ps1 al iniciar Windows, con la cuenta LOCAL SERVICE:
# sin permisos de administrador, sin contrasena y sin abrir puertos.

$ErrorActionPreference = "Stop"
$LocalServiceSid = "S-1-5-19"
$TaskName = "DataExpress-Comprobador"
$InstallFolder = Join-Path $env:ProgramFiles "Data Express\Comprobador"
$WatcherName = "Watch-BackupVerification.ps1"

function Get-LocalServiceName {
    # El nombre cambia con el idioma de Windows; se resuelve por SID.
    return (New-Object System.Security.Principal.SecurityIdentifier($LocalServiceSid)).Translate([System.Security.Principal.NTAccount]).Value
}

function Resolve-BackupRoot([string]$Value) {
    $path = $Value.Trim().Trim('"')
    if ($path -notmatch '^[A-Za-z]:\\') { throw "Indique la ruta LOCAL de la carpeta en este servidor (por ejemplo E:\Respaldos), no la ruta de red." }
    $full = [System.IO.Path]::GetFullPath($path)
    if (-not [System.IO.Directory]::Exists($full)) { throw "No existe la carpeta $full" }
    if ($full.TrimEnd('\') -match '^[A-Za-z]:$') { throw "Indique la carpeta compartida, no la unidad completa." }
    if ($full -match '"') { throw "Ruta no valida." }
    return $full.TrimEnd('\')
}

function Get-WatcherArguments([string]$Script, [string]$Folder) {
    return "-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Script`" -Root `"$Folder`""
}

function Invoke-Icacls([string[]]$Arguments) {
    $output = & icacls.exe @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) { throw "icacls fallo: $(($output | Out-String).Trim())" }
}

function Main {
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $isAdmin -and -not $DryRun) { throw "Ejecute este script como administrador." }
    Write-Host ""
    Write-Host "=== Comprobador de respaldos de Data Express ===" -ForegroundColor Cyan
    Write-Host "Ejecute esto en el servidor de RESPALDOS, no en el del agente."
    $script = Join-Path $InstallFolder $WatcherName

    if ($Uninstall) {
        if ($DryRun) { Write-Host "Quitaria la tarea $TaskName y $script"; return }
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($task) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        }
        if (Test-Path -LiteralPath $script) { Remove-Item -LiteralPath $script -Force }
        Write-Host "Comprobador quitado. El agente volvera a comprobar por la red." -ForegroundColor Green
        return
    }

    if (-not $Root) { $Root = Read-Host "Ruta local de la carpeta de respaldos en este servidor (por ejemplo E:\Respaldos)" }
    $folder = Resolve-BackupRoot $Root
    $queue = Join-Path $folder ".dataexpress-verify"
    $account = Get-LocalServiceName
    Write-Host "Carpeta: $folder"
    Write-Host "Cuenta:  $account (solo lectura de los respaldos)"
    if ($DryRun) {
        Write-Host "MODO PRUEBA: crearia $queue, daria lectura a $account y registraria la tarea $TaskName." -ForegroundColor Yellow
        return
    }

    [void][System.IO.Directory]::CreateDirectory($queue)
    (Get-Item -LiteralPath $queue -Force).Attributes = "Directory, Hidden"
    Invoke-Icacls @($folder, "/grant", "*${LocalServiceSid}:(OI)(CI)RX")
    Invoke-Icacls @($queue, "/grant", "*${LocalServiceSid}:(OI)(CI)M")
    [void][System.IO.Directory]::CreateDirectory($InstallFolder)
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $WatcherName) -Destination $script -Force

    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    $action = New-ScheduledTaskAction -Execute (Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe") -Argument (Get-WatcherArguments $script $folder)
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId $account -LogonType ServiceAccount
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
        -Description "Comprueba en este servidor los respaldos que envia Data Express Agent." -Force | Out-Null
    Start-ScheduledTask -TaskName $TaskName

    # Prueba real: el comprobador debe responder con la huella correcta.
    $id = [Guid]::NewGuid().ToString("N")
    $sample = Join-Path $folder ".prueba-$id.part"
    $request = Join-Path $queue "$id.json"
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    try {
        [System.IO.File]::WriteAllText($sample, "Data Express $id", $utf8)
        $expected = (Get-FileHash -Algorithm SHA256 -LiteralPath $sample).Hash
        $size = (Get-Item -LiteralPath $sample -Force).Length
        [System.IO.File]::WriteAllText($request, (ConvertTo-Json @{ version = 1; status = "pending"; path = ".prueba-$id.part"; size = $size } -Compress), $utf8)
        $answer = $null
        for ($wait = 0; $wait -lt 40; $wait++) {
            Start-Sleep -Milliseconds 500
            try { $answer = [System.IO.File]::ReadAllText($request) | ConvertFrom-Json } catch { continue }
            if (@("done", "error") -contains [string]$answer.status) { break }
        }
        if ([string]$answer.status -ne "done" -or [string]$answer.sha256 -ine $expected) {
            throw "El comprobador quedo instalado pero no respondio bien (estado: $($answer.status) $($answer.message)). Revise la tarea $TaskName en el Programador de tareas."
        }
    }
    finally {
        foreach ($path in @($sample, $request)) { if ([System.IO.File]::Exists($path)) { [System.IO.File]::Delete($path) } }
    }
    Write-Host "LISTO: el comprobador respondio correctamente y arrancara solo con Windows." -ForegroundColor Green
}

if ($MyInvocation.InvocationName -ne ".") {
    try { Main; exit 0 }
    catch { Write-Host "ERROR: $($_.Exception.Message)" -ForegroundColor Red; exit 1 }
}
