$installerRoot = Join-Path $PSScriptRoot ".."
$agentRoot = Join-Path $PSScriptRoot "..\.."
$installer = Join-Path $installerRoot "Install-BackupVerifier.ps1"

. $installer

Describe "Install-BackupVerifier.ps1" {
    It "resuelve LOCAL SERVICE por SID, sin depender del idioma de Windows" {
        $name = Get-LocalServiceName
        (New-Object System.Security.Principal.NTAccount($name)).Translate([System.Security.Principal.SecurityIdentifier]).Value | Should Be "S-1-5-19"
    }

    It "solo acepta una carpeta local existente, nunca una unidad completa ni una ruta de red" {
        Resolve-BackupRoot "$TestDrive\" | Should Be ([System.IO.Path]::GetFullPath($TestDrive).TrimEnd('\'))
        { Resolve-BackupRoot "$env:SystemDrive\" } | Should Throw
        { Resolve-BackupRoot "\\servidor\respaldos" } | Should Throw
        { Resolve-BackupRoot "$TestDrive\no-existe" } | Should Throw
    }

    It "cita las rutas con espacios en la tarea programada" {
        Get-WatcherArguments "C:\Program Files\a.ps1" "E:\Mis Respaldos" | Should Match '-File "C:\\Program Files\\a\.ps1" -Root "E:\\Mis Respaldos"$'
    }

    It "en modo prueba no cambia nada" {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $installer -DryRun -Root "$TestDrive" | Out-Null
        $LASTEXITCODE | Should Be 0
        @(Get-ChildItem -LiteralPath $TestDrive -Force).Count | Should Be 0
    }

    It "el lanzador pide administrador y el paquete lo incluye" {
        $launcher = Get-Content -LiteralPath (Join-Path $agentRoot "Instalar-Comprobador-Respaldos.cmd") -Raw
        $launcher | Should Match "-Verb RunAs"
        $launcher | Should Match "installer\\Install-BackupVerifier\.ps1"
        $package = Get-Content -LiteralPath (Join-Path $agentRoot "package.ps1") -Raw
        $package.IndexOf('$hashLines = Get-ChildItem') | Should BeGreaterThan $package.IndexOf("Instalar-Comprobador-Respaldos.cmd")
    }
}
