[CmdletBinding()]
param(
    [switch]$Configure,
    [switch]$RecoverInterrupted,
    [switch]$Gui
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$settingsDirectory = Join-Path $root '.runtime'
$settingsPath = Join-Path $settingsDirectory 'agent-settings.xml'
$deviceConfig = Join-Path $root 'configs/device.yaml'

function Get-CloudConnection([string]$Server) {
    if ($Server -match '^[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*$') {
        return @{ Url = 'ws://127.0.0.1:18780'; SshTarget = $Server }
    }
    $bare = $Server -notmatch '://'
    if ($bare) {
        $Server = $Server.TrimEnd('/')
        $ip = $null
        if (!$Server.StartsWith('[') -and [ipaddress]::TryParse($Server, [ref]$ip) -and
            $ip.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetworkV6) {
            $Server = "[$ip]"
        }
        if ($Server -notmatch ':\d+$') { $Server += ':8780' }
        $Server = "wss://$Server"
    }
    $url = $null
    if ([uri]::TryCreate($Server, [UriKind]::Absolute, [ref]$url) -and
        $url.Scheme -in @('ws', 'wss', 'http', 'https') -and $url.Host -and !$url.UserInfo -and
        $url.Port -ne 0 -and
        $url.AbsolutePath -eq '/' -and !$url.Query -and !$url.Fragment) {
        $origin = $url.GetLeftPart([UriPartial]::Authority) -replace '^https:', 'wss:' -replace '^http:', 'ws:'
        if ($bare -and ($url.Host.TrimEnd('.') -eq 'localhost' -or
            ($url.HostNameType -in @('IPv4', 'IPv6') -and $url.IsLoopback))) {
            $origin = "ws://$($url.Host):$($url.Port)"
        }
        return @{ Url = $origin; SshTarget = $null }
    }
    throw 'Enter a cloud IP or WebSocket address, for example wss://server-ip:8780.'
}

function New-AgentSettings {
    Write-Host 'For a private CA, set ECHO_EVAL_CA_FILE to a verified PEM root certificate before starting.'
    $server = (Read-Host 'Cloud IP or WebSocket address (for example wss://server-ip:8780)').Trim()
    $connection = Get-CloudConnection $server
    $serverPort = 8780
    if ($connection.SshTarget) {
        $portInput = (Read-Host 'Cloud Web port [8780]').Trim()
        if ($portInput -and (![int]::TryParse($portInput, [ref]$serverPort) -or $serverPort -lt 1 -or $serverPort -gt 65535)) {
            throw 'Cloud Web port must be an integer from 1 to 65535.'
        }
    }
    $agentId = (Read-Host 'Agent ID from the cloud console [s50-site]').Trim()
    if (!$agentId) { $agentId = 's50-site' }
    if ($agentId -cnotmatch '^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$') {
        throw 'Enter a valid Agent ID from the cloud console.'
    }
    $token = Read-Host 'Paste the Agent token from the cloud console' -AsSecureString
    if ($token.Length -lt 32) { throw 'An Agent token must have at least 32 characters.' }
    $settings = [pscustomobject]@{
        Server = $server
        ServerPort = $serverPort
        Credential = [pscredential]::new($agentId, $token)
    }
    New-Item -ItemType Directory -Path $settingsDirectory -Force | Out-Null
    $settings | Export-Clixml -LiteralPath $settingsPath
    return $settings
}

function Test-TunnelPort([int]$Port) {
    $socket = [System.Net.Sockets.TcpClient]::new()
    try {
        $socket.Connect([System.Net.IPAddress]::Loopback, $Port)
        return $true
    } catch [System.Net.Sockets.SocketException] {
        return $false
    } finally {
        $socket.Dispose()
    }
}

function Initialize-AgentPython {
    $python = Join-Path $root '.venv/Scripts/python.exe'
    if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
        $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
        if ($launcher) {
            & $launcher.Source -3 -m venv .venv | Out-Host
        } else {
            & python.exe -m venv .venv | Out-Host
        }
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment. Install Python 3.9 or newer.' }
    }
    & $python -c "import importlib.util, importlib.metadata, sys; packages = ('echo_eval', 'edge_tts', 'yaml', 'openpyxl', 'websockets'); available = all(importlib.util.find_spec(name) for name in packages); version = importlib.metadata.version('websockets') if available else ''; sys.exit(not version.startswith('15.') or version in ('15.0', '15.0.0'))"
    if ($LASTEXITCODE -ne 0) {
        $wheelTag = & $python -c "import sys, sysconfig; print('cp%d%d-%s' % (*sys.version_info[:2], sysconfig.get_platform().replace('-', '_')))"
        $wheelDir = Join-Path $settingsDirectory "wheels-$wheelTag"
        if (Test-Path -LiteralPath $wheelDir -PathType Container) {
            Write-Host "Installing Agent dependencies offline from $wheelDir ..."
            $localInstall = @('-m', 'pip', '--disable-pip-version-check', 'install', '--no-index', '--find-links', $wheelDir)
            & $python @localInstall --upgrade 'setuptools>=64' wheel | Out-Host
            if ($LASTEXITCODE -ne 0) { throw 'Could not install offline build dependencies.' }
            & $python @localInstall --no-build-isolation -e '.[yaml]' openpyxl | Out-Host
        } else {
            Write-Host 'Installing Agent dependencies...'
            & $python -m pip install -e '.[yaml]' openpyxl | Out-Host
        }
        if ($LASTEXITCODE -ne 0) { throw 'Could not install the Agent dependencies.' }
    }
    return $python
}

$tunnel = $null
$exitCode = 1
Push-Location -LiteralPath $root
try {
    if ($Gui) {
        $python = Initialize-AgentPython
        $pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
        $entry = Join-Path $root 'scripts/agent_desktop_entry.py'
        & $python -c "import tkinter"
        if ($LASTEXITCODE -ne 0) { throw 'The installed Python must include Tcl/Tk to open the Agent window.' }
        Start-Process -FilePath $pythonw -ArgumentList ('"' + $entry + '"') -WorkingDirectory $root -WindowStyle Normal
        exit 0
    }

    if (!(Test-Path -LiteralPath $deviceConfig -PathType Leaf)) {
        Copy-Item -LiteralPath "$deviceConfig.example" -Destination $deviceConfig
        throw "Created $deviceConfig. Set the S50 address and tool paths, then launch again."
    }

    if ($Configure -or !(Test-Path -LiteralPath $settingsPath -PathType Leaf)) {
        $settings = New-AgentSettings
    } else {
        $settings = Import-Clixml -LiteralPath $settingsPath
    }
    $connection = Get-CloudConnection $settings.Server
    $credential = $settings.Credential
    if ($credential -isnot [pscredential] -or $credential.Password.Length -lt 32) {
        throw 'Saved Agent credentials could not be read. Run start-agent.cmd -Configure.'
    }

    $python = Initialize-AgentPython

    if ($connection.SshTarget) {
        $ssh = Get-Command ssh.exe -CommandType Application -ErrorAction SilentlyContinue
        if (!$ssh) { throw 'Install the Windows OpenSSH Client to use an SSH tunnel.' }
        $localPort = ([uri]$connection.Url).Port
        if (Test-TunnelPort $localPort) { throw "Local port $localPort is in use. Stop the previous Agent or tunnel before starting." }
        $serverPort = [int]$settings.ServerPort
        Write-Host "Opening an SSH tunnel to $($connection.SshTarget) for cloud Web port $serverPort."
        Write-Host 'Verify the SSH host fingerprint on first connection. SSH may ask for its login password or key passphrase.'
        $sshStart = [System.Diagnostics.ProcessStartInfo]::new()
        $sshStart.FileName = $ssh.Source
        $sshStart.Arguments = "-N -T -o ExitOnForwardFailure=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -L 127.0.0.1:${localPort}:127.0.0.1:$serverPort $($connection.SshTarget)"
        $sshStart.UseShellExecute = $false
        $sshStart.EnvironmentVariables.Remove('ECHO_EVAL_AGENT_TOKEN')
        $tunnel = [System.Diagnostics.Process]::Start($sshStart)
        $deadline = [DateTime]::UtcNow.AddSeconds(120)
        while (!(Test-TunnelPort $localPort)) {
            if ($tunnel.HasExited) { throw 'SSH tunnel exited. Check the cloud SSH user, host and network.' }
            if ([DateTime]::UtcNow -ge $deadline) { throw 'Timed out waiting for the SSH tunnel.' }
            Start-Sleep -Milliseconds 250
        }
        if ($tunnel.HasExited) { throw 'SSH tunnel exited before the Agent could start.' }
        $env:NO_PROXY = (@($env:NO_PROXY, '127.0.0.1') | Where-Object { $_ }) -join ','
    }

    $env:ECHO_EVAL_AGENT_ID = $credential.UserName
    $env:ECHO_EVAL_AGENT_TOKEN = $credential.GetNetworkCredential().Password
    $agentArgs = @('-m', 'echo_eval.cloud_agent', '--cloud', $connection.Url, '--config', $deviceConfig)
    if ($RecoverInterrupted) { $agentArgs += '--recover-interrupted' }
    Write-Host "Starting Echo Eval Agent $($credential.UserName) at $($connection.Url). Press Ctrl+C to stop."
    & $python @agentArgs
    $exitCode = $LASTEXITCODE
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
} finally {
    Remove-Item Env:ECHO_EVAL_AGENT_TOKEN -ErrorAction SilentlyContinue
    if ($tunnel) {
        try {
            if (!$tunnel.HasExited) {
                $tunnel.Kill()
                $null = $tunnel.WaitForExit(5000)
            }
        } finally {
            $tunnel.Dispose()
        }
    }
    Pop-Location
}
exit $exitCode
