param([switch]$AllowGeneration, [switch]$ReadOnly, [int]$Port = 8021)
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$python = Join-Path $root 'runtime\ocv_mcp\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Run tools/setup_ocv_mcp.ps1 first.' }
$token = Join-Path $root 'runtime\ocv_mcp\http-token.txt'
if (-not (Test-Path -LiteralPath $token)) {
    $bytes = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    [IO.File]::WriteAllText($token, [Convert]::ToBase64String($bytes))
}
$serverArgs = @((Join-Path $root 'plugins\codex_bridge\mcp_server.py'), '--transport', 'http', '--http-port', "$Port", '--http-token-file', $token,
    '--state-dir', (Join-Path $root 'runtime\ocv_mcp\http-state'))
if ($AllowGeneration) { $serverArgs += '--allow-generation' }
if ($ReadOnly) { $serverArgs += '--read-only' }
Write-Output "MCP URL: http://127.0.0.1:$Port/mcp"
Write-Output "Private token file: $token (do not share publicly)"
Write-Output 'Keep this process running. Ctrl+C stops only this MCP endpoint.'
& $python @serverArgs
