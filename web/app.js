"use strict";

const { invoke } = window.oriel;
const byId = (id) => document.getElementById(id);
const monitor = byId("monitor");
const mic = byId("mic");
const gain = byId("gain");
const gainValue = byId("gain-value");
const denoise = byId("denoise");
// Each value is the most the filter may cut, in dB. 100 is no limit.
const strengths = [...document.querySelectorAll("[name=strength]")];
const camera = byId("camera");
const record = byId("record");
const preview = byId("preview");
const refresh = byId("refresh");
const openFolder = byId("open");
const timer = byId("timer");
const statusLine = byId("status");
const recordLabel = byId("record-label");
const stage = byId("stage");
const stageNote = byId("stage-note");
const bubble = byId("bubble");
const bubblePixels = 240; // DEFAULT_SIZE in camera-overlay.py

let status = { state: "ready", camera_visible: false, message: "", path: "", bubble: { x: 1, y: 1 } };
let busy = false;
let actionRevision = 0;
let initialized = false;
let startedAt;
let commandError = "";
let dragging = false;
let bubbleSending = false;
let bubblePending = null;

function options(select, entries, preferred) {
  const previous = select.value;
  select.replaceChildren(...entries.map(([value, label]) => new Option(label, value)));
  if (initialized && entries.some(([value]) => value === previous)) select.value = previous;
  else if (entries.some(([value]) => value === preferred)) select.value = preferred;
}

function rows(output) {
  return output.trim().split("\n").filter(Boolean).map((line) => line.split("|"));
}

function cameraEntries(output) {
  const devices = new Map();
  let name = "";
  for (const line of output.split("\n")) {
    const path = line.trim().split("|")[0];
    if (/^\/dev\/video\d+$/.test(path)) {
      devices.set(path, name || path);
    } else if (line.trim() && !line.startsWith("\t") && !line.startsWith(" ")) {
      name = line.replace(/\s+\([^)]*\):$/, "").replace(/:$/, "");
    }
  }
  return [...devices];
}

async function loadSources() {
  const sources = await invoke("sources");
  openFolder.title = sources.folder;
  const screens = rows(sources.monitors);
  options(monitor, screens.map(([id, size]) => [id, size ? id + " · " + size.replace("x", " × ") : id]));
  for (const [index, [, size]] of screens.entries()) monitor.options[index].dataset.size = size ?? "";
  const microphones = rows(sources.microphones).filter(([id]) => id !== "default_output" && !id.endsWith(".monitor"));
  options(mic, [...microphones, ["", "No microphone"]], "default_input");
  const devices = cameraEntries(sources.cameras);
  options(camera, [...devices, ["", "No camera"]], devices[0]?.[0]);
  initialized = true;
}

function render() {
  const recording = status.state === "recording";
  const processing = status.state === "processing";
  const saving = status.state === "saving" || processing;
  document.body.dataset.active = String(recording);
  document.body.dataset.working = String(saving);
  recordLabel.textContent = recording ? "Stop recording" : processing ? "Processing audio…" : saving ? "Saving MP4…" : "Start recording";
  record.disabled = busy || saving || !monitor.value;
  preview.textContent = status.camera_visible ? "Hide" : "Show";
  preview.disabled = busy || recording || saving || !monitor.value || !camera.value;
  refresh.disabled = monitor.disabled = camera.disabled = mic.disabled = busy || recording || saving;
  gain.disabled = denoise.disabled = mic.disabled || !mic.value;
  for (const option of strengths) option.disabled = denoise.disabled || !denoise.checked;
  openFolder.hidden = status.state !== "saved";
  openFolder.disabled = busy;
  statusLine.dataset.error = String(Boolean(commandError || status.message || status.state === "failed"));
  statusLine.textContent = commandError || status.message || ({
    ready: monitor.value ? "Saves an MP4 to Videos" : "No screen found. Try rescanning.",
    recording: "Recording",
    saving: "Finishing the video…",
    processing: "Adjusting your microphone audio…",
    saved: "Saved " + status.path.split("/").at(-1),
    failed: "Recording failed",
  })[status.state];
  statusLine.title = status.path;
  renderStage(recording);
}

function renderStage(recording) {
  const [width, height] = (monitor.selectedOptions[0]?.dataset.size || "1920x1080").split("x").map(Number);
  stage.style.aspectRatio = width + " / " + height;
  bubble.hidden = !camera.value;
  bubble.dataset.live = String(status.camera_visible);
  bubble.style.width = (bubblePixels / width) * 100 + "%";
  stageNote.textContent = recording || !camera.value ? "" : "Drag the bubble to place your camera";
  placeBubble();
}

// Position is a fraction of the free space, so it holds for any screen size.
function placeBubble() {
  bubble.style.left = status.bubble.x * (stage.clientWidth - bubble.offsetWidth) + "px";
  bubble.style.top = status.bubble.y * (stage.clientHeight - bubble.offsetHeight) + "px";
}

async function moveBubble(x, y) {
  const clamp = (value) => Math.min(1, Math.max(0, value));
  status.bubble = { x: clamp(x), y: clamp(y) };
  placeBubble();
  bubblePending = status.bubble;
  if (bubbleSending) return;
  bubbleSending = true;
  try {
    while (bubblePending) {
      const next = bubblePending;
      bubblePending = null;
      await invoke("moveBubble", next);
    }
  } catch (error) {
    commandError = error?.message || String(error);
    render();
  } finally {
    bubbleSending = false;
  }
}

function strengthValue() {
  return strengths.find((option) => option.checked).value;
}

function updateGainLabel() {
  gain.style.setProperty("--fill", ((gain.value - gain.min) / (gain.max - gain.min)) * 100 + "%");
  gainValue.value = (Number(gain.value) > 0 ? "+" : "") + gain.value + " dB";
}

try {
  gain.value = localStorage.getItem("recorder.micGain") ?? "0";
  denoise.checked = localStorage.getItem("recorder.denoise") === "true";
  const strength = strengths.find((option) => option.value === localStorage.getItem("recorder.denoiseStrength"));
  if (strength) strength.checked = true;
} catch {}
updateGainLabel();
gain.addEventListener("input", updateGainLabel);
for (const control of [gain, denoise, ...strengths]) {
  control.addEventListener("change", () => {
    try {
      localStorage.setItem("recorder.micGain", gain.value);
      localStorage.setItem("recorder.denoise", String(denoise.checked));
      localStorage.setItem("recorder.denoiseStrength", strengthValue());
    } catch {}
    render();
  });
}
mic.addEventListener("change", render);

function accept(next) {
  if (next.state === "recording" && status.state !== "recording") {
    startedAt = performance.now();
    timer.value = "00:00";
  }
  if (dragging || bubbleSending) next.bubble = status.bubble;
  status = next;
}

async function action(work) {
  if (busy) return;
  busy = true;
  actionRevision += 1;
  commandError = "";
  render();
  try {
    await work();
  } catch (error) {
    const detail = error?.message || String(error);
    commandError = detail.includes("CameraDidNotDeliverFrames")
      ? "The camera sent no video. Check that HollerShare or your virtual camera is streaming."
      : detail;
  } finally {
    busy = false;
    render();
  }
}

async function showCamera(device) {
  accept(await invoke("camera", { camera: device, monitor: monitor.value }));
}

preview.addEventListener("click", () => action(async () => {
  await showCamera(status.camera_visible ? "" : camera.value);
}));
for (const select of [monitor, camera]) {
  select.addEventListener("change", () => {
    if (status.camera_visible) action(() => showCamera(camera.value));
    else render();
  });
}
bubble.addEventListener("pointerdown", (event) => {
  if (event.button !== 0) return;
  const box = bubble.getBoundingClientRect();
  const grab = { x: event.clientX - box.left, y: event.clientY - box.top };
  dragging = true;
  bubble.setPointerCapture(event.pointerId);
  bubble.onpointermove = (move) => {
    const area = stage.getBoundingClientRect();
    moveBubble(
      (move.clientX - grab.x - area.left) / (area.width - box.width),
      (move.clientY - grab.y - area.top) / (area.height - box.height),
    );
  };
});
bubble.addEventListener("lostpointercapture", () => {
  dragging = false;
  bubble.onpointermove = null;
});
bubble.addEventListener("keydown", (event) => {
  const step = { ArrowLeft: [-0.02, 0], ArrowRight: [0.02, 0], ArrowUp: [0, -0.02], ArrowDown: [0, 0.02] }[event.key];
  if (!step) return;
  event.preventDefault();
  moveBubble(status.bubble.x + step[0], status.bubble.y + step[1]);
});
new ResizeObserver(placeBubble).observe(stage);
refresh.addEventListener("click", () => action(async () => {
  if (status.camera_visible) await showCamera("");
  await loadSources();
}));
openFolder.addEventListener("click", () => action(() => invoke("openFolder")));
record.addEventListener("click", () => action(async () => {
  if (status.state === "recording") {
    accept(await invoke("stop"));
    return;
  }
  if (camera.value && !status.camera_visible) await showCamera(camera.value);
  accept(await invoke("start", {
    monitor: monitor.value,
    microphone: mic.value,
    with_camera: Boolean(camera.value),
    gain_db: Number(gain.value),
    noise_limit_db: denoise.checked ? Number(strengthValue()) : 0,
  }));
}));

async function poll() {
  if (!busy) {
    const revision = actionRevision;
    try {
      const next = await invoke("status");
      if (!busy && revision === actionRevision) {
        accept(next);
        render();
      }
    } catch (error) {
      if (!busy && revision === actionRevision) {
        commandError = error?.message || String(error);
        render();
      }
    }
  }
  if (status.state === "recording" && startedAt !== undefined) {
    const seconds = Math.floor((performance.now() - startedAt) / 1000);
    timer.value = [Math.floor(seconds / 60), seconds % 60].map((n) => String(n).padStart(2, "0")).join(":");
  }
  setTimeout(poll, 250);
}

action(loadSources).then(poll);
