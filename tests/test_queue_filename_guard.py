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


class TestQueueFilenameGuard(unittest.TestCase):
    def test_bare_folder_name_replaced_by_url_filename_and_folder_recovered(self):
        url = "https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files/vae/wan2.2_vae.safetensors"
        model = {
            "filename": "vae",
            "target_filename": "vae",
            "display_name": "vae",
            "requested_path": "vae",
            "url": url,
            "folder": "checkpoints",
        }
        filename, folder, display_name, requested_path, target_filename = web_api._resolve_queued_file_identity(
            model,
            "checkpoints",
            url,
            is_hf_file_download=True,
            folder_locked=False,
        )
        self.assertEqual(filename, "wan2.2_vae.safetensors")
        self.assertEqual(target_filename, "wan2.2_vae.safetensors")
        self.assertEqual(display_name, "wan2.2_vae.safetensors")
        self.assertIsNone(requested_path)
        self.assertEqual(folder, "vae")

    def test_bare_text_encoders_replaced_by_url_filename(self):
        url = "https://huggingface.co/Comfy-Org/qwen/resolve/main/qwen3.5_9b_int8_convrot.safetensors"
        model = {
            "filename": "text_encoders",
            "target_filename": "text_encoders",
            "display_name": "text_encoders",
            "requested_path": "text_encoders",
            "url": url,
            "folder": "checkpoints",
        }
        filename, folder, display_name, requested_path, target_filename = web_api._resolve_queued_file_identity(
            model,
            "checkpoints",
            url,
            is_hf_file_download=True,
            folder_locked=False,
        )
        self.assertEqual(filename, "qwen3.5_9b_int8_convrot.safetensors")
        self.assertEqual(target_filename, "qwen3.5_9b_int8_convrot.safetensors")
        self.assertEqual(display_name, "qwen3.5_9b_int8_convrot.safetensors")
        self.assertIsNone(requested_path)
        self.assertEqual(folder, "text_encoders")

    def test_real_filename_is_preserved(self):
        url = "https://huggingface.co/Comfy-Org/qwen/resolve/main/original_name.safetensors"
        model = {
            "filename": "custom_alias.safetensors",
            "target_filename": "custom_alias.safetensors",
            "display_name": "custom_alias.safetensors",
            "requested_path": "sub/custom_alias.safetensors",
            "url": url,
            "folder": "text_encoders",
        }
        filename, folder, display_name, requested_path, target_filename = web_api._resolve_queued_file_identity(
            model,
            "text_encoders",
            url,
            is_hf_file_download=True,
            folder_locked=True,
        )
        self.assertEqual(filename, "custom_alias.safetensors")
        self.assertEqual(target_filename, "custom_alias.safetensors")
        self.assertEqual(display_name, "custom_alias.safetensors")
        self.assertEqual(requested_path, "sub/custom_alias.safetensors")
        self.assertEqual(folder, "text_encoders")


if __name__ == "__main__":
    unittest.main()
