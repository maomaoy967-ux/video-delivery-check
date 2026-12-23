from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from video_delivery_check import __version__, run_check
from video_delivery_check.cli import main
from video_delivery_check.core import find_tools, measure_loudness


pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None and not os.environ.get("FFMPEG_DIR"),
    reason="ffmpeg not found on PATH / FFMPEG_DIR",
)


def run_ffmpeg(args: list[str]) -> None:
    ff, _ = find_tools()
    subprocess.run([ff, *args], check=True, capture_output=True)


def write_voice_like_wav(path: Path, duration: float = 4.0, sr: int = 48000) -> Path:
    """Deterministic non-periodic speech-like signal (formant sweeps + syllable envelopes).

    Pure sine waves repeat every period and give ambiguous correlation peaks;
    syllable-like bursts mimic voiceover and produce one sharp correlation peak.
    """
    rng = np.random.default_rng(20261223)
    sig = np.zeros(int(duration * sr), dtype=np.float64)
    cursor = 0.0
    while cursor < duration - 0.25:
        burst_len = float(rng.uniform(0.08, 0.22))
        f0 = float(rng.uniform(180, 420))
        f1 = float(rng.uniform(900, 2400))
        start = int(cursor * sr)
        n = min(int(burst_len * sr), len(sig) - start)
        tt = np.arange(n) / sr
        env = np.hanning(n)
        sweep = f0 * tt + (f1 - f0) * tt * tt / (2 * burst_len)
        burst = env * (0.6 * np.sin(2 * np.pi * sweep) + 0.3 * np.sin(2 * np.pi * f1 * tt))
        burst += 0.12 * env * rng.standard_normal(n)
        sig[start:start + n] += burst
        cursor += float(rng.uniform(0.16, 0.34))
    sig = sig / max(1e-9, float(np.max(np.abs(sig)))) * 0.8
    pcm = (sig * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return path


@pytest.fixture(scope="module")
def ref_wav(tmp_path_factory) -> Path:
    return write_voice_like_wav(tmp_path_factory.mktemp("vqc_ref") / "mix.wav")


def make_video(
    path: Path,
    ref_wav: Path,
    audio_filter: str | None = None,
    extra_video_filters: str = "",
    duration: float = 4.0,
    rate: int = 25,
) -> Path:
    vf = (extra_video_filters + ",format=yuv420p") if extra_video_filters else "format=yuv420p"
    cmd = [
        "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=size=320x568:rate={rate}:duration={duration}",
        "-i", str(ref_wav),
    ]
    if audio_filter:
        cmd += ["-af", audio_filter]
    cmd += [
        "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-t", str(duration), "-movflags", "+faststart", str(path),
    ]
    run_ffmpeg(cmd)
    return path


def test_fft_lag_matches_brute_force() -> None:
    from video_delivery_check.core import _best_lag_and_corr
    rng = np.random.default_rng(7)
    ref = rng.standard_normal(1500)
    max_lag = 120
    for true_delay in (-75, -1, 0, 1, 43, 120):
        # cand[t] = ref[t - true_delay] -> positive delay means candidate lags.
        cand_full = np.zeros(2000)
        if true_delay >= 0:
            cand_full[true_delay:true_delay + len(ref)] = ref
        else:
            cand_full[:len(ref) + true_delay] = ref[-true_delay:]
        i = 500
        ref_seg = ref[i:i + 400]
        cand_seg = cand_full[i - max_lag:i + 400 + max_lag]
        brute_lag = max(range(-max_lag, max_lag + 1),
                        key=lambda l: float(np.dot(cand_seg[max_lag + l:max_lag + l + 400], ref_seg)))
        lag, r, margin = _best_lag_and_corr(ref_seg, cand_seg, max_lag, 1000)
        assert lag == brute_lag == true_delay
        assert abs(r - 1.0) < 1e-9
        assert margin > 0.5


def test_clean_video_passes_and_has_receipt(ref_wav: Path, tmp_path: Path) -> None:
    v = make_video(tmp_path / "clean.mp4", ref_wav)
    report = run_check(v, ref_wav, expect_fps=25, expect_size=(320, 568), expect_frames=100,
                       max_offset_ms=30.0, target_lufs=None, max_true_peak=None)
    assert report["passed"] is True, report
    assert report["spec"]["ok"] is True
    assert report["video"]["decode_ok"] is True
    assert len(report["sync"]["points"]) == 8
    assert all(p["ok"] and abs(p["offset_ms"]) <= 30.0 and p["correlation"] > 0.85
               for p in report["sync"]["points"])
    assert report["dark"]["unexpected_segments"] == []
    expected_sha = hashlib.sha256(v.read_bytes()).hexdigest()
    assert report["receipt"]["sha256"] == expected_sha
    assert report["receipt"]["passed"] is True


def test_delayed_audio_is_detected(ref_wav: Path, tmp_path: Path) -> None:
    v = make_video(tmp_path / "delayed.mp4", ref_wav, audio_filter="adelay=180:all=1")
    report = run_check(v, ref_wav, max_offset_ms=20.0, target_lufs=None, max_true_peak=None,
                       skip_dark=True)
    assert report["passed"] is False
    assert report["sync"]["ok"] is False
    offsets = [p["offset_ms"] for p in report["sync"]["points"]]
    # Candidate audio was delayed by 180 ms -> positive offset under our convention.
    assert all(abs(o - 180.0) <= 5.0 for o in offsets), offsets

    # Narrow search window (±40 ms, like legacy fixed ±2000 samples @48kHz) cannot lock onto 180 ms.
    narrow = run_check(v, ref_wav, search_ms=40.0, max_offset_ms=20.0,
                       target_lufs=None, max_true_peak=None, skip_dark=True)
    assert narrow["sync"]["ok"] is False


def test_spec_mismatch_fails(ref_wav: Path, tmp_path: Path) -> None:
    v = make_video(tmp_path / "fps25.mp4", ref_wav)
    report = run_check(v, expect_fps=50, target_lufs=None, max_true_peak=None)
    assert report["spec"]["criteria"]["fps_match"] is False
    assert report["passed"] is False


def test_black_segment_detection_and_allowlist(ref_wav: Path, tmp_path: Path) -> None:
    v = make_video(
        tmp_path / "black1s.mp4", ref_wav,
        extra_video_filters="drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill:enable='between(t,1.0,1.98)'",
    )
    strict = run_check(v, target_lufs=None, max_true_peak=None)
    assert strict["dark"]["ok"] is False
    assert len(strict["dark"]["unexpected_segments"]) == 1
    seg = strict["dark"]["unexpected_segments"][0]
    assert 0.7 <= seg["start_sec"] <= 1.2
    assert 1.8 <= seg["end_sec"] <= 2.2
    assert strict["passed"] is False

    allowed = run_check(v, target_lufs=None, max_true_peak=None,
                        allow_dark_ranges=[(0.9, 2.1)])
    assert allowed["dark"]["ok"] is True
    assert allowed["passed"] is True


def test_dim_scene_is_not_flagged_as_black(ref_wav: Path, tmp_path: Path) -> None:
    # Legacy script flagged frames whenever max(pixel) < 140; a solid 60/255 dim frame
    # would have been a false positive. True-black threshold (24) must NOT flag it.
    v = make_video(
        tmp_path / "dim.mp4", ref_wav,
        extra_video_filters="drawbox=x=0:y=0:w=iw:h=ih:color=0x3C3C3C:t=fill",
    )
    report = run_check(v, target_lufs=None, max_true_peak=None)
    assert report["dark"]["segments"] == []
    assert report["dark"]["ok"] is True


def test_short_video_checkpoints_in_bounds(ref_wav: Path, tmp_path: Path) -> None:
    v = make_video(tmp_path / "short.mp4", ref_wav, duration=1.5)
    short_ref = write_voice_like_wav(tmp_path / "ref_short.wav", duration=1.5)
    report = run_check(v, short_ref, target_lufs=None, max_true_peak=None, num_checks=4,
                       max_offset_ms=30.0)
    for p in report["sync"]["points"]:
        assert p.get("ok"), p
        assert p["window_start_sec"] >= 0


def test_loudness_targets(ref_wav: Path, tmp_path: Path) -> None:
    v = make_video(tmp_path / "loud.mp4", ref_wav)
    base = measure_loudness(v, target_lufs=None, max_true_peak=None)
    assert isinstance(base["integrated_lufs"], float)
    assert isinstance(base["true_peak_dbtp"], float)
    ok = measure_loudness(v, target_lufs=base["integrated_lufs"], lufs_tolerance=0.5, max_true_peak=None)
    assert ok["ok"] is True
    bad = measure_loudness(v, target_lufs=base["integrated_lufs"], lufs_tolerance=0.5, max_true_peak=-60.0)
    assert bad["ok"] is False


def test_cli_end_to_end_and_contact_sheet(ref_wav: Path, tmp_path: Path) -> None:
    v = make_video(tmp_path / "cli.mp4", ref_wav)
    out_json = tmp_path / "reports" / "report.json"
    sheets = tmp_path / "sheets"
    rc = main([
        str(v), "--ref-audio", str(ref_wav),
        "--expect-fps", "25", "--expect-size", "320x568",
        "--max-offset-ms", "30",
        "--no-loudness",
        "--contact-sheet", str(sheets),
        "--out", str(out_json),
    ])
    assert rc == 0
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["passed"] is True
    assert data["contact_sheets"]
    for p in data["contact_sheets"]:
        with Image.open(p) as im:
            im.verify()

    assert main([str(v), "--expect-fps", "60"]) == 1
    assert main([str(tmp_path / "nope.mp4")]) == 2


def test_module_entrypoint_runs(ref_wav: Path, tmp_path: Path) -> None:
    v = make_video(tmp_path / "m.mp4", ref_wav)
    script = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(script)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    res = subprocess.run(
        [sys.executable, "-B", "-m", "video_delivery_check", str(v), "--expect-fps", "25",
         "--no-loudness", "--no-dark"],
        capture_output=True, text=True, env=env, cwd=str(tmp_path),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert __version__ == "0.1.0"
