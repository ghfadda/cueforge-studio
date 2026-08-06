"""Model-family adapters for Stable Audio Studio.

Each adapter owns its model catalogue, request validation, capability metadata,
and ComfyUI graph construction. The app keeps job scheduling and post-processing
model-agnostic so a new family can be added without branching the main server.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any, Protocol
from pathlib import Path


@dataclass(frozen=True)
class ModelDefinition:
    name: str
    label: str
    max_seconds: float
    kind: str


class ModelAdapter(Protocol):
    adapter_id: str
    label: str
    description: str

    def metadata(self, comfy_models: list[str]) -> dict[str, Any]: ...
    def supports_backend(self, backend: str) -> bool: ...
    def build_comfy_graph(self, request: dict[str, Any]) -> tuple[dict[str, Any], int]: ...


DEFAULT_ADAPTER_ID = "stable-audio-3"


def _number(value: object, name: str, minimum: float, maximum: float, integer: bool = False) -> float | int:
    try:
        number = int(value) if integer else float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if number < minimum or number > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return number


class StableAudio3Adapter:
    adapter_id = DEFAULT_ADAPTER_ID
    label = "Stable Audio 3"
    description = "Official Stable Audio 3 and its ComfyUI workflow"
    models = (
        ModelDefinition("stable_audio_3_medium.safetensors", "Medium · High quality", 380.0, "mixed"),
        ModelDefinition("stable_audio_3_small_music.safetensors", "Small Music · Music", 120.0, "music"),
        ModelDefinition("stable_audio_3_small_sfx.safetensors", "Small SFX · Sound effects", 120.0, "sfx"),
    )

    def model(self, name: str) -> ModelDefinition:
        for model in self.models:
            if model.name == name:
                return model
        raise ValueError("Unsupported Stable Audio 3 model")

    def supports_backend(self, backend: str) -> bool:
        return backend in {"official", "comfyui"}

    def metadata(self, comfy_models: list[str]) -> dict[str, Any]:
        available = set(comfy_models)
        return {
            "id": self.adapter_id,
            "label": self.label,
            "description": self.description,
            "backends": ["official", "comfyui"],
            "capabilities": ["text", "variation", "inpaint", "continue", "lora", "batch"],
            "models": [
                {
                    "id": model.name,
                    "label": model.label,
                    "max_seconds": model.max_seconds,
                    "kind": model.kind,
                    "available_in_comfyui": model.name in available,
                }
                for model in self.models
            ],
        }

    def build_comfy_graph(self, request: dict[str, Any]) -> tuple[dict[str, Any], int]:
        model = self.model(str(request.get("model", self.models[0].name)))
        prompt = str(request.get("prompt", "")).strip()
        if not prompt:
            raise ValueError("Prompt is required")
        negative = str(request.get("negative", "")).strip()
        seconds = _number(request.get("seconds", 20), "seconds", 1, model.max_seconds)
        steps = _number(request.get("steps", 8), "steps", 1, 100, True)
        cfg = _number(request.get("cfg", 1), "CFG", 0, 25)
        denoise = _number(request.get("denoise", 1), "denoise", 0, 1)
        batch_size = _number(request.get("batch_size", 1), "batch size", 1, 4, True)
        seed_value = request.get("seed", "")
        seed = secrets.randbelow(2**63 - 1) if seed_value in (None, "", -1, "-1") else _number(seed_value, "seed", 0, 2**63 - 1, True)

        sampler = str(request.get("sampler", "lcm"))
        scheduler = str(request.get("scheduler", "simple"))
        if sampler not in {"lcm", "euler", "heun", "dpmpp_2m", "ddim"} or scheduler not in {"simple", "sgm_uniform", "karras", "normal"}:
            raise ValueError("Unsupported sampler or scheduler")

        output_format = str(request.get("format", "flac"))
        mode = str(request.get("mode", "text"))
        if mode not in {"text", "variation", "inpaint", "continue"}:
            raise ValueError("Unsupported generation mode")
        audio_file = Path(str(request.get("audio_file", ""))).name
        if mode != "text" and not audio_file:
            raise ValueError("Input audio is required for audio editing")
        mask_starts, mask_ends = str(request.get("mask_starts", "4")), str(request.get("mask_ends", "8"))
        feather_seconds = _number(request.get("feather_seconds", 0.15), "feather", 0, 2)
        tiled_decode = bool(request.get("tiled_decode", False))
        tile_size = _number(request.get("tile_size", 512), "tile size", 32, 8192, True)
        overlap = _number(request.get("overlap", 64), "overlap", 0, 1024, True)
        source_seconds = _number(request.get("source_seconds", 0), "source seconds", 0, model.max_seconds)
        if mode == "continue":
            if source_seconds <= 0:
                raise ValueError("Source audio duration is required for continuation")
            if seconds <= source_seconds:
                raise ValueError("Continuation duration must be longer than source audio")
            mask_starts, mask_ends = str(source_seconds), str(seconds)
        lora_name = str(request.get("lora_name", "")).strip().replace("\\", "/")
        if lora_name and (Path(lora_name).is_absolute() or ".." in Path(lora_name).parts):
            raise ValueError("Invalid LoRA path")
        lora_strength = _number(request.get("lora_strength", 1), "LoRA strength", -10, 10)
        save_class, save_inputs = "SaveAudio", {"filename_prefix": "audio/stable-audio-3"}
        if output_format.startswith("mp3-"):
            save_class, save_inputs = "SaveAudioMP3", {"filename_prefix": "audio/stable-audio-3", "quality": output_format.removeprefix("mp3-")}
        elif output_format.startswith("opus-"):
            save_class, save_inputs = "SaveAudioOpus", {"filename_prefix": "audio/stable-audio-3", "quality": output_format.removeprefix("opus-")}
        elif output_format != "flac":
            raise ValueError("Unsupported output format")

        graph: dict[str, Any] = {
            "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": model.name}},
            "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "t5gemma_b_b_ul2.safetensors", "type": "stable_audio"}},
            "3": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
            "4": {"class_type": "CLIPTextEncode", "inputs": {"text": negative, "clip": ["2", 0]}},
            "11": {"class_type": "ConditioningStableAudio", "inputs": {"positive": ["3", 0], "negative": ["4", 0], "seconds_start": 0.0, "seconds_total": seconds}},
            "6": {"class_type": "KSampler", "inputs": {"model": ["12", 0] if lora_name else ["1", 0], "seed": seed, "steps": steps, "cfg": cfg, "sampler_name": sampler, "scheduler": scheduler, "positive": ["11", 0], "negative": ["11", 1], "latent_image": ["10", 0] if mode != "text" else ["5", 0], "denoise": denoise}},
            "8": {"class_type": save_class, "inputs": {"audio": ["7", 0], **save_inputs}},
        }
        graph["7"] = {"class_type": "VAEDecodeAudioTiled", "inputs": {"samples": ["6", 0], "vae": ["1", 2], "tile_size": tile_size, "overlap": overlap}} if tiled_decode else {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["6", 0], "vae": ["1", 2]}}
        if mode != "text":
            graph["5"] = {"class_type": "LoadAudio", "inputs": {"audio": audio_file}}
            graph["10"] = {"class_type": "StableAudioPrepareTimeEdit", "inputs": {"audio": ["5", 0], "vae": ["1", 2], "mode": mode, "target_seconds": seconds, "mask_starts": mask_starts, "mask_ends": mask_ends, "feather_seconds": feather_seconds, "batch_size": batch_size}}
        else:
            graph["5"] = {"class_type": "EmptyLatentAudio", "inputs": {"seconds": seconds, "batch_size": batch_size}}
        if lora_name:
            graph["12"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": lora_name, "strength_model": lora_strength}}
        return graph, int(seed)


_ADAPTERS: dict[str, ModelAdapter] = {DEFAULT_ADAPTER_ID: StableAudio3Adapter()}


def adapter_for_request(request: dict[str, Any]) -> ModelAdapter:
    adapter_id = str(request.get("adapter", DEFAULT_ADAPTER_ID)).strip() or DEFAULT_ADAPTER_ID
    adapter = _ADAPTERS.get(adapter_id)
    if adapter is None:
        raise ValueError("Unsupported model adapter")
    return adapter


def adapter_catalog(comfy_models: list[str]) -> list[dict[str, Any]]:
    return [adapter.metadata(comfy_models) for adapter in _ADAPTERS.values()]
