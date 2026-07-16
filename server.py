#!/usr/bin/env python3
"""Local-only visual lab for PDM decoding and optional audio enhancement."""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import uuid
import wave
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse


ROOT = Path(__file__).resolve().parent
STATIC_ROOT = ROOT / "pdm_visual"
WORKSPACE = Path(os.environ.get("PDM_VISUAL_WORKSPACE", ROOT / "workspace")).resolve()
VENDOR = ROOT / "pipeline"
PIPELINE = VENDOR / "pdm05_pipeline"
RNNOISE_DEMO = Path(
    os.environ.get("PDM_RNNOISE_DEMO", ROOT / "tools" / "rnnoise_demo")
).expanduser().resolve()
sys.path.insert(0, str(VENDOR))

MAX_UPLOAD_BYTES = 64 * 1024 * 1024
MAX_JSON_BYTES = 64 * 1024
RUN_LOCK = threading.Lock()
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
NOISE_CHOICES = {"none", "afftdn_15db", "afftdn_20db", "afftdn_25db", "anlmdn", "rnnoise"}
BYTES_PER_SECOND = 256_000
CAPTURE_CONTRACT = {
    "spi_mode": 0,
    "pdm_clock_hz": 2_048_000,
    "bit_order": "msb_first",
    "byte_packing": "bit7_first",
    "raw_format": "mono_byte_packed_pdm_no_header",
}

BASELINE_PARAMETERS = {
    "volume": 8,
    "lp_hz": 6500,
    "hp_hz": 50,
    "shift": 0,
    "pdm_clock_hz": 2048000,
    "decimation": 128,
    "pcm_rate_hz": 16000,
    "periodic_hum": True,
    "periodic_hum_hz": 62.5,
    "periodic_hum_strength": 0.65,
    "bandpass_low_hz": 150,
    "bandpass_high_hz": 5000,
    "notch": "none",
    "noise_suppression": "none",
    "agc": False,
    "target_rms_dbfs": -18.0,
    "peak_dbfs": -3.0,
}


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class PdmContractError(ValueError):
    def __init__(self, message: str, report: dict | None = None) -> None:
        super().__init__(message)
        self.report = report


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def json_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def json_read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_pdm_upload(raw_path: Path, metadata: dict) -> dict:
    raw_path = Path(raw_path)
    expected_bytes = int(round(float(metadata["duration_s"]) * BYTES_PER_SECOND))
    for key, expected in CAPTURE_CONTRACT.items():
        if metadata.get(key) != expected:
            raise PdmContractError(f"{key} must be {expected!r}")

    data = raw_path.read_bytes()
    byte_count = len(data)
    one_bits = sum(value.bit_count() for value in data)
    density = one_bits * 1000 / (byte_count * 8) if byte_count else 0.0
    windows = [
        sum(value.bit_count() for value in data[offset : offset + 4096])
        * 1000
        / (len(data[offset : offset + 4096]) * 8)
        for offset in range(0, byte_count, 4096)
        if data[offset : offset + 4096]
    ]
    failures = []
    if byte_count != expected_bytes:
        failures.append("payload_length_mismatch")
    if data and all(value == 0 for value in data):
        failures.append("payload_all_zero")
    if data and all(value == 0xFF for value in data):
        failures.append("payload_all_ff")
    if not data or density <= 50 or density >= 950:
        failures.append("one_density_extreme")

    report = {
        "status": "failed" if failures else "ok",
        "contract": {**CAPTURE_CONTRACT, "expected_bytes_per_second": BYTES_PER_SECOND},
        "payload_bytes_expected": expected_bytes,
        "payload_bytes_received": byte_count,
        "payload_complete": byte_count == expected_bytes,
        "sha256": sha256(raw_path),
        "one_density_permille": density,
        "window_density_min_permille": min(windows) if windows else None,
        "window_density_max_permille": max(windows) if windows else None,
        "all_zero": bool(data) and all(value == 0 for value in data),
        "all_ff": bool(data) and all(value == 0xFF for value in data),
        "valid_for_decode": not failures,
    }
    if failures:
        report["failure_reasons"] = failures
        raise PdmContractError(", ".join(failures), report=report)
    return report


def rnnoise_capability() -> dict:
    available = RNNOISE_DEMO.is_file() and os.access(RNNOISE_DEMO, os.X_OK)
    return {
        "available": available,
        "backend": "rnnoise_demo",
        "path": str(RNNOISE_DEMO),
        "sha256": sha256(RNNOISE_DEMO) if available else None,
        "strict_no_fallback": True,
    }


def wav_info(path: Path) -> dict:
    with wave.open(str(path), "rb") as wav_file:
        frames = wav_file.getnframes()
        rate = wav_file.getframerate()
        return {
            "filename": path.name,
            "bytes": path.stat().st_size,
            "sha256": sha256(path),
            "sample_rate_hz": rate,
            "channels": wav_file.getnchannels(),
            "sample_width_bytes": wav_file.getsampwidth(),
            "frames": frames,
            "duration_s": frames / rate if rate else 0.0,
            "format": "wav_pcm_s16le",
        }


def safe_session(session_id: str) -> Path:
    if not SAFE_ID.fullmatch(session_id or ""):
        raise ApiError(400, "SESSION_INVALID", "实验 ID 不合法")
    session = (WORKSPACE / session_id).resolve()
    if session.parent != WORKSPACE:
        raise ApiError(400, "SESSION_INVALID", "实验目录越界")
    if not session.is_dir():
        raise ApiError(404, "SESSION_NOT_FOUND", "找不到该 PDM 实验")
    return session


def fixed_metadata(raw_bytes: int) -> dict:
    if raw_bytes <= 0:
        raise ApiError(422, "PDM_EMPTY", "PDM 文件为空")
    return {"duration_s": raw_bytes / BYTES_PER_SECOND, **CAPTURE_CONTRACT}


def translated_pipeline_error(text: str) -> str:
    replacements = {
        "payload_length_mismatch": "PDM 长度与 256000 bytes/s 合同不一致",
        "payload_all_zero": "PDM 全为 0",
        "payload_all_ff": "PDM 全为 FF",
        "one_density_extreme": "PDM one-density 异常",
    }
    result = text
    for code, message in replacements.items():
        result = result.replace(code, message)
    return result


def validate_number(payload: dict, key: str, low: float, high: float, *, integer: bool = False):
    try:
        value = int(payload[key]) if integer else float(payload[key])
    except (KeyError, TypeError, ValueError) as error:
        raise ApiError(400, "PARAMETER_INVALID", f"参数 {key} 不是有效数字") from error
    if not low <= value <= high:
        raise ApiError(400, "PARAMETER_OUT_OF_RANGE", f"参数 {key} 必须在 {low}..{high} 之间")
    return value


def validate_parameters(payload: dict) -> dict:
    merged = {**BASELINE_PARAMETERS, **(payload or {})}
    pdm_clock_hz = validate_number(merged, "pdm_clock_hz", 1024000, 2048000, integer=True)
    decimation = validate_number(merged, "decimation", 128, 128, integer=True)
    if pdm_clock_hz % 128000 != 0:
        raise ApiError(400, "PDM_CLOCK_UNSUPPORTED", "PDM 时钟必须对应 8kHz 到 16kHz 的整数 PCM 档位")
    pcm_rate_hz = pdm_clock_hz // decimation
    nyquist_hz = pcm_rate_hz // 2
    parameters = {
        "volume": validate_number(merged, "volume", 1, 128, integer=True),
        "lp_hz": validate_number(merged, "lp_hz", 500, 7900, integer=True),
        "hp_hz": validate_number(merged, "hp_hz", 0, 2000, integer=True),
        "shift": validate_number(merged, "shift", 0, 0, integer=True),
        "pdm_clock_hz": pdm_clock_hz,
        "decimation": decimation,
        "pcm_rate_hz": pcm_rate_hz,
        "periodic_hum": bool(merged.get("periodic_hum")),
        "periodic_hum_hz": validate_number(merged, "periodic_hum_hz", 20, 500),
        "periodic_hum_strength": validate_number(merged, "periodic_hum_strength", 0, 1.5),
        "bandpass_low_hz": validate_number(merged, "bandpass_low_hz", 20, 7000, integer=True),
        "bandpass_high_hz": validate_number(merged, "bandpass_high_hz", 100, 7900, integer=True),
        "notch": str(merged.get("notch", "none")).strip().lower() or "none",
        "noise_suppression": str(merged.get("noise_suppression", "none")),
        "agc": bool(merged.get("agc")),
        "target_rms_dbfs": validate_number(merged, "target_rms_dbfs", -40, -3),
        "peak_dbfs": validate_number(merged, "peak_dbfs", -12, 0),
    }
    if parameters["hp_hz"] >= parameters["lp_hz"]:
        raise ApiError(400, "DECODE_FILTER_INVALID", "OpenPDM HP 必须小于 LP")
    if parameters["lp_hz"] > nyquist_hz:
        raise ApiError(400, "DECODE_FILTER_NYQUIST", f"当前 PCM {pcm_rate_hz}Hz 时 LP 不能超过 {nyquist_hz}Hz")
    if parameters["bandpass_low_hz"] >= parameters["bandpass_high_hz"]:
        raise ApiError(400, "BANDPASS_INVALID", "带通下限必须小于上限")
    if parameters["bandpass_high_hz"] > nyquist_hz:
        raise ApiError(400, "BANDPASS_NYQUIST", f"当前 PCM {pcm_rate_hz}Hz 时带通上限不能超过 {nyquist_hz}Hz")
    if parameters["noise_suppression"] not in NOISE_CHOICES:
        raise ApiError(400, "NOISE_METHOD_INVALID", "不支持该降噪方法")
    if parameters["noise_suppression"] == "rnnoise" and not rnnoise_capability()["available"]:
        raise ApiError(503, "RNNOISE_UNAVAILABLE", "RNNoise 人声提取程序不可用，请检查本机工具文件")
    if parameters["notch"] != "none":
        try:
            frequencies = [float(item.strip()) for item in parameters["notch"].split(",") if item.strip()]
        except ValueError as error:
            raise ApiError(400, "NOTCH_INVALID", "Notch 频率必须用逗号分隔") from error
        if not frequencies or any(value < 20 or value > 7900 for value in frequencies):
            raise ApiError(400, "NOTCH_INVALID", "Notch 频率必须在 20..7900Hz")
        parameters["notch"] = ",".join(f"{value:g}" for value in frequencies)
    return parameters


def run_command(command: list[str], timeout: int = 300) -> dict:
    completed = subprocess.run(command, text=True, capture_output=True, timeout=timeout, check=False)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout)[-1500:]
        raise ApiError(500, "PIPELINE_FAILED", f"音频处理命令失败：{detail.strip()}")
    return {
        "returncode": completed.returncode,
        "stdout_tail": completed.stdout.splitlines()[-20:],
        "stderr_tail": completed.stderr.splitlines()[-20:],
    }


def next_run_dir(session: Path) -> tuple[str, Path]:
    runs = session / "runs"
    runs.mkdir(exist_ok=True)
    with RUN_LOCK:
        numbers = [int(match.group(1)) for path in runs.iterdir() if (match := re.fullmatch(r"run_(\d+)", path.name))]
        number = max(numbers, default=0) + 1
        run_id = f"run_{number:03d}"
        run_dir = runs / run_id
        run_dir.mkdir()
    return run_id, run_dir


def media_url(session_id: str, run_id: str, filename: str) -> str:
    return f"/media/{quote(session_id)}/runs/{quote(run_id)}/{quote(filename)}"


def process_session(session_id: str, raw_parameters: dict) -> dict:
    session = safe_session(session_id)
    original = session / "original.pdm"
    if not original.is_file():
        raise ApiError(409, "PDM_MISSING", "实验目录缺少 original.pdm")
    parameters = validate_parameters(raw_parameters)
    run_id, run_dir = next_run_dir(session)
    decoded = run_dir / "decoded_openpdm.wav"
    decode_report = run_dir / "decode_report.json"
    processed = run_dir / "processed_audio.wav"
    processing_report = run_dir / "processing_report.json"
    manifest_path = run_dir / "run_manifest.json"

    try:
        decode_command = [
            sys.executable,
            str(ROOT / "pdm_to_wav.py"),
            str(original),
            "--out-dir",
            str(run_dir),
            "--output-wav",
            str(decoded),
            "--report-name",
            decode_report.name,
            "--pdm-clock-hz",
            str(parameters["pdm_clock_hz"]),
            "--decimation",
            str(parameters["decimation"]),
            "--pcm-rate-hz",
            str(parameters["pcm_rate_hz"]),
            "--bit-order",
            "msb_first",
            "--byte-packing",
            "bit7_first",
            "--polarity",
            "normal",
            "--volume",
            str(parameters["volume"]),
            "--shift",
            str(parameters["shift"]),
            "--lp-hz",
            str(parameters["lp_hz"]),
            "--hp-hz",
            str(parameters["hp_hz"]),
        ]
        decode_execution = run_command(decode_command)

        enhance_command = [
            sys.executable,
            str(PIPELINE / "enhance_voice_from_decoded_wav.py"),
            str(decoded),
            "--output-wav",
            str(processed),
            "--report",
            str(processing_report),
            "--notch",
            parameters["notch"],
            "--bandpass",
            f"{parameters['bandpass_low_hz']}-{parameters['bandpass_high_hz']}",
            "--noise-suppression",
            parameters["noise_suppression"],
            "--periodic-hum-hz",
            str(parameters["periodic_hum_hz"] if parameters["periodic_hum"] else 0),
            "--periodic-hum-strength",
            str(parameters["periodic_hum_strength"]),
            "--target-rms-dbfs",
            str(parameters["target_rms_dbfs"]),
            "--peak-dbfs",
            str(parameters["peak_dbfs"]),
            "--periodic-hum" if parameters["periodic_hum"] else "--no-periodic-hum",
            "--agc" if parameters["agc"] else "--no-agc",
            "--no-asr",
        ]
        if parameters["noise_suppression"] == "rnnoise":
            enhance_command.extend(["--rnnoise-demo", str(RNNOISE_DEMO)])
        enhance_execution = run_command(enhance_command)

        decoded_info = wav_info(decoded)
        processed_info = wav_info(processed)
        expected_duration = original.stat().st_size / (parameters["pdm_clock_hz"] / 8)
        expected_rates = {"decoded": parameters["pcm_rate_hz"], "processed": 16000}
        for label, info in (("decoded", decoded_info), ("processed", processed_info)):
            if info["sample_rate_hz"] != expected_rates[label] or info["channels"] != 1 or info["sample_width_bytes"] != 2:
                raise ApiError(500, "WAV_FORMAT_INVALID", f"{label} WAV 格式与生成前参数不一致")
            if abs(info["duration_s"] - expected_duration) > 0.002:
                raise ApiError(500, "WAV_DURATION_INVALID", f"{label} WAV 时长与 PDM 不一致")

        manifest = {
            "status": "complete",
            "created_at": now_iso(),
            "session_id": session_id,
            "run_id": run_id,
            "parameters": parameters,
            "fixed_capture_contract": {**CAPTURE_CONTRACT, "bytes_per_second": BYTES_PER_SECOND},
            "selected_decode_contract": {
                "pdm_clock_hz": parameters["pdm_clock_hz"],
                "decimation": parameters["decimation"],
                "pcm_rate_hz": parameters["pcm_rate_hz"],
                "raw_bytes_per_second": parameters["pdm_clock_hz"] // 8,
            },
            "original_pdm": {
                "bytes": original.stat().st_size,
                "sha256": sha256(original),
                "preserved": True,
            },
            "decoded": decoded_info,
            "processed": processed_info,
            "execution": {
                "decode": decode_execution,
                "enhance": enhance_execution,
            },
            "scope": {
                "local_only": True,
                "remote_called": False,
                "asr_called": False,
                "image_generation_called": False,
                "gcode_generation_called": False,
            },
        }
        json_write(manifest_path, manifest)
    except Exception as error:
        json_write(
            manifest_path,
            {
                "status": "failed",
                "created_at": now_iso(),
                "session_id": session_id,
                "run_id": run_id,
                "parameters": parameters,
                "error": str(error),
                "no_fake_success": True,
            },
        )
        raise

    return {
        "session_id": session_id,
        "run_id": run_id,
        "parameters": parameters,
        "decoded": {**decoded_info, "url": media_url(session_id, run_id, decoded.name)},
        "processed": {**processed_info, "url": media_url(session_id, run_id, processed.name)},
        "decode_report_url": media_url(session_id, run_id, decode_report.name),
        "processing_report_url": media_url(session_id, run_id, processing_report.name),
        "manifest_url": media_url(session_id, run_id, manifest_path.name),
    }


def session_snapshot(session: Path) -> dict:
    import_report_path = session / "import_report.json"
    report = json_read(import_report_path) if import_report_path.is_file() else {}
    runs = []
    runs_root = session / "runs"
    if runs_root.is_dir():
        for run_dir in sorted(runs_root.glob("run_*"), reverse=True):
            manifest_path = run_dir / "run_manifest.json"
            if not manifest_path.is_file():
                continue
            manifest = json_read(manifest_path)
            item = {
                "run_id": run_dir.name,
                "status": manifest.get("status"),
                "created_at": manifest.get("created_at"),
                "parameters": {**BASELINE_PARAMETERS, **manifest.get("parameters", {})},
            }
            if manifest.get("status") == "complete":
                item["decoded"] = {
                    **manifest["decoded"],
                    "url": media_url(session.name, run_dir.name, "decoded_openpdm.wav"),
                }
                item["processed"] = {
                    **manifest["processed"],
                    "url": media_url(session.name, run_dir.name, "processed_audio.wav"),
                }
                item["manifest_url"] = media_url(session.name, run_dir.name, "run_manifest.json")
                item["decode_report_url"] = media_url(session.name, run_dir.name, "decode_report.json")
                item["processing_report_url"] = media_url(session.name, run_dir.name, "processing_report.json")
            else:
                item["error"] = manifest.get("error", "处理失败")
            runs.append(item)
    return {"session_id": session.name, "import_report": report, "runs": runs}


class Handler(BaseHTTPRequestHandler):
    server_version = "PdmAudioLab/1.0"

    def log_message(self, fmt: str, *args) -> None:
        print(f"[{self.log_date_time_string()}] {fmt % args}")

    def send_json(self, status: int, payload: dict) -> None:
        body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, content_type: str | None = None) -> None:
        if not path.is_file():
            raise ApiError(404, "FILE_NOT_FOUND", "文件不存在")
        size = path.stat().st_size
        start = 0
        end = size - 1
        range_header = self.headers.get("Range", "")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not match:
                raise ApiError(416, "RANGE_INVALID", "无效的音频 Range")
            if match.group(1):
                start = int(match.group(1))
            if match.group(2):
                end = int(match.group(2))
            if start > end or end >= size:
                raise ApiError(416, "RANGE_INVALID", "音频 Range 超出文件")
        length = end - start + 1
        self.send_response(206 if range_header else 200)
        self.send_header("Content-Type", content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        if range_header:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining:
                chunk = handle.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def body_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise ApiError(400, "CONTENT_LENGTH_INVALID", "Content-Length 无效") from error
        if length <= 0 or length > MAX_JSON_BYTES:
            raise ApiError(413, "JSON_SIZE_INVALID", "JSON 请求大小无效")
        try:
            return json.loads(self.rfile.read(length))
        except json.JSONDecodeError as error:
            raise ApiError(400, "JSON_INVALID", "JSON 格式错误") from error

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/api/health":
                self.send_json(
                    200,
                    {
                        "ok": True,
                        "service": "pdm-audio-lab",
                        "workspace": str(WORKSPACE),
                        "capabilities": {"rnnoise": rnnoise_capability()},
                    },
                )
                return
            if parsed.path == "/api/baseline":
                self.send_json(200, {"ok": True, "parameters": BASELINE_PARAMETERS})
                return
            if parsed.path == "/api/session":
                session_id = parse_qs(parsed.query).get("id", [""])[0]
                self.send_json(200, {"ok": True, "session": session_snapshot(safe_session(session_id))})
                return
            if parsed.path.startswith("/media/"):
                parts = [unquote(item) for item in parsed.path.split("/") if item][1:]
                if len(parts) != 4 or parts[1] != "runs" or not all(SAFE_ID.fullmatch(item) for item in parts[:3]):
                    raise ApiError(400, "MEDIA_PATH_INVALID", "产物路径不合法")
                session = safe_session(parts[0])
                target = (session / "runs" / parts[2] / parts[3]).resolve()
                if not target.is_relative_to(session):
                    raise ApiError(400, "MEDIA_PATH_INVALID", "产物路径越界")
                self.send_file(target)
                return
            static_name = "index.html" if parsed.path in ("", "/") else parsed.path.lstrip("/")
            target = (STATIC_ROOT / static_name).resolve()
            if not target.is_relative_to(STATIC_ROOT):
                raise ApiError(400, "STATIC_PATH_INVALID", "静态路径越界")
            self.send_file(target)
        except ApiError as error:
            self.send_json(error.status, {"ok": False, "error": error.code, "message": error.message})
        except Exception as error:
            self.send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "message": str(error)})

    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/api/import":
                self.handle_import(parsed)
                return
            if parsed.path == "/api/process":
                body = self.body_json()
                result = process_session(str(body.get("session_id", "")), body.get("parameters") or {})
                self.send_json(200, {"ok": True, "run": result})
                return
            raise ApiError(404, "API_NOT_FOUND", "接口不存在")
        except ApiError as error:
            self.send_json(error.status, {"ok": False, "error": error.code, "message": error.message})
        except PdmContractError as error:
            self.send_json(422, {"ok": False, "error": "PDM_CONTRACT_INVALID", "message": translated_pipeline_error(str(error))})
        except Exception as error:
            self.send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "message": str(error)})

    def handle_import(self, parsed) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise ApiError(400, "CONTENT_LENGTH_INVALID", "PDM 文件大小无效") from error
        if length <= 0:
            raise ApiError(422, "PDM_EMPTY", "PDM 文件为空")
        if length > MAX_UPLOAD_BYTES:
            raise ApiError(413, "PDM_TOO_LARGE", "PDM 文件超过 64 MiB")
        filename = unquote(parse_qs(parsed.query).get("filename", ["original.pdm"])[0])
        if Path(filename).suffix.lower() != ".pdm":
            raise ApiError(415, "PDM_EXTENSION_REQUIRED", "只允许导入 .pdm 文件")
        session_id = f"pdm_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        session = WORKSPACE / session_id
        session.mkdir(parents=True)
        original = session / "original.pdm"
        temporary = session / ".uploading.pdm"
        remaining = length
        with temporary.open("wb") as handle:
            while remaining:
                chunk = self.rfile.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ApiError(400, "UPLOAD_TRUNCATED", "PDM 上传中断")
                handle.write(chunk)
                remaining -= len(chunk)
        os.replace(temporary, original)
        try:
            capture = validate_pdm_upload(original, fixed_metadata(length))
            report = {
                **capture,
                "session_id": session_id,
                "source_filename": Path(filename).name,
                "imported_at": now_iso(),
                "duration_derivation": {
                    "raw_bytes": length,
                    "bytes_per_second": BYTES_PER_SECOND,
                    "duration_s": length / BYTES_PER_SECOND,
                },
                "original_preserved": True,
            }
            json_write(session / "import_report.json", report)
        except PdmContractError as error:
            report = error.report or {}
            report.update(
                {
                    "status": "failed",
                    "session_id": session_id,
                    "source_filename": Path(filename).name,
                    "imported_at": now_iso(),
                    "error": translated_pipeline_error(str(error)),
                    "original_preserved": True,
                }
            )
            json_write(session / "import_report.json", report)
            raise ApiError(422, "PDM_CONTRACT_INVALID", f"{report['error']}；实验 ID {session_id}")
        self.send_json(
            201,
            {
                "ok": True,
                "session": {
                    "session_id": session_id,
                    "source_filename": Path(filename).name,
                    "capture": report,
                    "runs": [],
                },
            },
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Local PDM to WAV visual lab")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PDM_VISUAL_PORT", "8771")))
    args = parser.parse_args()
    if args.host not in ("127.0.0.1", "localhost"):
        raise SystemExit("为保护原始语音，只允许监听 127.0.0.1")
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"PDM Audio Lab: http://{args.host}:{args.port}")
    print(f"Workspace: {WORKSPACE}")
    server.serve_forever()


if __name__ == "__main__":
    main()
