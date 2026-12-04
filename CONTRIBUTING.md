# 一起改进 Meeting Scribe

欢迎提 Issue 和 PR。用 AI 助手写代码也完全可以，把这份说明和 README 一起给它看。

## 在本机跑起来

需要 [uv](https://docs.astral.sh/uv/)（会自动装好 Python 3.12 和所有依赖）。

```bash
git clone https://github.com/<你的账号>/meeting-scribe.git && cd meeting-scribe
uv sync --group dev
uv run --group dev pytest -q          # 单测，几秒跑完，不需要模型和密钥
uv run scribe web --port 8799         # 开一个开发用管理页，别占正在用的 8767
```

想用一套干净的数据试（不碰自己真实的会议和配置）：`HOME=/tmp/scribe-try uv run scribe web --port 8799`。

## 提 PR

1. fork 本仓库，从 `main` 拉分支改。
2. 改了逻辑就补一个测试（`tests/test_core.py`），`pytest` 全过再提。
3. 提 PR 后云端会自动跑 Windows 单测和 Mac/Windows 从零安装测试，绿了再等合并。
4. 一个 PR 做一件事，说明里写清「改了什么、为什么、怎么验证的」。

## 🔴 隐私：仓库里不放真实会议的任何东西

这是公开仓库。代码、注释、测试、截图、提交说明里**只用虚构的人名、公司名、会议名**（张三、Alice、甲公司、ABC-FD 这类）。

- 不贴真实的逐字稿、纪要、录音、声纹、人员名单、截图。
- 写注释记录「某次会上发现的问题」时，把人和会都换成虚构的。
- 不提交任何密钥（`sk-`、`ck_` 开头的都不行），配置和密钥只存本机（`~/.config/meeting-scribe`、系统钥匙串 / 凭据管理器）。

想自查的话，可以拿自己的参会人名单在 diff 里搜一遍再推。

## 代码结构速览

| 文件 | 做什么 |
|---|---|
| `scribe/pipeline.py` | 会后处理主流程：转写 → 认人 → AI 校对和纪要 → 写 Markdown |
| `scribe/local_asr.py` | 本机转写（sherpa-onnx：VAD 切句、识别、声纹聚类分说话人）和模型下载 |
| `scribe/web.py` + `scribe/static/index.html` | 管理页（FastAPI + 单页 HTML） |
| `scribe/mcp_server.py` | 会议 MCP（列会、搜索、读全文），挂在管理页的 `/mcp` |
| `scribe/record.py` / `scribe/wrec.py` | 手动录音（Mac 用 ffmpeg，Windows 用 soundcard 录麦克风 + 系统声音） |
| `scribe/store.py` | 人员名单、组织、词库、声纹库（都是本机文件） |
| `scribe/config.py` | 配置和密钥 |
