#!/usr/bin/env python3
"""Decode real byte-packed PDM with the fixed OpenPDM2PCM baseline.

Baseline:
  PDM clock: 2048000 Hz
  Packing:   MSB first, first PDM bit in byte bit7
  PCM:       16000 Hz mono s16le
  Decoder:   Open_PDM_Filter_128, volume 32, normal polarity, shift 0
"""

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
import wave
from datetime import datetime
from pathlib import Path


DEFAULT_WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "")
OPENPDM_SOURCE_URL = "https://github.com/ArmDeveloperEcosystem/microphone-library-for-pico"


def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def tool_dir() -> Path:
    return Path(__file__).resolve().parent


def run_cmd(cmd: list[str | Path], *, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess:
    completed = subprocess.run(
        [str(part) for part in cmd],
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if check and completed.returncode != 0:
        raise RuntimeError(
            "command failed\n"
            f"cmd={' '.join(str(part) for part in cmd)}\n"
            f"returncode={completed.returncode}\n"
            f"stdout={completed.stdout[-4000:]}\n"
            f"stderr={completed.stderr[-4000:]}"
        )
    return completed


def compile_decoder() -> tuple[Path, list[str]]:
    base = tool_dir()
    build_dir = base / ".build"
    build_dir.mkdir(parents=True, exist_ok=True)
    exe = build_dir / "openpdm_decode_cli"
    sources = [
        base / "openpdm_decode_cli.c",
        base / "vendor" / "OpenPDM2PCM" / "OpenPDMFilter.c",
        base / "vendor" / "OpenPDM2PCM" / "OpenPDMFilter.h",
    ]
    needs_build = not exe.exists() or any(path.stat().st_mtime > exe.stat().st_mtime for path in sources)
    compiler = os.environ.get("CC") or shutil.which("clang") or shutil.which("cc") or shutil.which("gcc")
    if not compiler:
        raise RuntimeError("no C compiler found; expected clang, cc, or gcc")
    cmd = [
        compiler,
        "-O2",
        "-std=c11",
        "-Wall",
        "-Wextra",
        "-I",
        base / "vendor" / "OpenPDM2PCM",
        base / "openpdm_decode_cli.c",
        base / "vendor" / "OpenPDM2PCM" / "OpenPDMFilter.c",
        "-o",
        exe,
    ]
    if needs_build:
        run_cmd(cmd, timeout=120)
        return exe, [str(part) for part in cmd]
    return exe, []


def write_wav_from_pcm(pcm_path: Path, wav_path: Path, sample_rate: int) -> None:
    pcm = pcm_path.read_bytes()
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)


def read_wav_samples(path: Path) -> tuple[int, list[int]]:
    with wave.open(str(path), "rb") as wav:
        sample_rate = wav.getframerate()
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        frames = wav.readframes(wav.getnframes())
    if width != 2:
        raise ValueError(f"expected 16-bit WAV: {path}")
    usable = len(frames) - (len(frames) % (2 * channels))
    values = [sample for (sample,) in struct.iter_unpack("<h", frames[:usable])]
    if channels > 1:
        values = values[0::channels]
    return sample_rate, values


def zero_crossings(samples: list[int]) -> int:
    return sum(1 for a, b in zip(samples, samples[1:]) if (a < 0) != (b < 0))


def wav_stats(path: Path) -> dict[str, float | int]:
    sample_rate, samples = read_wav_samples(path)
    if not samples:
        return {
            "sample_rate": sample_rate,
            "samples": 0,
            "duration_s": 0.0,
            "rms": 0,
            "max_abs": 0,
            "mean": 0.0,
            "clip_ratio": 0.0,
            "zero_crossings_per_second": 0.0,
        }
    duration = len(samples) / sample_rate if sample_rate else 0.0
    abs_values = [abs(value) for value in samples]
    return {
        "sample_rate": sample_rate,
        "samples": len(samples),
        "duration_s": duration,
        "rms": int(math.sqrt(sum(value * value for value in samples) / len(samples))),
        "max_abs": max(abs_values),
        "mean": sum(samples) / len(samples),
        "clip_ratio": sum(1 for value in abs_values if value >= 32700) / len(samples),
        "zero_crossings_per_second": zero_crossings(samples) / duration if duration else 0.0,
    }


def cjk_text(value: str) -> str:
    return "".join(re.findall(r"[\u4e00-\u9fff]", value))


def parse_key_values(text: str) -> dict[str, object]:
    parsed: dict[str, object] = {}
    for key, value in re.findall(r"([A-Za-z0-9_]+)=([^ \t\r\n]+)", text):
        if re.fullmatch(r"-?\d+", value):
            parsed[key] = int(value)
        elif re.fullmatch(r"-?\d+\.\d+", value):
            parsed[key] = float(value)
        else:
            parsed[key] = value
    return parsed


def run_asr(wav_path: Path, whisper_cli: str, model_path: Path) -> dict[str, object]:
    if not Path(whisper_cli).exists():
        return {"enabled": False, "reason": "whisper-cli not found", "whisper_cli": whisper_cli}
    if not model_path.exists():
        return {"enabled": False, "reason": "whisper model not found", "model": str(model_path)}
    cmd = [whisper_cli, "-m", model_path, "-l", "zh", "-nt", "-np", "-f", wav_path]
    completed = run_cmd(cmd, timeout=300, check=True)
    text = (completed.stdout + "\n" + completed.stderr).strip()
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("load_", "ggml_", "whisper_", "system_info", "main:", "read_audio_data:")):
            continue
        lines.append(stripped)
    cleaned = "\n".join(lines).strip()
    return {
        "enabled": True,
        "command": [str(part) for part in cmd],
        "text": cleaned,
        "cjk_chars": len(cjk_text(cleaned)),
        "raw_tail": text.splitlines()[-20:],
    }


def ffmpeg_to_pcm(input_wav: Path, output_pcm: Path, audio_filter: str, sample_rate: int) -> list[str]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to create clean WAV output")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        input_wav,
        "-af",
        audio_filter,
        "-ar",
        str(sample_rate),
        "-ac",
        "1",
        "-f",
        "s16le",
        output_pcm,
    ]
    run_cmd(cmd, timeout=120, check=True)
    return [str(part) for part in cmd]


def decode_clean_output(
    exe: Path,
    raw_path: Path,
    out_dir: Path,
    sample_rate: int,
    decimation: int,
    output_wav_name: str,
    clean_volume: int,
    clean_lp_hz: int,
    clean_hp_hz: int,
    clean_filter: str,
    voice_enhance: bool,
    voice_output_wav_name: str,
    voice_filter: str,
    asr_enabled: bool,
    whisper_cli: str,
    whisper_model: Path,
) -> dict[str, object]:
    clean_decode_pcm = out_dir / f"decoded_spi_pdm_clean_openpdm_vol{clean_volume}.pcm"
    clean_decode_wav = out_dir / f"decoded_spi_pdm_clean_openpdm_vol{clean_volume}.wav"
    clean_filter_pcm = out_dir / (Path(output_wav_name).stem + ".pcm")
    clean_wav = out_dir / output_wav_name
    voice_filter_pcm = out_dir / (Path(voice_output_wav_name).stem + ".pcm")
    voice_wav = out_dir / voice_output_wav_name

    decode_cmd = [exe, raw_path, clean_decode_pcm, sample_rate, decimation, clean_volume, clean_lp_hz, clean_hp_hz]
    completed = run_cmd(decode_cmd, timeout=240, check=True)
    write_wav_from_pcm(clean_decode_pcm, clean_decode_wav, sample_rate)
    filter_cmd = ffmpeg_to_pcm(clean_decode_wav, clean_filter_pcm, clean_filter, sample_rate)
    write_wav_from_pcm(clean_filter_pcm, clean_wav, sample_rate)
    stats = wav_stats(clean_wav)
    voice = {"enabled": False, "reason": "disabled"}
    if voice_enhance:
        voice_filter_cmd = ffmpeg_to_pcm(clean_decode_wav, voice_filter_pcm, voice_filter, sample_rate)
        write_wav_from_pcm(voice_filter_pcm, voice_wav, sample_rate)
        voice_asr = {"enabled": False, "reason": "not requested"}
        if asr_enabled:
            voice_asr = run_asr(voice_wav, whisper_cli, whisper_model)
        voice = {
            "enabled": True,
            "filter_command": voice_filter_cmd,
            "filter": voice_filter,
            "outputs": {
                "voice_pcm_path": str(voice_filter_pcm),
                "voice_wav_path": str(voice_wav),
            },
            "wav_stats": wav_stats(voice_wav),
            "asr": voice_asr,
        }
    asr = {"enabled": False, "reason": "not requested"}
    if asr_enabled:
        asr = run_asr(clean_wav, whisper_cli, whisper_model)
    return {
        "enabled": True,
        "decode_command": [str(part) for part in decode_cmd],
        "decode_stderr_tail": completed.stderr.splitlines()[-20:],
        "filter_command": filter_cmd,
        "parameters": {
            "openpdm_volume": clean_volume,
            "lp_hz": clean_lp_hz,
            "hp_hz": clean_hp_hz,
            "filter": clean_filter,
            "pdm_clock_hz": 2048000,
            "decimation": decimation,
            "pcm_rate_hz": sample_rate,
            "bit_order": "msb_first",
            "byte_packing": "bit7_first",
            "polarity": "normal",
        },
        "openpdm": parse_key_values(completed.stderr),
        "outputs": {
            "pre_filter_pcm_path": str(clean_decode_pcm),
            "pre_filter_wav_path": str(clean_decode_wav),
            "clean_pcm_path": str(clean_filter_pcm),
            "clean_wav_path": str(clean_wav),
        },
        "wav_stats": stats,
        "asr": asr,
        "voice_enhanced": voice,
    }


def decode_fixed(args: argparse.Namespace) -> dict[str, object]:
    raw_path = Path(args.raw_path).expanduser().resolve()
    if not raw_path.exists():
        raise FileNotFoundError(raw_path)
    if args.pdm_clock_hz != 2048000 or args.decimation != 128 or args.pcm_rate_hz != 16000:
        raise ValueError("first-version real PDM decode is fixed to 2048000 Hz / decim128 / 16000 Hz")
    if args.bit_order != "msb_first" or args.byte_packing != "bit7_first" or args.polarity != "normal" or args.shift != 0:
        raise ValueError("first-version real PDM decode only accepts msb_first bit7_first normal shift0")
    if args.volume <= 0 or args.volume > 1024:
        raise ValueError("OpenPDM volume must be in range 1..1024")
    if args.lp_hz < 0 or args.lp_hz > (args.pcm_rate_hz // 2) or args.hp_hz < 0 or args.hp_hz > (args.pcm_rate_hz // 2):
        raise ValueError("LP/HP must be within 0..Nyquist")
    if args.clean_lp_hz < 0 or args.clean_lp_hz > (args.pcm_rate_hz // 2) or args.clean_hp_hz < 0 or args.clean_hp_hz > (args.pcm_rate_hz // 2):
        raise ValueError("clean LP/HP must be within 0..Nyquist")

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    wav_path = out_dir / args.output_wav
    pcm_path = out_dir / (wav_path.stem + ".pcm")
    report_path = out_dir / args.report_name

    exe, build_cmd = compile_decoder()
    decode_cmd = [exe, raw_path, pcm_path, args.pcm_rate_hz, args.decimation, args.volume, args.lp_hz, args.hp_hz]
    completed = run_cmd(decode_cmd, timeout=240, check=True)
    write_wav_from_pcm(pcm_path, wav_path, args.pcm_rate_hz)
    stats = wav_stats(wav_path)

    asr = {"enabled": False, "reason": "not requested"}
    if args.asr:
        asr = run_asr(wav_path, args.whisper_cli, Path(args.whisper_model).expanduser())
    clean = {"enabled": False, "reason": "disabled"}
    if args.clean:
        clean = decode_clean_output(
            exe,
            raw_path,
            out_dir,
            args.pcm_rate_hz,
            args.decimation,
            args.clean_output_wav,
            args.clean_volume,
            args.clean_lp_hz,
            args.clean_hp_hz,
            args.clean_filter,
            args.voice_enhance,
            args.voice_output_wav,
            args.voice_filter,
            args.asr,
            args.whisper_cli,
            Path(args.whisper_model).expanduser(),
        )

    report = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "decoder": "OpenPDM2PCM/OpenPDMFilter",
        "source_url": OPENPDM_SOURCE_URL,
        "raw_path": str(raw_path),
        "raw_bytes": raw_path.stat().st_size,
        "parameters": {
            "pdm_clock_hz": args.pdm_clock_hz,
            "decimation": args.decimation,
            "pcm_rate_hz": args.pcm_rate_hz,
            "channels": 1,
            "bit_order": args.bit_order,
            "byte_packing": args.byte_packing,
            "polarity": args.polarity,
            "volume": args.volume,
            "shift": args.shift,
            "lp_hz": args.lp_hz,
            "hp_hz": args.hp_hz,
            "openpdm_function": "Open_PDM_Filter_128",
        },
        "outputs": {
            "pcm_path": str(pcm_path),
            "wav_path": str(wav_path),
            "report_path": str(report_path),
        },
        "build_command": build_cmd,
        "decode_command": [str(part) for part in decode_cmd],
        "decode_stderr_tail": completed.stderr.splitlines()[-20:],
        "openpdm": parse_key_values(completed.stderr),
        "wav_stats": stats,
        "asr": asr,
        "clean": clean,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("---REAL_PDM_OPENPDM_DECODE---")
    print(f"raw={raw_path}")
    print(f"wav={wav_path}")
    print(f"report={report_path}")
    print(f"sample_rate={stats['sample_rate']} duration_s={stats['duration_s']:.3f} rms={stats['rms']} max_abs={stats['max_abs']}")
    openpdm = report.get("openpdm", {})
    if openpdm:
        print(
            "openpdm="
            f"init_count={openpdm.get('openpdm_init_count')} "
            f"block_count={openpdm.get('block_count')} "
            f"block_bytes={openpdm.get('block_bytes')} "
            f"state_reused={openpdm.get('filter_state_reused')} "
            f"lp_hz={openpdm.get('lp_hz')} hp_hz={openpdm.get('hp_hz')}"
        )
    if asr.get("enabled"):
        print(f"asr_text={asr.get('text', '').replace(os.linesep, ' ')}")
    elif args.asr:
        print(f"asr_skipped={asr.get('reason')}")
    if clean.get("enabled"):
        clean_stats = clean["wav_stats"]
        print(f"clean_wav={clean['outputs']['clean_wav_path']}")
        print(
            "clean="
            f"volume={clean['parameters']['openpdm_volume']} "
            f"rms={clean_stats['rms']} max_abs={clean_stats['max_abs']} "
            f"clip_ratio={clean_stats['clip_ratio']:.6f}"
        )
        if clean.get("asr", {}).get("enabled"):
            print(f"clean_asr_text={clean['asr'].get('text', '').replace(os.linesep, ' ')}")
        voice = clean.get("voice_enhanced", {})
        if voice.get("enabled"):
            voice_stats = voice["wav_stats"]
            print(f"voice_enhanced_wav={voice['outputs']['voice_wav_path']}")
            print(
                "voice_enhanced="
                f"rms={voice_stats['rms']} max_abs={voice_stats['max_abs']} "
                f"clip_ratio={voice_stats['clip_ratio']:.6f}"
            )
            if voice.get("asr", {}).get("enabled"):
                print(f"voice_enhanced_asr_text={voice['asr'].get('text', '').replace(os.linesep, ' ')}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Decode real SPI raw PDM with fixed OpenPDM2PCM parameters.")
    parser.add_argument("raw_path")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--output-wav", default="decoded_spi_pdm.wav")
    parser.add_argument("--report-name", default="decode_report.json")
    parser.add_argument("--pdm-clock-hz", type=int, default=2048000)
    parser.add_argument("--decimation", type=int, default=128)
    parser.add_argument("--pcm-rate-hz", type=int, default=16000)
    parser.add_argument("--bit-order", choices=("msb_first",), default="msb_first")
    parser.add_argument("--byte-packing", choices=("bit7_first",), default="bit7_first")
    parser.add_argument("--polarity", choices=("normal",), default="normal")
    parser.add_argument("--volume", type=int, default=32)
    parser.add_argument("--shift", type=int, default=0)
    parser.add_argument("--lp-hz", type=int, default=8000)
    parser.add_argument("--hp-hz", type=int, default=10)
    parser.add_argument("--asr", action=argparse.BooleanOptionalAction, default=False)
    parser.add_argument("--clean", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--clean-output-wav", default="decoded_spi_pdm_clean.wav")
    parser.add_argument("--clean-volume", type=int, default=12)
    parser.add_argument("--clean-lp-hz", type=int, default=6500)
    parser.add_argument("--clean-hp-hz", type=int, default=100)
    parser.add_argument(
        "--clean-filter",
        default="highpass=f=100,lowpass=f=6500,loudnorm=I=-18:LRA=7:TP=-2",
    )
    parser.add_argument("--voice-enhance", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--voice-output-wav", default="decoded_spi_pdm_voice_enhanced.wav")
    parser.add_argument(
        "--voice-filter",
        default="highpass=f=220,lowpass=f=3400,afftdn=nf=-34,agate=threshold=0.025:ratio=2.5:attack=10:release=220,loudnorm=I=-19:LRA=7:TP=-2",
    )
    parser.add_argument("--whisper-cli", default=shutil.which("whisper-cli") or "/opt/homebrew/bin/whisper-cli")
    parser.add_argument("--whisper-model", default=DEFAULT_WHISPER_MODEL)
    args = parser.parse_args()
    decode_fixed(args)


if __name__ == "__main__":
    main()
