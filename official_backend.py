from __future__ import annotations

"""Lazy local backend using Stability AI's official stable-audio-tools API.

The module deliberately imports torch/stable_audio_tools only when the first
official job is submitted. ComfyUI can therefore continue to run when the
optional official dependencies have not been installed yet.
"""

import secrets
import threading
import time
import importlib.util
import os
import json
from pathlib import Path
from typing import Callable


# Model downloads are handled explicitly with the `hf` CLI. Inference must not
# make background network requests, which can hang indefinitely on a broken TLS
# connection and leave the UI stuck at "loading official model".
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")


MODEL_REPOS = {
    "stable_audio_3_medium.safetensors": "stabilityai/stable-audio-3-medium",
    "stable_audio_3_small_music.safetensors": "stabilityai/stable-audio-3-small-music",
    "stable_audio_3_small_sfx.safetensors": "stabilityai/stable-audio-3-small-sfx",
}
T5GEMMA_REPO = "google/t5gemma-b-b-ul2"
SAMPLERS = {"pingpong", "euler", "rk4", "dpmpp"}
REQUIRED_MODULES = (
    "stable_audio_tools",
    "numpy",
    "soundfile",
    "torch",
    "torchaudio",
    "PIL",
    "sentencepiece",
    "transformers",
    "tokenizers",
)

_lock = threading.RLock()
_operation_lock = threading.RLock()
_loaded: dict[str, tuple[object, dict, int, int]] = {}
_last_error: str | None = None
_last_error_detail: str | None = None


def _hf_cache_root() -> Path:
    hf_home = os.environ.get("HF_HOME")
    if hf_home:
        return Path(hf_home).expanduser() / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def _repo_is_cached(repo: str) -> bool:
    repo_cache = _hf_cache_root() / ("models--" + repo.replace("/", "--")) / "snapshots"
    if not repo_cache.is_dir():
        return False
    for snapshot in repo_cache.iterdir():
        if not snapshot.is_dir() or not (snapshot / "model_config.json").is_file():
            continue
        if (snapshot / "model.safetensors").is_file() or (snapshot / "model.ckpt").is_file():
            return True
    return False


def _t5gemma_snapshot() -> Path | None:
    repo_cache = _hf_cache_root() / "models--google--t5gemma-b-b-ul2" / "snapshots"
    if not repo_cache.is_dir():
        return None
    candidates = sorted(repo_cache.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True)
    for snapshot in candidates:
        if not snapshot.is_dir():
            continue
        has_config = (snapshot / "config.json").is_file()
        # T5Gemma is normally published as sharded safetensors. Checking only
        # `model.safetensors` incorrectly reports a complete snapshot as absent.
        has_weights = any(snapshot.glob("*.safetensors")) or any(
            snapshot.glob("pytorch_model*.bin")
        )
        has_tokenizer = any(
            (snapshot / filename).is_file()
            for filename in ("tokenizer.json", "tokenizer.model", "spiece.model")
        )
        if has_config and has_weights and has_tokenizer:
            return snapshot
    return None


def _t5gemma_is_cached() -> bool:
    return _t5gemma_snapshot() is not None


def _hf_token_present() -> bool:
    if os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN"):
        return True
    hf_home = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface"))
    token_path = Path(os.environ.get("HF_TOKEN_PATH", hf_home / "token")).expanduser()
    try:
        return bool(token_path.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def require_model_access(model_name: str) -> None:
    """Fail before queueing when a gated official model cannot be loaded."""
    if model_name not in MODEL_REPOS:
        raise ValueError("Unsupported official model")
    repo = MODEL_REPOS[model_name]
    if not _repo_is_cached(repo):
        if _hf_token_present():
            raise RuntimeError(
                f"官方模型 {repo} 尚未完整缓存。请在 WSL 执行："
                f"/home/wct/ComfyUI/.venv/bin/hf download {repo} --max-workers 1"
            )
        raise RuntimeError(
            "官方模型属于 Hugging Face 受限仓库，WSL 当前未登录且模型未缓存。"
            f"请先在 https://huggingface.co/{repo} 同意许可，然后执行 "
            "/home/wct/ComfyUI/.venv/bin/hf auth login。"
        )
    if not _t5gemma_is_cached():
        raise RuntimeError(
            "Stable Audio 3 主模型已缓存，但官方后端还缺少 T5Gemma 文本编码器。"
            "请先同意 https://huggingface.co/google/t5gemma-b-b-ul2 的许可，再在 WSL 执行："
            "/home/wct/ComfyUI/.venv/bin/hf download google/t5gemma-b-b-ul2 --max-workers 1"
        )


def _rewrite_t5gemma_paths(
    value,
    in_t5gemma: bool = False,
    load_from: str = T5GEMMA_REPO,
):
    """Point SA3's T5Gemma conditioner at the official Google model repo."""
    if isinstance(value, list):
        return [
            _rewrite_t5gemma_paths(item, in_t5gemma, load_from)
            for item in value
        ]
    if not isinstance(value, dict):
        return value
    conditioner_type = " ".join(
        str(value.get(key, ""))
        for key in ("type", "id", "name", "model_name", "model_type")
    ).lower().replace("_", "")
    current_t5gemma = in_t5gemma or "t5gemma" in conditioner_type
    model_ref_keys = {
        "load_from",
        "model_path",
        "repo_id",
        "model_name",
        "pretrained_model_name_or_path",
    }
    result = {}
    for key, item in value.items():
        if key == "hf_kwargs" and isinstance(item, dict):
            # This is already the kwargs payload for Transformers; do not
            # recurse into it as if it were another conditioner config.
            result[key] = dict(item)
        elif (
            key in model_ref_keys
            and isinstance(item, str)
            and (current_t5gemma or item.startswith("stabilityai/stable-audio-3-"))
        ):
            result[key] = load_from
        else:
            result[key] = _rewrite_t5gemma_paths(item, current_t5gemma, load_from)
    if current_t5gemma and any(key in value for key in model_ref_keys):
        # The Stability model repositories keep T5Gemma under the
        # `t5gemma-b-b-ul2` subfolder. The standalone Google snapshot is rooted
        # at T5Gemma itself, so retaining that subfolder makes Transformers look
        # in a directory that does not exist.
        result["subfolder"] = None
    return result


def _create_model_offline(create_model_from_config, config):
    """Create SA3 while forcing its internally-created tokenizer to stay local.

    stable-audio-tools 0.0.20 does not expose tokenizer kwargs on
    T5GemmaConditioner, so passing an `hf_kwargs` config key is invalid. A
    short-lived patch at the Transformers class boundary gives that old API
    the compatible slow SentencePiece tokenizer without changing the package.
    """
    from transformers import AutoTokenizer

    original_from_pretrained = AutoTokenizer.from_pretrained

    def local_from_pretrained(pretrained_model_name_or_path, *args, **kwargs):
        kwargs["use_fast"] = False
        kwargs["local_files_only"] = True
        return original_from_pretrained(
            pretrained_model_name_or_path,
            *args,
            **kwargs,
        )

    AutoTokenizer.from_pretrained = local_from_pretrained
    try:
        return create_model_from_config(config)
    finally:
        AutoTokenizer.from_pretrained = original_from_pretrained


def _model_load_error(repo: str, exc: Exception) -> RuntimeError:
    detail = f"{type(exc).__name__}: {exc}"
    lowered = detail.lower()
    if "gatedrepo" in lowered or "restricted" in lowered or "authorized list" in lowered:
        message = (
            f"尚未获准访问官方模型 {repo}，或 WSL 中的 Hugging Face token 无效。"
            f"请在 https://huggingface.co/{repo} 同意许可后重新执行 hf auth login。"
        )
    elif "localentrynotfound" in lowered or "cannot find the requested files" in lowered:
        message = (
            f"官方模型 {repo} 未缓存，且当前无法从 Hugging Face 下载。"
            "请在 WSL 中完成 hf auth login 后，用 hf download 继续下载。"
        )
    elif "t5gemma" in lowered or "text encoder" in lowered:
        message = (
            "官方 T5Gemma 文本编码器加载失败："
            f"{detail}"
        )
    else:
        message = f"加载官方模型 {repo} 失败：{detail}"
    return RuntimeError(message)


def status() -> dict:
    """Return availability without importing the heavyweight backend."""
    with _lock:
        missing = [name for name in REQUIRED_MODULES if importlib.util.find_spec(name) is None]
        text_encoder_snapshot = _t5gemma_snapshot()
        return {
            "installed": not missing,
            "missing": missing,
            "available": bool(_loaded),
            "loaded_models": sorted(_loaded),
            "error": _last_error,
            "error_detail": _last_error_detail,
            "model_repos": MODEL_REPOS,
            "authenticated": _hf_token_present(),
            "offline_inference": True,
            "text_encoder_cached": text_encoder_snapshot is not None,
            "text_encoder_repo": T5GEMMA_REPO,
            "text_encoder_path": (
                str(text_encoder_snapshot) if text_encoder_snapshot is not None else None
            ),
            "ready": not missing and text_encoder_snapshot is not None,
            "cached_models": sorted(
                model_name
                for model_name, repo in MODEL_REPOS.items()
                if _repo_is_cached(repo)
            ),
        }


def _imports():
    global _last_error, _last_error_detail
    try:
        import numpy as np
        import soundfile as sf
        import torch
        import torchaudio
        from stable_audio_tools import create_model_from_config
        from stable_audio_tools.models.utils import load_ckpt_state_dict
        from stable_audio_tools.inference.generation import (
            generate_diffusion_cond_inpaint,
        )
    except Exception as exc:  # pragma: no cover - depends on optional install
        _last_error = (
            "官方后端依赖未安装或版本不兼容: "
            f"{type(exc).__name__}: {exc}"
        )
        _last_error_detail = f"{type(exc).__name__}: {exc}"
        raise RuntimeError(_last_error) from exc
    return (
        np,
        sf,
        torch,
        torchaudio,
        create_model_from_config,
        load_ckpt_state_dict,
        generate_diffusion_cond_inpaint,
    )


def _load_model(model_name: str):
    global _last_error, _last_error_detail
    if model_name not in MODEL_REPOS:
        raise ValueError("Unsupported official model")
    require_model_access(model_name)
    np, sf, torch, torchaudio, create_model_from_config, load_ckpt_state_dict, generate = _imports()
    with _operation_lock:
        with _lock:
            loaded = _loaded.get(model_name)
            if loaded is not None:
                return loaded, (np, sf, torch, torchaudio, generate)
            had_loaded_model = bool(_loaded)
            _loaded.clear()
        if had_loaded_model:
            torch.cuda.empty_cache()
        repo = MODEL_REPOS[model_name]
        try:
            from huggingface_hub import hf_hub_download

            model_config_path = hf_hub_download(
                repo,
                filename="model_config.json",
                repo_type="model",
                local_files_only=True,
            )
            with open(model_config_path, encoding="utf-8") as handle:
                t5_snapshot = _t5gemma_snapshot()
                if t5_snapshot is None:
                    raise RuntimeError(
                        "缺少官方 T5Gemma 文本编码器缓存。请先下载 "
                        f"{T5GEMMA_REPO} 的完整仓库。"
                    )
                config = _rewrite_t5gemma_paths(
                    json.load(handle),
                    load_from=str(t5_snapshot),
                )
            model = _create_model_offline(create_model_from_config, config)
            model_ckpt_path = hf_hub_download(
                repo,
                filename="model.safetensors",
                repo_type="model",
                local_files_only=True,
            )
            model.load_state_dict(load_ckpt_state_dict(model_ckpt_path))
        except Exception as exc:
            error = _model_load_error(repo, exc)
            _last_error = str(error)
            _last_error_detail = f"{type(exc).__name__}: {exc}"
            raise error from exc
        if not torch.cuda.is_available():
            raise RuntimeError("官方后端需要 CUDA")
        model = model.to("cuda").to(torch.float16)
        sample_rate = int(config["sample_rate"])
        sample_size = int(config["sample_size"])
        loaded = (model, config, sample_rate, sample_size)
        with _lock:
            _loaded[model_name] = loaded
            _last_error = None
            _last_error_detail = None
        return loaded, (np, sf, torch, torchaudio, generate)


def unload() -> None:
    """Release the official model before handing VRAM back to ComfyUI."""
    with _operation_lock:
        with _lock:
            if not _loaded:
                return
            _loaded.clear()
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass


def _audio_tensor(path: Path, sample_rate: int, torch, torchaudio):
    import soundfile as sf

    data, source_rate = sf.read(path, always_2d=True, dtype="float32")
    tensor = torch.from_numpy(data.T.copy())
    if source_rate != sample_rate:
        tensor = torchaudio.functional.resample(tensor, source_rate, sample_rate)
    return sample_rate, tensor


def _spectrogram_image(waveform, sample_rate: int, path: Path, torch, torchaudio) -> None:
    """Render a compact Mel spectrogram without requiring matplotlib."""
    from PIL import Image

    if waveform.dim() == 3:
        waveform = waveform[0]
    if waveform.dim() == 1:
        waveform = waveform.unsqueeze(0)
    mono = waveform[0].detach().float().cpu()
    mel = torchaudio.transforms.MelSpectrogram(
        sample_rate=sample_rate,
        n_fft=1024,
        hop_length=512,
        n_mels=128,
        power=2.0,
    )(mono)
    db = 10.0 * torch.log10(mel.clamp_min(1e-10))
    high = torch.quantile(db.flatten(), 0.995)
    normalized = ((db - (high - 80.0)) / 80.0).clamp(0, 1).flip(0)
    values = (normalized * 255).to(torch.uint8).numpy()
    image = Image.fromarray(values, mode="L").resize((960, 320)).convert("RGB")
    image.save(path, "PNG")


def source_name_for_request(request: dict) -> str:
    """Return an input filename only for modes that actually edit audio."""
    if str(request.get("mode", "text")) == "text":
        return ""
    return Path(str(request.get("audio_file", ""))).name


def _generate_one(
    request: dict,
    input_path_for: Callable[[str], Path],
    output_dir: Path,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Generate one official-backend WAV and return an output descriptor."""
    model_name = str(request.get("model", "stable_audio_3_medium.safetensors"))
    prompt = str(request.get("prompt", "")).strip()
    if not prompt:
        raise ValueError("Prompt is required")
    if progress:
        repo = MODEL_REPOS.get(model_name, model_name)
        suffix = "" if _repo_is_cached(repo) else "（首次使用需要下载模型）"
        progress(f"正在加载官方模型：{repo}{suffix}")
    model_info, deps = _load_model(model_name)
    model, config, sample_rate, sample_size = model_info
    np, sf, torch, torchaudio, generate_impl = deps
    if progress:
        progress("官方模型已就绪，正在准备生成参数")

    duration = max(1, min(int(float(request.get("seconds", 20))), sample_size // sample_rate))
    steps = max(1, min(int(request.get("steps", 8)), 500))
    cfg_scale = max(0.0, min(float(request.get("cfg", 1)), 25.0))
    seed_value = request.get("seed", -1)
    parsed_seed = -1 if seed_value in (None, "") else int(seed_value)
    seed = parsed_seed if parsed_seed > 0 else -1
    sampler_type = str(request.get("official_sampler", "pingpong"))
    if sampler_type not in SAMPLERS:
        raise ValueError("Unsupported official sampler")
    sigma_max = max(0.0, min(float(request.get("sigma_max", 1)), 1.0))
    apg_scale = max(0.0, min(float(request.get("apg_scale", 1)), 1.0))
    duration_padding = max(0.0, min(float(request.get("duration_padding", 6)), 30.0))
    init_noise = max(0.01, min(float(request.get("init_noise_level", 0.9)), 1.0))
    preview_every = max(0, min(int(request.get("preview_every", 0)), 100))
    negative = str(request.get("negative", "")).strip()
    mode = str(request.get("mode", "text"))
    source_name = source_name_for_request(request)
    source_path = input_path_for(source_name) if source_name else None
    if mode != "text" and source_path is None:
        raise ValueError("Input audio is required for official audio editing")

    model_dtype = next(model.parameters()).dtype
    init_audio = None
    inpaint_audio = None
    if source_path is not None:
        audio = _audio_tensor(source_path, sample_rate, torch, torchaudio)
        if mode == "variation":
            init_audio = audio
        else:
            inpaint_audio = audio

    source_seconds = float(request.get("source_seconds", 0) or 0)
    mask_start_raw = str(request.get("mask_starts", 0) or 0)
    mask_end_raw = str(request.get("mask_ends", 0) or 0)
    if "," in mask_start_raw or "," in mask_end_raw:
        raise ValueError("官方后端一次只支持一个重绘区间")
    mask_start = float(mask_start_raw)
    mask_end = float(mask_end_raw)
    if mode == "continue":
        if source_seconds <= 0:
            raise ValueError("Source audio duration is required for continuation")
        mask_start, mask_end = source_seconds, float(duration)
    if mode != "inpaint":
        # Official inpainting accepts one interval. A variation has no mask;
        # continuation uses the source duration as the mask start.
        mask_start = source_seconds if mode == "continue" else 0.0
        mask_end = float(duration) if mode == "continue" else 0.0

    conditioning = [{"prompt": prompt, "seconds_total": duration}]
    negative_conditioning = [{"prompt": negative, "seconds_total": duration}] if negative else None
    output_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(8)
    preview_files: list[dict[str, str]] = []
    kwargs = {
        "steps": steps,
        "cfg_scale": cfg_scale,
        "conditioning": conditioning,
        "negative_conditioning": negative_conditioning,
        "sample_size": sample_size,
        "sampler_type": sampler_type,
        "seed": seed,
        "device": "cuda",
        "sigma_max": sigma_max,
        "apg_scale": apg_scale,
        "duration_padding_sec": duration_padding,
    }
    if preview_every > 0:
        def preview_callback(info):
            step = int(info.get("i", 0))
            if step % preview_every != 0:
                return
            try:
                denoised = info["denoised"]
                if model.pretransform is not None:
                    denoised = model.pretransform.decode(denoised)
                preview_name = f"official-preview-{token}-step-{step + 1}.png"
                _spectrogram_image(
                    denoised,
                    sample_rate,
                    output_dir / preview_name,
                    torch,
                    torchaudio,
                )
                preview_files.append({"filename": preview_name, "label": f"Step {step + 1}"})
                if progress:
                    progress(f"官方采样中：已生成 Step {step + 1} 频谱预览")
            except Exception:
                return

        kwargs["callback"] = preview_callback
    if init_audio is not None:
        kwargs["init_audio"] = (init_audio[0], init_audio[1].to(model_dtype))
        kwargs["init_noise_level"] = init_noise
    if inpaint_audio is not None:
        kwargs["inpaint_audio"] = (inpaint_audio[0], inpaint_audio[1].to(model_dtype))
        if mask_end > mask_start:
            kwargs["inpaint_mask_start_seconds"] = max(0.0, mask_start)
            kwargs["inpaint_mask_end_seconds"] = min(float(duration), mask_end)

    if progress:
        progress(f"官方采样中：{sampler_type} · {steps} steps")
    started = time.time()
    with torch.inference_mode():
        output = generate_impl(model, **kwargs)
    if progress:
        progress(f"官方解码与保存中：{time.time() - started:.1f} 秒")

    cut_to_total = bool(request.get("cut_to_seconds_total", True))
    if cut_to_total:
        output = output[..., : duration * sample_rate]
    if output.dim() == 3:
        output = output[0]
    spectrogram_name = f"official-spectrogram-{token}.png"
    _spectrogram_image(
        output,
        sample_rate,
        output_dir / spectrogram_name,
        torch,
        torchaudio,
    )
    output = output.detach().float().clamp(-1, 1).cpu().numpy()
    if output.ndim == 1:
        output = output[:, None]
    elif output.shape[0] <= 2:
        output = output.T
    filename = f"official-{model_name.removesuffix('.safetensors')}-{token}.wav"
    path = output_dir / filename
    sf.write(path, output, sample_rate, subtype="PCM_16")
    return {
        "filename": filename,
        "subfolder": "official",
        "type": "official",
        "seed": seed,
        "duration": duration if cut_to_total else sample_size // sample_rate,
        "spectrogram": spectrogram_name,
        "previews": preview_files,
    }


def generate(
    request: dict,
    input_path_for: Callable[[str], Path],
    output_dir: Path,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Generate one or more variants while reusing the loaded official model."""
    try:
        batch_size = max(1, min(int(request.get("batch_size", 1)), 4))
    except (TypeError, ValueError):
        batch_size = 1
    if batch_size == 1:
        return _generate_one(request, input_path_for, output_dir, progress)

    results: list[dict] = []
    seed_value = request.get("seed", -1)
    fixed_seed = seed_value not in (None, "", -1, "-1")
    base_seed = int(seed_value) if fixed_seed else None
    for index in range(batch_size):
        variant_request = dict(request)
        variant_request["seed"] = base_seed + index if base_seed is not None else -1
        if progress:
            progress(f"官方变体 {index + 1}/{batch_size}")
        results.append(_generate_one(variant_request, input_path_for, output_dir, progress))
    first = dict(results[0])
    first["batch_outputs"] = results
    return first
