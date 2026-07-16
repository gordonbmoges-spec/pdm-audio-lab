#!/usr/bin/env python3
"""Generate WAV from PDM using selected pre-decode clock parameters."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parent
VENDOR = ROOT / "pipeline"
sys.path.insert(0, str(VENDOR))

from pdm05_pipeline import decode_real_pdm_openpdm as openpdm  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="按生成前参数调用 OpenPDM2PCM")
    parser.add_argument("raw_path")
    parser.add_argument("--out-dir")
    parser.add_argument("-o", "--output-wav")
    parser.add_argument("--report-name", default="decode_report.json")
    parser.add_argument("--pdm-clock-hz", type=int, default=2048000)
    parser.add_argument("--decimation", type=int, default=128)
    parser.add_argument("--pcm-rate-hz", type=int)
    parser.add_argument("--bit-order", default="msb_first")
    parser.add_argument("--byte-packing", default="bit7_first")
    parser.add_argument("--polarity", default="normal")
    parser.add_argument("--volume", type=int, default=8)
    parser.add_argument("--shift", type=int, default=0)
    parser.add_argument("--lp-hz", type=int, default=6500)
    parser.add_argument("--hp-hz", type=int, default=50)
    args = parser.parse_args()

    if args.pcm_rate_hz is None:
        args.pcm_rate_hz = args.pdm_clock_hz // args.decimation
    if not 1024000 <= args.pdm_clock_hz <= 2048000 or args.pdm_clock_hz % 128000 != 0:
        raise ValueError("pdm_clock_hz must map to an integer PCM rate from 8kHz to 16kHz")
    if args.decimation != 128:
        raise ValueError("this tool keeps the verified Open_PDM_Filter_128 path")
    if args.pcm_rate_hz != args.pdm_clock_hz // args.decimation:
        raise ValueError("pcm_rate_hz must equal pdm_clock_hz / decimation")
    if args.bit_order != "msb_first" or args.byte_packing != "bit7_first" or args.polarity != "normal":
        raise ValueError("only the verified msb_first/bit7_first/normal contract is supported")
    if args.shift != 0:
        raise ValueError("the verified OpenPDM wrapper currently supports shift=0 only")
    if args.lp_hz > args.pcm_rate_hz // 2 or args.hp_hz >= args.lp_hz:
        raise ValueError("HP/LP are invalid for the selected PCM Nyquist limit")

    raw_path = Path(args.raw_path).expanduser().resolve()
    wav_path = (
        Path(args.output_wav).expanduser().resolve()
        if args.output_wav
        else raw_path.with_suffix(".wav")
    )
    out_dir = (
        Path(args.out_dir).expanduser().resolve()
        if args.out_dir
        else wav_path.parent
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    pcm_path = out_dir / f"{wav_path.stem}.pcm"
    report_path = out_dir / args.report_name

    exe, build_command = openpdm.compile_decoder()
    decode_command = [
        exe,
        raw_path,
        pcm_path,
        args.pcm_rate_hz,
        args.decimation,
        args.volume,
        args.lp_hz,
        args.hp_hz,
    ]
    completed = openpdm.run_cmd(decode_command, timeout=240, check=True)
    openpdm.write_wav_from_pcm(pcm_path, wav_path, args.pcm_rate_hz)
    stats = openpdm.wav_stats(wav_path)

    report = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "decoder": "OpenPDM2PCM/Open_PDM_Filter_128",
        "source": "verified_vendor_openpdm",
        "raw_path": str(raw_path),
        "raw_bytes": raw_path.stat().st_size,
        "parameters": {
            "pdm_clock_hz": args.pdm_clock_hz,
            "decimation": args.decimation,
            "pcm_rate_hz": args.pcm_rate_hz,
            "bit_order": args.bit_order,
            "byte_packing": args.byte_packing,
            "polarity": args.polarity,
            "volume": args.volume,
            "shift": args.shift,
            "lp_hz": args.lp_hz,
            "hp_hz": args.hp_hz,
        },
        "build_command": build_command,
        "decode_command": [str(item) for item in decode_command],
        "decode_stderr_tail": completed.stderr.splitlines()[-20:],
        "openpdm": openpdm.parse_key_values(completed.stderr),
        "wav_stats": stats,
        "outputs": {"pcm_path": str(pcm_path), "wav_path": str(wav_path)},
        "scope": "local_only_no_asr_no_remote",
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
