#!/usr/bin/env python3
"""Enhance weak speech from an already decoded OpenPDM WAV."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import wave
from datetime import datetime
from pathlib import Path

from analyze_noise_profile import analyze_wav, band_energy, read_wav


DEFAULT_WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "")
DEFAULT_ARNNDN_MODEL_DIR = os.environ.get("ARNNDN_MODEL_DIR", "")


def run_cmd(cmd: list[str | Path], *, timeout: int = 300, check: bool = True) -> subprocess.CompletedProcess:
    completed = subprocess.run([str(part) for part in cmd], text=True, capture_output=True, timeout=timeout, check=False)
    if check and completed.returncode != 0:
        raise RuntimeError(
            "command failed\n"
            f"cmd={' '.join(str(part) for part in cmd)}\n"
            f"returncode={completed.returncode}\n"
            f"stdout={completed.stdout[-3000:]}\n"
            f"stderr={completed.stderr[-3000:]}"
        )
    return completed


def ffmpeg_filter(input_wav: Path, output_wav: Path, filters: list[str], sample_rate: int = 16000) -> list[str]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        input_wav,
    ]
    if filters:
        cmd += ["-af", ",".join(filters)]
    cmd += ["-ar", str(sample_rate), "-ac", "1", "-c:a", "pcm_s16le", output_wav]
    run_cmd(cmd, timeout=300, check=True)
    return [str(part) for part in cmd]


def write_wav(path: Path, samples: list[int], sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(b"".join(struct.pack("<h", max(-32768, min(32767, int(sample)))) for sample in samples))


def remove_periodic_hum(
    input_wav: Path,
    output_wav: Path,
    *,
    period_samples: int,
    strength: float,
) -> dict[str, object]:
    sample_rate, channels, samples = read_wav(input_wav)
    if channels != 1:
        raise RuntimeError(f"periodic hum remover expects mono WAV, got channels={channels}")
    if period_samples <= 1:
        raise ValueError("period_samples must be > 1")
    buckets: list[list[int]] = [[] for _ in range(period_samples)]
    for index, sample in enumerate(samples):
        buckets[index % period_samples].append(sample)

    template: list[float] = []
    for values in buckets:
        if not values:
            template.append(0.0)
            continue
        ordered = sorted(values)
        trim = max(0, min(len(ordered) // 4, int(len(ordered) * 0.1)))
        trimmed = ordered[trim : len(ordered) - trim] if trim and len(ordered) > trim * 2 else ordered
        template.append(sum(trimmed) / len(trimmed))
    template_mean = sum(template) / len(template)
    template = [value - template_mean for value in template]

    out_samples = []
    for index, sample in enumerate(samples):
        out_samples.append(round(sample - template[index % period_samples] * strength))
    write_wav(output_wav, out_samples, sample_rate)
    energy = sum(value * value for value in template) / len(template)
    return {
        "enabled": True,
        "period_samples": period_samples,
        "period_hz": sample_rate / period_samples if period_samples else None,
        "strength": strength,
        "template_rms": math.sqrt(energy),
        "input_wav": str(input_wav),
        "output_wav": str(output_wav),
    }


def normalize_target_rms_peak(input_wav: Path, output_wav: Path, target_rms_dbfs: float | None, peak_dbfs: float) -> dict[str, object]:
    sample_rate, _channels, samples = read_wav(input_wav)
    if target_rms_dbfs is None or not samples:
        shutil.copy2(input_wav, output_wav)
        return {"enabled": False, "reason": "no_agc"}
    rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples))
    peak = max(abs(sample) for sample in samples) or 1
    target_rms = 32768 * (10 ** (target_rms_dbfs / 20))
    target_peak = 32768 * (10 ** (peak_dbfs / 20))
    gain_rms = target_rms / max(rms, 1e-9)
    gain_peak = target_peak / peak
    gain = min(gain_rms, gain_peak)
    write_wav(output_wav, [round(sample * gain) for sample in samples], sample_rate)
    return {
        "enabled": True,
        "target_rms_dbfs": target_rms_dbfs,
        "peak_dbfs": peak_dbfs,
        "input_rms": rms,
        "input_peak": peak,
        "gain": gain,
        "gain_db": 20 * math.log10(max(gain, 1e-12)),
        "limited_by": "peak" if gain_peak < gain_rms else "rms",
    }


def notch_filters(notch: str) -> list[str]:
    if notch == "none":
        return []
    freqs = [float(part) for part in notch.split(",") if part.strip()]
    return [f"equalizer=f={freq:g}:t=q:w=18:g=-30" for freq in freqs]


def bandpass_filters(bandpass: str) -> list[str]:
    low, high = [int(part) for part in re.split(r"[-:~]", bandpass) if part.strip()]
    return [f"highpass=f={low}", f"lowpass=f={high}"]


def arnndn_model_path(method: str, model_dir: str, explicit_model: str | None) -> Path:
    if explicit_model:
        return Path(explicit_model).expanduser().resolve()
    suffix = method.split("_", 1)[1] if "_" in method else "sh"
    return Path(model_dir).expanduser().resolve() / f"{suffix}.rnnn"


def noise_filters(
    method: str,
    *,
    arnndn_model_dir: str,
    arnndn_model: str | None,
    arnndn_mix: float,
) -> tuple[list[str], dict[str, object]]:
    if method == "none":
        return [], {"method": method, "available": True}
    if method == "afftdn_15db":
        return ["afftdn=nr=15:nf=-40"], {"method": method, "available": True, "backend": "ffmpeg_afftdn"}
    if method == "afftdn_20db":
        return ["afftdn=nr=20:nf=-40"], {"method": method, "available": True, "backend": "ffmpeg_afftdn"}
    if method == "afftdn_25db":
        return ["afftdn=nr=25:nf=-40"], {"method": method, "available": True, "backend": "ffmpeg_afftdn"}
    if method == "anlmdn":
        return ["anlmdn=s=0.00008:p=0.002:r=0.006:m=11"], {"method": method, "available": True, "backend": "ffmpeg_anlmdn"}
    if method.startswith("speexdsp"):
        return [], {"method": method, "available": False, "reason": "speexdsp command-line noise suppressor not found"}
    if method == "arnndn" or method.startswith("arnndn_"):
        model_path = arnndn_model_path(method, arnndn_model_dir, arnndn_model)
        if not model_path.exists():
            return [], {"method": method, "available": False, "reason": "arnndn model not found", "model": str(model_path)}
        return [f"arnndn=m={model_path}:mix={arnndn_mix:g}"], {
            "method": method,
            "available": True,
            "backend": "ffmpeg_arnndn",
            "model": str(model_path),
            "mix": arnndn_mix,
        }
    if method in ("rnnoise", "deepfilternet"):
        return [], {"method": method, "available": False, "reason": "handled by external stage when available"}
    raise ValueError(f"unknown noise suppression method: {method}")


def external_rnnoise(input_wav: Path, output_wav: Path, rnnoise_demo: str | None) -> dict[str, object]:
    exe = rnnoise_demo or shutil.which("rnnoise_demo")
    if not exe:
        return {"enabled": False, "available": False, "reason": "rnnoise_demo not found"}
    sample_rate, _channels, samples = read_wav(input_wav)
    input_duration_s = len(samples) / sample_rate
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        in_raw = tmp / "input_48k_s16.raw"
        out_raw = tmp / "output_48k_s16.raw"
        ffmpeg_filter(input_wav, tmp / "input_48k.wav", [], sample_rate=48000)
        run_cmd([shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", tmp / "input_48k.wav", "-f", "s16le", "-ac", "1", "-ar", "48000", in_raw])
        run_cmd([exe, in_raw, out_raw], timeout=300, check=True)
        run_cmd([
            shutil.which("ffmpeg") or "ffmpeg",
            "-hide_banner", "-loglevel", "error", "-y",
            "-f", "s16le", "-ac", "1", "-ar", "48000", "-i", out_raw,
            "-af", f"apad,atrim=end={input_duration_s:.9f}",
            "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", output_wav,
        ])
    output_rate, _output_channels, output_samples = read_wav(output_wav)
    output_duration_s = len(output_samples) / output_rate
    return {
        "enabled": True,
        "available": True,
        "command": [exe, "input_48k_s16.raw", "output_48k_s16.raw"],
        "input_duration_s": input_duration_s,
        "output_duration_s": output_duration_s,
        "duration_preserved": abs(output_duration_s - input_duration_s) <= 1 / output_rate,
    }


def external_deepfilternet(input_wav: Path, output_wav: Path, deep_filter_cmd: str | None) -> dict[str, object]:
    exe = deep_filter_cmd or shutil.which("deep-filter") or shutil.which("deepFilter")
    if not exe:
        return {"enabled": False, "available": False, "reason": "deep-filter/deepFilter not found"}
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        in48 = tmp / "input_48k.wav"
        out_dir = tmp / "df_out"
        out_dir.mkdir()
        ffmpeg_filter(input_wav, in48, [], sample_rate=48000)
        completed = run_cmd([exe, "-o", out_dir, in48], timeout=600, check=False)
        candidates = sorted(out_dir.glob("*.wav"))
        if completed.returncode != 0 or not candidates:
            return {
                "enabled": False,
                "available": True,
                "reason": "deep-filter failed or did not produce wav",
                "returncode": completed.returncode,
                "stderr_tail": completed.stderr.splitlines()[-20:],
            }
        ffmpeg_filter(candidates[0], output_wav, [], sample_rate=16000)
    return {"enabled": True, "available": True, "command": [exe, "-o", "out_dir", "input_48k.wav"]}


def cjk_text(value: str) -> str:
    return "".join(re.findall(r"[\u4e00-\u9fff]", value or ""))


def run_asr(wav_path: Path, whisper_cli: str, model_path: Path) -> dict[str, object]:
    if not Path(whisper_cli).exists():
        return {"enabled": False, "reason": "whisper-cli not found"}
    if not model_path.exists():
        return {"enabled": False, "reason": "model not found", "model": str(model_path)}
    cmd = [whisper_cli, "-m", model_path, "-l", "zh", "-nt", "-np", "-f", wav_path]
    completed = run_cmd(cmd, timeout=300, check=True)
    lines = []
    for line in (completed.stdout + "\n" + completed.stderr).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("load_", "ggml_", "whisper_", "system_info", "main:", "read_audio_data:")):
            continue
        lines.append(stripped)
    text = "\n".join(lines).strip()
    return {"enabled": True, "text": text, "cjk_chars": len(cjk_text(text)), "command": [str(part) for part in cmd]}


def overlap_ratio(text: str, expected: str | None) -> float | None:
    if not expected:
        return None
    got = set(cjk_text(text))
    exp = set(cjk_text(expected))
    if not exp:
        return None
    return len(got & exp) / len(exp)


def band_metrics(wav_path: Path) -> dict[str, object]:
    sample_rate, _channels, samples = read_wav(wav_path)
    low = band_energy(samples, sample_rate, 0, 150)
    speech = band_energy(samples, sample_rate, 150, 5000)
    high = band_energy(samples, sample_rate, 5000, 8000)
    stats = analyze_wav(wav_path)
    stats.update(
        {
            "energy_0_150Hz": low,
            "energy_150_5000Hz": speech,
            "energy_5000_8000Hz": high,
            "speech_band_to_low_noise_ratio": speech / low if low > 0 else None,
            "speech_band_to_high_noise_ratio": speech / high if high > 0 else None,
        }
    )
    return stats


def enhance(args: argparse.Namespace) -> dict[str, object]:
    input_wav = Path(args.input_wav).expanduser().resolve()
    output_wav = Path(args.output_wav).expanduser().resolve()
    report_path = Path(args.report).expanduser().resolve() if args.report else output_wav.with_suffix(".json")
    output_wav.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        periodic = tmp / "periodic_hum_removed.wav"
        filtered = tmp / "filtered.wav"
        external = tmp / "external_ns.wav"
        agc_out = tmp / "agc.wav"

        periodic_report = {"enabled": False, "reason": "not_requested"}
        filter_source = input_wav
        period_samples = args.periodic_hum_period_samples
        if args.periodic_hum_hz > 0:
            sample_rate, _channels, _samples = read_wav(input_wav)
            period_samples = max(2, round(sample_rate / args.periodic_hum_hz))
        elif args.periodic_hum and period_samples <= 0:
            sample_rate, _channels, _samples = read_wav(input_wav)
            period_samples = max(2, round(sample_rate / 62.5))
        if args.periodic_hum or period_samples > 0:
            periodic_report = remove_periodic_hum(
                input_wav,
                periodic,
                period_samples=period_samples,
                strength=args.periodic_hum_strength,
            )
            filter_source = periodic

        filters = ["highpass=f=20"]
        filters.extend(notch_filters(args.notch))
        filters.extend(bandpass_filters(args.bandpass))
        ns_filters, ns_report = noise_filters(
            args.noise_suppression,
            arnndn_model_dir=args.arnndn_model_dir,
            arnndn_model=args.arnndn_model,
            arnndn_mix=args.arnndn_mix,
        )
        filters.extend(ns_filters)
        filter_cmd = ffmpeg_filter(filter_source, filtered, filters)

        external_report = {"enabled": False, "reason": "not requested"}
        ns_source = filtered
        if args.noise_suppression == "rnnoise":
            external_report = external_rnnoise(filtered, external, args.rnnoise_demo)
            if not external_report.get("enabled"):
                raise RuntimeError(f"RNNoise requested but unavailable: {external_report.get('reason', 'unknown error')}")
            ns_source = external
        elif args.noise_suppression == "deepfilternet":
            external_report = external_deepfilternet(filtered, external, args.deep_filter_cmd)
            if external_report.get("enabled"):
                ns_source = external

        agc_report = normalize_target_rms_peak(ns_source, agc_out, args.target_rms_dbfs if args.agc else None, args.peak_dbfs)
        shutil.copy2(agc_out, output_wav)

    metrics = band_metrics(output_wav)
    asr = {"enabled": False, "reason": "not requested"}
    if args.asr:
        asr = run_asr(output_wav, args.whisper_cli, Path(args.whisper_model).expanduser())
        asr["expected_overlap_ratio"] = overlap_ratio(str(asr.get("text") or ""), args.expected_text)

    report = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "input_wav": str(input_wav),
        "output_wav": str(output_wav),
        "parameters": {
            "notch": args.notch,
            "bandpass": args.bandpass,
            "noise_suppression": args.noise_suppression,
            "target_rms_dbfs": args.target_rms_dbfs,
            "peak_dbfs": args.peak_dbfs,
            "order": ["periodic_hum_template_subtract_optional", "dc_remove", "notch", "bandpass", "noise_suppression", "agc_or_normalize"],
        },
        "periodic_hum_removal": periodic_report,
        "ffmpeg_filter_command": filter_cmd,
        "noise_suppression": ns_report,
        "external_noise_suppression": external_report,
        "agc": agc_report,
        "metrics": metrics,
        "asr": asr,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"enhanced_wav={output_wav}")
    print(f"enhance_report={report_path}")
    print(
        "metrics="
        f"peak_dbfs={metrics.get('peak_dbfs'):.2f} "
        f"clip={metrics.get('clipping_count')} "
        f"speech_low={metrics.get('speech_band_to_low_noise_ratio')} "
        f"speech_high={metrics.get('speech_band_to_high_noise_ratio')}"
    )
    if asr.get("enabled"):
        print(f"asr_text={asr.get('text')}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Enhance voice from a decoded OpenPDM WAV.")
    parser.add_argument("input_wav")
    parser.add_argument("--output-wav", required=True)
    parser.add_argument("--report")
    parser.add_argument("--notch", default="50,100,150,200")
    parser.add_argument("--bandpass", default="150-5000")
    parser.add_argument(
        "--noise-suppression",
        choices=(
            "none",
            "afftdn_15db",
            "afftdn_20db",
            "afftdn_25db",
            "anlmdn",
            "speexdsp_-15db",
            "speexdsp_-25db",
            "rnnoise",
            "deepfilternet",
            "arnndn",
            "arnndn_sh",
            "arnndn_cb",
            "arnndn_std",
            "arnndn_bd",
            "arnndn_lq",
            "arnndn_mp",
        ),
        default="afftdn_20db",
    )
    parser.add_argument("--target-rms-dbfs", type=float, default=-18.0)
    parser.add_argument("--peak-dbfs", type=float, default=-3.0)
    parser.add_argument("--agc", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--periodic-hum", action=argparse.BooleanOptionalAction, default=False)
    parser.add_argument("--periodic-hum-hz", type=float, default=0.0)
    parser.add_argument("--periodic-hum-period-samples", type=int, default=0)
    parser.add_argument("--periodic-hum-strength", type=float, default=1.0)
    parser.add_argument("--asr", action=argparse.BooleanOptionalAction, default=False)
    parser.add_argument("--expected-text")
    parser.add_argument("--rnnoise-demo")
    parser.add_argument("--deep-filter-cmd")
    parser.add_argument("--arnndn-model-dir", default=DEFAULT_ARNNDN_MODEL_DIR)
    parser.add_argument("--arnndn-model")
    parser.add_argument("--arnndn-mix", type=float, default=1.0)
    parser.add_argument("--whisper-cli", default=shutil.which("whisper-cli") or "/opt/homebrew/bin/whisper-cli")
    parser.add_argument("--whisper-model", default=DEFAULT_WHISPER_MODEL)
    args = parser.parse_args()
    enhance(args)


if __name__ == "__main__":
    main()
