# PDM Audio Lab

一个完全本地运行的 PDM 语音解码和可视化调参工具。它把数字 MEMS 麦克风采集的无文件头 `.pdm` 位流转换为普通播放器可直接播放的 PCM WAV，并提供波形对比、滤波、降噪和 AGC 实验界面。

> A local-first PDM-to-WAV decoder and visual audio-processing lab based on STMicroelectronics OpenPDM2PCM.

## 这个工具是做什么的

PDM 麦克风输出的是高速 1-bit 脉冲密度数据，不是可直接播放的音频文件。本工具完成以下转换：

```text
raw byte-packed PDM
→ 合同和数据完整性检查
→ Open_PDM_Filter_128 抽取和滤波
→ 16-bit mono PCM
→ WAV 文件
→ 可选去周期干扰、带通、Notch、FFmpeg 降噪、AGC 和 RNNoise
```

它适合：

- 验证 ESP32、RP2040 或其他 MCU 采集到的原始 PDM 是否有效。
- 把 `.pdm` 转换为 8–16 kHz、16-bit、mono WAV 供人耳试听或 ASR 前处理。
- 对比 PDM 时钟、音量、HP/LP、周期噪声减除、Notch、降噪和 AGC 参数。
- 保留原始 PDM，每次调参产生新的独立运行记录，避免覆盖原数据。

它不会连接云端、不运行 ASR、不上传录音，也不控制任何硬件。服务器默认只监听 `127.0.0.1`。

## 已验证的 PDM 输入格式

| 参数 | 默认值 |
| --- | --- |
| 文件格式 | 无文件头、mono、byte-packed PDM |
| 位顺序 | MSB first，每字节 bit7 first |
| 极性 | normal |
| PDM 时钟 | 2.048 MHz |
| Decimation | 128 |
| PCM 输出 | 16 kHz / mono / signed 16-bit little-endian |
| 原始速率 | 256,000 bytes/s |

可视化工具允许把 PDM 时钟按 128 kHz 的整数档在 1.024–2.048 MHz 之间重新解释，对应 8–16 kHz PCM。如果你的采集格式不同，请不要直接套用默认参数。

## 快速开始

需要：

- Python 3.10+
- C 编译器：macOS 可用 Xcode Command Line Tools，Linux 可用 GCC/Clang
- FFmpeg（仅增强处理和可视化的第二轨 WAV 需要）

### 直接转换

```bash
python3 pdm_to_wav.py input.pdm
```

默认会在输入文件旁生成 `input.wav`、`input.pcm` 和 `decode_report.json`。

指定输出与参数：

```bash
python3 pdm_to_wav.py input.pdm \
  -o output/decoded.wav \
  --pdm-clock-hz 2048000 \
  --volume 8 \
  --hp-hz 50 \
  --lp-hz 6500
```

### 打开可视化工具

```bash
python3 server.py
```

然后打开 [http://127.0.0.1:8771](http://127.0.0.1:8771)，或在 macOS 中双击 `start.command`。

界面会生成两条可对比播放的 WAV：

1. `decoded_openpdm.wav`：OpenPDM 原始解码。
2. `processed_audio.wav`：按当前参数做噪声与频段处理。

每次处理还会生成 JSON 报告，记录输入 SHA-256、参数、WAV 格式、时长与输出路径。

## 可选 RNNoise

仓库不携带某一平台的 `rnnoise_demo` 二进制。安装 RNNoise 后，通过环境变量告诉工具可执行文件位置：

```bash
PDM_RNNOISE_DEMO=/path/to/rnnoise_demo python3 server.py
```

如果 RNNoise 不可用，界面会明确标记，不会静默降级或伪装成已执行。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试会生成临时 PDM、编译 OpenPDM 解码器、验证 WAV 格式，并确认全 0 PDM 会被拒绝。仓库不包含真实录音或私有黄金样本。

## 依赖与许可证

PDM 抽取使用 STMicroelectronics OpenPDM2PCM，对应源文件保留了原 Apache-2.0 版权声明。本仓库整体以 Apache-2.0 发布，详见 `LICENSE` 和 `NOTICE`。
