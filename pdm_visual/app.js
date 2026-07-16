const state = {
  baseline: null,
  session: null,
  currentRun: null,
  busy: false,
};

const $ = (id) => document.getElementById(id);

function setStatus(title, detail, tone = "idle") {
  $("statusTitle").textContent = title;
  $("statusDetail").textContent = detail;
  $("statusbar").dataset.tone = tone;
}

function setBusy(busy, text = "处理中") {
  state.busy = busy;
  $("busyOverlay").hidden = !busy;
  $("busyText").textContent = text;
  document.querySelectorAll("button, input, select").forEach((element) => {
    if (element.id === "processButton" && !state.session) return;
    element.disabled = busy;
  });
  $("processButton").disabled = busy || !state.session;
}

async function apiJson(url, options = {}) {
  const response = await fetch(url, options);
  const payload = await response.json();
  if (!response.ok || payload.ok === false) throw new Error(payload.message || payload.error || `HTTP ${response.status}`);
  return payload;
}

function shortHash(value) {
  return value ? `${value.slice(0, 10)}…${value.slice(-6)}` : "-";
}

function number(value, digits = 2) {
  return Number(value || 0).toLocaleString("zh-CN", { maximumFractionDigits: digits });
}

function collectParameters() {
  return {
    volume: Number($("volume").value),
    shift: Number($("shift").value),
    pdm_clock_hz: Number($("pdmClockHz").value),
    decimation: Number($("decimation").value),
    hp_hz: Number($("hpHz").value),
    lp_hz: Number($("lpHz").value),
    periodic_hum: $("periodicHum").checked,
    periodic_hum_hz: Number($("humHz").value),
    periodic_hum_strength: Number($("humStrength").value),
    bandpass_low_hz: Number($("bandLow").value),
    bandpass_high_hz: Number($("bandHigh").value),
    notch: $("notch").value.trim() || "none",
    noise_suppression: $("noiseSuppression").value,
    agc: $("agc").checked,
    target_rms_dbfs: Number($("targetRms").value),
    peak_dbfs: Number($("peakDbfs").value),
  };
}

function fillParameters(parameters) {
  const p = { ...(state.baseline || {}), ...(parameters || {}) };
  $("volume").value = p.volume;
  $("volumeValue").textContent = p.volume;
  $("shift").value = p.shift;
  $("pdmClockHz").value = String(p.pdm_clock_hz);
  $("decimation").value = String(p.decimation);
  $("pcmRateValue").textContent = `${number(p.pdm_clock_hz / p.decimation, 0)} Hz`;
  $("hpHz").value = p.hp_hz;
  $("lpHz").value = p.lp_hz;
  $("periodicHum").checked = p.periodic_hum;
  $("humHz").value = p.periodic_hum_hz;
  $("humStrength").value = p.periodic_hum_strength;
  $("humStrengthValue").textContent = p.periodic_hum_strength;
  $("bandLow").value = p.bandpass_low_hz;
  $("bandHigh").value = p.bandpass_high_hz;
  $("notch").value = p.notch;
  $("noiseSuppression").value = p.noise_suppression;
  $("agc").checked = p.agc;
  $("targetRms").value = p.target_rms_dbfs;
  $("peakDbfs").value = p.peak_dbfs;
}

function renderCapture() {
  const capture = state.session?.import_report || state.session?.capture;
  if (!capture) return;
  const cells = $("captureGrid").querySelectorAll("strong");
  cells[0].textContent = number(capture.payload_bytes_received || capture.bytes || capture.duration_derivation?.raw_bytes, 0);
  cells[1].textContent = `${number(capture.duration_derivation?.duration_s, 3)} s`;
  cells[2].textContent = `${number(capture.one_density_permille, 3)}‰`;
  cells[3].textContent = shortHash(capture.sha256);
  $("fileLabel").textContent = capture.source_filename || "original.pdm";
  $("fileMeta").textContent = `${capture.raw_format || "mono_byte_packed_pdm_no_header"}`;
}

async function drawWaveform(canvas, url, color) {
  const response = await fetch(url, { cache: "no-store" });
  if (!response.ok) throw new Error(`波形读取失败 HTTP ${response.status}`);
  const arrayBuffer = await response.arrayBuffer();
  const audioContext = new (window.AudioContext || window.webkitAudioContext)();
  const audioBuffer = await audioContext.decodeAudioData(arrayBuffer.slice(0));
  const samples = audioBuffer.getChannelData(0);
  const context = canvas.getContext("2d");
  const width = canvas.width;
  const height = canvas.height;
  context.clearRect(0, 0, width, height);
  context.fillStyle = "#f3f6f6";
  context.fillRect(0, 0, width, height);
  context.strokeStyle = "#d4dcde";
  context.lineWidth = 1;
  context.beginPath();
  context.moveTo(0, height / 2);
  context.lineTo(width, height / 2);
  context.stroke();
  const block = Math.max(1, Math.floor(samples.length / width));
  context.strokeStyle = color;
  context.lineWidth = 1.4;
  context.beginPath();
  for (let x = 0; x < width; x += 1) {
    let min = 1;
    let max = -1;
    const start = x * block;
    const end = Math.min(samples.length, start + block);
    for (let index = start; index < end; index += 1) {
      min = Math.min(min, samples[index]);
      max = Math.max(max, samples[index]);
    }
    context.moveTo(x, (1 + min) * height / 2);
    context.lineTo(x, (1 + max) * height / 2);
  }
  context.stroke();
  await audioContext.close();
}

function renderAudioInfo(prefix, info) {
  $(`${prefix}Badge`).textContent = `${number(info.duration_s, 3)}s · ${number(info.bytes, 0)}B`;
  const cells = $(`${prefix}Stats`).querySelectorAll("span");
  cells[0].textContent = `${number(info.sample_rate_hz, 0)} Hz`;
  cells[1].textContent = `${info.channels} ch · ${info.sample_width_bytes * 8} bit`;
  cells[2].textContent = shortHash(info.sha256);
}

function parameterSummary(parameters) {
  const clockKhz = Number(parameters.pdm_clock_hz || 2048000) / 1000;
  const decimation = Number(parameters.decimation || 128);
  const pcmKhz = Number(parameters.pcm_rate_hz || ((parameters.pdm_clock_hz || 2048000) / decimation)) / 1000;
  return `CLK${clockKhz}k D${decimation} PCM${pcmKhz}k | V${parameters.volume} HP${parameters.hp_hz} LP${parameters.lp_hz} | ${parameters.noise_suppression}`;
}

async function selectRun(run) {
  if (!run || run.status !== "complete") return;
  state.currentRun = run;
  fillParameters(run.parameters);
  $("runTitle").textContent = `${run.run_id} · ${parameterSummary(run.parameters)}`;
  $("decodedAudio").src = `${run.decoded.url}?v=${Date.now()}`;
  $("processedAudio").src = `${run.processed.url}?v=${Date.now()}`;
  renderAudioInfo("decoded", run.decoded);
  renderAudioInfo("processed", run.processed);
  $("metricsTable").innerHTML = `
    <div><span>参数</span><strong>${parameterSummary(run.parameters)}</strong></div>
    <div><span>Decoded SHA</span><strong title="${run.decoded.sha256}">${shortHash(run.decoded.sha256)}</strong></div>
    <div><span>Processed SHA</span><strong title="${run.processed.sha256}">${shortHash(run.processed.sha256)}</strong></div>
    <div><span>执行边界</span><strong>本机离线 · no ASR</strong></div>`;
  $("reportLinks").replaceChildren();
  for (const [label, url] of [
    ["解码报告", run.decode_report_url],
    ["处理报告", run.processing_report_url],
    ["Manifest", run.manifest_url],
  ]) {
    if (!url) continue;
    const link = document.createElement("a");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = label;
    $("reportLinks").append(link);
  }
  renderHistory();
  await Promise.all([
    drawWaveform($("decodedWave"), run.decoded.url, "#0b70b7"),
    drawWaveform($("processedWave"), run.processed.url, "#168152"),
  ]);
}

function renderHistory() {
  const container = $("runHistory");
  container.replaceChildren();
  for (const run of state.session?.runs || []) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = run.run_id;
    button.classList.toggle("active", run.run_id === state.currentRun?.run_id);
    button.disabled = run.status !== "complete";
    button.title = run.status === "complete" ? parameterSummary(run.parameters) : run.error || "失败";
    button.addEventListener("click", () => selectRun(run).catch(showError));
    container.append(button);
  }
}

async function loadSession(sessionId, selectLatest = true) {
  const payload = await apiJson(`/api/session?id=${encodeURIComponent(sessionId)}`);
  state.session = payload.session;
  $("sessionId").textContent = `SESSION ${state.session.session_id}`;
  renderCapture();
  renderHistory();
  $("processButton").disabled = false;
  if (selectLatest) {
    const latest = state.session.runs.find((run) => run.status === "complete");
    if (latest) await selectRun(latest);
  }
}

async function importFile(file) {
  if (!file) return;
  if (!file.name.toLowerCase().endsWith(".pdm")) throw new Error("只允许导入 .pdm 文件");
  setBusy(true, "校验 PDM");
  setStatus("导入中", file.name, "busy");
  try {
    const response = await fetch(`/api/import?filename=${encodeURIComponent(file.name)}`, {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream" },
      body: file,
    });
    const payload = await response.json();
    if (!response.ok || payload.ok === false) throw new Error(payload.message || payload.error);
    state.session = { ...payload.session, import_report: payload.session.capture };
    location.hash = `session=${state.session.session_id}`;
    $("sessionId").textContent = `SESSION ${state.session.session_id}`;
    renderCapture();
    renderHistory();
    $("processButton").disabled = false;
    setStatus("PDM 已通过校验", `${number(file.size, 0)} bytes · 可生成 WAV`);
  } finally {
    setBusy(false);
  }
}

async function processCurrent() {
  if (!state.session) return;
  setBusy(true, "OpenPDM 解码与音频增强");
  setStatus("生成中", parameterSummary(collectParameters()), "busy");
  try {
    await apiJson("/api/process", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: state.session.session_id, parameters: collectParameters() }),
    });
    await loadSession(state.session.session_id, true);
    setStatus("生成完成", `${state.currentRun.run_id} · 可直接试听`);
  } finally {
    setBusy(false);
  }
}

function showError(error) {
  setBusy(false);
  setStatus("操作失败", error.message || String(error), "error");
}

function bindEvents() {
  $("chooseFileButton").addEventListener("click", () => $("pdmFile").click());
  $("pdmFile").addEventListener("change", (event) => importFile(event.target.files[0]).catch(showError));
  const dropzone = $("chooseFileButton");
  dropzone.addEventListener("dragover", (event) => { event.preventDefault(); dropzone.classList.add("drag"); });
  dropzone.addEventListener("dragleave", () => dropzone.classList.remove("drag"));
  dropzone.addEventListener("drop", (event) => {
    event.preventDefault();
    dropzone.classList.remove("drag");
    importFile(event.dataTransfer.files[0]).catch(showError);
  });
  $("volume").addEventListener("input", () => { $("volumeValue").textContent = $("volume").value; });
  $("humStrength").addEventListener("input", () => { $("humStrengthValue").textContent = $("humStrength").value; });
  $("noiseSuppression").addEventListener("change", () => {
    if ($("noiseSuppression").value === "rnnoise") {
      $("agc").checked = true;
      $("targetRms").value = "-18";
      $("peakDbfs").value = "-3";
    }
  });
  $("pdmClockHz").addEventListener("change", () => {
    const pcmRate = Number($("pdmClockHz").value) / Number($("decimation").value);
    const safeHigh = Math.max(500, pcmRate / 2 - 200);
    $("pcmRateValue").textContent = `${number(pcmRate, 0)} Hz`;
    if (Number($("lpHz").value) > safeHigh) $("lpHz").value = String(safeHigh);
    if (Number($("bandHigh").value) > safeHigh) $("bandHigh").value = String(safeHigh);
  });
  $("resetButton").addEventListener("click", () => { fillParameters(state.baseline); setStatus("参数已恢复", "默认处理基线"); });
  $("processButton").addEventListener("click", () => processCurrent().catch(showError));
}

async function init() {
  bindEvents();
  const baseline = await apiJson("/api/baseline");
  state.baseline = baseline.parameters;
  fillParameters(state.baseline);
  const match = location.hash.match(/session=([A-Za-z0-9_-]+)/);
  if (match) {
    try {
      await loadSession(match[1], true);
      setStatus("实验已恢复", state.session.session_id);
    } catch {
      history.replaceState(null, "", location.pathname);
    }
  }
}

init().catch(showError);
