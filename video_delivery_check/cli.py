"""Command-line interface for video-delivery-check."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .core import ToolNotFoundError, _parse_ranges, run_check


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="video-delivery-check",
        description="短视频交付前质检：解码完整性、规格核对、EBU R128 响度、参考混音同步偏移、黑帧扫描与交付回执。",
    )
    p.add_argument("video", help="待交付的视频文件路径（mp4 等 ffmpeg 支持的格式）")
    p.add_argument("--ref-audio", default=None, help="参考混音音轨（wav/mp3/m4a 等），用于比对音画同步偏移")
    p.add_argument("--timeline", default=None, help="可选 timeline.json（读取 fps / width / height / frames / checks）")
    p.add_argument("--expect-fps", type=float, default=None, help="期望帧率，如 25 / 50")
    p.add_argument("--expect-size", default=None, help="期望分辨率，如 1080x1920")
    p.add_argument("--expect-frames", type=int, default=None, help="期望总帧数")

    p.add_argument("--checks", default=None, help="手动指定检查时间点（秒），逗号分隔，如 0.5,2.4,6.8")
    p.add_argument("--num-checks", type=int, default=8, help="自动布点时取多少个检查点（默认 8）")
    p.add_argument("--window-sec", type=float, default=2.0, help="每个检查点参与比对的窗口时长（默认 2.0 秒）")
    p.add_argument("--search-ms", type=float, default=250.0, help="最大搜索偏移窗口（±毫秒，默认 250ms）")
    p.add_argument("--max-offset-ms", type=float, default=20.0, help="允许的同步偏差阈值（毫秒，默认 20ms）")
    p.add_argument("--min-corr", type=float, default=0.85, help="最小互相关系数（0~1，默认 0.85）")

    p.add_argument("--target-lufs", type=float, default=-14.0, help="目标综合响度 LUFS（默认 -14.0）")
    p.add_argument("--lufs-tolerance", type=float, default=2.0, help="响度允许上下浮动 LU（默认 2.0）")
    p.add_argument("--max-true-peak", type=float, default=-1.0, help="最大 True Peak dBTP（默认 -1.0）")
    p.add_argument("--no-loudness", action="store_true", help="跳过响度检查")

    p.add_argument("--no-dark", action="store_true", help="跳过黑帧扫描")
    p.add_argument("--black-max-pixel", type=int, default=24, help="判为黑帧的最大像素亮度 0~255（默认 24）")
    p.add_argument("--black-min-duration", type=float, default=0.4, help="连续黑场至少多少秒才算异常（默认 0.4s）")
    p.add_argument("--allow-dark", default=None, help="允许出现黑场的区间（秒），如 0.0-0.5,19.8-20.0")

    p.add_argument("--contact-sheet", default=None, help="可选：输出抽帧联络表 JPG 到指定目录")
    p.add_argument("--out", default=None, help="可选：把完整检查报告与交付回执写成 JSON 文件")
    p.add_argument("--ffmpeg-dir", default=None, help="可选：ffmpeg / ffprobe 所在目录（默认读 FFMPEG_DIR 或 PATH）")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    expect_size = None
    if args.expect_size:
        try:
            w, h = args.expect_size.lower().split("x")
            expect_size = (int(w), int(h))
        except ValueError:
            print("错误：--expect-size 格式应为 1080x1920", file=sys.stderr)
            return 2
    checks = [float(x) for x in args.checks.split(",") if x.strip()] if args.checks else None

    try:
        report = run_check(
            args.video,
            ref_audio=args.ref_audio,
            timeline=args.timeline,
            expect_fps=args.expect_fps,
            expect_size=expect_size,
            expect_frames=args.expect_frames,
            checks=checks,
            num_checks=args.num_checks,
            window_sec=args.window_sec,
            search_ms=args.search_ms,
            max_offset_ms=args.max_offset_ms,
            min_corr=args.min_corr,
            target_lufs=args.target_lufs,
            lufs_tolerance=args.lufs_tolerance,
            max_true_peak=args.max_true_peak,
            skip_loudness=args.no_loudness,
            skip_dark=args.no_dark,
            black_max_pixel=args.black_max_pixel,
            black_min_duration=args.black_min_duration,
            allow_dark_ranges=_parse_ranges(args.allow_dark),
            contact_sheet_dir=args.contact_sheet,
            ffmpeg_dir=args.ffmpeg_dir,
        )
    except (ToolNotFoundError, FileNotFoundError, ValueError, RuntimeError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    v = report["video"]
    print(f"视频：{args.video}  ({v['width']}x{v['height']}, {v['fps']:.3f}fps, {v['frames']} 帧, {v['duration_sec']}s)")
    print(f"  解码与规格：{'通过' if report['spec']['ok'] else '未通过'} {report['spec']['criteria']}")
    if not report["loudness"].get("skipped"):
        l = report["loudness"]
        print(f"  响度：{'通过' if l['ok'] else '未通过'}  I={l['integrated_lufs']} LUFS, True Peak={l['true_peak_dbtp']} dBTP")
    if report["sync"]["checked"]:
        offs = [p.get("offset_ms") for p in report["sync"]["points"]]
        print(f"  同步（{len(offs)} 点）：{'通过' if report['sync']['ok'] else '未通过'}  偏移 ms = {offs}")
    if not report["dark"].get("skipped"):
        print(f"  黑帧：{'通过' if report['dark']['ok'] else '未通过'}  检出段={report['dark']['segments']}  异常段={report['dark']['unexpected_segments']}")
    print(f"  SHA-256：{report['receipt']['sha256']}")
    if report["contact_sheets"]:
        print(f"  抽帧联络表：{', '.join(report['contact_sheets'])}")
    if args.out:
        out_p = Path(args.out).expanduser()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"报告已写入：{out_p}")
    print("结论：" + ("通过 PASS" if report["passed"] else "未通过 FAIL"))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
