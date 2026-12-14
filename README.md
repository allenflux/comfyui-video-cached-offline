# video cached

从 URL 加载图片或视频，并按地址缓存已下载的素材。反复调试同一段素材时可复用缓存，首次获取远程文件需要网络连接。

[节点索引](#catalog)　·　[打包说明](PACKAGING.md)　·　[原版说明](#original)

## 使用示例

```mermaid
flowchart LR
    A["填写视频来源地址"] --> B["设置抽帧间隔"] --> C["首次下载并缓存"] --> D["重复读取同一素材"]
    style A fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    style B fill:#ede9fe,stroke:#8b5cf6,color:#4c1d95
    style C fill:#ede9fe,stroke:#8b5cf6,color:#4c1d95
    style D fill:#ccfbf1,stroke:#0d9488,color:#134e4a
```

## 安装与定位

接口参考版本 **1.0.3**　·　**2** 个节点　·　部署基线 **Linux x86_64 / Python 3.12 / ComfyUI 0.48.1**

在已配置对应 Registry 的 ComfyUI 环境中，使用以下命令安装指定版本。`--no-deps` 会跳过依赖安装，运行时使用镜像和包内提供的依赖。

```bash
comfy node install comfyui-video-cached-offline@1.0.3 --mode local --no-deps --exit-on-fail
```

重启 ComfyUI 后，在画布上双击并搜索 **Load Image From URL (Cached)**。导入 API 工作流时，用下表中的 `class_type` 核对节点标识。

<a name="catalog"></a>

## 节点索引

点击节点名查看接线图。蓝色表示必填项，橙色表示可选项，绿色表示输出。`COMBO` 表示下拉选择。端口较多时，图中每组展示前四项，完整顺序见图下方的表格。

| 节点接线图 | 工作流 class_type | 必填 / 可选 | 输出类型 |
|:---|:---|---:|:---|
| [Load Image From URL (Cached)](#node-1) | `LoadImageFromURLCached_ZHO` | 2 / 0 | `STRING` · `IMAGE` · `MASK` |
| [Load Video From URL (Cached)](#node-2) | `LoadVideoFromURLCached_ZHO` | 4 / 6 | `STRING` · `IMAGE` · `MASK` … |

<a name="node-1"></a>

### Load Image From URL (Cached)

工作流标识 `LoadImageFromURLCached_ZHO`　·　菜单 `MediaLoaders`

```mermaid
flowchart LR
    N["Load Image From URL (Cached)"]
    A["url · STRING<br/>filename_prefix · STRING"] -->|必填| N
    N -->|输出| Z["image_path · STRING<br/>image · IMAGE<br/>mask · MASK"]
    style N fill:#ede9fe,stroke:#8b5cf6,color:#4c1d95
    style A fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    style Z fill:#ccfbf1,stroke:#0d9488,color:#134e4a
```

| 方向 | 端口或参数 | 数据类型 | 说明或取值 |
|:---|:---|:---|:---|
| 必填 | `url` | `STRING` | 文本 |
| 必填 | `filename_prefix` | `STRING` | 文本 |
| 输出 1 | `image_path` | `STRING` | 文本 |
| 输出 2 | `image` | `IMAGE` | 图像批次 |
| 输出 3 | `mask` | `MASK` | 遮罩 |

<a name="node-2"></a>

### Load Video From URL (Cached)

工作流标识 `LoadVideoFromURLCached_ZHO`　·　菜单 `MediaLoaders`

```mermaid
flowchart LR
    N["Load Video From URL (Cached)"]
    A["url · STRING<br/>filename_prefix · STRING<br/>frame_limit · INT<br/>force_format · STRING"] -->|必填| N
    B["force_rate · FLOAT<br/>custom_width · INT<br/>custom_height · INT<br/>skip_first_frames · INT<br/>另有 2 项"] -->|可选| N
    N -->|输出| Z["video_path · STRING<br/>frames · IMAGE<br/>mask · MASK<br/>audio · AUDIO<br/>另有 3 项"]
    style N fill:#ede9fe,stroke:#8b5cf6,color:#4c1d95
    style A fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    style B fill:#fef3c7,stroke:#d97706,color:#78350f
    style Z fill:#ccfbf1,stroke:#0d9488,color:#134e4a
```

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

<a name="original"></a>

## 原版说明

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
