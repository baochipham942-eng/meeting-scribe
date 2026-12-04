#!/bin/sh
# Meeting Scribe 一行安装（macOS）：
#   curl -LsSf https://raw.githubusercontent.com/baochipham942-eng/meeting-scribe/main/install.sh | sh
# 装好 uv（自带 Python，不用管理员权限）→ 装 scribe → 开机自启管理页和录完自动处理 → 打开「开始使用」页。
# 模型下载、填 AI 密钥、接入 WorkBuddy 都在网页里点。重复运行就是升级。
# 拿到的是源码文件夹：在文件夹里执行 sh install.sh。换来源：SCRIBE_SRC=<zip 地址或本地目录> sh install.sh
set -eu

HERE=$(cd "$(dirname "$0")" 2>/dev/null && pwd || true)
# 在源码文件夹里运行就装这份（拿到的是文件夹而不是链接时）；curl | sh 时从 GitHub 下
if [ -z "${SCRIBE_SRC:-}" ] && [ -f "$HERE/pyproject.toml" ]; then SCRIBE_SRC="$HERE"; fi
SRC="${SCRIBE_SRC:-https://github.com/baochipham942-eng/meeting-scribe/archive/refs/heads/main.zip}"
PORT=8767

say() { printf '\n\033[1m%s\033[0m\n' "$1"; }

if ! command -v uv >/dev/null 2>&1; then
  say "① 安装 uv（Python 环境管理，装在你自己的用户目录）"
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"

say "② 安装 Meeting Scribe"
uv tool install --force --python 3.12 "$SRC"

if [ "${SCRIBE_NO_AGENT:-}" = "1" ]; then
  say "跳过开机自启（SCRIBE_NO_AGENT=1）"
else
  say "③ 设置开机自启：管理页常驻、录完自动转写"
  scribe install-agent --apply
  scribe install-agent --web --apply
fi

say "④ 打开「开始使用」页"
[ "${SCRIBE_NO_AGENT:-}" = "1" ] && { echo "先手动运行 scribe web"; exit 0; }
i=0
until curl -fs "http://127.0.0.1:$PORT/api/version" >/dev/null 2>&1; do
  i=$((i + 1)); [ "$i" -gt 30 ] && break; sleep 1
done
command -v open >/dev/null 2>&1 && open "http://127.0.0.1:$PORT/#setup" || true

cat <<EOF

✓ 装好了。浏览器里按「开始使用」页做完：下载模型 → 填 AI 密钥 → 接入 WorkBuddy。
  管理页：http://127.0.0.1:$PORT
  想自动录 Teams / 腾讯会议等线上会（同时录对方声音），装录音 App 后在管理页「设置 → 录音」打开自动录制：
    brew tap pasrom/meeting-transcriber && brew install --cask meeting-transcriber
  不装也能用：管理页里点「开始录音」手动录（只录麦克风）。
EOF
