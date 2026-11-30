[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet("start", "status", "stop", "restart")]
    [string]$Action = "status",
    [ValidateRange(1, 65535)]
    [int]$Port = 8000,
    [string]$PythonPath = "",
    [ValidateRange(1, 120)]
    [int]$StartupTimeoutSeconds = 120,
    [ValidateRange(1, 3600)]
    [int]$DrainTimeoutSeconds = 120,
    [ValidateRange(1, 300)]
    [int]$ShutdownTimeoutSeconds = 30,
    [string]$InitialProtocolCutoverReceipt = ""
)

$ErrorActionPreference = "Stop"
$ListenAddress = "127.0.0.1"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DataRoot = $ProjectRoot
$ReleaseManifest = Join-Path $ProjectRoot 'release_manifest.json'
if (Test-Path -LiteralPath $ReleaseManifest -PathType Leaf) {
    $release = Get-Content -Raw -LiteralPath $ReleaseManifest | ConvertFrom-Json
    if (-not [IO.Path]::IsPathFullyQualified([string]$release.data_root)) {throw 'Invalid release data root'}
    $DataRoot = (Resolve-Path -LiteralPath ([string]$release.data_root)).Path
}
$env:CGI_DATA_ROOT = $DataRoot
$SourceRoot = (Resolve-Path (Join-Path $ProjectRoot "src")).Path
$env:PYTHONPATH = ((@($SourceRoot) + @($env:PYTHONPATH -split [IO.Path]::PathSeparator)) |
    Where-Object { $_ } | Select-Object -Unique) -join [IO.Path]::PathSeparator
$McpRegistration = Get-Content -Raw -LiteralPath (Join-Path $ProjectRoot ".mcp.json") | ConvertFrom-Json
$RegisteredPython = [string]$McpRegistration.mcpServers.cgi_pipeline.command
if (-not $RegisteredPython) {
    # Source checkouts use the portable HTTP declaration. Frozen deployments may pin Python.
    $RegisteredPython = $PythonPath
}
if (-not [IO.Path]::IsPathFullyQualified($RegisteredPython) -or
    -not (Test-Path -LiteralPath $RegisteredPython -PathType Leaf)) {
    throw "Pass an absolute -PythonPath for a source checkout, or use a release with Python pinned in .mcp.json."
}
$RegisteredPython = (Resolve-Path -LiteralPath $RegisteredPython).Path
$NotesPythonPrefix = Split-Path $RegisteredPython -Parent
if ($NotesPythonPrefix) {
    $env:PYTHONNOUSERSITE = "1"
    $managedPath = @(
        $NotesPythonPrefix,
        (Join-Path $NotesPythonPrefix "Library\mingw-w64\bin"),
        (Join-Path $NotesPythonPrefix "Library\usr\bin"),
        (Join-Path $NotesPythonPrefix "Library\bin"),
        (Join-Path $NotesPythonPrefix "Scripts")
    ) | Where-Object { Test-Path -LiteralPath $_ }
    $env:PATH = (($managedPath + ($env:PATH -split [IO.Path]::PathSeparator)) |
        Where-Object { $_ } | Select-Object -Unique) -join [IO.Path]::PathSeparator
}
$ServerPath = (Resolve-Path (Join-Path $SourceRoot "cgi_pipeline\server\server.py")).Path
$RuntimeDir = Join-Path $DataRoot "runtime"
$LogDir = Join-Path $DataRoot "logs"
$PidFile = Join-Path $RuntimeDir "mcp_http_$Port.pid"
$ControlFile = Join-Path $RuntimeDir "mcp_http_$Port.control.json"
$StdoutLog = Join-Path $LogDir "mcp_http_$Port.stdout.log"
$StderrLog = Join-Path $LogDir "mcp_http_$Port.stderr.log"
$Endpoint = "http://${ListenAddress}:$Port/mcp"
$MutexName = "Global\CGIPipeline.McpHttp.Port$Port"
. (Join-Path $PSScriptRoot "mcp_http_control.ps1")

function Write-ServiceResult {
    param([object]$Value)
    $Value | ConvertTo-Json -Depth 4 -Compress
}

function Get-ListenerPid {
    $endpoint = "${ListenAddress}:$Port"
    foreach ($line in (& netstat.exe -ano -p tcp)) {
        $parts = $line.Trim() -split '\s+'
        if ($parts.Count -ge 5 -and
            $parts[0] -eq "TCP" -and
            $parts[1] -eq $endpoint -and
            $parts[3] -eq "LISTENING") {
            return [int]$parts[4]
        }
    }
    return $null
}

function Get-ProcessRecord {
    param([int]$ProcessId)
    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (-not $process) {
        return $null
    }
    try {
        $creationTime = $process.StartTime.ToUniversalTime()
    }
    catch {
        return $null
    }
    $commandLine = $null
    $executablePath = $null
    if ($process.PSObject.Properties.Name -contains "CommandLine") {
        $commandLine = $process.CommandLine
    }
    try {
        $executablePath = $process.Path
    }
    catch {
        $executablePath = $null
    }
    if (-not $commandLine -or -not $executablePath) {
        $cimRecord = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction SilentlyContinue
        if ($cimRecord) {
            if (-not $commandLine) {
                $commandLine = $cimRecord.CommandLine
            }
            if (-not $executablePath) {
                $executablePath = $cimRecord.ExecutablePath
            }
        }
    }
    return [pscustomobject]@{
        process = $process
        creation_time = $creationTime
        command_line = $commandLine
        executable_path = $executablePath
    }
}

function Test-ServerProcess {
    param([int]$ProcessId)
    $record = Get-ProcessRecord $ProcessId
    if (-not $record -or -not $record.command_line) {
        return $false
    }
    $command = $record.command_line.Replace("\", "/").ToLowerInvariant()
    $server = $ServerPath.Replace("\", "/").ToLowerInvariant()
    return $command.Contains($server) -and $command -match '(^|\s)--http(\s|$)'
}

function Read-PidMetadata {
    if (-not (Test-Path -LiteralPath $PidFile -PathType Leaf)) {
        return [pscustomobject]@{
            exists = $false
            valid_json = $false
            metadata = $null
            reason = "no_pid_file"
        }
    }
    try {
        $metadata = Get-Content -Raw -LiteralPath $PidFile | ConvertFrom-Json
    }
    catch {
        return [pscustomobject]@{
            exists = $true
            valid_json = $false
            metadata = $null
            reason = "invalid_pid_metadata_json"
        }
    }
    $requiredFields = @("pid", "creation_time", "port", "server_path")
    foreach ($field in $requiredFields) {
        if (-not $metadata -or $metadata.PSObject.Properties.Name -notcontains $field) {
            return [pscustomobject]@{
                exists = $true
                valid_json = $false
                metadata = $metadata
                reason = "missing_pid_metadata_$field"
            }
        }
    }
    return [pscustomobject]@{
        exists = $true
        valid_json = $true
        metadata = $metadata
        reason = "metadata_loaded"
    }
}

function ConvertTo-UtcTicks {
    param([object]$Value)
    try {
        if ($Value -is [datetime]) {
            return ([datetime]$Value).ToUniversalTime().Ticks
        }
        $parsed = [DateTimeOffset]::Parse(
            [string]$Value,
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::RoundtripKind
        )
        return $parsed.UtcDateTime.Ticks
    }
    catch {
        return $null
    }
}

function Test-RepositoryPythonEntry {
    param([string]$Value)
    try {
        if (-not [IO.Path]::IsPathFullyQualified($Value)) {
            return $false
        }
        $candidate = [IO.Path]::GetFullPath($Value)
        $root = [IO.Path]::GetFullPath($ProjectRoot).TrimEnd('\', '/')
        $prefix = $root + [IO.Path]::DirectorySeparatorChar
        return $candidate.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -and
            [string]::Equals(
                [IO.Path]::GetExtension($candidate),
                ".py",
                [StringComparison]::OrdinalIgnoreCase
            )
    }
    catch {
        return $false
    }
}

function Get-ManagedIdentity {
    param(
        [switch]$RequireListener,
        [switch]$AllowRepositoryRelocation
    )
    $loaded = Read-PidMetadata
    if (-not $loaded.valid_json) {
        return [pscustomobject]@{
            exists = $loaded.exists
            valid = $false
            reason = $loaded.reason
            metadata = $loaded.metadata
            process = $null
        }
    }
    $metadata = $loaded.metadata
    $metadataPid = 0
    $metadataPort = 0
    if (-not [int]::TryParse([string]$metadata.pid, [ref]$metadataPid) -or $metadataPid -le 0) {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "invalid_metadata_pid"; metadata = $metadata; process = $null }
    }
    if (-not [int]::TryParse([string]$metadata.port, [ref]$metadataPort) -or $metadataPort -ne $Port) {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "metadata_port_mismatch"; metadata = $metadata; process = $null }
    }
    $managedServerPath = [string]$metadata.server_path
    $repositoryRelocation = -not [string]::Equals(
        $managedServerPath,
        $ServerPath,
        [StringComparison]::OrdinalIgnoreCase
    )
    if ($repositoryRelocation -and
        (-not $AllowRepositoryRelocation -or
         -not (Test-RepositoryPythonEntry $managedServerPath))) {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "metadata_server_path_mismatch"; metadata = $metadata; process = $null }
    }
    $record = Get-ProcessRecord $metadataPid
    if (-not $record) {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "metadata_process_missing"; metadata = $metadata; process = $null }
    }
    $expectedTicks = ConvertTo-UtcTicks $metadata.creation_time
    if ($null -eq $expectedTicks -or $expectedTicks -ne $record.creation_time.Ticks) {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "metadata_creation_time_mismatch"; metadata = $metadata; process = $record.process }
    }
    if (-not $record.command_line) {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "metadata_command_line_unavailable"; metadata = $metadata; process = $record.process }
    }
    $canonicalPython = Resolve-PythonPath
    if (-not $record.executable_path -or -not [string]::Equals(
        [IO.Path]::GetFullPath([string]$record.executable_path),
        $canonicalPython,
        [StringComparison]::OrdinalIgnoreCase
    )) {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "metadata_executable_path_mismatch"; metadata = $metadata; process = $record.process }
    }
    $command = $record.command_line.Replace("\", "/").ToLowerInvariant()
    $server = $managedServerPath.Replace("\", "/").ToLowerInvariant()
    if (-not $command.Contains($server) -or $command -notmatch '(^|\s)--http(\s|$)') {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "metadata_command_line_mismatch"; metadata = $metadata; process = $record.process }
    }
    if ($repositoryRelocation) {
        $python = (Resolve-PythonPath).Replace("\", "/").ToLowerInvariant()
        if (-not $command.Contains($python)) {
            return [pscustomobject]@{ exists = $true; valid = $false; reason = "metadata_python_path_mismatch"; metadata = $metadata; process = $record.process }
        }
    }
    if ($RequireListener) {
        $listenerPid = Get-ListenerPid
        if ($null -eq $listenerPid) {
            return [pscustomobject]@{ exists = $true; valid = $false; reason = "metadata_process_not_listening"; metadata = $metadata; process = $record.process }
        }
        if ($listenerPid -ne $metadataPid) {
            return [pscustomobject]@{ exists = $true; valid = $false; reason = "metadata_listener_pid_mismatch"; metadata = $metadata; process = $record.process }
        }
    }
    return [pscustomobject]@{
        exists = $true
        valid = $true
        reason = if ($repositoryRelocation) { "metadata_repository_relocation_match" } else { "metadata_identity_match" }
        metadata = $metadata
        process = $record.process
        repository_relocation = $repositoryRelocation
        managed_server_path = $managedServerPath
    }
}

function Get-LegacyModuleIdentity {
    $listenerPid = Get-ListenerPid
    if ($null -eq $listenerPid) {
        return [pscustomobject]@{ exists = $false; valid = $false; reason = "legacy_listener_missing"; process = $null }
    }
    $record = Get-ProcessRecord $listenerPid
    if (-not $record -or -not $record.command_line -or -not $record.executable_path) {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "legacy_process_identity_unavailable"; process = $null }
    }
    $canonicalPython = (Resolve-PythonPath).Replace("\", "/")
    $actualPython = ([IO.Path]::GetFullPath([string]$record.executable_path)).Replace("\", "/")
    if (-not [string]::Equals($actualPython, $canonicalPython, [StringComparison]::OrdinalIgnoreCase)) {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "legacy_python_path_mismatch"; process = $record.process }
    }
    $command = $record.command_line.Replace("\", "/")
    if ($command -notmatch '(?i)(^|\s)-s(\s|$)' -or
        $command -notmatch '(?i)(^|\s)-m\s+[''\"]?cgi_pipeline\.server\.server[''\"]?(\s|$)' -or
        $command -notmatch '(?i)(^|\s)--http(\s|$)') {
        return [pscustomobject]@{ exists = $true; valid = $false; reason = "legacy_module_command_mismatch"; process = $record.process }
    }
    return [pscustomobject]@{
        exists = $true
        valid = $true
        reason = "legacy_module_identity_match"
        process = $record.process
        repository_relocation = $false
        managed_server_path = "module:cgi_pipeline.server.server"
        legacy_module_entry = $true
    }
}

function Write-PidMetadata {
    param([System.Diagnostics.Process]$Process)
    $metadata = [ordered]@{
        pid = $Process.Id
        creation_time = $Process.StartTime.ToUniversalTime().ToString("o", [Globalization.CultureInfo]::InvariantCulture)
        port = $Port
        server_path = $ServerPath
    }
    $json = $metadata | ConvertTo-Json -Compress
    $temporaryPath = "$PidFile.$([guid]::NewGuid().ToString('N')).tmp"
    $utf8WithoutBom = [Text.UTF8Encoding]::new($false)
    try {
        [IO.File]::WriteAllText($temporaryPath, $json, $utf8WithoutBom)
        if ([IO.File]::Exists($PidFile)) {
            try {
                [IO.File]::Replace($temporaryPath, $PidFile, $null)
            }
            catch {
                Move-Item -LiteralPath $temporaryPath -Destination $PidFile -Force
            }
        }
        else {
            [IO.File]::Move($temporaryPath, $PidFile)
        }
    }
    finally {
        Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue
    }
}

function Remove-PidMetadata {
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
}

function Test-PidMetadataOwnerAbsent {
    # A failed identity check is not evidence of process death: it can mean a
    # different release, a reused PID, or an inaccessible process. Only an
    # explicit process-not-found result permits stale metadata cleanup.
    $record = Read-PidMetadata
    if (-not $record.valid_json) { return $false }
    $recordedPid = 0
    $recordedPort = 0
    if (-not [int]::TryParse([string]$record.metadata.pid, [ref]$recordedPid) -or
        $recordedPid -le 0 -or
        -not [int]::TryParse([string]$record.metadata.port, [ref]$recordedPort) -or
        $recordedPort -ne $Port) {
        return $false
    }
    try {
        $null = Get-Process -Id $recordedPid -ErrorAction Stop
        return $false
    }
    catch {
        return $_.CategoryInfo.Category -eq [Management.Automation.ErrorCategory]::ObjectNotFound
    }
}

function Invoke-WithPortLock {
    param([scriptblock]$ScriptBlock)
    $mutex = [Threading.Mutex]::new($false, $MutexName)
    $acquired = $false
    try {
        try {
            $acquired = $mutex.WaitOne([TimeSpan]::FromSeconds($StartupTimeoutSeconds + 10))
        }
        catch [Threading.AbandonedMutexException] {
            $acquired = $true
        }
        if (-not $acquired) {
            throw "Timed out waiting for the CGI Pipeline HTTP manager lock for port $Port"
        }
        return (& $ScriptBlock)
    }
    finally {
        if ($acquired) {
            [void]$mutex.ReleaseMutex()
        }
        $mutex.Dispose()
    }
}

function Get-ServiceState {
    $listenerPid = Get-ListenerPid
    $identity = Get-ManagedIdentity -RequireListener
    $running = $null -ne $listenerPid
    $serverMatch = $running -and (Test-ServerProcess $listenerPid)
    return [pscustomobject]@{
        status = if ($running) { "RUNNING" } else { "STOPPED" }
        managed = $running -and $identity.valid
        server_match = $serverMatch
        metadata_reason = $identity.reason
        pid = $listenerPid
        host = $ListenAddress
        port = $Port
        endpoint = $Endpoint
        pid_file = $PidFile
        stdout_log = $StdoutLog
        stderr_log = $StderrLog
    }
}

function Resolve-PythonPath {
    function Test-SupportedPython {
        param([string]$Candidate)
        try {
            $version = (& $Candidate -s -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null).Trim()
            return $version -in @("3.12", "3.11")
        }
        catch {
            return $false
        }
    }

    $canonical = $RegisteredPython
    if (-not (Test-Path -LiteralPath $canonical -PathType Leaf)) {
        throw "Canonical CGI Python not found: $canonical. See DEPLOYMENT.md for the Brain Python runtime."
    }
    $canonical = (Resolve-Path -LiteralPath $canonical).Path
    if ($PythonPath) {
        $requested = (Resolve-Path -LiteralPath $PythonPath -ErrorAction Stop).Path
        if ($requested -ne $canonical) {
            throw "CGI Pipeline uses one canonical Python only: $canonical"
        }
    }
    if (-not (Test-SupportedPython $canonical)) {
        throw "CGI requires Brain Python 3.12 or the Python 3.11 rollback interpreter: $canonical"
    }
    return $canonical
}

function Invoke-CooperativeShutdown {
    $cleanupProcess = [Diagnostics.Process]::new()
    try {
        $python = Resolve-PythonPath
        $cleanupCode = "from cgi_pipeline.core.service_manager import share_worker_runtime; share_worker_runtime()"
        $startInfo = [Diagnostics.ProcessStartInfo]::new()
        $startInfo.FileName = $python
        $startInfo.Arguments = "-s -c `"$cleanupCode`""
        $startInfo.WorkingDirectory = $ProjectRoot
        $startInfo.UseShellExecute = $false
        $startInfo.CreateNoWindow = $true
        $startInfo.RedirectStandardOutput = $true
        $startInfo.RedirectStandardError = $true
        $cleanupProcess.StartInfo = $startInfo
        if (-not $cleanupProcess.Start()) {
            return [pscustomobject]@{
                status = "FAILED"
                detail = "Could not start scoped Worker shutdown helper"
            }
        }
        $stdoutTask = $cleanupProcess.StandardOutput.ReadToEndAsync()
        $stderrTask = $cleanupProcess.StandardError.ReadToEndAsync()
        if (-not $cleanupProcess.WaitForExit(20000)) {
            $cleanupProcess.Kill()
            $cleanupProcess.WaitForExit()
            [void]$stdoutTask.GetAwaiter().GetResult()
            [void]$stderrTask.GetAwaiter().GetResult()
            return [pscustomobject]@{
                status = "TIMEOUT"
                detail = "Scoped Worker shutdown did not finish within 20 seconds"
            }
        }
        [void]$stdoutTask.GetAwaiter().GetResult()
        $cleanupError = $stderrTask.GetAwaiter().GetResult().Trim()
        if ($cleanupProcess.ExitCode -ne 0) {
            return [pscustomobject]@{
                status = "FAILED"
                detail = if ($cleanupError) { $cleanupError } else { "Scoped Worker shutdown exited with code $($cleanupProcess.ExitCode)" }
            }
        }
        return [pscustomobject]@{
            status = "COMPLETED"
            detail = "Shared Worker preserved before HTTP frontend termination"
        }
    }
    catch {
        return [pscustomobject]@{
            status = "FAILED"
            detail = $_.Exception.Message
        }
    }
    finally {
        $cleanupProcess.Dispose()
    }
}

function Stop-ManagedService {
    param(
        [switch]$AllowRepositoryRelocation,
        [switch]$AllowLegacyModuleEntry
    )
    $identity = Get-ManagedIdentity -RequireListener -AllowRepositoryRelocation:$AllowRepositoryRelocation
    if (-not $identity.valid -and $AllowLegacyModuleEntry -and $InitialProtocolCutoverReceipt) {
        $legacyIdentity = Get-LegacyModuleIdentity
        if ($legacyIdentity.valid) {
            $identity = $legacyIdentity
        }
    }
    if (-not $identity.valid) {
        $listenerPid = Get-ListenerPid
        if ($null -ne $listenerPid) {
            throw "Refusing to stop unmanaged listener PID $listenerPid on $Endpoint ($($identity.reason))"
        }
        if ($identity.exists) {
            if (-not (Test-PidMetadataOwnerAbsent)) {
                throw "Refusing to clear CGI Pipeline HTTP metadata on $Endpoint ($($identity.reason)); owner is alive or cannot be confirmed absent. No process was stopped."
            }
            Remove-PidMetadata
        }
        return [pscustomobject]@{
            status = "STOPPED"
            managed = $false
            pid = $null
            endpoint = $Endpoint
            message = if ($identity.exists) { "Stale CGI Pipeline HTTP metadata removed; no process was stopped." } else { "No managed CGI Pipeline HTTP service is running." }
        }
    }

    # Validate the same process handle immediately before requesting the
    # authenticated service-side drain and atomic idle shutdown commit.
    $confirmed = Get-ManagedIdentity -RequireListener -AllowRepositoryRelocation:$AllowRepositoryRelocation
    if (-not $confirmed.valid -and $AllowLegacyModuleEntry -and $InitialProtocolCutoverReceipt) {
        $legacyIdentity = Get-LegacyModuleIdentity
        if ($legacyIdentity.valid) {
            $confirmed = $legacyIdentity
        }
    }
    if (-not $confirmed.valid) {
        throw "Managed process identity changed before stop ($($confirmed.reason)); no process was stopped."
    }
    $managedProcess = $confirmed.process
    $managedProcessId = $managedProcess.Id
    $cleanupResult = if ($InitialProtocolCutoverReceipt) {
        Stop-HttpServiceForInitialProtocolCutover $confirmed
    }
    else { Stop-HttpServiceCooperatively $confirmed }
    Remove-PidMetadata
    $listenerPid = Get-ListenerPid
    if ($null -ne $listenerPid) {
        throw "A listener PID $listenerPid is still present on $Endpoint after stopping managed PID $managedProcessId"
    }
    return [pscustomobject]@{
        status = "STOPPED"
        managed = $true
        pid = $managedProcessId
        endpoint = $Endpoint
        shutdown_cleanup = $cleanupResult.status
        shutdown_detail = $cleanupResult.detail
        replaced_repository_entry = [bool]$confirmed.repository_relocation
        replaced_legacy_module_entry = [bool]$confirmed.legacy_module_entry
        previous_server_path = if ($confirmed.repository_relocation) { [string]$confirmed.managed_server_path } else { $null }
        message = "Managed CGI Pipeline HTTP service stopped."
    }
}

function Start-ManagedService {
    $state = Get-ServiceState
    if ($state.status -eq "RUNNING") {
        if (-not $state.server_match) {
            throw "Port $Port is occupied by unrelated PID $($state.pid)"
        }
        $state.status = "ALREADY_RUNNING"
        return $state
    }

    $oldIdentity = Get-ManagedIdentity
    if ($oldIdentity.exists) {
        if ($oldIdentity.valid) {
            throw "Managed CGI Pipeline HTTP PID $($oldIdentity.metadata.pid) exists but is not listening on $Endpoint; refusing a duplicate start."
        }
        if (-not (Test-PidMetadataOwnerAbsent)) {
            throw "Refusing to clear CGI Pipeline HTTP metadata on $Endpoint ($($oldIdentity.reason)); owner is alive or cannot be confirmed absent. No duplicate service was started."
        }
        Remove-PidMetadata
    }

    New-Item -ItemType Directory -Force -Path $RuntimeDir, $LogDir | Out-Null
    $python = Resolve-PythonPath
    $oldHost = [Environment]::GetEnvironmentVariable("MCP_HOST", "Process")
    $oldPort = [Environment]::GetEnvironmentVariable("MCP_PORT", "Process")
    try {
        $env:MCP_HOST = $ListenAddress
        $env:MCP_PORT = [string]$Port
        # Start-Process inherits a kill-on-close client Job. Reuse the runtime's
        # detached/WMI boundary so closing/restarting Codex cannot kill HTTP.
        $launchJson = & $python -B -s (Join-Path $PSScriptRoot "launch_detached_http.py") `
            --server $ServerPath --stdout $StdoutLog --stderr $StderrLog
        if ($LASTEXITCODE -ne 0) { throw "Detached HTTP launch failed; no fallback process was started." }
        $launched = $launchJson | ConvertFrom-Json
        $process = Get-Process -Id ([int]$launched.pid) -ErrorAction Stop
    }
    finally {
        [Environment]::SetEnvironmentVariable("MCP_HOST", $oldHost, "Process")
        [Environment]::SetEnvironmentVariable("MCP_PORT", $oldPort, "Process")
    }

    Write-PidMetadata $process
    $deadline = [DateTime]::UtcNow.AddSeconds($StartupTimeoutSeconds)
    while ([DateTime]::UtcNow -lt $deadline) {
        $process.Refresh()
        if ($process.HasExited) {
            Remove-PidMetadata
            throw "CGI Pipeline HTTP service exited with code $($process.ExitCode). See $StderrLog"
        }
        $listenerPid = Get-ListenerPid
        if ($null -ne $listenerPid) {
            if ($listenerPid -ne $process.Id) {
                if (-not $process.HasExited) {
                    Stop-Process -InputObject $process -Force -ErrorAction SilentlyContinue
                }
                Remove-PidMetadata
                throw "Port $Port was claimed by PID $listenerPid while starting PID $($process.Id)"
            }
            return (Get-ServiceState)
        }
        Start-Sleep -Milliseconds 100
    }

    if (-not $process.HasExited) {
        Stop-Process -InputObject $process -Force -ErrorAction SilentlyContinue
    }
    Remove-PidMetadata
    throw "CGI Pipeline HTTP service did not listen on $Endpoint within ${StartupTimeoutSeconds}s. See $StderrLog"
}

try {
    if ($InitialProtocolCutoverReceipt -and $Action -ne "restart") {
        throw "InitialProtocolCutoverReceipt is allowed only with restart."
    }
    $result = switch ($Action) {
        "status" { Get-ServiceState }
        "start" { Invoke-WithPortLock { Start-ManagedService } }
        "stop" { Invoke-WithPortLock { Stop-ManagedService } }
        "restart" {
            Invoke-WithPortLock {
                $stopped = Stop-ManagedService -AllowRepositoryRelocation -AllowLegacyModuleEntry
                $started = Start-ManagedService
                $started | Add-Member -NotePropertyName replaced_repository_entry -NotePropertyValue ([bool]$stopped.replaced_repository_entry)
                $started | Add-Member -NotePropertyName replaced_legacy_module_entry -NotePropertyValue ([bool]$stopped.replaced_legacy_module_entry)
                $started | Add-Member -NotePropertyName previous_server_path -NotePropertyValue $stopped.previous_server_path
                $started
            }
        }
    }
    Write-ServiceResult $result
}
catch {
    Write-ServiceResult ([pscustomobject]@{
        status = "ERROR"
        managed = $false
        endpoint = $Endpoint
        error = $_.Exception.Message
        pid_file = $PidFile
        stdout_log = $StdoutLog
        stderr_log = $StderrLog
    })
    exit 1
}
