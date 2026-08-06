# CueForge Studio

面向游戏音频制作的本地工作台。CueForge Studio 当前提供官方 Stable Audio 3 推理和 ComfyUI 推理、音频生成、批量资产队列、质量检查、智能切片、循环检测、游戏引擎导出、局域网共享，以及可供本机 Agent 调用的 API。

> 本仓库只包含应用代码和工作流，不包含 Stable Audio 3、T5Gemma 或 ComfyUI 的模型权重。模型、`stable-audio-tools` 和 Hugging Face 上的资源受各自许可证与使用条款约束；使用前必须在对应模型页同意许可。仓库代码采用 MIT 许可证，不改变任何上游模型或依赖的许可。

## 功能

- 官方 Stable Audio 3：Medium、Small Music、Small SFX，支持文本生成、变体、Init、Inpainting 与续写。
- ComfyUI：批量变体、LoRA、时间编辑、分块解码和导入的 ComfyUI 工作流。
- 游戏音频工具：响度/峰值/静音分析、归一化、淡入淡出、智能切片并对齐采样点、循环点建议。
- 资产管理：CSV 批量生成、自动质量门槛、命名、最近生成、指定导出路径。
- 引擎交付：通用包、Unity、Wwise、FMOD、Unreal（含 Unreal 导入脚本和清单）。
- 自动化：本机 Agent API 支持批量提交、查询、取消和质量结果；详见 [API.md](API.md)。
- 模型适配器：生成队列、质量工具和导出与模型家族解耦；当前内置 Stable Audio 3，后续模型可独立接入。

## 系统要求

- Windows 11 + WSL2（Ubuntu 22.04/24.04）或 Linux。
- NVIDIA GPU、兼容的 CUDA PyTorch 和足够显存。实际容量取决于所选 SA3 模型、时长和批量大小。
- Python 3.10+；建议使用 ComfyUI 的 Python 环境，避免出现两套 CUDA/PyTorch。
- 已运行的 ComfyUI，默认地址为 `http://127.0.0.1:8188`。
- 最新版 ComfyUI，且其节点列表必须包含 `ConditioningStableAudio`、`EmptyLatentAudio`、`VAEDecodeAudio` 与 `SaveAudio`。若没有，先更新 ComfyUI 或安装提供 Stable Audio 节点的组件。

## 快速开始

以下示例在 WSL/Linux 中执行。`$PYTHON` 必须替换为 ComfyUI 实际使用的 Python。

```bash
git clone https://github.com/YOUR_ACCOUNT/cueforge-studio.git
cd cueforge-studio
chmod +x scripts/*.sh

PYTHON="$HOME/ComfyUI/.venv/bin/python"
./scripts/install.sh --python "$PYTHON"
cp .env.example .env
```

启动 ComfyUI，确保它监听 `.env` 中 `COMFY_URL` 对应的地址和端口。然后启动 Studio：

```bash
./scripts/start.sh --python "$PYTHON"
```

打开 [http://127.0.0.1:7860](http://127.0.0.1:7860)。Windows 用户也可以双击 `Launch-Studio.cmd`；它要求 WSL 默认发行版已配置，且 Python 可通过 `python3` 使用。若不是，请在 WSL 中执行上述命令。

先在 ComfyUI 中导入 `comfyui-workflow.json` 验证模型节点是否完整，再使用 Studio。将 ComfyUI 所需的 SA3 checkpoint 和 T5Gemma 文本编码器放入你的 ComfyUI 模型目录，并在 UI 下拉框中确认可见。

## 官方 Stable Audio 3 后端（可选）

官方后端绕过 ComfyUI 的采样图，直接调用 `stable-audio-tools`。它默认离线推理，避免推理时在后台下载导致任务卡住。

1. 在 Hugging Face 同意你计划使用的模型许可：
   - `stabilityai/stable-audio-3-medium`
   - `stabilityai/stable-audio-3-small-music`
   - `stabilityai/stable-audio-3-small-sfx`
   - `google/t5gemma-b-b-ul2`
2. 在同一个 Python 环境安装可选依赖。脚本不会替换现有的 CUDA PyTorch：

```bash
./scripts/install-official-backend.sh --python "$PYTHON"
hf auth login
./scripts/download-official-models.sh small-sfx
```

3. 重启 Studio。首次加载每个模型仍会占用时间和显存。

如果下载中断，直接重新运行下载脚本；Hugging Face 缓存会续传。模型权重不要提交到 Git。

## 配置与后台服务

`.env` 可配置 Studio 的监听地址、端口与 ComfyUI URL：

```ini
STUDIO_HOST=127.0.0.1
STUDIO_PORT=7860
COMFY_URL=http://127.0.0.1:8188
```

默认只监听回环地址。不要把 `STUDIO_HOST` 改成 `0.0.0.0` 后直接暴露到公网。需要受控共享时使用网页的“网络共享”页，或在反向代理和防火墙之后部署。

安装 systemd 用户服务：

```bash
./scripts/install-user-service.sh --python "$PYTHON"
systemctl --user status stable-audio-studio.service
journalctl --user -u stable-audio-studio.service -f
```

服务只管理 Studio；ComfyUI 仍需由你的 ComfyUI 服务、进程管理器或终端启动。

## 使用建议

- 游戏 Foley：优先 `Small SFX`，`1-4` 秒、`8-16` steps、`CFG 0.8-1.5`；提示词明确写 `dry`, `isolated`, `no music`, `no voice`。
- 音乐：优先 `Small Music` 或 `Medium`；提示词指定 BPM、拍号、调性、段落、编配和混音目标。
- 环境与长音频：使用 `Medium`，先用短时长测试，再提高时长。
- 批量资产：在“资产批量”页导入 CSV 模板；队列会串行运行以避免 GPU 争用。使用质量检查结果筛选，再用智能切片导出单次事件。
- 引擎交付：在工作台选择输出后使用“游戏包导出”；Unreal 包附带 `SoundManifest.csv` 与 `ImportSounds.py`。

## API 和 Agent

所有本机接口及 Agent API 见 [API.md](API.md)。Agent API 需要 `X-Stable-Audio-Token`，令牌由 Studio 启动时生成并保存在未被 Git 跟踪的 `agent_api.json`。局域网/外网共享端口会明确拒绝 Agent 管理接口。

当前仅安装了 Stable Audio 3 适配器，不会因为此框架自动下载或显示其他模型。新增模型的适配器规范见 [MODEL_ADAPTERS.md](MODEL_ADAPTERS.md)。

仓库包含合并后的 `$stable-audio-studio` Skill：它先为音乐、SFX、Foley、环境音和游戏资产生成含 BPM、调性、材质、时序与混音要求的专业提示词，再在明确要求生成时直接提交 Agent 批次、等待结果或调用分析/切片/导出接口，不需要手动把提示词复制到网页。

安装此可移植 Skill 后重启/新开 Codex 对话，再通过环境变量指向运行中 Studio 的令牌文件：

```bash
cp -R codex-skill/stable-audio-studio ~/.codex/skills/
export STUDIO_AGENT_CONFIG="$(pwd)/agent_api.json"
```

Windows + WSL 用户可将 `STUDIO_AGENT_CONFIG` 设为对应的 `/mnt/c/.../agent_api.json` 路径。该文件仅保留在本机，绝不可提交或发送。

## 测试

```bash
"$PYTHON" -m pip install -r requirements.txt
"$PYTHON" -m unittest discover -s . -p 'test_*.py' -q
```

CI 会执行不依赖模型权重或 GPU 的单元测试。

## 发布到 GitHub

创建一个空 GitHub 仓库后，在本目录执行：

```bash
git init
git add .
git commit -m "Initial public release"
git branch -M main
git remote add origin https://github.com/YOUR_ACCOUNT/cueforge-studio.git
git push -u origin main
```

推送前运行 `git status --ignored`，确认 `agent_api.json`、`.env`、生成媒体和 Hugging Face 缓存都处于忽略状态。

## 贡献

提交 Issue 时请提供：操作系统/WSL 版本、Python 与 PyTorch 版本、GPU、后端类型（官方或 ComfyUI）、完整错误日志（移除 Hugging Face token 和共享链接口令）。请不要提交模型权重、生成音频、`agent_api.json` 或 `.env`。
