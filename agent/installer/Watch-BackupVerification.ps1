[CmdletBinding()]
param(
    # Carpeta LOCAL que se comparte como destino de respaldos.
    [Parameter(Mandatory = $true)][string]$Root,
    [int]$PollMilliseconds = 1000,
    # Solo para pruebas: termina despues de estos segundos.
    [int]$StopAfterSeconds = 0
)

# Comprobador de Data Express para el servidor de respaldos.
#
# Lee solicitudes de <Root>\.dataexpress-verify\<id>.json, calcula el SHA-256 del
# archivo en el disco local y escribe el resultado en la misma solicitud. Asi el
# agente no tiene que traer el ZIP de vuelta por la red.
#
# Solo lee archivos .part dentro de <Root>, no sigue enlaces, no abre puertos y no
# modifica ni borra respaldos.

$ErrorActionPreference = "Stop"
$Root = [System.IO.Path]::GetFullPath($Root).TrimEnd('\')
$Queue = Join-Path $Root ".dataexpress-verify"
$Utf8 = New-Object System.Text.UTF8Encoding($false)
$script:Beat = 0

function Write-Answer([string]$Path, [hashtable]$Value) {
    if (-not [System.IO.File]::Exists($Path)) { return }  # el agente ya no espera
    $script:Beat++
    $Value.version = 1
    $Value.beat = $script:Beat
    $bytes = $Utf8.GetBytes((ConvertTo-Json $Value -Compress))
    # El agente puede estar leyendo: se reintenta unos instantes.
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        try {
            $stream = New-Object System.IO.FileStream($Path, [System.IO.FileMode]::Truncate, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
            try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
            return
        }
        catch [System.IO.FileNotFoundException] { return }
        catch { Start-Sleep -Milliseconds 50 }
    }
}

function Read-Request([string]$Path) {
    try {
        $info = New-Object System.IO.FileInfo($Path)
        if (-not $info.Exists -or $info.Length -gt 8192) { return $null }
        return [System.IO.File]::ReadAllText($Path) | ConvertFrom-Json
    }
    catch { return $null }
}

function Resolve-Target([string]$Relative) {
    if (-not $Relative -or $Relative -match '[:*?"<>|]' -or $Relative -notmatch '\.part$') { throw "Ruta no permitida" }
    $full = [System.IO.Path]::GetFullPath((Join-Path $Root $Relative.Replace('/', '\')))
    if (-not $full.StartsWith("$Root\", [System.StringComparison]::OrdinalIgnoreCase)) { throw "Ruta no permitida" }
    $item = New-Object System.IO.FileInfo($full)
    if (-not $item.Exists) { throw "No existe el archivo" }
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { throw "Ruta no permitida" }
    $folder = $item.Directory
    while ($null -ne $folder -and $folder.FullName.TrimEnd('\') -ine $Root) {
        if ($folder.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { throw "Ruta no permitida" }
        $folder = $folder.Parent
    }
    return $full
}

# Avisa a las demas solicitudes que hay fila, para que sus agentes sigan esperando.
function Update-Waiting([string]$Current) {
    foreach ($path in [System.IO.Directory]::GetFiles($Queue, "*.json")) {
        if ($path -eq $Current) { continue }
        $request = Read-Request $path
        if ($null -ne $request -and @("pending", "queued") -contains [string]$request.status) {
            Write-Answer $path @{ status = "queued"; path = [string]$request.path; size = [long]$request.size }
        }
    }
}

function Invoke-Verification([string]$RequestPath, $Request) {
    $relative = [string]$Request.path
    $expected = [long]$Request.size
    try {
        $target = Resolve-Target $relative
        $options = [System.IO.FileOptions]::SequentialScan
        $share = [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete
        $stream = New-Object System.IO.FileStream($target, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, $share, 1048576, $options)
        $hash = [System.Security.Cryptography.SHA256]::Create()
        try {
            $buffer = New-Object byte[] 4194304
            $done = [long]0
            Write-Answer $RequestPath @{ status = "working"; path = $relative; size = $expected; percent = 0 }
            $clock = [System.Diagnostics.Stopwatch]::StartNew()
            while (($read = $stream.Read($buffer, 0, $buffer.Length)) -gt 0) {
                [void]$hash.TransformBlock($buffer, 0, $read, $null, 0)
                $done += $read
                if ($clock.ElapsedMilliseconds -gt 5000) {
                    if (-not [System.IO.File]::Exists($RequestPath)) { return }
                    $percent = [math]::Min(99, [int](100 * $done / [math]::Max(1, $expected)))
                    Write-Answer $RequestPath @{ status = "working"; path = $relative; size = $expected; percent = $percent }
                    Update-Waiting $RequestPath
                    $clock.Restart()
                }
            }
            [void]$hash.TransformFinalBlock($buffer, 0, 0)
            $hex = ([System.BitConverter]::ToString($hash.Hash)).Replace("-", "").ToLowerInvariant()
        }
        finally { $stream.Dispose(); $hash.Dispose() }
        Write-Answer $RequestPath @{ status = "done"; path = $relative; size = $done; sha256 = $hex }
    }
    catch {
        Write-Answer $RequestPath @{ status = "error"; path = $relative; size = $expected; message = $_.Exception.Message }
    }
}

$life = [System.Diagnostics.Stopwatch]::StartNew()
while ($true) {
    try {
        if ([System.IO.Directory]::Exists($Queue)) {
            foreach ($path in ([System.IO.Directory]::GetFiles($Queue, "*.json") | Sort-Object { [System.IO.File]::GetCreationTimeUtc($_) })) {
                if ([System.IO.File]::GetLastWriteTimeUtc($path) -lt [DateTime]::UtcNow.AddDays(-1)) {
                    [System.IO.File]::Delete($path)  # solicitud abandonada
                    continue
                }
                $request = Read-Request $path
                if ($null -ne $request -and @("pending", "queued") -contains [string]$request.status) {
                    Invoke-Verification $path $request
                }
            }
        }
    }
    catch { Write-Warning $_.Exception.Message }
    if ($StopAfterSeconds -gt 0 -and $life.Elapsed.TotalSeconds -ge $StopAfterSeconds) { break }
    Start-Sleep -Milliseconds $PollMilliseconds
}
