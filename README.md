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
  <p>面向 Windows 的本地视频与图片 AI 超分桌面工具，支持重复帧复用与可视化帧复查。</p>
  <p>
    <a href="https://github.com/cknrsz/FrameScale/releases">下载最新版本</a>
    ·
    <a href="./README.md">简体中文</a>
    ·
    <a href="./README.en.md">English</a>
  </p>
</div>

## 简介

FrameScale 是一款在本地运行的桌面超分软件，支持对视频（MP4 等常见格式）和图片进行 AI 放大与降噪。

针对动画、对话演示、视觉小说等包含大量静止或重复画面的视频，软件可以在超分前识别相似帧并直接复用已有结果，减少重复计算时间；同时提供可视化帧复查界面，方便在正式超分前调整阈值或手动修正单帧与区间。

**核心特性**
- **重复帧复用与可视化复查**：自动跳过重复画面节省算力，支持在时间轴上预览差异曲线、对比参考帧并批量微调。
- **多引擎多模型与自动 VFR 处理**：内置 `Real-CUGAN`、`Real-ESRGAN` 与 `libplacebo` 着色器，支持视频与图片混合批量处理；遇到可变帧率（VFR）视频时自动转换为恒定帧率处理，成片无损保留原音轨、字幕与内嵌封面。
- **断点续跑与原片安全**：支持随时暂停、恢复与拖拽调整队列顺序，磁盘空间不足时自动安全保存进度并暂停后续队列；所有结果均另存为新文件，不修改或删除原文件。
- **完整桌面端体验**：支持核显 / 独显切换、自定义临时目录、浅色 / 深色主题、多语言界面、防止休眠、全部完成后自动关机 / 睡眠以及应用内检查更新。

## 界面展示

<p align="center">
  <img src="./docs/images/main_window_zh.png" width="800" alt="处理队列主界面" />
  <br />
  <em>处理队列：查看文件规格、帧复用率与当前进度</em>
</p>

<p align="center">
  <img src="./docs/images/workbench_zh.png" width="800" alt="帧复查工作台" />
  <br />
  <em>帧复查工作台：按时间轴预览差异曲线、对比参考帧并批量标注。曲线越高则该帧变化越大。</em>
</p>

## 安装方式

### Windows 安装程序（推荐）

1. 前往 [GitHub Releases](https://github.com/cknrsz/FrameScale/releases) 下载最新安装包。
2. 双击运行安装程序，按提示选择界面语言并完成安装。
3. 启动桌面上的 **FrameScale** 即可使用。

**系统要求**
- **操作系统**：Windows 10 / 11（64 位）
- **显卡**：支持 Vulkan 的显卡（支持 NVIDIA / AMD 独显及常见核显；其中 `NVENC` 硬件编码仅限 NVIDIA 显卡，其他显卡会自动回退或选择 `CPU 编码`）
- **磁盘空间**：处理过程中会产生临时文件（任务完成或取消后自动清理），可在「设置」中自定义临时目录；常规短视频建议预留 20 GB 以上，2 小时 1080p60 等超长高帧率任务建议预留 120–150 GB 以上

<details>
<summary>从源码运行与本地构建（开发者）</summary>

需要 Python 3.12 环境：

```powershell
# 1. 创建虚拟环境并安装依赖
python -m venv .venv
.\.venv\Scripts\pip install -r requirements-desktop.txt

# 2. 直接启动桌面窗口
.\.venv\Scripts\python.exe desktop.py

# 3. 本地打包 Windows 桌面端可执行程序
.\.venv\Scripts\python.exe scripts\build_desktop.py
```

如需构建完整发版安装包（需安装 Inno Setup 6）：

```powershell
.\.venv\Scripts\python.exe scripts\build_release.py
```

</details>

## 具体用法

### 1. 添加文件

将视频、图片或文件夹直接拖入窗口，或点击右上角「添加文件」。支持批量添加混合文件，并可在弹窗中点击单个文件为其单独调整预设。

### 2. 配置模型与参数

在添加预设弹窗中可设置：

- **模型**：支持 `Real-CUGAN`、`Real-ESRGAN` 与 `libplacebo（着色器）`，按素材类型选择对应的放大倍率与降噪等级。
- **帧复用**（仅视频）：
  - **宽松度（0–100）**：控制相邻两帧之间的画面差异门槛。数值越高，允许复用的画面差异越大、复用率越高；设为 `0` 时仅复用完全相同的帧。软件会计算当前帧与上一帧的差异分数，达到宽松度阈值即判定为需要超分。
  - **上下帧系数**：用于捕捉缓慢推镜、渐变等连续微动画面。即使单帧与上一帧的差异未达到宽松度阈值，只要「与上一帧的差异」和「与下一帧的差异」中较小的值达到 `宽松度 × 上下帧系数`，也会判定为需要超分。系数越小越敏感、越不易漏掉缓动，系数越大越偏向复用。
  - 若确认当前参数无需人工检查，可勾选「不进行复查」，直接同步进行判重与超分。
- **编码设置**：选择输出视频格式、编码器（`硬编（NVENC）` 或 `CPU 编码`）与画质参数。

配置完成后点击「添加到队列」。

> 关于帧复用判重与阈值的详细计算规则，见 [帧复用原理说明](./docs/algorithm.md)。

### 3. 帧复查（可选）

当任务状态变为「待复查确认」时，点击「复查帧」进入复查工作台：

- 使用 `←` / `→` 或鼠标拖拽时间轴逐帧查看、`Space` 播放/暂停，按住 `R` 可即时对比当前帧对应的参考帧。
- 拖动右侧**宽松度**或**上下帧系数**滑条可实时重新计算复用率。
- 在底部时间轴上可使用「设为超分」（`B`）、「设为复用」（`G`）、「清除修改」（`E`）拖拽批量标注。
- 确认无误后点击「开始超分」即可进入处理队列。

### 4. 开始处理与查看结果

- 任务执行期间可随时暂停、恢复或拖拽调整队列顺序，也可在「设置」中切换处理显卡、自定义临时目录、开启防止休眠或配置全部完成后的系统行为。
- 完成后点击任务右侧的「打开输出位置」即可查看成片，原文件不会被修改或删除。

## 问题反馈

使用过程中遇到 Bug 或有功能建议，欢迎直接在 [GitHub Issues](https://github.com/cknrsz/FrameScale/issues) 提交反馈。

## 致谢与协议

本项目自身代码基于 [MIT License](./LICENSE) 开源。

本项目的实现依赖以下开源项目，具体版权与许可证见 [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)：

- [Video2X](https://github.com/k4yt3x/video2x) — 底层视频超分引擎
- [Real-CUGAN](https://github.com/bilibili/ailab/tree/main/Real-CUGAN) / [realcugan-ncnn-vulkan](https://github.com/nihui/realcugan-ncnn-vulkan) — 动漫超分模型与 Vulkan 加速实现
- [Real-ESRGAN](https://github.com/xinntao/Real-ESRGAN) / [libplacebo](https://code.videolan.org/videolan/libplacebo) — 通用超分模型与着色器缩放
- [FFmpeg](https://ffmpeg.org/) — 音视频解码、编码与封装