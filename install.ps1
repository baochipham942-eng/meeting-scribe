# Meeting Scribe 一行安装（Windows，PowerShell 里执行）：
#   irm https://raw.githubusercontent.com/baochipham942-eng/meeting-scribe/main/install.ps1 | iex
# 装好 uv（自带 Python，不用管理员权限）→ 装 scribe → 开机自启管理页 → 打开「开始使用」页。
# 模型下载、填 AI 密钥、接入 WorkBuddy 都在网页里点。重复运行就是升级。
# 拿到的是源码文件夹：在文件夹里执行 powershell -ExecutionPolicy Bypass -File install.ps1
# 换来源：$env:SCRIBE_SRC = "<zip 地址或本地目录>"
$ErrorActionPreference = "Stop"

$src = if ($env:SCRIBE_SRC) { $env:SCRIBE_SRC } elseif ($PSScriptRoot -and (Test-Path (Join-Path $PSScriptRoot "pyproject.toml"))) { $PSScriptRoot } else { "https://github.com/baochipham942-eng/meeting-scribe/archive/refs/heads/main.zip" }
$port = 8767
function Say($t) { Write-Host "`n$t" -ForegroundColor Cyan }

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
  Say "① 安装 uv（Python 环境管理，装在你自己的用户目录）"
  powershell -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"
}
$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"

Say "② 安装 Meeting Scribe"
uv tool install --force --python 3.12 $src
if ($LASTEXITCODE) { throw "安装失败" }

if ($env:SCRIBE_NO_AGENT -ne "1") {
  Say "③ 设置开机自启，并现在就在后台启动管理页"
  scribe install-agent
  $bat = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\meeting-scribe.bat"
  Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
    ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }  # 升级：停掉旧的
  Start-Process -FilePath $bat -WindowStyle Hidden
}

Say "④ 打开「开始使用」页"
for ($i = 0; $i -lt 30; $i++) {
  try { Invoke-WebRequest "http://127.0.0.1:$port/api/version" -UseBasicParsing -TimeoutSec 2 | Out-Null; break } catch { Start-Sleep 1 }
}
if ($env:SCRIBE_NO_BROWSER -ne "1") { Start-Process "http://127.0.0.1:$port/#setup" }

Write-Host @"

✓ 装好了。浏览器里按「开始使用」页做完：下载模型 → 填 AI 密钥 → 接入 WorkBuddy。
  管理页：http://127.0.0.1:$port
  开会时在管理页点「开始录音」，散会点「结束并转写」（同时录你的麦克风和电脑播放的声音）。
"@
