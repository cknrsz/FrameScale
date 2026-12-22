<div align="center">
  <img src="./assets/icon.svg" width="120" alt="FrameScale" />
  <h1>FrameScale</h1>
  <p>
    <a href="https://github.com/cknrsz/FrameScale/releases">
      <img src="https://img.shields.io/github/v/release/cknrsz/FrameScale?label=release" alt="Latest Release" />
    </a>
    <img src="https://img.shields.io/badge/platform-Windows%2010%20%2F%2011-0078D6" alt="Windows 10/11" />
    <a href="./LICENSE">
      <img src="https://img.shields.io/badge/license-MIT-2ea44f" alt="MIT License" />
    </a>
  </p>
  <p>A local AI video and image upscaling desktop tool for Windows, featuring duplicate frame reuse and a visual frame review workbench.</p>
  <p>
    <a href="https://github.com/cknrsz/FrameScale/releases">Download Latest Release</a>
    ·
    <a href="./README.md">简体中文</a>
    ·
    <a href="./README.en.md">English</a>
  </p>
</div>

## Overview

FrameScale is a local desktop upscaling application that supports AI super-resolution and denoising for videos (MP4 and other common formats) and images.

For anime, dialogue presentations, visual novels, and other videos containing many static or repeated frames, FrameScale can identify similar frames before upscaling and directly reuse existing results to reduce redundant computation time. It also provides a visual frame review interface so you can adjust thresholds or manually override individual frames and ranges before upscaling begins.

**Key Features**
- **Frame Reuse & Visual Review**: Automatically skips duplicate frames to save compute, with a timeline view to preview difference curves, compare against reference frames, and batch-edit decisions.
- **Multiple Engines/Models & Automatic VFR Handling**: Built-in `Real-CUGAN`, `Real-ESRGAN`, and `libplacebo` shaders with mixed batch processing for videos and images. Automatically converts variable frame rate (VFR) videos to constant frame rate for processing, while losslessly preserving original audio tracks, subtitles, and embedded cover art.
- **Checkpointing & Source Safety**: Pause, resume, and drag-to-reorder queue items at any time. Automatically saves progress safely and pauses subsequent tasks if disk space runs low. All outputs are saved as new files—original files are never modified or deleted.
- **Complete Desktop Experience**: Supports integrated/dedicated GPU selection, custom temporary directory, light/dark themes, multi-language UI, sleep prevention, automatic shutdown/sleep after all tasks complete, and in-app update checks.

## Screenshots

<p align="center">
  <img src="./docs/images/main_window_en.png" width="800" alt="Processing Queue Main Window" />
  <br />
  <em>Processing Queue: View file specs, frame reuse rate, and current progress</em>
</p>

<p align="center">
  <img src="./docs/images/workbench_en.png" width="800" alt="Frame Review Workbench" />
  <br />
  <em>Frame Review Workbench: Preview the difference curve along the timeline, compare reference frames, and batch-annotate. Higher curves indicate greater frame changes.</em>
</p>

## Installation

### Windows Installer (Recommended)

1. Go to [GitHub Releases](https://github.com/cknrsz/FrameScale/releases) and download the latest installer.
2. Double-click the installer, choose your interface language as prompted, and complete the installation.
3. Launch **FrameScale** from your desktop to get started.

**System Requirements**
- **Operating System**: Windows 10 / 11 (64-bit)
- **GPU**: Vulkan-capable GPU (supports NVIDIA / AMD dedicated GPUs and common integrated GPUs; `NVENC` hardware encoding is limited to NVIDIA GPUs, while other GPUs automatically fall back to or can select `CPU (x264)`)
- **Disk Space**: Temporary files are generated during processing (automatically cleaned up when a task completes or is cancelled), and you can configure a custom temporary directory in **Settings**. At least 20 GB of free space is recommended for typical short videos, and 120–150 GB+ for very long, high-frame-rate tasks such as 2-hour 1080p60 videos.

<details>
<summary>Running from Source & Local Build (Developers)</summary>

Requires Python 3.12:

```powershell
# 1. Create a virtual environment and install dependencies
python -m venv .venv
.\.venv\Scripts\pip install -r requirements-desktop.txt

# 2. Launch the desktop window directly
.\.venv\Scripts\python.exe desktop.py

# 3. Build the Windows desktop executable locally
.\.venv\Scripts\python.exe scripts\build_desktop.py
```

To build the full release installer (requires Inno Setup 6):

```powershell
.\.venv\Scripts\python.exe scripts\build_release.py
```

</details>

## Usage

### 1. Add Files

Drag videos, images, or folders directly into the window, or click **Add Files** in the top-right corner. Mixed batch imports are supported, and you can click any individual file in the modal to customize its preset separately.

### 2. Configure Model and Parameters

In the Add Preset modal, you can configure:

- **Model**: Supports `Real-CUGAN`, `Real-ESRGAN`, and `libplacebo` (shaders). Choose the appropriate scale factor and denoise level for your footage.
- **Frame Reuse** (videos only):
  - **Tolerance (0–100)**: Controls the visual difference threshold between two adjacent frames. Higher values tolerate larger differences for a higher reuse rate; setting it to `0` only reuses identical frames. FrameScale computes the difference score between the current frame and the previous frame, marking it for upscaling once it reaches the Tolerance threshold.
  - **Neighbor Factor**: Designed to catch continuous subtle motion such as slow camera pans and fades. Even if the difference from the previous frame is below the Tolerance threshold, the frame will still be upscaled if the smaller of "difference vs. previous frame" and "difference vs. next frame" reaches `Tolerance × Neighbor Factor`. Lower values are more sensitive and less likely to miss slow motion; higher values favor more reuse.
  - If you are confident your parameters do not need manual inspection, check **Skip Review** to run frame detection and upscaling concurrently.
- **Encoding Settings**: Choose the output video format, encoder (`NVENC (GPU)` or `CPU (x264)`), and quality parameters.

Click **Add to Queue** when finished.

> For detailed calculation rules behind frame reuse detection and thresholds, see [How Frame Reuse Works](./docs/algorithm.en.md).

### 3. Frame Review (Optional)

When a task status changes to **Needs Review**, click **Review** to open the Frame Review Workbench:

- Use `←` / `→` or drag the timeline to step through frames, `Space` to play/pause, and hold `R` to instantly compare the current frame with its reference frame.
- Drag the **Tolerance** or **Neighbor Factor** sliders on the right to recalculate the reuse rate in real time.
- On the bottom timeline, use **Upscale** (`B`), **Reuse** (`G`), and **Clear** (`E`) to drag and batch-annotate frame ranges.
- Once everything looks good, click **Start** to move the task into the upscaling queue.

### 4. Start Processing and View Results

- While tasks are running, you can pause, resume, or drag-to-reorder the queue at any time. In **Settings**, you can also switch GPUs, customize the temporary directory, enable sleep prevention, or configure post-completion system actions.
- When finished, click **Open output folder** on the right side of the task to view the output file. Original files are never modified or deleted.

## Feedback

If you encounter a bug or have a feature request, please submit it on [GitHub Issues](https://github.com/cknrsz/FrameScale/issues).

## Acknowledgments & License

This project's own source code is open-sourced under the [MIT License](./LICENSE).

This project relies on the following open-source projects. For full copyright notices and licenses, see [THIRD_PARTY_NOTICES.en.md](./THIRD_PARTY_NOTICES.en.md):

- [Video2X](https://github.com/k4yt3x/video2x) — Underlying video upscaling engine
- [Real-CUGAN](https://github.com/bilibili/ailab/tree/main/Real-CUGAN) / [realcugan-ncnn-vulkan](https://github.com/nihui/realcugan-ncnn-vulkan) — Anime upscaling model and Vulkan-accelerated implementation
- [Real-ESRGAN](https://github.com/xinntao/Real-ESRGAN) / [libplacebo](https://code.videolan.org/videolan/libplacebo) — General-purpose upscaling model and shader-based scaling
- [FFmpeg](https://ffmpeg.org/) — Audio/video decoding, encoding, and muxing
