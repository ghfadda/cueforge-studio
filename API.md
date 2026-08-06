# CueForge Studio API

Base URL: `http://127.0.0.1:7860`

Studio is intended for local use. Standard web APIs serve the UI and require no separate header on the loopback listener. Agent APIs use a dedicated token. Shared LAN/external servers require their share token and reject every `/api/agent/*` request.

## Standard Studio API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/status` | ComfyUI device, models, LoRAs, official backend state and model adapter catalogue. |
| `POST` | `/api/generate` | Submit one official or ComfyUI generation request. |
| `GET` | `/api/history?id={prompt_id}` | Poll the submitted generation result. |
| `POST` | `/api/interrupt` | Request interruption of the active ComfyUI task. |
| `GET` | `/api/audio?filename={name}&subfolder={folder}` | Stream generated audio with HTTP range support. |
| `POST` | `/api/analyze-audio` | Return duration, sample rate, peak, RMS, clipping and silence. |
| `POST` | `/api/normalize-audio` | Render normalized WAV files. |
| `POST` | `/api/detect-loop` | Suggest a loop end point and confidence score. |
| `POST` | `/api/process-audio` | Trim and apply fades. |
| `POST` | `/api/slice` | Detect events, slice them and align frame counts. |
| `POST` | `/api/export-generated` | Copy selected generated files to an allowed output folder. |
| `POST` | `/api/export-game-package` | Export generic, Unity, Wwise, FMOD or Unreal packages. |

`POST /api/generate` accepts the UI generation fields. Common fields are:

```json
{
  "adapter": "stable-audio-3",
  "backend": "official",
  "model": "stable_audio_3_small_sfx.safetensors",
  "mode": "text",
  "prompt": "Dry isolated stone footstep, close perspective, game-ready Foley.",
  "negative": "music, voice, reverb, distortion",
  "seconds": 2,
  "steps": 12,
  "cfg": 1.1,
  "seed": -1,
  "batch_size": 1
}
```

`adapter` defaults to `stable-audio-3` for backward compatibility. A request is validated by the selected adapter before it reaches ComfyUI or an official backend. Read `GET /api/status` → `adapters` to discover installed adapter IDs, models, supported backends and model duration limits.

For ComfyUI, `sampler`, `scheduler`, `denoise`, `lora_name`, `lora_strength`, `tiled_decode`, `tile_size` and `overlap` are also available. Audio editing modes use `audio_file`, `source_seconds`, `mask_starts`, `mask_ends` and `feather_seconds`. Official mode additionally accepts `official_sampler`, `sigma_max`, `apg_scale`, `duration_padding`, `init_noise_level`, `preview_every` and `cut_to_seconds_total`.

## Agent API

The API is versioned by the running app. Retrieve its machine-readable description from:

```text
GET /api/agent/openapi.json
```

All other Agent routes require this header:

```text
X-Stable-Audio-Token: <value from agent_api.json>
```

| Method | Path | Result |
| --- | --- | --- |
| `GET` | `/api/agent/status` | Agent API availability and active job count. |
| `POST` | `/api/agent/batch` | Submit `1-100` serial generation items. Returns `202`. |
| `GET` | `/api/agent/jobs/{job_id}` | Job state, per-item outputs, analyses and quality result. |
| `POST` | `/api/agent/jobs/{job_id}/cancel` | Stop scheduling remaining items and interrupt ComfyUI when possible. |

Agent batches intentionally run serially and reserve the GPU. Normal Studio generation returns a clear error until the Agent batch finishes or is cancelled.

### Submit a batch

```bash
TOKEN="$(jq -r .token agent_api.json)"
curl --fail-with-body http://127.0.0.1:7860/api/agent/batch \
  -H "X-Stable-Audio-Token: $TOKEN" \
  -H 'Content-Type: application/json' \
  --data @examples/agent-batch.json
```

The body has `items` and an optional `quality_gate`:

```json
{
  "quality_gate": {
    "max_peak_db": -1,
    "min_rms_db": -35,
    "max_silence_percent": 70
  },
  "items": [{ "prompt": "...", "backend": "official" }]
}
```

Each item accepts the same generation fields as `/api/generate`. Missing quality gate fields use `-1 dB`, `-35 dB` and `70%` respectively. A completed item reports `passed` or `review:peak,loudness,silence`; it does not delete outputs automatically.

### Poll and cancel

```bash
curl --fail-with-body \
  -H "X-Stable-Audio-Token: $TOKEN" \
  http://127.0.0.1:7860/api/agent/jobs/agent-EXAMPLE

curl --fail-with-body -X POST \
  -H "X-Stable-Audio-Token: $TOKEN" \
  http://127.0.0.1:7860/api/agent/jobs/agent-EXAMPLE/cancel
```

Use the bundled unified Codex Skill instead of manually handling the token when possible. It designs the audio prompt and parameters first, then its `status`, `submit`, `wait`, `job`, `cancel` and `call` commands control Studio.

## Errors and Security

- `400`: invalid fields, missing prompt, unsupported model or an unknown job.
- `401`: absent or invalid Agent API token.
- `403`: an Agent endpoint was attempted through a shared LAN/external link.
- `503`: ComfyUI is unavailable.

Never commit `agent_api.json`, `.env`, Hugging Face tokens or share URLs. Keep `STUDIO_HOST=127.0.0.1` unless a separately protected network design requires another binding.
