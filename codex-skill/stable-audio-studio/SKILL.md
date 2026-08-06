---
name: stable-audio-studio
description: Design production-ready Stable Audio 3 prompts and directly control the local Stable Audio 3 Studio Agent API. Use for music, SFX, Foley, ambience, loops, transitions, game-audio asset batches, prompt diagnosis, or when a user wants audio generated without manually copying prompts into the Studio web UI.
---

# Stable Audio Studio

Turn the user's intent into a professional Stable Audio 3 prompt, then submit it to the local Studio only when the user explicitly asks to generate, submit, or one-click generate. Keep `agent_api.json` and Agent API routes local; never expose either through LAN/external sharing.

## Workflow

1. Extract audio type, subject, duration, chronology, environment, perspective, delivery target, and all stated constraints.
2. Choose the model: `Small SFX` for Foley/SFX/compact ambience up to 120 seconds; `Small Music` for focused music up to 120 seconds; `Medium` for long, mixed, or complex audio up to 380 seconds.
3. Build one fluent English positive prompt and a short relevant English negative prompt. Avoid keyword piles and visual-only descriptions.
4. Recommend duration, steps, CFG, backend, and a useful filename stem. Default to `CFG 1.0`; use `0.8-1.5` for SFX and `1.0-2.0` for music. Do not default to image-diffusion CFG ranges such as `5-7`.
5. If the user asks only for a prompt, return the copy-ready result. If the user explicitly requests generation, use the bundled Agent client to submit a batch and poll it.

## Prompt Construction

For music, include exact BPM unless free time is requested, meter, key/mode, harmony or a justified non-tonal alternative, groove, instruments and roles, a duration-plausible structure, performance/dynamics, and mix/master intent. State `instrumental, no vocals` when vocals would otherwise be ambiguous.

For SFX/Foley, describe source, material, force/motion, onset, event sequence, decay, distance, environment, reflections, transient shape, spectral character, and recording perspective. Do not add BPM to a non-rhythmic sound solely to fill a template.

For ambience, describe location/time/weather, foreground and distant layers, natural variation, listener position, spatial image, recording character, and loop behavior when requested.

Read [references/prompt-patterns.md](references/prompt-patterns.md) for templates, loop/transition wording, timed structures, and diagnosis patterns.

## Prompt-Only Result

When the user does not request generation, answer in Chinese around this compact structure:

```text
推荐模型：<model>
建议时长：<seconds>
建议参数：<backend, steps, CFG, sampler when relevant>

Prompt:
<English prompt>

Negative prompt:
<English negative prompt>

说明：<only material assumptions or tradeoffs>
```

Provide meaningful creative variants only when requested. When the user says “直接打开” or “跳转”, provide a URL-encoded Studio link with the prompt and parameters. Add `auto=1` only after an explicit request to start inference immediately.

## Direct Generation

Use `scripts/studio_api.py status` before submitting. Set `STUDIO_AGENT_CONFIG` to the running Studio's `agent_api.json` if the client cannot find it. Submit one or more items as JSON:

```json
{
  "quality_gate": {"max_peak_db": -1, "min_rms_db": -35, "max_silence_percent": 70},
  "items": [{
    "backend": "official",
    "model": "stable_audio_3_small_sfx.safetensors",
    "prompt": "...",
    "negative": "...",
    "custom_name": "footstep_stone_walk_01",
    "seconds": 2,
    "steps": 12,
    "cfg": 1.1,
    "seed": -1,
    "batch_size": 4
  }]
}
```

Use `official` by default. Use `comfyui` only when the request needs a LoRA, time editing, or another ComfyUI-only capability. Run `submit`, then `wait`; do not start concurrent GPU work. Inspect every returned item's `analyses` and `quality`. `review:*` preserves the output but requires listening review. Use `cancel <job-id>` to stop remaining items.

Use `call` for existing local Studio tools: `/api/analyze-audio`, `/api/slice`, `/api/normalize-audio`, `/api/process-audio`, `/api/detect-loop`, and `/api/export-game-package`.

## Quality Checks

- Put each requested sound in the positive prompt, not only in negatives.
- Keep short clips to one compact event or no more than three timed stages.
- For noise/static, simplify layers, name the dominant source first, remove contradictory texture words, and use only relevant clean-output negatives.
- For muddy music, reduce simultaneous instruments and define kick/bass roles and controlled low end.
- For a wrong temporal order, use `first`, `then`, and `followed by`.
- Never claim sample rate, LUFS, codec, or peak targets as model guarantees; use Studio processing/export tools for delivery requirements.
