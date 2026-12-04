# Meeting Scribe

会议录音 → 带人名的逐字稿。只要逐字稿，不做摘要。

市面上的会议工具大多只给「发言人1/发言人2」。Meeting Scribe 用三条线索认人：

1. **参会人名单**：Teams 会议的参与者面板
2. **声纹**：本机计算，纠正一次就记住，下次自动认出
3. **语义**：有人点名、介绍、接话，职责对得上人员名单

同一个词每次被转写成不同写法（`G C` / `机C` / `gc`），会按上下文统一成一个标准写法。标准写法还会作为热词提交给转写服务，从源头减少转错。

## 怎么工作

```
MeetingTranscriber（只录音模式）
  会议结束 → recordings/<时间>_app.wav（对方） _mic.wav（我） _meta.json
      ↓ launchd 监视文件夹
scribe pending
  ① 两条音轨分别转写：默认本机转写（Qwen3-ASR + 逐句声纹分说话人，录音不出电脑）；可切阿里云百炼（更快，带热词）
  ② 每个说话人算声纹（sherpa-onnx + CAM++，本机），和声纹库比对
  ③ AI 校对（任何兼容 OpenAI 接口的模型）：参会名单 + 声纹 + 语义认人；同词异写统一
  ④ 写 Markdown 逐字稿（可以直接写进 Obsidian），末尾附判定依据
```

## 安装

一行命令，不用管理员权限，不用自己装 Python 和 ffmpeg（安装器 uv 会带上）。重复运行就是升级。

**macOS 14.2+**（终端里执行）：

```bash
curl -LsSf https://raw.githubusercontent.com/baochipham942-eng/meeting-scribe/main/install.sh | sh
```

**Windows 10/11**（PowerShell 里执行）：

```powershell
irm https://raw.githubusercontent.com/baochipham942-eng/meeting-scribe/main/install.ps1 | iex
```

拿到的是源码文件夹：Mac 在文件夹里执行 `sh install.sh`，Windows 在文件夹里执行 `powershell -ExecutionPolicy Bypass -File install.ps1`。

装完会自动打开管理页的「开始使用」：下载模型（约 870MB）→ 填 AI 密钥（公司 WorkBuddy，或任意兼容 OpenAI 的接口）→ 一键接入 WorkBuddy（MCP）。

**声纹认人默认关闭**：声纹属于生物识别信息，要用的话在「设置」里打开，并先取得被收录人的同意。

Mac 想自动录 Teams / 腾讯会议（同时录到对方声音），再装录音 App，并在「系统设置 → 隐私与安全性 → 辅助功能」里打开它（开 Teams 会时打开「参与者」面板，就能读到参会人名单）：

```bash
brew tap pasrom/meeting-transcriber && brew install --cask meeting-transcriber
defaults write app.meetingtranscriber recordOnly -bool true   # 只录音，转写交给本工具
```

从源码跑：`git clone` 后执行 `uv sync && uv run scribe web`。

### Windows

和 Mac 版的区别：

- **没有自动录会**：开会时在管理页点「开始录音」，散会点「结束并转写」。会同时录麦克风（你）和电脑播放的声音（对方），线上会、线下会都用这一个按钮；对方那条没声音时自动按线下会处理
- **没有**会中读参会人名单、会中实时转写、共享屏幕自动截图、系统通知。认人靠声纹 + 语义 + 人员名单
- 截图从「图片\屏幕截图」文件夹找

## 管理页

| 页面 | 用途 |
|---|---|
| 状态 | 一键自检 key、模型、权限、录音 App、自动处理，没过的项直接给修法 |
| 会议 | 列表和详情；每个说话人可以试听，点选人名「记住」，逐字稿自动重新生成 |
| 人员名单 | AI 认人参考的表，存成 Markdown，在 Obsidian 里改也行。重名写成「Kevin（产品）」「Kevin（售后）」 |
| 声纹库 | 每个人的每段声纹都能试听、单独删除 |
| 设置 | key、模型、你的名字和团队背景、声纹总开关、热词、合并被拆开的说话人 |

## 费用

- 本机转写（默认）：不花钱。一小时的会在 Apple M 系列上约 10 分钟出结果，配置低的 Windows 笔记本会更慢；不支持热词，同词异写交给 AI 校对统一
- 百炼转写（可选）：Paraformer 每小时约 0.29 元，两条音轨各算一次；每月有 10 小时免费额度
- AI 校对：配了公司 WorkBuddy 密钥走公司账号；否则用自己的接口，一小时的会约 1.5 万 token，用 DeepSeek 每场一两毛
- 声纹：本机计算，不花钱

## 隐私

- 录音、逐字稿、声纹都只存在本机。默认本机转写时录音不出电脑；只有 AI 校对会把文字发给你配置的服务（公司 WorkBuddy 或你自己的接口）
- **声纹属于敏感个人信息**（《个人信息保护法》里的生物识别信息）：默认只自动收录你自己。给别人存声纹前，页面会弹出「已获本人同意」确认；声纹库里可以随时删除。不需要声纹可以在设置里整体关掉

## 开发

Windows 兼容性在 GitHub Actions 的 windows-latest 上跑（`.github/workflows/windows.yml`）；云端机器没有声卡，录音本身要在实机上试。

```bash
uv run --group dev pytest -q
```

代码在 `scribe/`：`pipeline.py`（处理流程）、`store.py`（名单/词表/声纹库）、`doctor.py`（自检）、`web.py` + `static/index.html`（管理页）、`cli.py`。

想一起改进：见 [CONTRIBUTING.md](CONTRIBUTING.md)。
