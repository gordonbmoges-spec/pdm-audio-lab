#!/usr/bin/env python3
"""Analyze real SPI PDM raw bytes and decoded WAV noise profile."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import struct
import wave
from collections import Counter
from datetime import datetime
from pathlib import Path

try:
    import numpy as np
except ImportError:  # pragma: no cover - runtime fallback for constrained envs
    np = None


PDM_CLOCK_HZ = 2048000
FFT_SAMPLE_LIMIT = 32768


def bit_count(raw: bytes) -> int:
    return sum(int(value).bit_count() for value in raw)


def density_permille(raw: bytes) -> int:
    return 0 if not raw else (bit_count(raw) * 1000) // (len(raw) * 8)


def density_windows(raw: bytes, window_bytes: int) -> list[int]:
    return [density_permille(raw[i : i + window_bytes]) for i in range(0, len(raw), window_bytes) if raw[i : i + window_bytes]]


def max_consecutive_bit(raw: bytes, target: int) -> int:
    best = 0
    current = 0
    for value in raw:
        for bit_index in range(7, -1, -1):
            bit = (value >> bit_index) & 1
            if bit == target:
                current += 1
                best = max(best, current)
            else:
                current = 0
    return best


def repeated_block_ratio(raw: bytes, block_bytes: int = 4096) -> float:
    hashes = Counter()
    total = 0
    for start in range(0, len(raw), block_bytes):
        chunk = raw[start : start + block_bytes]
        if len(chunk) != block_bytes:
            continue
        hashes[hashlib.sha256(chunk).digest()] += 1
        total += 1
    if total == 0:
        return 0.0
    repeated = sum(count for count in hashes.values() if count > 1)
    return repeated / total


def count_uniform_blocks(raw: bytes, target: int, block_bytes: int = 4096) -> int:
    return sum(1 for i in range(0, len(raw), block_bytes) if raw[i : i + block_bytes] == bytes([target]) * len(raw[i : i + block_bytes]))


def count_aa55_like_blocks(raw: bytes, block_bytes: int = 4096) -> int:
    count = 0
    for start in range(0, len(raw), block_bytes):
        chunk = raw[start : start + block_bytes]
        if len(chunk) != block_bytes:
            continue
        aa55 = sum(1 for value in chunk if value in (0xAA, 0x55))
        if aa55 / len(chunk) > 0.80:
            count += 1
    return count


def ascii_contamination(raw: bytes) -> dict[str, object]:
    printable = sum(1 for value in raw if value in (9, 10, 13) or 32 <= value <= 126)
    decoded = raw.decode("ascii", "ignore")
    sequences = re.findall(r"[ -~]{12,}", decoded)
    return {
        "printable_ratio": printable / len(raw) if raw else 0.0,
        "long_printable_sequences": sequences[:12],
        "long_printable_sequence_count": len(sequences),
    }


def analyze_raw(path: Path, pdm_clock_hz: int) -> dict[str, object]:
    raw = path.read_bytes()
    window_100ms_bytes = pdm_clock_hz // 80
    densities = density_windows(raw, window_100ms_bytes)
    return {
        "path": str(path),
        "file_size": len(raw),
        "duration_estimate_sec": len(raw) * 8 / pdm_clock_hz if pdm_clock_hz else 0.0,
        "overall_bit_density": density_permille(raw) / 1000.0,
        "bit_density_per_100ms": [value / 1000.0 for value in densities],
        "min_density": (min(densities) / 1000.0) if densities else 0.0,
        "max_density": (max(densities) / 1000.0) if densities else 0.0,
        "mean_density": (sum(densities) / len(densities) / 1000.0) if densities else 0.0,
        "max_consecutive_0_bits": max_consecutive_bit(raw, 0),
        "max_consecutive_1_bits": max_consecutive_bit(raw, 1),
        "repeated_block_ratio": repeated_block_ratio(raw),
        "count_00_blocks": count_uniform_blocks(raw, 0x00),
        "count_ff_blocks": count_uniform_blocks(raw, 0xFF),
        "count_aa55_like_blocks": count_aa55_like_blocks(raw),
        "ascii_contamination": ascii_contamination(raw),
        "first_256_bytes_hex": raw[:256].hex(" "),
    }


def read_wav(path: Path) -> tuple[int, int, list[int]]:
    with wave.open(str(path), "rb") as wav:
        sample_rate = wav.getframerate()
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        frames = wav.readframes(wav.getnframes())
    if width != 2:
        raise ValueError(f"expected 16-bit WAV: {path}")
    usable = len(frames) - (len(frames) % (2 * channels))
    all_samples = [sample for (sample,) in struct.iter_unpack("<h", frames[:usable])]
    mono = all_samples[0::channels] if channels > 1 else all_samples
    return sample_rate, channels, mono


def band_energy(samples: list[int], sample_rate: int, low_hz: float, high_hz: float) -> float:
    if not samples:
        return 0.0
    if np is not None:
        arr = np.asarray(samples, dtype=np.float64)
        arr = arr - np.mean(arr)
        window = np.hanning(len(arr))
        spectrum = np.fft.rfft(arr * window)
        freqs = np.fft.rfftfreq(len(arr), d=1.0 / sample_rate)
        mask = (freqs >= low_hz) & (freqs < high_hz)
        if not np.any(mask):
            return 0.0
        return float(np.sum(np.abs(spectrum[mask]) ** 2))

    n = 1
    limit = min(len(samples), FFT_SAMPLE_LIMIT)
    while n * 2 <= limit:
        n *= 2
    if n < 2:
        return 0.0
    segment = samples[:n]
    mean = sum(segment) / n
    values = []
    for index, sample in enumerate(segment):
        window = 0.5 - 0.5 * math.cos((2 * math.pi * index) / (n - 1))
        values.append(complex((sample - mean) * window, 0.0))
    fft_inplace(values)
    bin_hz = sample_rate / n
    start_bin = max(0, int(math.ceil(low_hz / bin_hz)))
    end_bin = min(n // 2, int(math.floor(high_hz / bin_hz)))
    return float(sum((values[bin_index].real * values[bin_index].real) + (values[bin_index].imag * values[bin_index].imag)
                     for bin_index in range(start_bin, end_bin + 1)))


def fft_inplace(values: list[complex]) -> None:
    n = len(values)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            values[i], values[j] = values[j], values[i]
    length = 2
    while length <= n:
        angle = -2 * math.pi / length
        wlen = complex(math.cos(angle), math.sin(angle))
        for i in range(0, n, length):
            w = 1 + 0j
            half = length // 2
            for j in range(i, i + half):
                u = values[j]
                v = values[j + half] * w
                values[j] = u + v
                values[j + half] = u - v
                w *= wlen
        length *= 2


def zero_crossing_rate(samples: list[int], sample_rate: int) -> float:
    if len(samples) < 2 or sample_rate <= 0:
        return 0.0
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if (a < 0) != (b < 0))
    return crossings / (len(samples) / sample_rate)


def analyze_wav(path: Path) -> dict[str, object]:
    sample_rate, channels, samples = read_wav(path)
    if not samples:
        return {"path": str(path), "sample_rate": sample_rate, "channels": channels, "duration": 0.0}
    abs_values = [abs(value) for value in samples]
    rms = math.sqrt(sum(value * value for value in samples) / len(samples))
    peak = max(abs_values)
    low = band_energy(samples, sample_rate, 0, 300)
    speech = band_energy(samples, sample_rate, 300, 3400)
    high = band_energy(samples, sample_rate, 3400, 8000)
    return {
        "path": str(path),
        "sample_rate": sample_rate,
        "channels": channels,
        "duration": len(samples) / sample_rate,
        "RMS": rms,
        "peak": peak,
        "peak_dbfs": 20 * math.log10(max(peak, 1) / 32768),
        "clipping_count": sum(1 for value in abs_values if value >= 32700),
        "clipping_ratio": sum(1 for value in abs_values if value >= 32700) / len(samples),
        "DC_offset": sum(samples) / len(samples),
        "zero_crossing_rate": zero_crossing_rate(samples, sample_rate),
        "spectral_energy_low_0_300Hz": low,
        "spectral_energy_speech_300_3400Hz": speech,
        "spectral_energy_high_3400_8000Hz": high,
        "speech_band_to_high_band_ratio": speech / high if high > 0 else None,
        "speech_band_to_low_band_ratio": speech / low if low > 0 else None,
        "estimated_snr_speech_to_noise_bands": speech / (low + high) if (low + high) > 0 else None,
    }


def classify_noise(raw_report: dict[str, object], wav_report: dict[str, object]) -> list[str]:
    labels: list[str] = []
    clipping_ratio = float(wav_report.get("clipping_ratio", 0.0) or 0.0)
    if clipping_ratio > 0.001:
        labels.append("clipping")
    if float(wav_report.get("speech_band_to_high_band_ratio") or 999.0) < 2.0:
        labels.append("hiss_high_band_noise")
    if float(wav_report.get("speech_band_to_low_band_ratio") or 999.0) < 2.0:
        labels.append("hum_or_low_frequency_rumble")
    if float(wav_report.get("zero_crossing_rate", 0.0) or 0.0) > 3000:
        labels.append("robotic_or_metallic_high_zcr")
    if int(raw_report.get("max_consecutive_0_bits", 0) or 0) > 512 or int(raw_report.get("max_consecutive_1_bits", 0) or 0) > 512:
        labels.append("pop_click_or_discontinuity_long_bit_run")
    if float(raw_report.get("repeated_block_ratio", 0.0) or 0.0) > 0.01:
        labels.append("discontinuity_or_repeated_blocks")
    if not labels:
        labels.append("no_single_dominant_noise_type")
    return labels


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze PDM raw and decoded WAV noise profile.")
    parser.add_argument("--raw", required=True)
    parser.add_argument("--wav", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--pdm-clock-hz", type=int, default=PDM_CLOCK_HZ)
    args = parser.parse_args()

    raw_report = analyze_raw(Path(args.raw).expanduser().resolve(), args.pdm_clock_hz)
    wav_report = analyze_wav(Path(args.wav).expanduser().resolve())
    report = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "raw_pdm": raw_report,
        "pcm_wav": wav_report,
        "noise_classification": classify_noise(raw_report, wav_report),
    }
    out = Path(args.out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"noise_profile_report={out}")
    print(f"classification={','.join(report['noise_classification'])}")
    print(
        "pcm="
        f"peak_dbfs={wav_report.get('peak_dbfs'):.2f} "
        f"clipping_ratio={wav_report.get('clipping_ratio'):.6f} "
        f"speech_to_high={wav_report.get('speech_band_to_high_band_ratio')}"
    )


if __name__ == "__main__":
    main()
