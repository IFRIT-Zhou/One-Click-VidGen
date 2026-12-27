param(
    [switch]$AllowGeneration,
    [switch]$AllowDelete,
    [switch]$ReadOnly,
    [string[]]$UploadRoots = @(),
    [string[]]$UploadFiles = @(),
    [string]$CookieFile = '',
    [switch]$SkipInstall,
    [switch]$NoRegister
)
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$bootstrap = Join-Path $root 'runtime\python\python.exe'
$environment = Join-Path $root 'runtime\ocv_mcp'
$python = Join-Path $environment 'Scripts\python.exe'
$server = Join-Path $root 'plugins\codex_bridge\mcp_server.py'
if (-not (Test-Path -LiteralPath $bootstrap)) { throw '找不到 OCV 便携 Python。此脚本用于 Windows 整合包，单独下载的源码不含便携环境。请确认已解压整合包并在其中运行，或参考 README.md 的源码部署说明。' }
if (-not (Test-Path -LiteralPath $python)) {
    & $bootstrap -m venv $environment
    if ($LASTEXITCODE -ne 0) { throw 'MCP 独立环境创建失败。' }
}
if (-not $SkipInstall) {
    & $python -m pip install -r (Join-Path $root 'plugins\codex_bridge\mcp-requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'MCP 依赖安装失败；OCV 原环境未修改。' }
}
$serverArgs = @($server, '--use-app-settings')  # also honour permissions saved on OCV's AI 助手 page
if ($AllowGeneration) { $serverArgs += '--allow-generation' }
if ($AllowDelete) { $serverArgs += '--allow-delete' }
if ($ReadOnly) { $serverArgs += '--read-only' }
foreach ($uploadRoot in $UploadRoots) {
    $resolved = (Resolve-Path -LiteralPath $uploadRoot).Path
    if (-not (Test-Path -LiteralPath $resolved -PathType Container)) { throw '上传授权根必须是目录。' }
    $serverArgs += @('--allow-upload-root', $resolved)
}
if ($CookieFile) {
    $serverArgs += @('--cookie-file', (Resolve-Path -LiteralPath $CookieFile).Path)
}
foreach ($uploadFile in $UploadFiles) {
    $resolved = (Resolve-Path -LiteralPath $uploadFile).Path
    if (-not (Test-Path -LiteralPath $resolved -PathType Leaf)) { throw '上传文件授权必须指向文件。' }
    $serverArgs += @('--allow-upload-file', $resolved)
}
$config = @{ mcpServers = @{ ocv = @{ command = $python; args = $serverArgs } } }
$destination = Join-Path $environment 'client-config.json'
$config | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $destination -Encoding UTF8
Write-Output "MCP 独立环境就绪。客户端配置：$destination"
if (-not $NoRegister) {
    # Register with installed AI tools (WorkBuddy / Claude Code / Codex / Cursor / Claude Desktop): only adds an "ocv"
    # entry, keeps an existing one, backs up edited files. Use -NoRegister to skip.
    # Same final arguments as client-config.json, so -ReadOnly etc. are kept in every registration.
    & $python @serverArgs --register
    if ($LASTEXITCODE -ne 0) { Write-Output '部分 AI 工具登记失败，见上方说明；可稍后运行 mcp_server.py --register 重试。' }
}
Write-Output '没有启动 OCV、没有修改任何制作项目，也没有提交模型任务。'
Write-Output '启动 OCV 后，mcp_server.py --check 只验证连接组件能否访问 OCV。请在目标 AI 里新开任务，发送「AI 助手」页的检查指令确认实际连接。'
Write-Output '连接后可发送「请带我做 OCV 首次设置」，按需选择个人 API 或号池、整片监督和素材目录。可以跳过；密钥只在本机 OCV 填写，别发给 AI。'
