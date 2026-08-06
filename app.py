from __future__ import annotations

import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.cookies import CookieError, SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import soundfile as sf

import official_backend
from model_adapters import DEFAULT_ADAPTER_ID, adapter_catalog, adapter_for_request


HOST = os.environ.get("STUDIO_HOST", "127.0.0.1")
PORT = int(os.environ.get("STUDIO_PORT", "7860"))
DEFAULT_SHARE_PORT = 7861
COMFY = os.environ.get("COMFY_URL", "http://127.0.0.1:8188").rstrip("/")
ROOT = Path(__file__).resolve().parent
OFFICIAL_OUTPUT_ROOT = ROOT / "official_outputs"
OFFICIAL_INPUT_ROOT = ROOT / "official_inputs"
SLICE_OUTPUT_ROOT = ROOT / "sliced_outputs"
OUTPUT_SETTINGS_PATH = ROOT / "output_folder.json"
AGENT_API_SETTINGS_PATH = ROOT / "agent_api.json"
SLICE_EXPORT_ROOTS = (
    Path.home().resolve(),
    Path("/mnt/c/Users/WCT").resolve(),
)
SELECTED_OUTPUT_ROOT: Path | None = None
SELECTED_OUTPUT_ROOT_LOCK = threading.RLock()
OFFICIAL_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stable-audio-official")
OFFICIAL_JOBS: dict[str, dict] = {}
OFFICIAL_JOBS_LOCK = threading.RLock()
AGENT_API_LOCK = threading.RLock()
AGENT_API_TOKEN = ""
AGENT_JOBS: dict[str, dict] = {}
AGENT_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stable-audio-agent")
# A batch holds this lock while it owns the GPU. Interactive submissions receive
# a clear error instead of competing with an unattended batch job.
AGENT_GENERATION_LOCK = threading.Lock()
SHARE_LOCK = threading.RLock()
SHARE_SERVER: ThreadingHTTPServer | None = None
SHARE_THREAD: threading.Thread | None = None
SHARE_TOKEN = ""
SHARE_PUBLIC_PORT = 0
SHARE_TUNNEL_PROCESS: subprocess.Popen[str] | None = None
SHARE_TUNNEL_THREAD: threading.Thread | None = None
SHARE_TUNNEL_URL = ""
WINDOWS_NODE_PATH = Path("/mnt/c/Program Files/nodejs/node.exe")
SHARE_BRIDGE_PROCESS: subprocess.Popen[str] | None = None

WINDOWS_LAN_BRIDGE_SCRIPT = r"""
const net = require('net');
const listenPort = Number(process.argv[1]);
const targetPort = Number(process.argv[2]);
const hosts = JSON.parse(process.argv[3]);
const servers = hosts.map(host => {
  const server = net.createServer(client => {
    const upstream = net.connect(targetPort, '127.0.0.1');
    client.pipe(upstream);
    upstream.pipe(client);
    client.on('error', () => upstream.destroy());
    upstream.on('error', () => client.destroy());
  });
  server.on('error', error => { console.error(`${host}:${listenPort} ${error.message}`); process.exitCode = 1; });
  server.listen(listenPort, host);
  return server;
});
function shutdown() {
  let remaining = servers.length;
  if (!remaining) process.exit(0);
  for (const server of servers) server.close(() => { if (!--remaining) process.exit(0); });
}
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
"""


def comfy_request(path: str, payload: dict | None = None) -> tuple[bytes, str]:
    body = None
    headers = {}
    method = "GET"
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    request = urllib.request.Request(
        COMFY + path, data=body, headers=headers, method=method
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read(), response.headers.get_content_type()


def comfy_upload(filename: str, data: bytes) -> dict:
    boundary = "----StableAudio3" + secrets.token_hex(12)
    safe_name = Path(filename).name.replace('"', "")
    content_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{safe_name}\"\r\nContent-Type: {content_type}\r\n\r\n".encode(),
        data,
        f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"type\"\r\n\r\ninput\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue\r\n--{boundary}--\r\n".encode(),
    ]
    body = b"".join(parts)
    request = urllib.request.Request(
        COMFY + "/upload/image",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read())


def comfy_input_path(filename: str) -> Path:
    """Materialize a ComfyUI input upload for the optional official backend."""
    safe_name = Path(filename).name
    if not safe_name or safe_name in {".", ".."}:
        raise ValueError("Invalid input audio")
    target = OFFICIAL_INPUT_ROOT / safe_name
    if not target.exists():
        query = urllib.parse.urlencode(
            {"filename": safe_name, "subfolder": "", "type": "input"}
        )
        data, _ = comfy_request("/view?" + query)
        OFFICIAL_INPUT_ROOT.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return target


def _official_progress(job_id: str, message: str) -> None:
    with OFFICIAL_JOBS_LOCK:
        job = OFFICIAL_JOBS.get(job_id)
        if job is not None:
            job["message"] = message


def agent_api_token() -> str:
    """Load a stable local credential, creating it on first Agent API use."""
    global AGENT_API_TOKEN
    with AGENT_API_LOCK:
        if AGENT_API_TOKEN:
            return AGENT_API_TOKEN
        try:
            saved = json.loads(AGENT_API_SETTINGS_PATH.read_text(encoding="utf-8"))
            token = str(saved.get("token", ""))
        except (OSError, ValueError, TypeError):
            token = ""
        if not token:
            token = secrets.token_urlsafe(32)
            AGENT_API_SETTINGS_PATH.write_text(
                json.dumps({"token": token, "created": int(time.time())}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            try:
                AGENT_API_SETTINGS_PATH.chmod(0o600)
            except OSError:
                pass
        AGENT_API_TOKEN = token
        return token


def agent_api_info(include_token: bool = False) -> dict:
    result = {
        "enabled": True,
        "base_url": f"http://{HOST}:{PORT}",
        "openapi_url": "/api/agent/openapi.json",
        "authentication": "X-Stable-Audio-Token request header",
        "jobs_running": sum(
            job.get("status") in {"queued", "running", "cancelling"}
            for job in AGENT_JOBS.values()
        ),
    }
    if include_token:
        result["token"] = agent_api_token()
    return result


def _agent_quality_gate(raw: object) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    return {
        "max_peak_db": float(clamp_number(raw.get("max_peak_db", -1), "max peak", -12, 0)),
        "min_rms_db": float(clamp_number(raw.get("min_rms_db", -35), "min RMS", -60, -3)),
        "max_silence_percent": float(clamp_number(raw.get("max_silence_percent", 70), "max silence", 0, 100)),
    }


def _agent_item_request(raw: object, index: int) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"Item {index + 1} must be an object")
    request = dict(raw)
    backend = str(request.get("backend", "official"))
    if backend not in {"official", "comfyui"}:
        raise ValueError(f"Item {index + 1} has an unsupported backend")
    request["backend"] = backend
    request["adapter"] = str(request.get("adapter", DEFAULT_ADAPTER_ID)).strip() or DEFAULT_ADAPTER_ID
    if not adapter_for_request(request).supports_backend(backend):
        raise ValueError(f"Item {index + 1} backend is not supported by this model adapter")
    request["mode"] = str(request.get("mode", "text"))
    request["prompt"] = str(request.get("prompt", "")).strip()
    if not request["prompt"]:
        raise ValueError(f"Item {index + 1} requires a prompt")
    request["custom_name"] = sanitize_filename_stem(str(request.get("custom_name", ""))) if request.get("custom_name") else ""
    return request


def submit_agent_batch(request: dict) -> dict:
    raw_items = request.get("items", [])
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 100:
        raise ValueError("items must contain between 1 and 100 generation requests")
    items = [_agent_item_request(item, index) for index, item in enumerate(raw_items)]
    job_id = "agent-" + secrets.token_hex(10)
    job = {
        "id": job_id,
        "status": "queued",
        "created": time.time(),
        "started": None,
        "finished": None,
        "cancel_requested": False,
        "quality_gate": _agent_quality_gate(request.get("quality_gate")),
        "items": [
            {"index": index, "name": item.get("custom_name") or f"asset_{index + 1}", "request": item,
             "status": "queued", "message": "等待执行", "outputs": [], "analyses": [], "quality": ""}
            for index, item in enumerate(items)
        ],
    }
    with AGENT_API_LOCK:
        AGENT_JOBS[job_id] = job
    AGENT_EXECUTOR.submit(_run_agent_batch, job_id)
    return agent_job_status(job_id)


def _agent_job(job_id: str) -> dict:
    with AGENT_API_LOCK:
        job = AGENT_JOBS.get(job_id)
        if job is None:
            raise ValueError("Agent job not found")
        return job


def _agent_cancelled(job_id: str) -> bool:
    with AGENT_API_LOCK:
        return bool(AGENT_JOBS.get(job_id, {}).get("cancel_requested"))


def _agent_quality(analyses: list[dict], gate: dict) -> str:
    issues: set[str] = set()
    for analysis in analyses:
        if analysis.get("clipped_percent", 0) > 0 or analysis.get("peak_db", -120) > gate["max_peak_db"]:
            issues.add("peak")
        if analysis.get("rms_db", 0) < gate["min_rms_db"]:
            issues.add("loudness")
        if analysis.get("silence_percent", 0) > gate["max_silence_percent"]:
            issues.add("silence")
    return "passed" if not issues else "review:" + ",".join(sorted(issues))


def _agent_wait_for_outputs(job_id: str, prompt_id: str, backend: str) -> list[dict]:
    while True:
        if _agent_cancelled(job_id):
            raise InterruptedError("Cancelled")
        if backend == "official":
            history = official_history(prompt_id)
        else:
            data, _ = comfy_request(f"/history/{urllib.parse.quote(prompt_id)}")
            history = json.loads(data)
        entry = history.get(prompt_id)
        if entry:
            status = entry.get("status", {}).get("status_str")
            if status == "error":
                messages = entry.get("status", {}).get("messages", [])
                detail = messages[0][1] if messages and len(messages[0]) > 1 else "Generation failed"
                raise RuntimeError(str(detail))
            if status == "success":
                outputs = [
                    output for value in entry.get("outputs", {}).values()
                    for output in value.get("audio", [])
                ]
                if not outputs:
                    raise RuntimeError("Generation returned no audio")
                return outputs
        time.sleep(0.85)


def _agent_generate(job_id: str, request: dict) -> list[dict]:
    if request["backend"] == "official":
        submitted = queue_official(request)
    else:
        official_backend.unload()
        graph, seed = build_graph(request)
        data, _ = comfy_request("/prompt", {"prompt": graph})
        submitted = json.loads(data)
        submitted["seed"] = seed
    return _agent_wait_for_outputs(job_id, submitted["prompt_id"], request["backend"])


def _run_agent_batch(job_id: str) -> None:
    job = _agent_job(job_id)
    with AGENT_GENERATION_LOCK:
        with AGENT_API_LOCK:
            job.update(status="running", started=time.time())
        try:
            for item in job["items"]:
                if _agent_cancelled(job_id):
                    item.update(status="cancelled", message="已取消")
                    continue
                item.update(status="running", message="生成中")
                try:
                    outputs = _agent_generate(job_id, item["request"])
                    item["outputs"] = outputs
                    item["analyses"] = [
                        analyze_audio({"filename": output["filename"], "subfolder": output.get("subfolder", "audio")})
                        for output in outputs
                    ]
                    item["quality"] = _agent_quality(item["analyses"], job["quality_gate"])
                    item.update(status="completed", message=f"已生成 {len(outputs)} 个文件")
                except InterruptedError:
                    item.update(status="cancelled", message="已取消")
                except Exception as exc:
                    item.update(status="error", message=f"{type(exc).__name__}: {exc}")
            with AGENT_API_LOCK:
                job.update(status="cancelled" if job["cancel_requested"] else "completed", finished=time.time())
        except Exception as exc:
            with AGENT_API_LOCK:
                job.update(status="error", error=f"{type(exc).__name__}: {exc}", finished=time.time())


def agent_job_status(job_id: str) -> dict:
    job = _agent_job(job_id)
    with AGENT_API_LOCK:
        items = []
        for item in job["items"]:
            outputs = [dict(output, url=f"/api/audio?filename={urllib.parse.quote(str(output.get('filename', '')))}&subfolder={urllib.parse.quote(str(output.get('subfolder', 'audio')))}") for output in item["outputs"]]
            items.append({key: item[key] for key in ("index", "name", "status", "message", "quality")}
                         | {"outputs": outputs, "analyses": item["analyses"]})
        return {
            "id": job["id"], "status": job["status"], "created": job["created"], "started": job["started"],
            "finished": job["finished"], "cancel_requested": job["cancel_requested"],
            "quality_gate": job["quality_gate"], "items": items,
        }


def cancel_agent_job(job_id: str) -> dict:
    job = _agent_job(job_id)
    with AGENT_API_LOCK:
        if job["status"] in {"completed", "cancelled", "error"}:
            return agent_job_status(job_id)
        job.update(cancel_requested=True, status="cancelling")
    try:
        comfy_request("/interrupt", {})
    except Exception:
        pass
    return agent_job_status(job_id)


def agent_openapi() -> dict:
    return {
        "openapi": "3.0.3", "info": {"title": "CueForge Studio Agent API", "version": "1.0.0"},
        "servers": [{"url": f"http://{HOST}:{PORT}"}],
        "components": {"securitySchemes": {"StableAudioToken": {"type": "apiKey", "in": "header", "name": "X-Stable-Audio-Token"}}},
        "security": [{"StableAudioToken": []}],
        "paths": {
            "/api/agent/status": {"get": {"summary": "Agent API status"}},
            "/api/agent/batch": {"post": {"summary": "Submit 1-100 serial generation requests"}},
            "/api/agent/jobs/{job_id}": {"get": {"summary": "Read job status"}},
            "/api/agent/jobs/{job_id}/cancel": {"post": {"summary": "Cancel a job after its current inference"}},
        },
    }


def _run_official_job(job_id: str, request: dict) -> None:
    with OFFICIAL_JOBS_LOCK:
        OFFICIAL_JOBS[job_id]["status"] = "running"
    print(f"[official/{job_id}] started", flush=True)
    try:
        _official_progress(job_id, "正在释放 ComfyUI 占用的显存")
        try:
            comfy_request("/free", {"unload_models": True, "free_memory": True})
        except Exception:
            pass
        _official_progress(job_id, "正在初始化官方 Stable Audio 3 后端")
        result = official_backend.generate(
            request,
            input_path_for=comfy_input_path,
            output_dir=OFFICIAL_OUTPUT_ROOT,
            progress=lambda message: _official_progress(job_id, message),
        )
        with OFFICIAL_JOBS_LOCK:
            OFFICIAL_JOBS[job_id].update(status="success", result=result, finished=time.time())
        print(f"[official/{job_id}] completed", flush=True)
    except Exception as exc:
        print(f"[official/{job_id}] failed: {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
        with OFFICIAL_JOBS_LOCK:
            OFFICIAL_JOBS[job_id].update(
                status="error",
                error=f"{type(exc).__name__}: {exc}",
                finished=time.time(),
            )


def queue_official(request: dict) -> dict:
    adapter = adapter_for_request(request)
    if not adapter.supports_backend("official"):
        raise ValueError("This model adapter does not support the official backend")
    model_name = str(request.get("model", "stable_audio_3_medium.safetensors"))
    official_backend.require_model_access(model_name)
    job_id = "official-" + secrets.token_hex(10)
    seed_value = request.get("seed", -1)
    parsed_seed = -1 if seed_value in (None, "") else int(seed_value)
    seed = parsed_seed if parsed_seed > 0 else -1
    request = dict(request)
    request["seed"] = seed
    with OFFICIAL_JOBS_LOCK:
        active = [
            job
            for job in OFFICIAL_JOBS.values()
            if job.get("status") in {"pending", "running"}
        ]
        if active:
            raise ValueError("已有官方后端任务正在运行，请等待完成后再提交")
        OFFICIAL_JOBS[job_id] = {
            "status": "pending",
            "message": "官方后端任务已排队",
            "created": time.time(),
            "seed": seed,
        }
    OFFICIAL_EXECUTOR.submit(_run_official_job, job_id, request)
    return {"prompt_id": job_id, "seed": seed, "backend": "official"}


def official_history(prompt_id: str) -> dict:
    with OFFICIAL_JOBS_LOCK:
        job = OFFICIAL_JOBS.get(prompt_id)
        if job is None:
            return {}
        status = job.get("status", "pending")
        if status == "success":
            result = dict(job["result"])
            audio_outputs = result.get("batch_outputs") or [result]
            return {
                prompt_id: {
                    "status": {"status_str": "success"},
                    "outputs": {"official": {"audio": audio_outputs}},
                }
            }
        if status == "error":
            return {
                prompt_id: {
                    "status": {"status_str": "error", "messages": [["execution_error", job["error"]]]},
                    "outputs": {},
                }
            }
        return {
            prompt_id: {
                "status": {"status_str": "running"},
                "outputs": {},
                "message": (
                    f"{job.get('message', '官方后端处理中')} · "
                    f"已用时 {int(time.time() - job.get('created', time.time()))} 秒"
                ),
            }
        }


def output_audio_bytes(filename: str, subfolder: str) -> bytes:
    safe_name = Path(filename).name
    if not safe_name or ".." in subfolder:
        raise ValueError("Invalid audio path")
    if subfolder == "official":
        target = OFFICIAL_OUTPUT_ROOT / safe_name
        if not target.is_file() or target.parent != OFFICIAL_OUTPUT_ROOT:
            raise ValueError("Audio not found")
        return target.read_bytes()
    view_query = urllib.parse.urlencode(
        {"filename": safe_name, "subfolder": subfolder, "type": "output"}
    )
    data, _ = comfy_request("/view?" + view_query)
    return data


def analyze_audio(request: dict) -> dict:
    filename = str(request.get("filename", ""))
    subfolder = str(request.get("subfolder", "audio"))
    try:
        audio, sample_rate = sf.read(
            io.BytesIO(output_audio_bytes(filename, subfolder)),
            dtype="float32",
            always_2d=True,
        )
    except (RuntimeError, ValueError) as exc:
        raise ValueError(f"Unable to decode audio: {exc}") from exc
    if audio.size == 0 or sample_rate <= 0:
        raise ValueError("Audio is empty")
    samples = audio.astype(np.float64, copy=False)
    peak = float(np.max(np.abs(samples)))
    rms = float(np.sqrt(np.mean(samples * samples)))
    clipped = float(np.mean(np.abs(samples) >= 0.999))
    silence = float(np.mean(np.max(np.abs(samples), axis=1) < 0.001))
    to_db = lambda value: round(20.0 * np.log10(max(value, 1e-9)), 2)
    return {
        "filename": Path(filename).name,
        "duration": round(audio.shape[0] / sample_rate, 4),
        "sample_rate": int(sample_rate),
        "channels": int(audio.shape[1]),
        "peak_db": to_db(peak),
        "rms_db": to_db(rms),
        "lufs_approx": to_db(rms),
        "clipped_percent": round(clipped * 100.0, 4),
        "silence_percent": round(silence * 100.0, 2),
        "quality": "warning" if clipped > 0.0001 or peak > 1.0 or silence > 0.95 else "ok",
    }


def normalize_audio(request: dict) -> dict:
    files = request.get("files", [])
    if not isinstance(files, list) or not 1 <= len(files) <= 4:
        raise ValueError("Between 1 and 4 audio files are required")
    target_db = float(clamp_number(request.get("target_db", -18), "target loudness", -40, -6))
    export_root = resolve_slice_export_root(request.get("output_path", ""))
    job_id = f"normalized-{int(time.time())}-{secrets.token_hex(4)}"
    job_dir = SLICE_OUTPUT_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    selected_dir = None
    if export_root is not None:
        selected_dir = export_root / f"normalized_{time.strftime('%Y%m%d-%H%M%S')}"
        selected_dir.mkdir(parents=True, exist_ok=True)
    exported = []
    try:
        for index, item in enumerate(files):
            if not isinstance(item, dict):
                raise ValueError("Invalid audio file")
            source_name = Path(str(item.get("filename", ""))).name
            audio, sample_rate = sf.read(
                io.BytesIO(output_audio_bytes(source_name, str(item.get("subfolder", "audio")))),
                dtype="float32",
                always_2d=True,
            )
            rms = float(np.sqrt(np.mean(np.square(audio.astype(np.float64)))))
            if rms < 1e-9:
                raise ValueError(f"Audio is silent: {source_name}")
            gain = 10 ** ((target_db - 20 * np.log10(rms)) / 20)
            peak = float(np.max(np.abs(audio)))
            gain = min(gain, 10 ** (-1 / 20) / max(peak, 1e-9))
            normalized = np.clip(audio * gain, -1, 1)
            stem = sanitize_filename_stem(Path(source_name).stem)
            target_name = f"{stem}_normalized_{index + 1:02d}.wav"
            cache_path = job_dir / target_name
            sf.write(cache_path, normalized, sample_rate, subtype="PCM_24")
            if selected_dir is not None:
                shutil.copy2(cache_path, selected_dir / target_name)
            exported.append({"filename": target_name, "url": f"/api/slice-file?job={job_id}&filename={urllib.parse.quote(target_name)}"})
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    return {
        "count": len(exported),
        "files": exported,
        "target_db": target_db,
        "output_path": display_slice_path(selected_dir or job_dir),
    }


def detect_loop(request: dict) -> dict:
    filename = Path(str(request.get("filename", ""))).name
    subfolder = str(request.get("subfolder", "audio"))
    audio, sample_rate = sf.read(
        io.BytesIO(output_audio_bytes(filename, subfolder)),
        dtype="float32",
        always_2d=True,
    )
    mono = np.mean(audio, axis=1).astype(np.float64)
    duration = mono.size / sample_rate
    window_seconds = min(0.75, max(0.25, duration / 5))
    window = max(32, int(sample_rate * window_seconds))
    if mono.size < window * 3:
        raise ValueError("Audio is too short for loop detection")
    head = mono[:window]
    head -= head.mean()
    head_norm = np.linalg.norm(head)
    if head_norm < 1e-9:
        raise ValueError("Audio beginning is silent")
    best_score = -1.0
    best_end = mono.size
    search_start = max(window * 2, mono.size - int(sample_rate * 6))
    for end in range(search_start, mono.size + 1, max(1, window // 8)):
        segment = mono[end - window:end].copy()
        segment -= segment.mean()
        norm = np.linalg.norm(segment)
        if norm < 1e-9:
            continue
        score = float(np.dot(head, segment) / (head_norm * norm))
        if score > best_score:
            best_score, best_end = score, end
    return {
        "filename": filename,
        "loop_start": 0.0,
        "loop_end": round(best_end / sample_rate, 4),
        "duration": round(duration, 4),
        "confidence": round(max(0.0, min(1.0, (best_score + 1) / 2)), 4),
        "match": round(best_score, 4),
    }


def process_audio(request: dict) -> dict:
    files = request.get("files", [])
    if not isinstance(files, list) or not 1 <= len(files) <= 4:
        raise ValueError("Between 1 and 4 audio files are required")
    trim_start = max(0.0, float(request.get("trim_start", 0)))
    trim_end = max(0.0, float(request.get("trim_end", 0)))
    fade_in = max(0.0, min(float(request.get("fade_in", 0)), 2.0))
    fade_out = max(0.0, min(float(request.get("fade_out", 0)), 2.0))
    output_root = resolve_slice_export_root(request.get("output_path", ""))
    job_id = f"processed-{int(time.time())}-{secrets.token_hex(4)}"
    job_dir = SLICE_OUTPUT_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    selected_dir = output_root / f"processed_{time.strftime('%Y%m%d-%H%M%S')}" if output_root else None
    if selected_dir is not None:
        selected_dir.mkdir(parents=True, exist_ok=True)
    exported = []
    try:
        for index, item in enumerate(files):
            source_name = Path(str(item.get("filename", ""))).name
            audio, sample_rate = sf.read(io.BytesIO(output_audio_bytes(source_name, str(item.get("subfolder", "audio")))), dtype="float32", always_2d=True)
            start = min(audio.shape[0], round(trim_start * sample_rate))
            end = audio.shape[0] - min(audio.shape[0] - start, round(trim_end * sample_rate))
            clip = audio[start:end].copy()
            if not clip.size:
                raise ValueError(f"Trim removed all audio: {source_name}")
            fade_in_samples = min(clip.shape[0], round(fade_in * sample_rate))
            fade_out_samples = min(clip.shape[0], round(fade_out * sample_rate))
            if fade_in_samples:
                clip[:fade_in_samples] *= np.linspace(0, 1, fade_in_samples, dtype=np.float32)[:, None]
            if fade_out_samples:
                clip[-fade_out_samples:] *= np.linspace(1, 0, fade_out_samples, dtype=np.float32)[:, None]
            target_name = f"{sanitize_filename_stem(Path(source_name).stem)}_processed_{index + 1:02d}.wav"
            cache_path = job_dir / target_name
            sf.write(cache_path, clip, sample_rate, subtype="PCM_24")
            if selected_dir is not None:
                shutil.copy2(cache_path, selected_dir / target_name)
            exported.append({"filename": target_name, "url": f"/api/slice-file?job={job_id}&filename={urllib.parse.quote(target_name)}"})
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    return {"count": len(exported), "files": exported, "output_path": display_slice_path(selected_dir or job_dir)}


def _energy_regions(
    audio: np.ndarray,
    sample_rate: int,
    threshold_db: float,
    min_silence: float,
) -> tuple[list[tuple[int, int]], float]:
    mono = np.max(np.abs(audio), axis=1).astype(np.float64, copy=False)
    if mono.size == 0:
        raise ValueError("Audio is empty")

    window = max(16, round(sample_rate * 0.020))
    hop = max(1, round(sample_rate * 0.005))
    starts = np.arange(0, mono.size, hop, dtype=np.int64)
    ends = np.minimum(starts + window, mono.size)
    squared_sum = np.concatenate(([0.0], np.cumsum(mono * mono)))
    rms = np.sqrt((squared_sum[ends] - squared_sum[starts]) / np.maximum(1, ends - starts))
    peak = float(np.max(rms))
    if peak < 1e-6:
        raise ValueError("Audio is silent")

    noise_floor = float(np.percentile(rms, 20))
    threshold = max(peak * (10.0 ** (threshold_db / 20.0)), noise_floor * 2.5, 1e-6)
    active = rms >= threshold
    edges = np.diff(np.pad(active.astype(np.int8), (1, 1)))
    region_starts = np.flatnonzero(edges == 1)
    region_ends = np.flatnonzero(edges == -1)
    if not region_starts.size:
        raise ValueError("No distinct sound events detected; lower the detection threshold")

    merge_gap = max(1, round(min_silence * sample_rate / hop))
    merged: list[list[int]] = []
    for start, end in zip(region_starts.tolist(), region_ends.tolist()):
        if merged and start - merged[-1][1] < merge_gap:
            merged[-1][1] = end
        else:
            merged.append([start, end])

    minimum_frames = max(1, round(0.025 * sample_rate / hop))
    regions = [
        (start * hop, min(audio.shape[0], end * hop + window))
        for start, end in merged
        if end - start >= minimum_frames
    ]
    if not regions:
        raise ValueError("Detected events are too short; lower the detection threshold")
    if len(regions) > 64:
        raise ValueError("Detected more than 64 events; raise the threshold or minimum silence")
    return regions, 20.0 * np.log10(max(threshold / peak, 1e-12))


def resolve_slice_export_root(value: object) -> Path | None:
    raw_path = str(value or "").strip().strip('"')
    if not raw_path:
        return None
    if "\x00" in raw_path:
        raise ValueError("Invalid output path")
    if len(raw_path) >= 3 and raw_path[1] == ":" and raw_path[2] in {"\\", "/"}:
        drive = raw_path[0].lower()
        path = Path(f"/mnt/{drive}") / raw_path[3:].replace("\\", "/")
    else:
        path = Path(raw_path).expanduser()
    if not path.is_absolute():
        raise ValueError("Output path must be an absolute Windows or WSL path")
    path = path.resolve(strict=False)
    with SELECTED_OUTPUT_ROOT_LOCK:
        selected_root = SELECTED_OUTPUT_ROOT
    if path != selected_root and not any(
        path == root or root in path.parents for root in SLICE_EXPORT_ROOTS
    ):
        raise ValueError("Output path must be inside C:\\Users\\WCT or /home/wct")
    return path


def display_slice_path(path: Path) -> str:
    parts = path.parts
    if len(parts) >= 4 and parts[0] == "/" and parts[1] == "mnt" and len(parts[2]) == 1:
        return f"{parts[2].upper()}:\\" + "\\".join(parts[3:])
    return str(path)


def load_selected_output_root() -> None:
    global SELECTED_OUTPUT_ROOT
    try:
        payload = json.loads(OUTPUT_SETTINGS_PATH.read_text(encoding="utf-8"))
        raw_path = str(payload.get("path", ""))
        path = Path(raw_path).resolve(strict=False) if raw_path else None
        if path is not None and path.is_dir():
            with SELECTED_OUTPUT_ROOT_LOCK:
                SELECTED_OUTPUT_ROOT = path
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass


def save_selected_output_root(path: Path | None) -> None:
    global SELECTED_OUTPUT_ROOT
    with SELECTED_OUTPUT_ROOT_LOCK:
        SELECTED_OUTPUT_ROOT = path
    if path is None:
        OUTPUT_SETTINGS_PATH.unlink(missing_ok=True)
        return
    temporary = OUTPUT_SETTINGS_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps({"path": str(path)}), encoding="utf-8")
    temporary.replace(OUTPUT_SETTINGS_PATH)


def selected_output_folder() -> dict:
    with SELECTED_OUTPUT_ROOT_LOCK:
        path = SELECTED_OUTPUT_ROOT
    return {
        "selected": path is not None,
        "path": display_slice_path(path) if path is not None else "",
    }


def select_windows_output_folder() -> dict:
    powershell = Path(
        "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    if not powershell.is_file():
        raise ValueError("Windows folder picker is unavailable")
    script = r"""
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Runtime.InteropServices;

public static class StableAudioFolderPickerWindow {
    [DllImport("user32.dll")]
    public static extern bool SetForegroundWindow(IntPtr hWnd);
}
"@

$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = '选择 Stable Audio 3 的统一输出文件夹'
$dialog.ShowNewFolderButton = $true

# A picker launched by the WSL systemd service has no foreground owner. Give it
# a tiny, transparent, top-most WinForms owner so the native dialog is reliably
# shown above the browser instead of opening behind it.
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedToolWindow
$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.Opacity = 0

try {
    $owner.Show()
    $owner.Activate()
    [StableAudioFolderPickerWindow]::SetForegroundWindow($owner.Handle) | Out-Null
    $result = $dialog.ShowDialog($owner)
    if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::Write($dialog.SelectedPath)
    }
}
finally {
    $owner.Close()
    $owner.Dispose()
    $dialog.Dispose()
}
"""
    try:
        result = subprocess.run(
            [
                str(powershell),
                "-NoProfile",
                "-NonInteractive",
                "-STA",
                "-WindowStyle",
                "Hidden",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Folder selection timed out") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or "Windows folder picker failed"
        raise ValueError(detail)
    raw_path = result.stdout.strip()
    if not raw_path:
        return {"cancelled": True, **selected_output_folder()}
    if len(raw_path) < 3 or raw_path[1] != ":":
        raise ValueError("Folder picker returned an invalid Windows path")
    path = Path(f"/mnt/{raw_path[0].lower()}") / raw_path[3:].replace("\\", "/")
    path = path.resolve(strict=False)
    if not path.is_dir():
        raise ValueError("Selected output folder does not exist")
    save_selected_output_root(path)
    return {"cancelled": False, **selected_output_folder()}



_STOP_WORDS = frozenset(
    "a an the and or with for at in on of to from by as is are was were be been "
    "being have has had do does did will would could should may might must can "
    "this that these those it its their his her our your my we you they he she "
    "clean isolated sound effect effects recording ambient foley cinematic game "
    "ready production studio mix master modern polished tight warm bright clear "
    "natural smooth gentle soft heavy light dry wet no not nor but than then "
    "first second next followed begin end start stop type only very quite such "
    "using used uses one two each every some any all both more most less least "
    "about above below after before during while until since between through "
    "across along around near into upon onto over under up down out off again "
    "further once here there where when why how what which who whom whose that "
    "enough".split()
)


def sanitize_filename_stem(name: str, max_length: int = 80) -> str:
    cleaned = re.sub(r"[/\\]", "-", str(name).strip())
    cleaned = re.sub(r'[<>:"|?*\x00-\x1f]', "_", cleaned)
    cleaned = re.sub(r"[\s]+", "-", cleaned)
    cleaned = re.sub(r"-+", "-", cleaned)
    cleaned = cleaned.strip(".-_")
    return cleaned[:max_length].strip(".-_") or "audio"


def suggest_filename(prompt: str, mode: str = "text") -> str:
    words = re.findall(r"[A-Za-z][A-Za-z0-9-]+", prompt.lower())
    keywords: list[str] = []
    seen: set[str] = set()
    for word in words:
        if len(word) > 2 and word not in _STOP_WORDS and word not in seen:
            seen.add(word)
            keywords.append(word)
    selected = keywords[:5]
    if not selected:
        return "audio"
    return "-".join(selected)



def open_windows_folder(path_str: str) -> dict:
    raw = str(path_str or "").strip().strip('"')
    if not raw:
        raise ValueError("Path is required")
    if raw.startswith("/mnt/") and len(raw) > 6:
        drive = raw[5].upper()
        rest = raw[6:].replace("/", "\\")
        win_path = f"{drive}:\\{rest}"
    elif len(raw) >= 3 and raw[1] == ":" and raw[2] in {"\\", "/"}:
        win_path = raw.replace("/", "\\")
    else:
        raise ValueError("Invalid path format")
    explorer = Path("/mnt/c/Windows/explorer.exe")
    if not explorer.is_file():
        raise ValueError("Windows explorer is unavailable")
    try:
        result = subprocess.run(
            [str(explorer), win_path],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Open folder timed out") from exc
    if result.returncode != 0:
        raise ValueError("Failed to open folder")
    return {"opened": True, "path": win_path}


def export_generated_files(request: dict) -> dict:
    output_root = resolve_slice_export_root(request.get("output_path", ""))
    if output_root is None:
        raise ValueError("Output folder is required")
    files = request.get("files", [])
    if not isinstance(files, list) or not 1 <= len(files) <= 4:
        raise ValueError("Between 1 and 4 generated files are required")
    output_root.mkdir(parents=True, exist_ok=True)
    custom_name = ""
    raw_custom = request.get("custom_name", "")
    if raw_custom:
        custom_name = sanitize_filename_stem(str(raw_custom))
    exported: list[str] = []
    for index, item in enumerate(files):
        if not isinstance(item, dict):
            raise ValueError("Invalid generated file")
        filename = Path(str(item.get("filename", ""))).name
        subfolder = str(item.get("subfolder", "audio"))
        if not filename:
            raise ValueError("Generated filename is required")
        data = output_audio_bytes(filename, subfolder)
        if custom_name:
            suffix = Path(filename).suffix or ".wav"
            target_name = (
                f"{custom_name}_{index + 1:02d}{suffix}"
                if len(files) > 1
                else f"{custom_name}{suffix}"
            )
        else:
            target_name = filename
        target = output_root / target_name
        temporary = output_root / f".{target_name}.{secrets.token_hex(4)}.tmp"
        try:
            temporary.write_bytes(data)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        exported.append(target_name)
    return {
        "count": len(exported),
        "files": exported,
        "output_path": display_slice_path(output_root),
    }



def build_unreal_manifest_csv(metadata: list) -> str:
    columns = ["Name", "Group", "File", "Category", "Material", "Action", "Intensity", "Distance", "Duration", "Seed", "Prompt"]
    lines = [",".join(columns)]
    for row in metadata:
        tags = row.get("game_tags") or {}
        if not isinstance(tags, dict):
            tags = {}
        stem = row["filename"].rsplit(".", 1)[0]
        group = re.sub(r"_\d+$", "", stem)
        record = {
            "Name": stem,
            "Group": group,
            "File": row["filename"],
            "Category": tags.get("category", ""),
            "Material": tags.get("material", ""),
            "Action": tags.get("action", ""),
            "Intensity": tags.get("intensity", ""),
            "Distance": tags.get("distance", ""),
            "Duration": row.get("seconds", ""),
            "Seed": row.get("seed", ""),
            "Prompt": row.get("prompt", ""),
        }
        lines.append(",".join(json.dumps(record.get(column, ""), ensure_ascii=False) for column in columns))
    return "\ufeff" + "\n".join(lines)


UNREAL_IMPORT_SCRIPT = r"""# Stable Audio 3 -> Unreal Engine import script
# 用法：
#   1. 解压游戏包，保持目录结构（audio/ 与 unreal/ 同级）。
#   2. Unreal 工程启用插件：Python Editor Script Plugin、MetaSounds。
#   3. 编辑器菜单 Tools -> Execute Python Script，选择本文件。
# 脚本会：批量导入 WAV（按 Category/Material 分目录）、创建近/中/远三个
# Sound Attenuation 资产、为每组变体创建 MetaSound Source（尽力自动接线，
# 失败时按日志提示手动补一个 Wave Player 节点即可，约 30 秒）。
import csv
import os
import unreal

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
AUDIO_DIR = os.path.normpath(os.path.join(BASE_DIR, "..", "audio"))
MANIFEST_PATH = os.path.join(BASE_DIR, "SoundManifest.csv")
CONTENT_ROOT = "/Game/Audio/SA3"


def log(message):
    unreal.log("[SA3] " + str(message))


def warn(message):
    unreal.log_warning("[SA3] " + str(message))


def safe_part(text, fallback="Misc"):
    text = "".join(ch for ch in str(text or "") if ch.isalnum() or ch in ("_", "-")).strip("_-")
    return text or fallback


def read_manifest():
    with open(MANIFEST_PATH, "r", encoding="utf-8-sig", newline="") as handle:
        return [row for row in csv.DictReader(handle)]


def import_waves(rows):
    tools = unreal.AssetToolsHelpers.get_asset_tools()
    tasks = []
    folders = {}
    for row in rows:
        wav_path = os.path.join(AUDIO_DIR, row.get("File", ""))
        if not os.path.isfile(wav_path):
            warn("missing wav: " + wav_path)
            continue
        folder = CONTENT_ROOT + "/" + safe_part(row.get("Category"), "SFX") + "/" + safe_part(row.get("Material"), "Generic")
        task = unreal.AssetImportTask()
        task.set_editor_property("filename", wav_path)
        task.set_editor_property("destination_path", folder)
        task.set_editor_property("replace_existing", True)
        task.set_editor_property("automated", True)
        task.set_editor_property("save", True)
        tasks.append(task)
        folders[row.get("Group") or os.path.splitext(row["File"])[0]] = folder
    if tasks:
        tools.import_asset_tasks(tasks)
    log("imported %d wave(s)" % len(tasks))
    return folders


def create_attenuation():
    tools = unreal.AssetToolsHelpers.get_asset_tools()
    specs = {"ATT_Near": (800.0, 400.0), "ATT_Mid": (2500.0, 1200.0), "ATT_Far": (6000.0, 3000.0)}
    for name, (radius, falloff) in specs.items():
        try:
            package = CONTENT_ROOT + "/Attenuation"
            asset = tools.create_asset(name, package, unreal.SoundAttenuation, unreal.SoundAttenuationFactoryNew())
            if asset is None:
                asset = unreal.load_asset(package + "/" + name)
            if asset is None:
                warn("cannot create attenuation " + name)
                continue
            settings = asset.get_editor_property("attenuation")
            try:
                settings.set_editor_property("falloff_distance", float(falloff))
            except Exception:
                pass
            try:
                settings.set_editor_property("attenuation_function", unreal.AttenuationFunction.NATURAL_SOUND)
            except Exception:
                pass
            try:
                extents = settings.get_editor_property("attenuation_shape_extents")
                extents.set_editor_property("x", float(radius))
                settings.set_editor_property("attenuation_shape_extents", extents)
            except Exception:
                pass
            asset.set_editor_property("attenuation", settings)
            unreal.EditorAssetLibrary.save_loaded_asset(asset)
            log("attenuation ready: " + name)
        except Exception as exc:
            warn("attenuation %s failed: %s" % (name, exc))


def try_wire_wave_player(subsystem, asset):
    # 不同 UE 版本的 MetaSound Python API 差异较大，这里尽力而为。
    class_name = unreal.MetasoundFrontendClassName()
    for prop, value in (("namespace", "UE"), ("name", "Wave Player")):
        try:
            class_name.set_editor_property(prop, value)
        except Exception:
            pass
    result = subsystem.add_node_by_class_name(asset, class_name)
    log("wave player node added: " + str(result))


def create_metasounds(rows, folders):
    try:
        subsystem = unreal.get_editor_subsystem(unreal.MetaSoundEditorSubsystem)
    except Exception:
        subsystem = None
    tools = unreal.AssetToolsHelpers.get_asset_tools()
    groups = {}
    for row in rows:
        groups.setdefault(row.get("Group") or os.path.splitext(row.get("File", "SFX"))[0], []).append(row)
    for group in groups:
        name = "MS_" + safe_part(group)
        package = CONTENT_ROOT + "/MetaSounds"
        try:
            asset = tools.create_asset(name, package, unreal.MetaSoundSource, unreal.MetasoundFactoryNew())
            if asset is None:
                asset = unreal.load_asset(package + "/" + name)
            if asset is None:
                warn("cannot create metasound " + name)
                continue
            wired = False
            if subsystem is not None:
                try:
                    try_wire_wave_player(subsystem, asset)
                    wired = True
                except Exception as exc:
                    warn("auto-wiring %s failed: %s" % (name, exc))
            unreal.EditorAssetLibrary.save_loaded_asset(asset)
            if wired:
                log("MetaSound ready: " + name)
            else:
                log("MetaSound created: " + name + " — open it, add a Wave Player node, assign the Wave Asset and connect to Output (30s)")
        except Exception as exc:
            warn("metasound %s failed: %s" % (name, exc))


def main():
    rows = read_manifest()
    log("manifest rows: %d" % len(rows))
    folders = import_waves(rows)
    create_attenuation()
    create_metasounds(rows, folders)
    log("done. Assets under " + CONTENT_ROOT + " — manifest: unreal/SoundManifest.csv (Data Table importable)")


main()
"""

UNREAL_README = """Stable Audio 3 -> Unreal Engine 导入说明
=====================================

1. 解压本 zip，保持目录结构：
     audio/    WAV 音频文件
     unreal/   ImportSounds.py、SoundManifest.csv、本说明
2. 在 Unreal 工程中启用插件：Python Editor Script Plugin、MetaSounds。
3. 编辑器菜单 Tools -> Execute Python Script，选择 unreal/ImportSounds.py。
4. 脚本完成后资产位于 /Game/Audio/SA3/：
     <Category>/<Material>/   导入的 SoundWave（按分类与材质分目录）
     Attenuation/             ATT_Near / ATT_Mid / ATT_Far 衰减资产
     MetaSounds/              每组变体一个 MS_<Group> MetaSound Source
5. MetaSound 自动接线依赖 UE 版本的 Python API；若输出日志提示手动接线，
   打开对应 MS_ 资产，加入 Wave Player 节点，指定 Wave Asset，连接 Output 即可。
6. SoundManifest.csv 可按 Unreal Data Table 流程导入（先建一个同名结构体），
   用于按 Category/Material/Intensity 驱动音效切换（如脚步材质切换）。
7. 距离标签建议：near -> ATT_Near，mid -> ATT_Mid，far -> ATT_Far。
"""


def export_game_package(request: dict) -> dict:
    files = request.get("files", [])
    if not isinstance(files, list) or not 1 <= len(files) <= 4:
        raise ValueError("Between 1 and 4 generated files are required")
    settings = request.get("settings", {})
    if not isinstance(settings, dict):
        settings = {}
    custom_name = sanitize_filename_stem(str(request.get("custom_name", "") or "game-audio"))
    job_id = f"package-{int(time.time())}-{secrets.token_hex(4)}"
    job_dir = SLICE_OUTPUT_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    metadata = []
    try:
        with zipfile.ZipFile(job_dir / f"{custom_name}.zip", "w", zipfile.ZIP_DEFLATED) as archive:
            for index, item in enumerate(files):
                if not isinstance(item, dict):
                    raise ValueError("Invalid generated file")
                source_name = Path(str(item.get("filename", ""))).name
                if not source_name:
                    raise ValueError("Generated filename is required")
                data = output_audio_bytes(source_name, str(item.get("subfolder", "audio")))
                suffix = Path(source_name).suffix or ".wav"
                target_name = f"{custom_name}_{index + 1:02d}{suffix}" if len(files) > 1 else f"{custom_name}{suffix}"
                archive.writestr(f"audio/{target_name}", data)
                metadata.append({
                    "filename": target_name,
                    "source_filename": source_name,
                    "prompt": str(settings.get("prompt", "")),
                    "negative_prompt": str(settings.get("negative", "")),
                    "model": str(settings.get("model", "")),
                    "backend": str(settings.get("backend", "")),
                    "seed": int(settings.get("seed", -1) or -1) + index,
                    "seconds": settings.get("seconds"),
                    "steps": settings.get("steps"),
                    "cfg": settings.get("cfg"),
                    "game_tags": request.get("game_tags", settings.get("game_tags", {})),
                })
            archive.writestr("metadata.json", json.dumps(metadata, ensure_ascii=False, indent=2))
            columns = ["filename", "source_filename", "model", "backend", "seed", "seconds", "steps", "cfg"]
            csv_lines = [",".join(columns)]
            for row in metadata:
                csv_lines.append(",".join(json.dumps(row.get(column, ""), ensure_ascii=False) for column in columns))
            archive.writestr("metadata.csv", "\ufeff" + "\n".join(csv_lines))
            archive.writestr("README.txt", "Stable Audio 3 game audio package\n\nAudio files are under audio/. Metadata is in metadata.json and metadata.csv.\n")
            engine = str(request.get("engine", "generic")).lower()
            if engine == "unity":
                archive.writestr("unity_manifest.json", json.dumps({"clips": [{"name": row["filename"].rsplit('.', 1)[0], "path": f"audio/{row['filename']}"} for row in metadata]}, ensure_ascii=False, indent=2))
            elif engine == "wwise":
                lines = ["Event,AudioFile"] + [f"{row['filename'].rsplit('.', 1)[0]},audio/{row['filename']}" for row in metadata]
                archive.writestr("wwise_events.csv", "\ufeff" + "\n".join(lines))
            elif engine == "fmod":
                archive.writestr("fmod_events.json", json.dumps({"events": [{"name": row["filename"].rsplit('.', 1)[0], "audio": f"audio/{row['filename']}"} for row in metadata]}, ensure_ascii=False, indent=2))
            elif engine == "unreal":
                archive.writestr("unreal/SoundManifest.csv", build_unreal_manifest_csv(metadata))
                archive.writestr("unreal/ImportSounds.py", UNREAL_IMPORT_SCRIPT)
                archive.writestr("unreal/README_Unreal.txt", UNREAL_README)
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    package_name = f"{custom_name}.zip"
    return {
        "filename": package_name,
        "url": f"/api/slice-file?job={job_id}&filename={urllib.parse.quote(package_name)}",
        "count": len(files),
    }


def export_slice_job(job_dir: Path, export_root: Path, safe_stem: str, job_id: str) -> Path:
    export_root.mkdir(parents=True, exist_ok=True)
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    export_dir = export_root / f"{safe_stem}_slices_{timestamp}_{job_id[:6]}"
    export_dir.mkdir()
    try:
        for source in job_dir.iterdir():
            if source.is_file():
                shutil.copy2(source, export_dir / source.name)
    except Exception:
        shutil.rmtree(export_dir, ignore_errors=True)
        raise
    return export_dir


def smart_slice(request: dict) -> dict:
    filename = Path(str(request.get("filename", ""))).name
    subfolder = str(request.get("subfolder", "audio"))
    if not filename:
        raise ValueError("Audio filename is required")

    threshold_db = float(clamp_number(request.get("threshold_db", -32), "threshold", -60, -6))
    min_silence = float(clamp_number(request.get("min_silence", 0.18), "minimum silence", 0.05, 2))
    pre_roll = float(clamp_number(request.get("pre_roll", 0.03), "pre-roll", 0, 0.5))
    tail = float(clamp_number(request.get("tail", 0.18), "tail", 0, 2))
    target_seconds = float(clamp_number(request.get("target_seconds", 0), "target duration", 0, 30))
    normalize = bool(request.get("normalize", True))
    export_root = resolve_slice_export_root(request.get("output_path", ""))

    try:
        audio, sample_rate = sf.read(
            io.BytesIO(output_audio_bytes(filename, subfolder)),
            dtype="float32",
            always_2d=True,
        )
    except (RuntimeError, ValueError) as exc:
        raise ValueError(f"Unable to decode audio: {exc}") from exc
    if sample_rate < 8000 or sample_rate > 384000:
        raise ValueError("Unsupported sample rate")

    regions, detected_threshold_db = _energy_regions(
        audio, sample_rate, threshold_db, min_silence
    )
    pre_samples = round(pre_roll * sample_rate)
    tail_samples = round(tail * sample_rate)
    clip_ranges: list[tuple[int, int]] = []
    for index, (start, end) in enumerate(regions):
        clip_start = max(0, start - pre_samples)
        clip_end = min(audio.shape[0], end + tail_samples)
        if index + 1 < len(regions):
            next_start = max(0, regions[index + 1][0] - pre_samples)
            clip_end = min(clip_end, max(end, next_start))
        clip_ranges.append((clip_start, max(clip_start + 1, clip_end)))

    if target_seconds > 0:
        target_samples = max(1, round(target_seconds * sample_rate))
    else:
        longest = max(end - start for start, end in clip_ranges)
        alignment = max(1, round(sample_rate * 0.010))
        target_samples = ((longest + alignment - 1) // alignment) * alignment
    aligned_seconds = target_samples / sample_rate

    SLICE_OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    job_id = secrets.token_hex(8)
    job_dir = SLICE_OUTPUT_ROOT / job_id
    job_dir.mkdir()
    raw_custom_name = request.get("custom_name", "")
    if raw_custom_name:
        safe_stem = sanitize_filename_stem(str(raw_custom_name))
    else:
        safe_stem = "".join(char if char.isalnum() or char in "-_" else "_" for char in Path(filename).stem)
        safe_stem = safe_stem[:80].strip("_") or "audio"
    files: list[dict] = []
    fade_in_samples = max(1, round(sample_rate * 0.005))
    fade_out_samples = max(1, round(sample_rate * 0.012))

    for index, (start, end) in enumerate(clip_ranges, 1):
        clip = audio[start:end].copy()
        if normalize:
            peak = float(np.max(np.abs(clip)))
            if peak > 1e-6:
                clip *= (10.0 ** (-1.0 / 20.0)) / peak
        fade_in = min(fade_in_samples, clip.shape[0])
        fade_out = min(fade_out_samples, clip.shape[0])
        clip[:fade_in] *= np.linspace(0.0, 1.0, fade_in, dtype=np.float32)[:, None]
        clip[-fade_out:] *= np.linspace(1.0, 0.0, fade_out, dtype=np.float32)[:, None]

        aligned = np.zeros((target_samples, audio.shape[1]), dtype=np.float32)
        copied = min(target_samples, clip.shape[0])
        aligned[:copied] = clip[:copied]
        output_name = f"{safe_stem}_slice_{index:02d}.wav"
        sf.write(job_dir / output_name, aligned, sample_rate, subtype="PCM_24")
        files.append(
            {
                "filename": output_name,
                "url": f"/api/slice-file?job={job_id}&filename={urllib.parse.quote(output_name)}",
                "source_start": round(start / sample_rate, 4),
                "source_end": round(end / sample_rate, 4),
            }
        )

    zip_name = f"{safe_stem}_slices.zip"
    with zipfile.ZipFile(job_dir / zip_name, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in files:
            archive.write(job_dir / item["filename"], item["filename"])

    exported_dir = (
        export_slice_job(job_dir, export_root, safe_stem, job_id)
        if export_root is not None
        else job_dir
    )

    jobs = sorted(
        (path for path in SLICE_OUTPUT_ROOT.iterdir() if path.is_dir()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for old_job in jobs[20:]:
        shutil.rmtree(old_job, ignore_errors=True)

    return {
        "count": len(files),
        "files": files,
        "sample_rate": sample_rate,
        "samples_per_file": target_samples,
        "aligned_seconds": round(aligned_seconds, 4),
        "threshold_db": round(detected_threshold_db, 2),
        "zip_url": f"/api/slice-file?job={job_id}&filename={urllib.parse.quote(zip_name)}",
        "zip_name": zip_name,
        "output_path": display_slice_path(exported_dir),
    }


def windows_lan_addresses() -> list[str]:
    """Return Windows host IPv4 addresses that are useful to other LAN devices."""
    powershell = Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
    if powershell.is_file():
        script = (
            "Get-NetIPAddress -AddressFamily IPv4 | "
            "Where-Object {$_.IPAddress -notlike '127.*' -and "
            "$_.IPAddress -notlike '169.254*' -and $_.PrefixOrigin -ne 'WellKnown'} | "
            "Select-Object -ExpandProperty IPAddress"
        )
        try:
            result = subprocess.run(
                [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            addresses = re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", result.stdout)
            if addresses:
                return list(dict.fromkeys(addresses))
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        return [
            address
            for address in socket.gethostbyname_ex(socket.gethostname())[2]
            if not address.startswith(("127.", "169.254."))
        ]
    except OSError:
        return []


def share_link(host: str, port: int, token: str) -> str:
    return f"http://{host}:{port}/?share_token={urllib.parse.quote(token, safe='')}"


def stop_windows_lan_bridge() -> None:
    global SHARE_BRIDGE_PROCESS
    with SHARE_LOCK:
        process = SHARE_BRIDGE_PROCESS
        SHARE_BRIDGE_PROCESS = None
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()


def start_windows_lan_bridge(listen_port: int, target_port: int) -> None:
    """Bridge the mirrored WSL listener through the Windows LAN stack.

    WSL mirrored networking can accept localhost connections while Hyper-V
    drops LAN ingress. A Windows-bound TCP bridge avoids changing the global
    Hyper-V firewall policy and only forwards the selected share port.
    """
    global SHARE_BRIDGE_PROCESS
    if not WINDOWS_NODE_PATH.is_file():
        raise ValueError("未找到 Windows Node.js，无法启动局域网桥接")
    addresses = windows_lan_addresses()
    if not addresses:
        raise ValueError("未找到 Windows 局域网 IPv4 地址")
    stop_windows_lan_bridge()
    process = subprocess.Popen(
        [
            str(WINDOWS_NODE_PATH),
            "-e",
            WINDOWS_LAN_BRIDGE_SCRIPT,
            str(listen_port),
            str(target_port),
            json.dumps(addresses),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    time.sleep(0.35)
    if process.poll() is not None:
        error = process.stderr.read().strip() if process.stderr is not None else ""
        raise ValueError(f"Windows 局域网桥接启动失败：{error or '未知错误'}")
    with SHARE_LOCK:
        SHARE_BRIDGE_PROCESS = process


def stop_share_tunnel() -> None:
    global SHARE_TUNNEL_PROCESS, SHARE_TUNNEL_THREAD, SHARE_TUNNEL_URL
    with SHARE_LOCK:
        process = SHARE_TUNNEL_PROCESS
        SHARE_TUNNEL_PROCESS = None
        SHARE_TUNNEL_THREAD = None
        SHARE_TUNNEL_URL = ""
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()


def stop_network_share() -> dict:
    global SHARE_SERVER, SHARE_THREAD, SHARE_TOKEN, SHARE_PUBLIC_PORT
    stop_share_tunnel()
    stop_windows_lan_bridge()
    with SHARE_LOCK:
        server = SHARE_SERVER
        thread = SHARE_THREAD
        SHARE_SERVER = None
        SHARE_THREAD = None
        SHARE_TOKEN = ""
        SHARE_PUBLIC_PORT = 0
    if server is not None:
        server.shutdown()
        server.server_close()
    if thread is not None and thread.is_alive():
        thread.join(timeout=3)
    return {"enabled": False}


def share_status() -> dict:
    with SHARE_LOCK:
        server = SHARE_SERVER
        token = SHARE_TOKEN
        tunnel = SHARE_TUNNEL_PROCESS
        tunnel_url = SHARE_TUNNEL_URL
        bridge = SHARE_BRIDGE_PROCESS
        public_port = SHARE_PUBLIC_PORT
    if server is None or not token:
        return {
            "enabled": False,
            "tunnel_available": shutil.which("cloudflared") is not None,
            "tunnel_running": False,
            "bridge_running": False,
            "lan_urls": [],
            "public_url": "",
        }
    internal_port = int(server.server_address[1])
    lan_urls = [share_link(address, public_port, token) for address in windows_lan_addresses()]
    return {
        "enabled": True,
        "port": public_port,
        "internal_port": internal_port,
        "token": token,
        "lan_urls": lan_urls,
        "tunnel_available": shutil.which("cloudflared") is not None,
        "tunnel_running": tunnel is not None and tunnel.poll() is None,
        "bridge_running": bridge is not None and bridge.poll() is None,
        "public_url": f"{tunnel_url}/?share_token={urllib.parse.quote(token, safe='')}" if tunnel_url else "",
    }


def next_available_share_port(start_port: int) -> int:
    for candidate in range(max(start_port, PORT + 1), 65536):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return candidate
    raise ValueError("没有可用的内部共享端口")


def start_network_share(request: dict) -> dict:
    global SHARE_SERVER, SHARE_THREAD, SHARE_TOKEN, SHARE_PUBLIC_PORT
    port = clamp_number(request.get("port", DEFAULT_SHARE_PORT), "Share port", 1024, 65535, integer=True)
    requested_token = str(request.get("token", "")).strip()
    if requested_token and not 8 <= len(requested_token) <= 128:
        raise ValueError("访问口令需要 8 到 128 个字符")
    token = requested_token or secrets.token_urlsafe(24)
    with SHARE_LOCK:
        existing = SHARE_SERVER
        existing_public_port = SHARE_PUBLIC_PORT
    if existing is not None and existing_public_port != port:
        stop_network_share()
        existing = None
    if existing is None:
        internal_port = next_available_share_port(int(port) + 1)
        try:
            server = ThreadingHTTPServer(("127.0.0.1", internal_port), StableAudioHandler)
        except OSError as exc:
            raise ValueError(f"共享端口 {port} 无法启动：{exc}") from exc
        server.share_requires_token = True
        server.share_token = token
        thread = threading.Thread(target=server.serve_forever, name="stable-audio-share", daemon=True)
        with SHARE_LOCK:
            SHARE_SERVER = server
            SHARE_THREAD = thread
            SHARE_TOKEN = token
            SHARE_PUBLIC_PORT = int(port)
        thread.start()
        try:
            start_windows_lan_bridge(int(port), internal_port)
        except Exception:
            stop_network_share()
            raise
    else:
        existing.share_token = token
        with SHARE_LOCK:
            SHARE_TOKEN = token
        stop_share_tunnel()
    return share_status()


def capture_tunnel_url(process: subprocess.Popen[str]) -> None:
    global SHARE_TUNNEL_URL
    if process.stdout is None:
        return
    for line in iter(process.stdout.readline, ""):
        match = re.search(r"https://[-a-z0-9]+\.trycloudflare\.com", line, re.IGNORECASE)
        if match:
            with SHARE_LOCK:
                if SHARE_TUNNEL_PROCESS is process:
                    SHARE_TUNNEL_URL = match.group(0)


def start_share_tunnel() -> dict:
    global SHARE_TUNNEL_PROCESS, SHARE_TUNNEL_THREAD, SHARE_TUNNEL_URL
    with SHARE_LOCK:
        server = SHARE_SERVER
        running = SHARE_TUNNEL_PROCESS
    if server is None:
        raise ValueError("请先启用局域网共享")
    if running is not None and running.poll() is None:
        return share_status()
    executable = shutil.which("cloudflared")
    if not executable:
        raise ValueError("未检测到 cloudflared；安装 Cloudflare Tunnel 后即可启用外网共享")
    port = int(server.server_address[1])
    try:
        process = subprocess.Popen(
            [executable, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        raise ValueError(f"无法启动 Cloudflare Tunnel：{exc}") from exc
    thread = threading.Thread(target=capture_tunnel_url, args=(process,), name="stable-audio-tunnel", daemon=True)
    with SHARE_LOCK:
        SHARE_TUNNEL_PROCESS = process
        SHARE_TUNNEL_THREAD = thread
        SHARE_TUNNEL_URL = ""
    thread.start()
    return share_status()


class StableAudioHandler(SimpleHTTPRequestHandler):
    def translate_path(self, path: str) -> str:
        clean_path = urllib.parse.urlparse(path).path.lstrip("/") or "index.html"
        return str(ROOT / clean_path)

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"[app] {self.address_string()} {fmt % args}")

    def end_headers(self) -> None:
        token = getattr(self, "_share_cookie_token", "")
        if token:
            self.send_header(
                "Set-Cookie",
                f"sa3_share={urllib.parse.quote(token, safe='')}; HttpOnly; SameSite=Strict; Path=/",
            )
            self._share_cookie_token = ""
        super().end_headers()

    def authorize_share(self, parsed: urllib.parse.ParseResult) -> bool:
        """Require the share URL token for every request on the share server."""
        if not getattr(self.server, "share_requires_token", False):
            return True
        expected = str(getattr(self.server, "share_token", ""))
        query_token = urllib.parse.parse_qs(parsed.query).get("share_token", [""])[0]
        cookie_token = ""
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            cookie_token = cookies.get("sa3_share").value if cookies.get("sa3_share") else ""
        except (CookieError, KeyError):
            pass
        candidate = query_token or cookie_token
        if expected and candidate and secrets.compare_digest(candidate, expected):
            if query_token:
                self._share_cookie_token = expected
            return True
        self.send_json({"error": "共享链接无效或已失效"}, 401)
        return False

    def reject_share_admin(self) -> bool:
        if not getattr(self.server, "share_requires_token", False):
            return False
        self.send_json({"error": "此操作只能在本机 CueForge Studio 中执行"}, 403)
        return True

    def authorize_agent(self) -> bool:
        """Agent controls are local-only and require their own credential."""
        if getattr(self.server, "share_requires_token", False):
            self.send_json({"error": "Agent API cannot be used through a shared link"}, 403)
            return False
        supplied = self.headers.get("X-Stable-Audio-Token", "")
        if supplied and secrets.compare_digest(supplied, agent_api_token()):
            return True
        self.send_json({"error": "Missing or invalid X-Stable-Audio-Token"}, 401)
        return False

    def send_json(self, payload: dict, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length) or b"{}")

    def send_ranged_bytes(
        self, data: bytes, content_type: str, filename: str
    ) -> None:
        total = len(data)
        start = 0
        end = max(total - 1, 0)
        range_header = self.headers.get("Range", "")
        status = 200

        if range_header.startswith("bytes=") and total:
            requested = range_header[6:].split(",", 1)[0].strip()
            try:
                first, last = requested.split("-", 1)
                if first:
                    start = int(first)
                    end = min(int(last), total - 1) if last else total - 1
                elif last:
                    suffix_length = min(int(last), total)
                    start = total - suffix_length
                    end = total - 1
                if start < 0 or start >= total or end < start:
                    raise ValueError
                status = 206
            except (ValueError, TypeError):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

        payload = data[start : end + 1] if total else b""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Disposition", f'inline; filename="{filename}"')
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        try:
            if not self.authorize_share(parsed):
                return
            if parsed.path.startswith("/api/agent/") and self.reject_share_admin():
                return
            if parsed.path == "/api/agent/openapi.json":
                self.send_json(agent_openapi())
                return
            if parsed.path == "/api/agent/status":
                if not self.authorize_agent():
                    return
                self.send_json(agent_api_info())
                return
            if parsed.path.startswith("/api/agent/jobs/"):
                if not self.authorize_agent():
                    return
                job_id = Path(parsed.path.removeprefix("/api/agent/jobs/")).name
                self.send_json(agent_job_status(job_id))
                return
            if parsed.path == "/api/share/status":
                if self.reject_share_admin():
                    return
                self.send_json(share_status())
                return
            if parsed.path == "/api/output-folder":
                self.send_json(selected_output_folder())
                return

            if parsed.path == "/api/status":
                stats_raw, _ = comfy_request("/system_stats")
                info_raw, _ = comfy_request("/object_info/CheckpointLoaderSimple")
                lora_info_raw, _ = comfy_request("/object_info/LoraLoaderModelOnly")
                stats = json.loads(stats_raw)
                info = json.loads(info_raw)
                models = info["CheckpointLoaderSimple"]["input"]["required"][
                    "ckpt_name"
                ][0]
                lora_info = json.loads(lora_info_raw)
                loras = lora_info.get("LoraLoaderModelOnly", {}).get("input", {}).get("required", {}).get("lora_name", [[]])[0]
                device = stats.get("devices", [{}])[0]
                self.send_json(
                    {
                        "online": True,
                        "models": [m for m in models if "stable_audio_3" in m],
                        "adapters": adapter_catalog(models),
                        "loras": loras,
                        "device": device.get("name", "CUDA"),
                        "vram_free": device.get("vram_free", 0),
                        "vram_total": device.get("vram_total", 0),
                        "official": official_backend.status(),
                    }
                )
                return

            if parsed.path == "/api/history":
                query = urllib.parse.parse_qs(parsed.query)
                prompt_id = query.get("id", [""])[0]
                if not prompt_id:
                    self.send_json({"error": "Missing prompt id"}, 400)
                    return
                if prompt_id.startswith("official-"):
                    self.send_json(official_history(prompt_id))
                    return
                data, _ = comfy_request(f"/history/{urllib.parse.quote(prompt_id)}")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if parsed.path == "/api/audio":
                query = urllib.parse.parse_qs(parsed.query)
                filename = Path(query.get("filename", [""])[0]).name
                subfolder = query.get("subfolder", ["audio"])[0]
                if not filename or ".." in subfolder:
                    self.send_error(400, "Invalid audio path")
                    return
                if subfolder == "official":
                    target = OFFICIAL_OUTPUT_ROOT / filename
                    if not target.is_file() or target.parent != OFFICIAL_OUTPUT_ROOT:
                        self.send_error(404, "Audio not found")
                        return
                    data = target.read_bytes()
                    self.send_ranged_bytes(
                        data,
                        mimetypes.guess_type(filename)[0] or "audio/wav",
                        filename,
                    )
                    return
                view_query = urllib.parse.urlencode(
                    {"filename": filename, "subfolder": subfolder, "type": "output"}
                )
                data, content_type = comfy_request("/view?" + view_query)
                self.send_ranged_bytes(
                    data,
                    content_type
                    or mimetypes.guess_type(filename)[0]
                    or "audio/flac",
                    filename,
                )
                return

            if parsed.path == "/api/image":
                query = urllib.parse.parse_qs(parsed.query)
                filename = Path(query.get("filename", [""])[0]).name
                target = OFFICIAL_OUTPUT_ROOT / filename
                if (
                    not filename.lower().endswith(".png")
                    or not target.is_file()
                    or target.parent != OFFICIAL_OUTPUT_ROOT
                ):
                    self.send_error(404, "Image not found")
                    return
                data = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if parsed.path == "/api/slice-file":
                query = urllib.parse.parse_qs(parsed.query)
                job_id = Path(query.get("job", [""])[0]).name
                filename = Path(query.get("filename", [""])[0]).name
                target = SLICE_OUTPUT_ROOT / job_id / filename
                if (
                    not job_id
                    or not filename
                    or not target.is_file()
                    or target.parent != SLICE_OUTPUT_ROOT / job_id
                ):
                    self.send_error(404, "Slice not found")
                    return
                data = target.read_bytes()
                self.send_ranged_bytes(
                    data,
                    mimetypes.guess_type(filename)[0] or "audio/wav",
                    filename,
                )
                return

            super().do_GET()
        except (urllib.error.URLError, TimeoutError) as exc:
            self.send_json({"online": False, "error": str(exc)}, 503)
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        try:
            if not self.authorize_share(parsed):
                return
            if parsed.path == "/api/agent/batch":
                if not self.authorize_agent():
                    return
                self.send_json(submit_agent_batch(self.read_json()), 202)
                return
            if parsed.path.startswith("/api/agent/jobs/") and parsed.path.endswith("/cancel"):
                if not self.authorize_agent():
                    return
                suffix = parsed.path.removeprefix("/api/agent/jobs/").removesuffix("/cancel").rstrip("/")
                self.send_json(cancel_agent_job(Path(suffix).name))
                return
            if parsed.path == "/api/share/start":
                if self.reject_share_admin():
                    return
                self.send_json(start_network_share(self.read_json()))
                return

            if parsed.path == "/api/share/stop":
                if self.reject_share_admin():
                    return
                self.send_json(stop_network_share())
                return

            if parsed.path == "/api/share/tunnel/start":
                if self.reject_share_admin():
                    return
                self.send_json(start_share_tunnel())
                return

            if parsed.path == "/api/share/tunnel/stop":
                if self.reject_share_admin():
                    return
                stop_share_tunnel()
                self.send_json(share_status())
                return

            if parsed.path == "/api/upload":
                query = urllib.parse.parse_qs(parsed.query)
                filename = Path(query.get("filename", [""])[0]).name
                length = int(self.headers.get("Content-Length", "0"))
                if not filename or length <= 0 or length > 200 * 1024 * 1024:
                    raise ValueError("Invalid audio upload")
                result = comfy_upload(filename, self.rfile.read(length))
                self.send_json(result)
                return

            if parsed.path == "/api/select-folder":
                self.send_json(select_windows_output_folder())
                return

            if parsed.path == "/api/clear-output-folder":
                save_selected_output_root(None)
                self.send_json(selected_output_folder())
                return

            if parsed.path == "/api/suggest-name":
                request = self.read_json()
                prompt = str(request.get("prompt", ""))
                mode = str(request.get("mode", "text"))
                self.send_json({"name": suggest_filename(prompt, mode)})
                return

            if parsed.path == "/api/open-folder":
                request = self.read_json()
                self.send_json(open_windows_folder(str(request.get("path", ""))))
                return

            if parsed.path == "/api/export-generated":
                self.send_json(export_generated_files(self.read_json()))
                return

            if parsed.path == "/api/export-game-package":
                self.send_json(export_game_package(self.read_json()))
                return

            if parsed.path == "/api/analyze-audio":
                self.send_json(analyze_audio(self.read_json()))
                return

            if parsed.path == "/api/normalize-audio":
                self.send_json(normalize_audio(self.read_json()))
                return

            if parsed.path == "/api/detect-loop":
                self.send_json(detect_loop(self.read_json()))
                return

            if parsed.path == "/api/process-audio":
                self.send_json(process_audio(self.read_json()))
                return

            if parsed.path == "/api/slice":
                self.send_json(smart_slice(self.read_json()))
                return

            if parsed.path == "/api/generate":
                if AGENT_GENERATION_LOCK.locked():
                    raise ValueError("Agent 批量任务正在使用 GPU；请等待完成或取消任务")
                request = self.read_json()
                if str(request.get("backend", "comfyui")) == "official":
                    self.send_json(queue_official(request))
                    return
                official_backend.unload()
                graph, seed = build_graph(request)
                data, _ = comfy_request("/prompt", {"prompt": graph})
                result = json.loads(data)
                result["seed"] = seed
                self.send_json(result)
                return

            if parsed.path == "/api/interrupt":
                comfy_request("/interrupt", {})
                self.send_json({"ok": True})
                return

            self.send_error(404)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            self.send_json({"error": detail or str(exc)}, exc.code)
        except (urllib.error.URLError, TimeoutError) as exc:
            self.send_json({"error": f"ComfyUI unavailable: {exc}"}, 503)
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)


def clamp_number(
    value: object, name: str, minimum: float, maximum: float, integer: bool = False
) -> float | int:
    try:
        number = int(value) if integer else float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if number < minimum or number > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return number


def _legacy_stable_audio_3_graph(request: dict) -> tuple[dict, int]:
    model = str(request.get("model", "stable_audio_3_medium.safetensors"))
    allowed_models = {
        "stable_audio_3_small_music.safetensors",
        "stable_audio_3_small_sfx.safetensors",
        "stable_audio_3_medium.safetensors",
    }
    if model not in allowed_models:
        raise ValueError("Unsupported model")

    prompt = str(request.get("prompt", "")).strip()
    if not prompt:
        raise ValueError("Prompt is required")
    negative = str(request.get("negative", "")).strip()
    max_seconds = 380.0 if "medium" in model else 120.0
    seconds = clamp_number(request.get("seconds", 20), "seconds", 1, max_seconds)
    steps = clamp_number(request.get("steps", 8), "steps", 1, 100, True)
    cfg = clamp_number(request.get("cfg", 1), "CFG", 0, 25)
    denoise = clamp_number(request.get("denoise", 1), "denoise", 0, 1)
    batch_size = clamp_number(request.get("batch_size", 1), "batch size", 1, 4, True)
    seed_value = request.get("seed", "")
    seed = (
        secrets.randbelow(2**63 - 1)
        if seed_value in (None, "", -1, "-1")
        else clamp_number(seed_value, "seed", 0, 2**63 - 1, True)
    )

    sampler = str(request.get("sampler", "lcm"))
    scheduler = str(request.get("scheduler", "simple"))
    allowed_samplers = {"lcm", "euler", "heun", "dpmpp_2m", "ddim"}
    allowed_schedulers = {"simple", "sgm_uniform", "karras", "normal"}
    if sampler not in allowed_samplers or scheduler not in allowed_schedulers:
        raise ValueError("Unsupported sampler or scheduler")

    output_format = str(request.get("format", "flac"))
    mode = str(request.get("mode", "text"))
    if mode not in {"text", "variation", "inpaint", "continue"}:
        raise ValueError("Unsupported generation mode")
    audio_file = Path(str(request.get("audio_file", ""))).name
    if mode != "text" and not audio_file:
        raise ValueError("Input audio is required for audio editing")
    mask_starts = str(request.get("mask_starts", "4"))
    mask_ends = str(request.get("mask_ends", "8"))
    feather_seconds = clamp_number(
        request.get("feather_seconds", 0.15), "feather", 0, 2
    )
    tiled_decode = bool(request.get("tiled_decode", False))
    tile_size = clamp_number(request.get("tile_size", 512), "tile size", 32, 8192, True)
    overlap = clamp_number(request.get("overlap", 64), "overlap", 0, 1024, True)
    source_seconds = clamp_number(
        request.get("source_seconds", 0), "source seconds", 0, max_seconds
    )
    if mode == "continue":
        if source_seconds <= 0:
            raise ValueError("Source audio duration is required for continuation")
        if seconds <= source_seconds:
            raise ValueError("Continuation duration must be longer than source audio")
        mask_starts = str(source_seconds)
        mask_ends = str(seconds)
    lora_name = str(request.get("lora_name", "")).strip().replace("\\", "/")
    lora_parts = Path(lora_name).parts
    if lora_name and (Path(lora_name).is_absolute() or ".." in lora_parts):
        raise ValueError("Invalid LoRA path")
    lora_strength = clamp_number(request.get("lora_strength", 1), "LoRA strength", -10, 10)
    prefix = "audio/stable-audio-3"
    save_class = "SaveAudio"
    save_inputs: dict = {"filename_prefix": prefix}
    if output_format.startswith("mp3-"):
        save_class = "SaveAudioMP3"
        save_inputs["quality"] = output_format.removeprefix("mp3-")
    elif output_format.startswith("opus-"):
        save_class = "SaveAudioOpus"
        save_inputs["quality"] = output_format.removeprefix("opus-")
    elif output_format != "flac":
        raise ValueError("Unsupported output format")

    graph = {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": model},
        },
        "2": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "t5gemma_b_b_ul2.safetensors",
                "type": "stable_audio",
            },
        },
        "3": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["2", 0]},
        },
        "4": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": negative, "clip": ["2", 0]},
        },
        "11": {
            "class_type": "ConditioningStableAudio",
            "inputs": {
                "positive": ["3", 0],
                "negative": ["4", 0],
                "seconds_start": 0.0,
                "seconds_total": seconds,
            },
        },
        "6": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["12", 0] if lora_name else ["1", 0],
                "seed": seed,
                "steps": steps,
                "cfg": cfg,
                "sampler_name": sampler,
                "scheduler": scheduler,
                "positive": ["11", 0],
                "negative": ["11", 1],
                "latent_image": ["10", 0] if mode != "text" else ["5", 0],
                "denoise": denoise,
            },
        },
        "8": {
            "class_type": save_class,
            "inputs": {"audio": ["7", 0], **save_inputs},
        },
    }
    if tiled_decode:
        graph["7"] = {
            "class_type": "VAEDecodeAudioTiled",
            "inputs": {
                "samples": ["6", 0],
                "vae": ["1", 2],
                "tile_size": tile_size,
                "overlap": overlap,
            },
        }
    else:
        graph["7"] = {
            "class_type": "VAEDecodeAudio",
            "inputs": {"samples": ["6", 0], "vae": ["1", 2]},
        }

    if mode != "text":
        graph["5"] = {"class_type": "LoadAudio", "inputs": {"audio": audio_file}}
        graph["10"] = {
            "class_type": "StableAudioPrepareTimeEdit",
            "inputs": {
                "audio": ["5", 0],
                "vae": ["1", 2],
                "mode": mode,
                "target_seconds": seconds,
                "mask_starts": mask_starts,
                "mask_ends": mask_ends,
                "feather_seconds": feather_seconds,
                "batch_size": batch_size,
            },
        }
    else:
        graph["5"] = {
            "class_type": "EmptyLatentAudio",
            "inputs": {"seconds": seconds, "batch_size": batch_size},
        }
    if lora_name:
        graph["12"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": ["1", 0],
                "lora_name": lora_name,
                "strength_model": lora_strength,
            },
        }
    return graph, int(seed)


def build_graph(request: dict) -> tuple[dict, int]:
    """Build through the selected model-family adapter.

    The legacy implementation remains below as a migration reference until a
    following cleanup release removes it; all production requests use adapters.
    """
    adapter = adapter_for_request(request)
    if not adapter.supports_backend("comfyui"):
        raise ValueError("This model adapter does not support the ComfyUI backend")
    return adapter.build_comfy_graph(request)


if __name__ == "__main__":
    load_selected_output_root()
    agent_api_token()
    print(f"CueForge Studio: http://127.0.0.1:{PORT}")
    app_server = ThreadingHTTPServer((HOST, PORT), StableAudioHandler)
    app_server.share_requires_token = False
    app_server.serve_forever()
