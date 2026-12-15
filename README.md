# Video Cached

简体中文 · [English](README.en.md)

## 简介

从 URL 加载图片或视频，并按地址缓存已下载的素材。

**主要功能**

- 缓存从网址读取的图片和视频
- 可跳过开头帧、间隔取帧并限制总帧数
- 分别输出画面、音轨和帧率信息

<details>
<summary>常用参数的可选值</summary>

- [Load Video From URL (Cached)](#node-2) · `format`  
  `None` · `AnimateDiff` · `Mochi` · `LTXV` · `Hunyuan` · `Cosmos` · `Wan` · `H3`

</details>

<a name="catalog"></a>

[查看全部 2 个节点及接线图](#ports)

## 示例

<details>
<summary>缓存远程视频并重复抽帧</summary>

相关节点　[Load Video From URL (Cached)](#node-2)

![缓存远程视频并重复抽帧](docs-cn/art/workflow.svg)

![Load Video From URL (Cached) 接线图](docs-cn/art/node-002.svg)

</details>

## ComfyUI 工作流

在画布上添加 [Load Video From URL (Cached)](#node-2)。

用网址载入视频，首次联网下载后按地址缓存素材。反复调整抽帧间隔或限制读取帧数时，可复用同一份源文件，省去重复下载。

<a name="install"></a>

## 安装

先安装 [ComfyUI](https://github.com/Comfy-Org/ComfyUI) 和 `comfy-cli`，将 CLI 指向提供此版本的 Registry。

```bash
comfy node install comfyui-video-cached-offline@1.0.3 --mode local --no-deps --exit-on-fail
```

`--no-deps` 会跳过依赖安装，运行时使用镜像和包中已有的依赖。重启 ComfyUI 后，双击画布搜索 `Load Video From URL (Cached)`。

参考环境为 Linux x86_64、Python 3.12 和 ComfyUI 0.48.1。

<a name="ports"></a>

## 参数与接线图

<a name="node-1"></a>

<details>
<summary>Load Image From URL (Cached)</summary>

工作流标识 `LoadImageFromURLCached_ZHO`　·　菜单 `MediaLoaders`

![Load Image From URL (Cached) · 接线图](docs-cn/art/node-001.svg)

| 方向 | 端口或参数 | 数据类型 | 说明或取值 |
|:---|:---|:---|:---|
| 必填 | `url` | `STRING` | 文本 |
| 必填 | `filename_prefix` | `STRING` | 文本 |
| 输出 1 | `image_path` | `STRING` | 文本 |
| 输出 2 | `image` | `IMAGE` | 图像批次 |
| 输出 3 | `mask` | `MASK` | 遮罩 |

</details>

<a name="node-2"></a>

<details>
<summary>Load Video From URL (Cached)</summary>

工作流标识 `LoadVideoFromURLCached_ZHO`　·　菜单 `MediaLoaders`

![Load Video From URL (Cached) · 接线图](docs-cn/art/node-002.svg)

| 方向 | 端口或参数 | 数据类型 | 说明或取值 |
|:---|:---|:---|:---|
| 必填 | `url` | `STRING` | 文本 |
| 必填 | `filename_prefix` | `STRING` | 文本 |
| 必填 | `frame_limit` | `INT` | 0 ～ 10000 |
| 必填 | `force_format` | `STRING` | 文本 |
| 可选 | `force_rate` | `FLOAT` | 0 ～ 1000 |
| 可选 | `custom_width` | `INT` | 0 ～ 8192 |
| 可选 | `custom_height` | `INT` | 0 ～ 8192 |
| 可选 | `skip_first_frames` | `INT` | 0 ～ 10000000 |
| 可选 | `select_every_nth` | `INT` | 1 ～ 10000000 |
| 可选 | `format` | `COMBO` | `None` / `AnimateDiff` / `Mochi` / `LTXV` / `Hunyuan` / `Cosmos` / `Wan` / `H3` |
| 输出 1 | `video_path` | `STRING` | 文本 |
| 输出 2 | `frames` | `IMAGE` | 图像批次 |
| 输出 3 | `mask` | `MASK` | 遮罩 |
| 输出 4 | `audio` | `AUDIO` | 音频 |
| 输出 5 | `fps` | `FLOAT` | 浮点数 |
| 输出 6 | `frame_count` | `INT` | 整数 |
| 输出 7 | `video_info` | `VHS_VIDEOINFO` | — |

</details>

---

[打包说明](PACKAGING.md)

<a name="original"></a>

<details>
<summary>展开查看原有文档、来源与版本说明</summary>

# comfyui-video-cached-offline

Offline-ready, memory-guarded ComfyUI custom node pack (`comfyui-video-cached`) prepared for air-gapped deployments and memory-bounded containers.

## Offline & Stability Hardening

- **Preflight RAM/VRAM OOM protection (`_offline_memory.py`)**: Guards large (`>= 64 MiB`) tensor allocations, concatenations, upscales, and batch repeats (`0` call sites) via ComfyUI `comfy.memory_management.check_cpu_allocation` (with cgroup v2/v1 fallback) and GPU free VRAM checks.
- **Zero startup/runtime pip installs**: Removed `install.py` / `requirements.txt` (`dependencies = []` in `pyproject.toml`) and neutralized `0` runtime pip call(s).
- **Offline-first model loading**: Enforced `local_files_only=True` on `0` HuggingFace loader/download call(s) (overridable via `COMFYUI_OFFLINE_ALLOW_DOWNLOAD=1`).
- **CPU-only & headless safety**: Guarded `0` `torch.cuda.empty_cache()` call(s) and `0` top-level `PromptServer.instance` reference(s).
- **Public sanitization**: 单测内网IP示例脱敏.
- **Built-in offline fallbacks**: none required.


</details>
