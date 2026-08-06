# Model Adapter Guide

Stable Audio Studio separates model-family behavior from job scheduling, Agent API, audio analysis, slicing and game-engine export. The built-in `stable-audio-3` adapter is the reference implementation; no additional model is enabled by this repository.

## Contract

Add a model-family adapter in `model_adapters.py` and register it in `_ADAPTERS`. An adapter must provide:

- A stable `adapter_id`, label and description.
- A model catalogue with stable IDs, user-facing labels, maximum duration and model kind.
- `metadata(comfy_models)`: UI/API metadata, including capability and backend declarations.
- `supports_backend(backend)`: whether `official`, `comfyui`, or a future backend is valid.
- `build_comfy_graph(request)`: full request validation and a ComfyUI prompt graph, returning `(graph, seed)`.

Native inference belongs in its own backend module. Keep the app-level queue generic and dispatch it by adapter ID, rather than adding model-specific conditionals to `app.py`.

## Integration Steps

1. Add an adapter implementation and register it. Do not reuse Stable Audio 3 node names or limits unless the new model actually supports them.
2. Declare its supported modes and controls in `metadata`. Extend the frontend only for controls that cannot be represented by common fields.
3. Add model-specific validation and graph tests. Verify unknown adapter IDs and unsupported model/backend combinations fail before GPU submission.
4. Add an optional installer/download script for the model, with its upstream license and source clearly documented. Never include gated weights or access tokens.
5. Update `README.md`, `API.md`, the Agent Skill, and CSV/JSON examples with the new adapter ID.

## Compatibility Rules

- Existing requests omit `adapter`; they continue to select `stable-audio-3`.
- Post-processing APIs use `{filename, subfolder}` and remain adapter-neutral.
- An adapter must report concrete output audio files in the existing history/output shape, or provide a narrow result translator at its backend boundary.
- Do not expose adapter management through LAN/external sharing. Local Agent API token checks remain mandatory.
