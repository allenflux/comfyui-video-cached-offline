# Video Cached

[简体中文](README.md) · English

## About

Load images and videos by URL and reuse downloaded files across runs. The first download requires network access.

**Features**

- Local caching for images and videos loaded by URL
- Frame skipping, sampling intervals and frame count limits
- Separate frame, audio and frame rate outputs

<details>
<summary>Supported options for common parameters</summary>

- [Load Video From URL (Cached)](#node-2) · `format`  
  `None` · `AnimateDiff` · `Mochi` · `LTXV` · `Hunyuan` · `Cosmos` · `Wan` · `H3`

</details>

<a name="catalog"></a>

[Browse all 2 nodes and wiring diagrams](#ports)

## Examples

<details>
<summary>Sample frames from a cached video</summary>

Nodes · [Load Video From URL (Cached)](#node-2)

![Sample frames from a cached video (Chinese diagram)](docs-cn/art/workflow.svg)

![Load Video From URL (Cached) wiring diagram](docs-cn/art/node-002.svg)

</details>

## ComfyUI workflow

Start with [Load Video From URL (Cached)](#node-2).

1. Enter the video URL.
2. Choose a frame sampling interval.
3. Download and cache the file.
4. Reuse the cached video.

<a name="install"></a>

## Installation

Install [ComfyUI](https://github.com/Comfy-Org/ComfyUI) and `comfy-cli`, then configure the CLI to use the registry that hosts this version.

```bash
comfy node install comfyui-video-cached-offline@1.0.3 --mode local --no-deps --exit-on-fail
```

`--no-deps` skips dependency installation. The package uses the libraries in the image and the bundle. Restart ComfyUI, double-click the canvas and search for `Load Video From URL (Cached)`.

Reference environment · Linux x86_64 · Python 3.12 · ComfyUI 0.48.1

<a name="ports"></a>

## Parameters and wiring

<a name="node-1"></a>

<details>
<summary>Load Image From URL (Cached)</summary>

Workflow ID `LoadImageFromURLCached_ZHO` · Menu `MediaLoaders`

![Load Image From URL (Cached) · wiring diagram](docs-cn/art/node-001.svg)

| Direction | Port or parameter | Type | Values or description |
|:---|:---|:---|:---|
| Required | `url` | `STRING` | Text |
| Required | `filename_prefix` | `STRING` | Text |
| Output 1 | `image_path` | `STRING` | Text |
| Output 2 | `image` | `IMAGE` | Image batch |
| Output 3 | `mask` | `MASK` | Mask |

</details>

<a name="node-2"></a>

<details>
<summary>Load Video From URL (Cached)</summary>

Workflow ID `LoadVideoFromURLCached_ZHO` · Menu `MediaLoaders`

![Load Video From URL (Cached) · wiring diagram](docs-cn/art/node-002.svg)

| Direction | Port or parameter | Type | Values or description |
|:---|:---|:---|:---|
| Required | `url` | `STRING` | Text |
| Required | `filename_prefix` | `STRING` | Text |
| Required | `frame_limit` | `INT` | 0 to 10000 |
| Required | `force_format` | `STRING` | Text |
| Optional | `force_rate` | `FLOAT` | 0 to 1000 |
| Optional | `custom_width` | `INT` | 0 to 8192 |
| Optional | `custom_height` | `INT` | 0 to 8192 |
| Optional | `skip_first_frames` | `INT` | 0 to 10000000 |
| Optional | `select_every_nth` | `INT` | 1 to 10000000 |
| Optional | `format` | `COMBO` | `None` / `AnimateDiff` / `Mochi` / `LTXV` / `Hunyuan` / `Cosmos` / `Wan` / `H3` |
| Output 1 | `video_path` | `STRING` | Text |
| Output 2 | `frames` | `IMAGE` | Image batch |
| Output 3 | `mask` | `MASK` | Mask |
| Output 4 | `audio` | `AUDIO` | Audio |
| Output 5 | `fps` | `FLOAT` | Float |
| Output 6 | `frame_count` | `INT` | Integer |
| Output 7 | `video_info` | `VHS_VIDEOINFO` | — |

</details>

---

[Packaging](PACKAGING.md) · [Original documentation](README.md#original)
