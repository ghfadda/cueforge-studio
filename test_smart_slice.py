from __future__ import annotations

import io
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf

import app
import model_adapters
from http.server import ThreadingHTTPServer
from threading import Thread


class SmartSliceTests(unittest.TestCase):
    sample_rate = 48000

    def make_footsteps(self) -> bytes:
        audio = np.zeros((self.sample_rate * 3, 2), dtype=np.float32)
        starts = [0.30, 0.95, 1.60, 2.25]
        durations = [0.12, 0.18, 0.15, 0.20]
        amplitudes = [0.9, 0.7, 0.8, 0.65]
        rng = np.random.default_rng(42)
        for start, duration, amplitude in zip(starts, durations, amplitudes):
            count = round(duration * self.sample_rate)
            position = round(start * self.sample_rate)
            envelope = np.exp(-np.linspace(0, 5, count, dtype=np.float32))
            body = np.sin(2 * np.pi * 110 * np.arange(count) / self.sample_rate)
            grit = rng.normal(0, 0.35, count)
            event = amplitude * envelope * (0.7 * body + 0.3 * grit)
            audio[position : position + count, 0] = event
            audio[position : position + count, 1] = event * 0.92
        buffer = io.BytesIO()
        sf.write(buffer, audio, self.sample_rate, format="WAV", subtype="PCM_24")
        return buffer.getvalue()

    def run_slice(self, target_seconds: float) -> tuple[dict, Path]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        request = {
            "filename": "sand-footsteps.wav",
            "subfolder": "official",
            "threshold_db": -30,
            "min_silence": 0.18,
            "pre_roll": 0.03,
            "tail": 0.15,
            "target_seconds": target_seconds,
            "normalize": True,
        }
        with (
            mock.patch.object(app, "SLICE_OUTPUT_ROOT", root),
            mock.patch.object(app, "output_audio_bytes", return_value=self.make_footsteps()),
        ):
            result = app.smart_slice(request)
        return result, root

    def test_auto_alignment_uses_identical_frame_counts(self) -> None:
        result, root = self.run_slice(0)
        self.assertEqual(result["count"], 4)
        frame_counts = []
        for file in root.rglob("*.wav"):
            frame_counts.append(sf.info(file).frames)
        self.assertEqual(len(frame_counts), 4)
        self.assertEqual(len(set(frame_counts)), 1)
        self.assertEqual(frame_counts[0], result["samples_per_file"])

        archive_path = next(root.rglob("*.zip"))
        with zipfile.ZipFile(archive_path) as archive:
            self.assertEqual(len(archive.namelist()), 4)

    def test_fixed_alignment_matches_exact_requested_duration(self) -> None:
        result, root = self.run_slice(0.75)
        self.assertEqual(result["samples_per_file"], 36000)
        self.assertEqual(result["aligned_seconds"], 0.75)
        for file in root.rglob("*.wav"):
            self.assertEqual(sf.info(file).frames, 36000)

    def test_custom_output_path_receives_wavs_and_zip(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        managed_root = root / "managed"
        export_root = root / "exports"
        request = {
            "filename": "sand-footsteps.wav",
            "subfolder": "official",
            "threshold_db": -30,
            "min_silence": 0.18,
            "pre_roll": 0.03,
            "tail": 0.15,
            "target_seconds": 0,
            "normalize": True,
            "output_path": str(export_root),
        }
        with (
            mock.patch.object(app, "SLICE_OUTPUT_ROOT", managed_root),
            mock.patch.object(app, "SLICE_EXPORT_ROOTS", (root,)),
            mock.patch.object(app, "output_audio_bytes", return_value=self.make_footsteps()),
        ):
            result = app.smart_slice(request)

        exported_dir = Path(result["output_path"])
        self.assertEqual(len(list(exported_dir.glob("*.wav"))), 4)
        self.assertEqual(len(list(exported_dir.glob("*.zip"))), 1)
        self.assertTrue(exported_dir.parent.samefile(export_root))

    def test_relative_or_outside_output_path_is_rejected(self) -> None:
        with mock.patch.object(app, "SLICE_EXPORT_ROOTS", (Path("/home/wct"),)):
            with self.assertRaisesRegex(ValueError, "absolute"):
                app.resolve_slice_export_root("Desktop/Footsteps")
            with self.assertRaisesRegex(ValueError, "inside"):
                app.resolve_slice_export_root("/tmp/Footsteps")

    def test_generated_audio_exports_to_selected_folder(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        audio_bytes = self.make_footsteps()
        with (
            mock.patch.object(app, "SELECTED_OUTPUT_ROOT", root),
            mock.patch.object(app, "output_audio_bytes", return_value=audio_bytes),
        ):
            result = app.export_generated_files(
                {
                    "output_path": str(root),
                    "files": [
                        {"filename": "generated-footsteps.wav", "subfolder": "audio"}
                    ],
                }
            )
        exported = root / "generated-footsteps.wav"
        self.assertEqual(result["count"], 1)
        self.assertTrue(exported.is_file())
        self.assertEqual(exported.read_bytes(), audio_bytes)


    def test_suggest_filename_extracts_keywords(self) -> None:
        prompt = "A clean isolated Foley sequence of footsteps walking on sand at 108 BPM"
        name = app.suggest_filename(prompt)
        self.assertIn("footsteps", name)
        self.assertIn("sand", name)
        self.assertIn("bpm", name)
        self.assertNotIn("clean", name)
        self.assertNotIn("isolated", name)

    def test_official_text_mode_ignores_stale_audio_input(self) -> None:
        request = {"mode": "text", "audio_file": "deleted-comfy-input.wav"}
        self.assertEqual(app.official_backend.source_name_for_request(request), "")
        request["mode"] = "variation"
        self.assertEqual(
            app.official_backend.source_name_for_request(request),
            "deleted-comfy-input.wav",
        )

    def test_sanitize_filename_stem_handles_special_chars(self) -> None:
        self.assertEqual(app.sanitize_filename_stem("hello/world"), "hello-world")
        self.assertEqual(app.sanitize_filename_stem('file:name*?'), "file_name")
        self.assertEqual(app.sanitize_filename_stem(""), "audio")
        self.assertEqual(app.sanitize_filename_stem("..."), "audio")

    def test_custom_name_used_in_export(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        audio_bytes = self.make_footsteps()
        with (
            mock.patch.object(app, "SELECTED_OUTPUT_ROOT", root),
            mock.patch.object(app, "output_audio_bytes", return_value=audio_bytes),
        ):
            result = app.export_generated_files(
                {
                    "output_path": str(root),
                    "custom_name": "sand-walk",
                    "files": [
                        {"filename": "generated-footsteps.wav", "subfolder": "audio"}
                    ],
                }
            )
        exported = root / "sand-walk.wav"
        self.assertTrue(exported.is_file())
        self.assertEqual(result["files"], ["sand-walk.wav"])

    def test_custom_name_used_in_slice(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        request = {
            "filename": "sand-footsteps.wav",
            "subfolder": "official",
            "threshold_db": -30,
            "min_silence": 0.18,
            "pre_roll": 0.03,
            "tail": 0.15,
            "target_seconds": 0,
            "normalize": True,
            "custom_name": "sand-step",
        }
        with (
            mock.patch.object(app, "SLICE_OUTPUT_ROOT", root),
            mock.patch.object(app, "output_audio_bytes", return_value=self.make_footsteps()),
        ):
            result = app.smart_slice(request)
        filenames = [f["filename"] for f in result["files"]]
        self.assertTrue(all(fn.startswith("sand-step_slice_") for fn in filenames))

    def test_agent_batch_rejects_missing_items_or_prompt(self) -> None:
        with self.assertRaisesRegex(ValueError, "items"):
            app.submit_agent_batch({"items": []})
        with self.assertRaisesRegex(ValueError, "requires a prompt"):
            app.submit_agent_batch({"items": [{"backend": "official"}]})

    def test_agent_batch_reports_outputs_and_quality(self) -> None:
        with app.AGENT_API_LOCK:
            app.AGENT_JOBS.clear()
        request = {"items": [{"backend": "official", "prompt": "dry stone footstep", "custom_name": "stone_step"}]}
        output = [{"filename": "stone.wav", "subfolder": "official"}]
        analysis = {"peak_db": -2.0, "rms_db": -18.0, "silence_percent": 5.0, "clipped_percent": 0.0}
        with (
            mock.patch.object(app.AGENT_EXECUTOR, "submit", return_value=None),
            mock.patch.object(app, "_agent_generate", return_value=output),
            mock.patch.object(app, "analyze_audio", return_value=analysis),
        ):
            submitted = app.submit_agent_batch(request)
            self.assertEqual(submitted["status"], "queued")
            app._run_agent_batch(submitted["id"])
            result = app.agent_job_status(submitted["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["items"][0]["status"], "completed")
        self.assertEqual(result["items"][0]["quality"], "passed")
        self.assertIn("/api/audio?filename=stone.wav", result["items"][0]["outputs"][0]["url"])

    def test_agent_cancel_marks_queued_job(self) -> None:
        with app.AGENT_API_LOCK:
            app.AGENT_JOBS.clear()
        with mock.patch.object(app.AGENT_EXECUTOR, "submit", return_value=None):
            submitted = app.submit_agent_batch({"items": [{"prompt": "wind ambience"}]})
        with mock.patch.object(app, "comfy_request", side_effect=OSError("offline")):
            result = app.cancel_agent_job(submitted["id"])
        self.assertTrue(result["cancel_requested"])
        self.assertEqual(result["status"], "cancelling")

    def test_agent_endpoint_rejects_request_without_token(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.StableAudioHandler)
        server.share_requires_token = False
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/api/agent/status"
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(url, timeout=3)
        self.assertEqual(raised.exception.code, 401)

    def test_default_adapter_catalog_and_comfy_graph(self) -> None:
        catalog = model_adapters.adapter_catalog(["stable_audio_3_small_sfx.safetensors"])
        self.assertEqual(catalog[0]["id"], "stable-audio-3")
        self.assertEqual(len(catalog[0]["models"]), 3)
        sfx = next(item for item in catalog[0]["models"] if item["kind"] == "sfx")
        self.assertTrue(sfx["available_in_comfyui"])
        graph, seed = app.build_graph(
            {"adapter": "stable-audio-3", "model": sfx["id"], "prompt": "dry footstep", "seed": 42}
        )
        self.assertEqual(seed, 42)
        self.assertEqual(graph["1"]["inputs"]["ckpt_name"], sfx["id"])

    def test_unknown_adapter_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "adapter"):
            app.build_graph({"adapter": "not-installed", "prompt": "test"})


if __name__ == "__main__":
    unittest.main()
