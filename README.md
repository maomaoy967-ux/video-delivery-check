# video-delivery-check · 短视频交付前质检与回执工具

把剪辑交片时最容易扯皮的几件事——**能不能完整解码、分辨率/帧率/帧数对不对、响度超没超标、人声有没有和参考混音错位、有没有意外黑场**——做成一条命令，并生成带文件 SHA-256 的 JSON 交付回执。

> 代码中不含任何真人素材、音色、公司内部素材或本机写死路径。测试视频和参考混音全部由测试脚本用 `ffmpeg` 现场合成。

## 功能亮点

- **完整解码校验**：用 `ffmpeg -xerror` 全片解码，任何解码错误都会标红。
- **规格核对**：支持 `--timeline` 读取项目规格（`fps / width / height / frames`），或直接 `--expect-fps / --expect-size / --expect-frames` 指定。
- **EBU R128 响度**：解析综合响度 `Integrated LUFS`、响度范围 `LRA`、真峰值 `True Peak (dBTP)`，阈值可调。
- **音画同步比对**：
  - 不绑死固定时间点——支持 `--checks` 手动指定、timeline 配置 `checks`，或按时长自动均匀布点（自动避开首尾与边界，短视频也能用）。
  - 默认 ±250ms 搜索窗口（早期内部脚本的 ±42ms 窗口遇到大偏移会直接“找不到峰”）。
  - FFT 互相关系数 + 最优滞后采样点同时校验，不能只靠单点能量判断。
- **真·黑场检测（低误伤）**：只有在降采样灰度图上**最亮像素 ≤ 24/255** 且**持续 ≥ 0.4 秒**才计为黑场，正常暗光室内镜头（有灯、屏幕、亮边）不会误报。片头片尾正常黑场可用 `--allow-dark` 声明豁免。
- **抽帧联络表（可选）**：`--contact-sheet` 自动生成带帧号标注的缩略图拼图，方便给审片人快速扫一遍画面。
- **轻量依赖**：只需 Python 包 `numpy` 和 `Pillow`，外加系统 `ffmpeg / ffprobe`（不需要 OpenCV / SciPy / soundfile）。

## 安装

需要 Python 3.10+，以及已安装并加入 `PATH` 的 **FFmpeg**（也可用环境变量 `FFMPEG_DIR` 或 `--ffmpeg-dir` 指定 `bin` 目录）。

```bash
git clone https://github.com/maomaoy967-ux/video-delivery-check.git
cd video-delivery-check
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -e .[test]
```

## 30 秒上手

不依赖参考混音时，先做解码、规格、响度和黑帧检查：

```bash
python check.py your_video.mp4 --expect-size 1080x1920 --expect-fps 50
```

指定参考混音（剪辑定稿混音轨）做音画同步比对，并生成联络表和 JSON 回执：

> 响度阈值请按你的发布平台目标设定（如 `-14 LUFS`）。如果素材实测是 `-17 LUFS` 而目标是 `-14`，响度项会**如实判为不通过**并返回退出码 `1`——这不是误报，是工具在拦截响度偏离的成片。

```bash
video-delivery-check final.mp4 \
  --ref-audio mix.wav \
  --expect-fps 50 --expect-size 1080x1920 \
  --target-lufs -14 --lufs-tolerance 1.5 --max-true-peak -1.0 \
  --max-offset-ms 20 --num-checks 10 \
  --allow-dark 0.0-0.3 \
  --contact-sheet ./qc_sheets \
  --out ./qc_report.json
```

也可以完全用 `python -m video_delivery_check ...` 调用，参数完全一致。

### 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 全部启用的检查项通过 |
| `1` | 检查跑完但有指标未达标（可直接接 CI 或交付脚本阻断交片） |
| `2` | 参数错误、找不到文件、未安装/找不到 `ffmpeg` 等执行错误 |

## 参数速查

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--ref-audio` | 无 | 参考混音音频，用于计算同步偏移 |
| `--timeline` | 无 | JSON 文件，读取 `fps/width/height/frames/checks` |
| `--expect-fps` / `--expect-size` / `--expect-frames` | 无 | 显式指定期望规格（优先级高于 timeline） |
| `--checks` | 自动均布 | 手动指定检查时间点（秒），逗号分隔 |
| `--num-checks` | `8` | 自动均布点数 |
| `--window-sec` | `2.0` | 每个检查点参与比对的音频窗口时长（秒） |
| `--contact-sheet` | 无 | 指定目录则输出抽帧联络表 JPG |
| `--search-ms` | `250` | 最大搜索偏移（±ms），超出该范围的大偏移请调大 |
| `--max-offset-ms` | `20` | 合格偏移容差（ms） |
| `--min-corr` | `0.85` | 最低互相关系数（0~1），静音/纯音乐复杂混音可按需调整 |
| `--target-lufs` / `--lufs-tolerance` | `-14` / `2.0` | 综合响度目标与容差 |
| `--max-true-peak` | `-1.0` | 真峰值上限（dBTP） |
| `--black-max-pixel` | `24` | 黑场像素峰值阈值（0~255） |
| `--black-min-duration` | `0.4` | 连续黑场最短时长（秒），过滤短闪黑/淡入淡出 |
| `--allow-dark` | 无 | 允许的黑场区间，格式 `0.0-0.5,19.8-20.0` |

### 偏移正负号约定

报告 JSON 中 `offset_ms` 的符号固定为：
- `offset_ms > 0`：视频里的声音**晚于**参考混音（延迟了多少毫秒）。
- `offset_ms < 0`：视频里的声音**早于**参考混音（提前了多少毫秒）。

测试验证：把参考音轨延迟 180ms 再封装进视频，脚本可测得 `+180ms` 左右的偏移并判为不通过。

## 运行测试

测试会调用 `ffmpeg` 现场生成几段 3～4 秒的合成视频（含延迟 180ms 的错位版、插入纯黑场版、暗灰画面版），无需下载任何外部素材：

```bash
pytest
```

## 已知边界（诚实说明）

- **互相关假设人声/波形结构一致**：本工具测的是“同一条混音偏移了多少”，不能替代人耳判断“背景音乐盖过人声、音色难听”这类主观听感问题。若参考混音本身被重混过、去掉了伴奏或换了 BGM，波形相关性会下降，应调低 `--min-corr` 或改用干净人声参考轨。
- **纯周期信号有“周期模糊”**：纯 440Hz 正弦波每隔 2.27ms 就重复一次，互相关会出现多个同高峰值（报告里对应 `peak_margin` 接近 0）。真实语音、鼓点或混合配乐包络不重复，`peak_margin` 明显为正，定位才可靠。
- **依赖 FFmpeg 5.1+**：抽帧功能使用 `-fps_mode passthrough`（旧参数 `-vsync` 已在 FFmpeg 9 移除）。
- **黑帧判据只认“纯黑”**：如果事故画面是“花屏”“绿屏”“卡在一帧静态画面”，本工具不直接判为黑场（冻结帧检测可配合 `ffprobe`/人工抽帧联络表复核）。
- **本工具不是自动剪辑器**：只输出证据与通过/不通过结论，不擅自修改交付视频。
- **开发方式说明**：核心指标逻辑源于作者在真实短视频交付流程中的 Python 质检脚本，开源版对通用性修复、命令行接口、轻量依赖与自动化测试进行了重构；代码编写与测试整理过程中使用了 AI 编程助手辅助，所有测试均在本机真实执行通过。
