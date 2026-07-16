from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import wave
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server import PdmContractError, fixed_metadata, validate_pdm_upload


class PdmAudioLabSmokeTest(unittest.TestCase):
    def test_cli_builds_playable_16k_mono_wav(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdm-audio-lab-") as temporary:
            root = Path(temporary)
            raw = root / "synthetic.pdm"
            raw.write_bytes(bytes([0xAA, 0x55, 0xCC, 0x33]) * 8000)
            output = root / "decoded.wav"
            completed = subprocess.run(
                [sys.executable, str(ROOT / "pdm_to_wav.py"), str(raw), "-o", str(output)],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue(output.is_file())
            with wave.open(str(output), "rb") as wav_file:
                self.assertEqual(wav_file.getframerate(), 16000)
                self.assertEqual(wav_file.getnchannels(), 1)
                self.assertEqual(wav_file.getsampwidth(), 2)
                self.assertEqual(wav_file.getnframes(), raw.stat().st_size // 16)
            report = json.loads((root / "decode_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["parameters"]["pdm_clock_hz"], 2048000)
            self.assertEqual(report["parameters"]["pcm_rate_hz"], 16000)

    def test_contract_accepts_balanced_pdm_and_rejects_all_zero(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdm-audio-contract-") as temporary:
            root = Path(temporary)
            valid = root / "valid.pdm"
            valid.write_bytes(bytes([0xAA, 0x55]) * 16000)
            report = validate_pdm_upload(valid, fixed_metadata(valid.stat().st_size))
            self.assertEqual(report["status"], "ok")
            self.assertAlmostEqual(report["one_density_permille"], 500.0)

            invalid = root / "invalid.pdm"
            invalid.write_bytes(bytes(32000))
            with self.assertRaises(PdmContractError):
                validate_pdm_upload(invalid, fixed_metadata(invalid.stat().st_size))

    def test_visual_server_imports_and_processes_pdm(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with tempfile.TemporaryDirectory(prefix="pdm-audio-server-") as temporary:
            env = {**os.environ, "PDM_VISUAL_WORKSPACE": str(Path(temporary) / "workspace")}
            process = subprocess.Popen(
                [sys.executable, str(ROOT / "server.py"), "--port", str(port)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            base = f"http://127.0.0.1:{port}"
            try:
                for _ in range(100):
                    try:
                        with urllib.request.urlopen(f"{base}/api/health", timeout=1) as response:
                            health = json.loads(response.read())
                            if health.get("ok"):
                                break
                    except (OSError, urllib.error.URLError):
                        time.sleep(0.05)
                else:
                    self.fail("visual server did not become ready")

                pdm_bytes = bytes([0xAA, 0x55, 0xCC, 0x33]) * 8000
                request = urllib.request.Request(
                    f"{base}/api/import?filename=synthetic.pdm",
                    data=pdm_bytes,
                    headers={"Content-Type": "application/octet-stream"},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=30) as response:
                    imported = json.loads(response.read())
                session_id = imported["session"]["session_id"]
                body = json.dumps({"session_id": session_id, "parameters": {}}).encode()
                request = urllib.request.Request(
                    f"{base}/api/process",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=120) as response:
                    result = json.loads(response.read())
                self.assertTrue(result["ok"])
                self.assertEqual(result["run"]["decoded"]["sample_rate_hz"], 16000)
                self.assertEqual(result["run"]["processed"]["sample_rate_hz"], 16000)
                self.assertEqual(result["run"]["run_id"], "run_001")
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                if process.stdout is not None:
                    process.stdout.close()


if __name__ == "__main__":
    unittest.main()
