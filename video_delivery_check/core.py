"""Core video / audio delivery checks built on ffmpeg/ffprobe + numpy + Pillow.

No OpenCV / SciPy / soundfile dependency is required:
- Audio decoding goes through ffmpeg to mono float32 PCM.
- Cross-correlation uses numpy FFT (O(n log n)).
- Frame inspection streams downscaled grayscale frames from ffmpeg.
- Contact sheets are composed with Pillow.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from . import __version__


class ToolNotFoundError(RuntimeError):
    """Raised when ffmpeg / ffprobe cannot be located."""


def find_tools(ffmpeg_dir: str | Path | None = None) -> tuple[str, str]:
    """Locate (ffmpeg, ffprobe) from explicit dir, FFMPEG_DIR env var, or PATH."""
    candidates: list[Path] = []
    if ffmpeg_dir:
        candidates.append(Path(ffmpeg_dir).expanduser())
    env_dir = os.environ.get("FFMPEG_DIR")
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    for d in candidates:
        exe = d / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        probe = d / ("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if exe.is_file() and probe.is_file():
            return str(exe), str(probe)
    ff = shutil.which("ffmpeg")
    fp = shutil.which("ffprobe")
    if ff and fp:
        return ff, fp
    raise ToolNotFoundError(
        "未找到 ffmpeg / ffprobe。请先安装 FFmpeg，或将 bin 目录加入 PATH / FFMPEG_DIR 环境变量，"
        "或传入 --ffmpeg-dir。"
    )


def _run(cmd: Sequence[str], timeout: float = 600.0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def decode_audio_mono(path: Path, sample_rate: int = 48000, ffmpeg: str | None = None) -> np.ndarray:
    if ffmpeg is None:
        ffmpeg, _ = find_tools()
    res = _run([
        ffmpeg, "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1",
        "-ar", str(sample_rate), "-vn", "-f", "f32le", "pipe:1",
    ])
    if res.returncode != 0:
        raise RuntimeError(f"音频解码失败：{path}（{res.stderr.decode('utf-8', 'replace').strip()}）")
    arr = np.frombuffer(res.stdout, dtype=np.float32).astype(np.float64)
    return arr


def _finite(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return value


def measure_loudness(
    path: Path,
    ffmpeg: str | None = None,
    target_lufs: float | None = -14.0,
    lufs_tolerance: float = 2.0,
    max_true_peak: float | None = -1.0,
) -> dict[str, Any]:
    """Measure integrated loudness (LUFS), LRA and true peak (dBTP) via EBU R128."""
    if ffmpeg is None:
        ffmpeg, _ = find_tools()
    res = _run([ffmpeg, "-hide_banner", "-nostats", "-i", str(path), "-vn",
                "-af", "ebur128=peak=true", "-f", "null", "-"])
    text = res.stderr.decode("utf-8", "replace")
    if res.returncode != 0 or "Summary:" not in text:
        raise RuntimeError(f"响度测量失败：{path}（{text[-500:]}）")
    summary = text.split("Summary:")[-1]
    summary = summary.split("[out#")[0] if "[out#]" in summary else summary

    def grab(pattern: str) -> float | None:
        m = re.search(pattern, summary)
        if not m:
            return None
        token = m.group(1)
        if token == "-inf" or token == "inf":
            return float(token)
        try:
            return float(token)
        except ValueError:
            return None

    i_lufs = grab(r"I:\s+(-?inf|[-+]?\d+(?:\.\d+)?)\s+LUFS")
    lra = grab(r"LRA:\s+(-?inf|[-+]?\d+(?:\.\d+)?)\s+LU")
    peak = grab(r"Peak:\s+(-?inf|[-+]?\d+(?:\.\d+)?)\s+dBFS")

    checks: dict[str, bool] = {}
    if target_lufs is not None and i_lufs is not None and math.isfinite(i_lufs):
        checks["lufs_in_range"] = abs(i_lufs - target_lufs) <= lufs_tolerance
    elif target_lufs is not None:
        checks["lufs_in_range"] = False
    if max_true_peak is not None and peak is not None and math.isfinite(peak):
        checks["true_peak_ok"] = peak <= max_true_peak
    elif max_true_peak is not None:
        checks["true_peak_ok"] = False

    return {
        "integrated_lufs": _finite(i_lufs),
        "loudness_range_lu": _finite(lra),
        "true_peak_dbtp": _finite(peak),
        "target_lufs": target_lufs,
        "lufs_tolerance": lufs_tolerance,
        "max_true_peak": max_true_peak,
        "ok": all(checks.values()) if checks else True,
        "criteria": checks,
        "raw_summary": summary.strip(),
    }


def probe_video(path: Path, ffprobe: str, ffmpeg: str) -> dict[str, Any]:
    res = _run([ffprobe, "-v", "error", "-count_frames", "-show_streams", "-show_format",
                "-of", "json", str(path)])
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe 无法读取文件：{path}（{res.stderr.decode('utf-8', 'replace')[:300]}）")
    info = json.loads(res.stdout.decode("utf-8", "replace"))
    streams = info.get("streams", [])
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not v_streams:
        raise RuntimeError(f"文件中找不到视频流：{path}")
    v = v_streams[0]

    def frac(s: Any) -> str:
        try:
            return str(float(Fraction(str(s))))
        except (ValueError, ZeroDivisionError):
            return str(s)

    decode_res = _run([ffmpeg, "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"])
    decode_ok = decode_res.returncode == 0

    nb_read = int(v.get("nb_read_frames") or 0)
    fps_text = v.get("avg_frame_rate", "0/1")
    fps_val = float(Fraction(fps_text)) if fps_text and fps_text != "0/0" else 0.0
    duration = float(v.get("duration") or info.get("format", {}).get("duration") or 0.0)
    if duration <= 0 and fps_val > 0:
        duration = nb_read / fps_val

    out: dict[str, Any] = {
        "width": int(v.get("width", 0)),
        "height": int(v.get("height", 0)),
        "codec_name": v.get("codec_name"),
        "pix_fmt": v.get("pix_fmt"),
        "avg_frame_rate": fps_text,
        "fps": fps_val,
        "r_frame_rate": frac(v.get("r_frame_rate", "0/1")),
        "frames": nb_read,
        "duration_sec": round(duration, 6),
        "stream_types": [s.get("codec_type") for s in streams],
        "has_audio": bool(a_streams),
        "decode_ok": decode_ok,
        "decode_stderr": decode_res.stderr.decode("utf-8", "replace").strip()[:500],
        "sha256": sha256_file(path),
        "size_bytes": path.stat().st_size,
    }
    if a_streams:
        a = a_streams[0]
        out["audio"] = {
            "codec_name": a.get("codec_name"),
            "sample_rate": int(a.get("sample_rate") or 0),
            "channels": a.get("channels"),
        }
    return out


def _best_lag_and_corr(ref_seg: np.ndarray, cand_seg: np.ndarray, max_lag: int,
                       sample_rate: int = 48000) -> tuple[int, float, float]:
    """Return (lag_samples, best_r, peak_margin) maximizing Pearson correlation.

    cand_seg has length len(ref_seg) + 2*max_lag. Start position s in [0, 2*max_lag]
    pairs cand_seg[s:s+n] with ref_seg, and lag = s - max_lag. Positive lag means
    candidate audio lags (is delayed relative to) reference by lag samples.
    """
    n_ref = len(ref_seg)
    n_cand = len(cand_seg)
    n_fft = 1 << (n_cand + n_ref - 1).bit_length()
    cc = np.fft.irfft(np.fft.rfft(cand_seg, n=n_fft) * np.conj(np.fft.rfft(ref_seg, n=n_fft)), n=n_fft)
    starts = np.arange(0, 2 * max_lag + 1)
    dots = cc[starts]
    cs = np.concatenate(([0.0], np.cumsum(cand_seg * cand_seg)))
    energies = cs[starts + n_ref] - cs[starts]
    ref_e = float(np.sum(ref_seg * ref_seg))
    denom = np.sqrt(np.maximum(energies, 1e-20) * max(ref_e, 1e-20))
    rs = dots / denom
    best_i = int(np.argmax(rs))
    best_r = float(rs[best_i])
    best_lag = int(best_i - max_lag)
    lags = starts - max_lag
    # Peak distinctiveness: best correlation difference against peaks at least 10 ms away.
    far = np.abs(lags - best_lag) >= max(1, int(round(0.01 * sample_rate)))
    margin = best_r - float(np.max(rs[far])) if np.any(far) else 0.0
    return best_lag, best_r, margin


def default_checkpoints(duration_ref: float, duration_cand: float, num_checks: int = 8,
                        window_sec: float = 2.0) -> list[float]:
    """Evenly spaced checkpoint start times (seconds) valid for both audio streams."""
    usable = min(duration_ref, duration_cand)
    if usable <= 0.2:
        raise ValueError(f"可用音轨时长过短（{usable:.3f}s），无法做同步检查。")
    margin = min(0.2, usable * 0.05)
    latest_start = max(0.0, usable - window_sec)
    lo = min(margin, latest_start)
    hi = max(lo, min(usable - margin, latest_start))
    if num_checks <= 1 or hi - lo < 1e-6:
        return [round((lo + hi) / 2.0, 3)]
    return [round(lo + (hi - lo) * i / (num_checks - 1), 3) for i in range(num_checks)]


def check_sync(
    cand_audio: np.ndarray,
    ref_audio: np.ndarray,
    sample_rate: int,
    checkpoints: Sequence[float] | None = None,
    window_sec: float = 2.0,
    search_ms: float = 250.0,
    num_checks: int = 8,
    max_offset_ms: float = 20.0,
    min_corr: float = 0.85,
) -> list[dict[str, Any]]:
    """Check alignment of candidate audio against a reference mix.

    Sign convention:
      offset_ms > 0  -> candidate audio is BEHIND reference (delayed / lags)
      offset_ms < 0  -> candidate audio is AHEAD of reference (plays earlier)
    """
    duration = min(len(cand_audio), len(ref_audio)) / sample_rate
    if checkpoints is None:
        cps = default_checkpoints(len(ref_audio) / sample_rate, len(cand_audio) / sample_rate,
                                  num_checks=num_checks, window_sec=window_sec)
    else:
        cps = [float(t) for t in checkpoints]

    max_lag = max(0, int(round(search_ms * sample_rate / 1000.0)))
    results: list[dict[str, Any]] = []
    for t in cps:
        if t < 0:
            raise ValueError(f"检查时间点不能为负数：{t}")
        earliest = max_lag / sample_rate
        latest_start = duration - window_sec - max_lag / sample_rate - 1e-4
        if latest_start < earliest - 1e-6:
            win = max(0.05, duration - 2 * max_lag / sample_rate - 0.01)
            s = min(max(t, earliest), max(earliest, duration - win - max_lag / sample_rate))
        else:
            win = window_sec
            s = min(max(t, earliest), latest_start)
        i = int(round(s * sample_rate))
        n = int(round(win * sample_rate))
        ref_seg = ref_audio[i:i + n]
        cand_seg = cand_audio[i - max_lag:i + n + max_lag]
        if len(ref_seg) < n or len(cand_seg) < n + 2 * max_lag:
            results.append({
                "requested_sec": round(t, 4),
                "ok": False,
                "error": "超出音轨有效范围，无法取完整采样窗口",
            })
            continue
        lag, corr, margin = _best_lag_and_corr(ref_seg, cand_seg, max_lag, sample_rate)
        offset_ms = lag * 1000.0 / sample_rate
        ok = abs(offset_ms) <= max_offset_ms and corr >= min_corr and corr > 0
        results.append({
            "requested_sec": round(t, 4),
            "window_start_sec": round(i / sample_rate, 4),
            "window_sec": round(win, 4),
            "offset_samples": int(lag),
            "offset_ms": round(offset_ms, 3),
            "correlation": round(corr, 5),
            "peak_margin": round(margin, 5),
            "ok": bool(ok),
        })
    return results


def detect_dark_segments(
    path: Path,
    width: int,
    height: int,
    ffmpeg: str | None = None,
    sample_fps: float = 10.0,
    max_pixel: int = 24,
    min_duration: float = 0.4,
    allow_ranges: Sequence[tuple[float, float]] = (),
) -> dict[str, Any]:
    """Detect true black frames using downscaled grayscale max luminance.

    A frame is "black" only if its brightest sampled pixel <= max_pixel (default 24/255).
    This avoids flagging dim interior scenes that still contain lamps, screens or highlights.
    Segments shorter than min_duration, or covered by allow_ranges, are not treated as failures.
    """
    if ffmpeg is None:
        ffmpeg, _ = find_tools()
    w = 160
    h = max(2, int(round((height / max(1, width)) * 160)) // 2 * 2)
    vf = f"fps={sample_fps},scale={w}:{h}:flags=area,format=gray"
    cmd = [ffmpeg, "-v", "error", "-i", str(path), "-an", "-vf", vf, "-f", "rawvideo", "pipe:1"]
    res = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert res.stdout is not None
    frame_bytes = w * h
    dark_flags: list[bool] = []
    max_pixels: list[int] = []
    while True:
        buf = res.stdout.read(frame_bytes)
        if not buf or len(buf) < frame_bytes:
            break
        frame = np.frombuffer(buf, dtype=np.uint8)
        mx = int(frame.max())
        max_pixels.append(mx)
        dark_flags.append(mx <= max_pixel)
    stderr = res.stderr.read().decode("utf-8", "replace") if res.stderr else ""
    rc = res.wait()
    if rc != 0:
        raise RuntimeError(f"暗帧扫描解码失败（{stderr[-300:]}）")

    segments: list[dict[str, Any]] = []
    start: int | None = None
    for idx, flag in enumerate(dark_flags + [False]):
        if flag and start is None:
            start = idx
        elif not flag and start is not None:
            s = start / sample_fps
            e = idx / sample_fps
            dur = e - s
            if dur >= min_duration - 1e-9:
                segments.append({
                    "start_sec": round(s, 3),
                    "end_sec": round(e, 3),
                    "duration_sec": round(dur, 3),
                })
            start = None

    unexpected = []
    for seg in segments:
        covered = any(a <= seg["start_sec"] + 1e-6 and seg["end_sec"] <= b + 1e-6
                      for a, b in allow_ranges)
        if not covered:
            unexpected.append(seg)

    return {
        "sample_fps": sample_fps,
        "max_pixel_threshold": max_pixel,
        "min_duration_sec": min_duration,
        "sampled_frames": len(max_pixels),
        "allow_ranges": [[float(a), float(b)] for a, b in allow_ranges],
        "segments": segments,
        "unexpected_segments": unexpected,
        "ok": len(unexpected) == 0,
    }


def build_contact_sheet(
    video_path: Path,
    frame_indices: Sequence[int],
    fps: float,
    out_dir: Path,
    ffmpeg: str | None = None,
    cols: int = 6,
    thumb_w: int = 186,
) -> list[str]:
    """Render selected frames into contact-sheet JPEGs with frame-number labels."""
    from PIL import Image, ImageDraw, ImageFont

    if ffmpeg is None:
        ffmpeg, _ = find_tools()
    indices = sorted(set(int(i) for i in frame_indices if int(i) >= 0))
    if not indices:
        return []
    expr = "+".join(f"eq(n\\,{i})" for i in indices)
    vf = f"select='{expr}',scale={thumb_w}:-2:flags=area"
    res = _run([ffmpeg, "-v", "error", "-i", str(video_path), "-an", "-vf", vf,
                "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
    if res.returncode != 0:
        raise RuntimeError(f"抽帧失败（{res.stderr.decode('utf-8', 'replace')[-200:]}）")
    # Infer height from first frame size by reading ffprobe-scaled ratio via Pillow after probing:
    # Use ffmpeg scale output size parsed from a single-frame probe to be exact.
    probe_res = _run([ffmpeg, "-v", "error", "-i", str(video_path), "-an", "-vf",
                      f"scale={thumb_w}:-2", "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"])
    import io
    with Image.open(io.BytesIO(probe_res.stdout)) as im0:
        tw, th = im0.size
    frame_size = tw * th * 3
    raw = res.stdout
    frames: list[Any] = []
    label_font = None
    try:
        label_font = ImageFont.load_default(size=14)
    except TypeError:
        label_font = ImageFont.load_default()
    for k in range(min(len(indices), len(raw) // frame_size)):
        im = Image.frombytes("RGB", (tw, th), raw[k * frame_size:(k + 1) * frame_size])
        draw = ImageDraw.Draw(im)
        label = f"{indices[k]}f"
        try:
            draw.rectangle((0, th - 20, 78, th), fill=(0, 0, 0))
            draw.text((4, th - 18), label, fill=(255, 255, 255), font=label_font)
        except TypeError:
            draw.text((4, th - 16), label, fill=(255, 255, 255))
        frames.append(im)

    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    for page_i in range(0, len(frames), cols * 4):
        chunk = frames[page_i:page_i + cols * 4]
        rows = math.ceil(len(chunk) / cols)
        canvas = Image.new("RGB", (cols * tw, rows * th), (20, 20, 20))
        for j, im in enumerate(chunk):
            x = (j % cols) * tw
            y = (j // cols) * th
            canvas.paste(im, (x, y))
        p = out_dir / f"contact_sheet_{page_i // (cols * 4) + 1}.jpg"
        canvas.save(p, "JPEG", quality=90)
        paths.append(str(p))
    return paths


def _parse_ranges(text: str | None) -> list[tuple[float, float]]:
    if not text:
        return []
    out = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        a, b = part.split("-", 1)
        out.append((float(a), float(b)))
    return out


def run_check(
    video: str | Path,
    ref_audio: str | Path | None = None,
    *,
    timeline: str | Path | None = None,
    expect_fps: float | None = None,
    expect_size: tuple[int, int] | None = None,
    expect_frames: int | None = None,
    checks: Sequence[float] | None = None,
    num_checks: int = 8,
    window_sec: float = 2.0,
    search_ms: float = 250.0,
    max_offset_ms: float = 20.0,
    min_corr: float = 0.85,
    target_lufs: float | None = -14.0,
    lufs_tolerance: float = 2.0,
    max_true_peak: float | None = -1.0,
    skip_loudness: bool = False,
    skip_dark: bool = False,
    black_max_pixel: int = 24,
    black_min_duration: float = 0.4,
    allow_dark_ranges: Sequence[tuple[float, float]] = (),
    contact_sheet_dir: str | Path | None = None,
    ffmpeg_dir: str | Path | None = None,
) -> dict[str, Any]:
    video_p = Path(video).expanduser()
    if not video_p.is_file():
        raise FileNotFoundError(f"视频文件不存在：{video_p}")
    ffmpeg, ffprobe = find_tools(ffmpeg_dir)
    sample_rate = 48000

    info = probe_video(video_p, ffprobe, ffmpeg)
    tl: dict[str, Any] = {}
    if timeline is not None:
        tl = json.loads(Path(timeline).read_text(encoding="utf-8-sig"))

    exp_fps = expect_fps if expect_fps is not None else tl.get("fps")
    exp_w = expect_size[0] if expect_size else tl.get("width")
    exp_h = expect_size[1] if expect_size else tl.get("height")
    exp_frames = expect_frames if expect_frames is not None else tl.get("frames")

    spec_items = {
        "full_decode": bool(info["decode_ok"]),
    }
    if exp_fps is not None:
        spec_items["fps_match"] = abs(info["fps"] - float(exp_fps)) < 1e-3
    if exp_w is not None and exp_h is not None:
        spec_items["resolution_match"] = (info["width"], info["height"]) == (int(exp_w), int(exp_h))
    if exp_frames is not None:
        spec_items["frame_count_match"] = int(info["frames"]) == int(exp_frames)
    spec_ok = all(spec_items.values())

    # Loudness
    if skip_loudness or not info["has_audio"]:
        loud = {"skipped": True, "ok": True}
        if not info["has_audio"] and not skip_loudness and ref_audio is not None:
            loud = {"skipped": False, "ok": False, "error": "视频没有音轨，无法检查响度与同步"}
    else:
        loud = measure_loudness(video_p, ffmpeg, target_lufs, lufs_tolerance, max_true_peak)
        loud["skipped"] = False

    # Sync against reference mix
    sync_results: list[dict[str, Any]] = []
    sync_ok = True
    sync_meta: dict[str, Any] = {"checked": False, "reference": None, "search_ms": search_ms}
    if ref_audio is not None:
        ref_p = Path(ref_audio).expanduser()
        if not ref_p.is_file():
            raise FileNotFoundError(f"参考混音文件不存在：{ref_p}")
        if not info["has_audio"]:
            sync_ok = False
            sync_meta.update({"checked": True, "error": "视频没有音轨，无法与参考混音比对"})
        else:
            ref_a = decode_audio_mono(ref_p, sample_rate, ffmpeg)
            cand_a = decode_audio_mono(video_p, sample_rate, ffmpeg)
            use_checks = list(checks) if checks is not None else tl.get("checks")
            sync_results = check_sync(
                cand_a, ref_a, sample_rate, checkpoints=use_checks,
                window_sec=window_sec, search_ms=search_ms, num_checks=num_checks,
                max_offset_ms=max_offset_ms, min_corr=min_corr,
            )
            sync_ok = bool(sync_results) and all(r.get("ok") for r in sync_results)
            sync_meta = {
                "checked": True,
                "reference": str(ref_p),
                "sample_rate": sample_rate,
                "search_ms": search_ms,
                "max_offset_ms": max_offset_ms,
                "min_corr": min_corr,
                "convention": "offset_ms > 0 表示视频音轨晚于（延迟）参考混音；< 0 表示早于（超前）参考混音",
                "reference_duration_sec": round(len(ref_a) / sample_rate, 4),
            }

    # Dark frames
    if skip_dark:
        dark: dict[str, Any] = {"skipped": True, "ok": True}
    else:
        dark = detect_dark_segments(
            video_p, info["width"], info["height"], ffmpeg=ffmpeg,
            max_pixel=black_max_pixel, min_duration=black_min_duration,
            allow_ranges=allow_dark_ranges,
        )
        dark["skipped"] = False

    contact_sheets: list[str] = []
    if contact_sheet_dir:
        step = max(1, info["frames"] // 16)
        picks = list(range(0, max(1, info["frames"]), step))
        if tl.get("shots"):
            picks = sorted(set(picks) | {max(0, int(s["start"])) for s in tl["shots"] if isinstance(s, dict) and "start" in s})
        contact_sheets = build_contact_sheet(video_p, picks, info["fps"], Path(contact_sheet_dir), ffmpeg)

    passed = bool(spec_ok and loud.get("ok", True) and sync_ok and dark.get("ok", True))
    receipt = {
        "file": str(video_p.resolve()),
        "sha256": info["sha256"],
        "size_bytes": info["size_bytes"],
        "frames": info["frames"],
        "duration_sec": info["duration_sec"],
        "passed": passed,
        "tool": f"video-delivery-check {__version__}",
    }
    return {
        "passed": passed,
        "video": info,
        "spec": {"ok": spec_ok, "criteria": spec_items,
                 "expected": {"fps": exp_fps, "width": exp_w, "height": exp_h, "frames": exp_frames}},
        "loudness": loud,
        "sync": {"ok": sync_ok, **sync_meta, "points": sync_results},
        "dark": dark,
        "contact_sheets": contact_sheets,
        "receipt": receipt,
    }


__all__ = [
    "ToolNotFoundError",
    "find_tools",
    "decode_audio_mono",
    "measure_loudness",
    "probe_video",
    "default_checkpoints",
    "check_sync",
    "detect_dark_segments",
    "build_contact_sheet",
    "run_check",
    "_parse_ranges",
]
