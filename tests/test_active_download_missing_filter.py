import os
import sys
import unittest
from unittest.mock import MagicMock

for mod_name in ["comfy_api", "comfy_api.latest", "folder_paths", "server", "aiohttp", "aiohttp.web"]:
    sys.modules.setdefault(mod_name, MagicMock())

current_dir = os.path.dirname(os.path.abspath(__file__))
repo_dir = os.path.dirname(current_dir)
parent_dir = os.path.dirname(repo_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

import ComfyUI_HuggingFace_Downloader.web_api as web_api


class TestFilterActiveDownloadsFromMissing(unittest.TestCase):
    def setUp(self):
        with web_api.download_status_lock:
            self._orig_status = dict(web_api.download_status)
            web_api.download_status.clear()
        with web_api.download_queue_lock:
            self._orig_queue = list(web_api.download_queue)
            web_api.download_queue.clear()

    def tearDown(self):
        with web_api.download_status_lock:
            web_api.download_status.clear()
            web_api.download_status.update(self._orig_status)
        with web_api.download_queue_lock:
            web_api.download_queue.clear()
            web_api.download_queue.extend(self._orig_queue)

    def test_excludes_actively_downloading_and_verifying_models(self):
        with web_api.download_status_lock:
            web_api.download_status["dl_1"] = {
                "status": "downloading",
                "filename": "qwen3.8_27b_uncensored_w4a8_convrot.safetensors",
                "folder": "text_encoders",
            }
            web_api.download_status["dl_2"] = {
                "status": "verifying",
                "filename": "minimax_h3_vae.safetensors",
                "folder": "vae",
            }
            web_api.download_status["dl_3"] = {
                "status": "failed",
                "filename": "broken_model.safetensors",
                "folder": "checkpoints",
            }

        result = {
            "missing": [
                {
                    "filename": "qwen3.8_27b_uncensored_w4a8_convrot.safetensors",
                    "requested_path": "qwen3.8_27b_uncensored_w4a8_convrot.safetensors",
                    "folder": "text_encoders",
                },
                {
                    "filename": "minimax_h3_vae.safetensors",
                    "requested_path": "vae/minimax_h3_vae.safetensors",
                    "folder": "vae",
                },
                {
                    "filename": "broken_model.safetensors",
                    "requested_path": "broken_model.safetensors",
                    "folder": "checkpoints",
                },
            ],
            "found": [],
        }

        filtered = web_api._filter_active_downloads_from_missing(result)
        self.assertEqual(
            [m["filename"] for m in filtered["missing"]],
            ["broken_model.safetensors"],
        )
        self.assertEqual(len(filtered["found"]), 2)
        self.assertTrue(all(f.get("in_progress") for f in filtered["found"]))

    def test_matches_exact_destination_path_with_subfolders(self):
        with web_api.download_status_lock:
            web_api.download_status["dl_sub"] = {
                "status": "downloading",
                "filename": "style.safetensors",
                "folder": "loras/wan",
                "destination_key": "file|loras/wan|style.safetensors",
            }

        result = {
            "missing": [
                {
                    "filename": "style.safetensors",
                    "requested_path": "wan/style.safetensors",
                    "folder": "loras",
                },
                {
                    "filename": "style.safetensors",
                    "requested_path": "other/style.safetensors",
                    "folder": "loras",
                },
                {
                    "filename": "style.safetensors",
                    "requested_path": "style.safetensors",
                    "folder": "loras",
                },
                {
                    "filename": "style.safetensors",
                    "requested_path": "wan/style.safetensors",
                    "folder": "checkpoints",
                },
            ],
            "found": [],
        }

        filtered = web_api._filter_active_downloads_from_missing(result)
        self.assertEqual(
            [(m["folder"], m["requested_path"]) for m in filtered["missing"]],
            [
                ("loras", "other/style.safetensors"),
                ("loras", "style.safetensors"),
                ("checkpoints", "wan/style.safetensors"),
            ],
        )
        self.assertEqual(len(filtered["found"]), 1)
        self.assertEqual(filtered["found"][0]["requested_path"], "wan/style.safetensors")
        self.assertTrue(filtered["found"][0]["in_progress"])

    def test_destination_key_uses_actual_target_path_not_requested_subfolder(self):
        with web_api.download_status_lock:
            web_api.download_status["dl_root"] = {
                "status": "queued",
                "filename": "wan/style.safetensors",
                "requested_path": "wan/style.safetensors",
                "target_filename": "style.safetensors",
                "folder": "loras",
                "destination_key": "file|loras|style.safetensors",
            }

        result = {
            "missing": [
                {
                    "filename": "style.safetensors",
                    "requested_path": "wan/style.safetensors",
                    "folder": "loras",
                },
                {
                    "filename": "style.safetensors",
                    "requested_path": "style.safetensors",
                    "folder": "loras",
                },
            ],
            "found": [],
        }

        filtered = web_api._filter_active_downloads_from_missing(result)
        self.assertEqual(
            [m["requested_path"] for m in filtered["missing"]],
            ["wan/style.safetensors"],
        )

    def test_disk_path_and_queue_items_and_statuses(self):
        with web_api.download_status_lock:
            web_api.download_status["dl_disk"] = {
                "status": "verifying",
                "path": "/workspace/ComfyUI/models/loras/wan/disk_model.safetensors",
            }
            web_api.download_status["dl_cancelled"] = {
                "status": "cancelled",
                "filename": "cancelled_model.safetensors",
                "folder": "checkpoints",
            }
            web_api.download_status["dl_completed"] = {
                "status": "completed",
                "filename": "done_model.safetensors",
                "folder": "checkpoints",
            }
            web_api.download_status["dl_paused"] = {
                "status": "paused",
                "filename": "paused_model.safetensors",
                "folder": "vae",
            }
        with web_api.download_queue_lock:
            web_api.download_queue.append({
                "download_id": "q_only",
                "filename": "queued_only.safetensors",
                "folder": "diffusion_models",
                "destination_key": "file|diffusion_models|queued_only.safetensors",
            })

        result = {
            "missing": [
                {"filename": "disk_model.safetensors", "requested_path": "wan/disk_model.safetensors", "folder": "loras"},
                {"filename": "paused_model.safetensors", "requested_path": "paused_model.safetensors", "folder": "vae"},
                {"filename": "queued_only.safetensors", "requested_path": "queued_only.safetensors", "folder": "diffusion_models"},
                {"filename": "cancelled_model.safetensors", "requested_path": "cancelled_model.safetensors", "folder": "checkpoints"},
                {"filename": "done_model.safetensors", "requested_path": "done_model.safetensors", "folder": "checkpoints"},
            ],
            "found": [],
        }

        filtered = web_api._filter_active_downloads_from_missing(result)
        self.assertEqual(
            [m["filename"] for m in filtered["missing"]],
            ["cancelled_model.safetensors", "done_model.safetensors"],
        )

    def test_folder_download_matches_folder_entries_only(self):
        with web_api.download_status_lock:
            web_api.download_status["dl_folder"] = {
                "status": "downloading",
                "download_mode": "folder",
                "folder": "loras/my_pack",
                "filename": "org/my_pack",
                "destination_key": "folder|loras/my_pack|org/my_pack|",
            }

        result = {
            "missing": [
                {"download_mode": "folder", "folder": "loras/my_pack", "filename": "my_pack"},
                {"download_mode": "folder", "folder": "loras/other_pack", "filename": "other_pack"},
                {"download_mode": "file", "folder": "loras", "filename": "my_pack"},
            ],
            "found": [],
        }

        filtered = web_api._filter_active_downloads_from_missing(result)
        self.assertEqual(
            [(m["download_mode"], m["folder"]) for m in filtered["missing"]],
            [("folder", "loras/other_pack"), ("file", "loras")],
        )


if __name__ == "__main__":
    unittest.main()
