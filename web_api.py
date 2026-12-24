import os
import json
import traceback
import threading
import time
import uuid
import asyncio
import mimetypes
import shutil
import re
from collections import Counter
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, unquote
from aiohttp import web
from .backup import (
    backup_to_huggingface,
    restore_from_huggingface,
    get_backup_browser_tree,
    backup_selected_to_huggingface,
    restore_selected_from_huggingface,
    delete_selected_from_huggingface,
    create_hf_backup_repo,
    get_backup_tasks_snapshot,
    cancel_backup_task,
    set_backup_status_notifier,
)
from .file_manager import (
    get_model_subfolders,
    resolve_target_dir,
    resolve_model_absolute_path,
    get_allowed_model_roots,
    is_path_within_allowed_roots,
    sanitize_rel_folder,
)
from . import model_discovery
from .model_discovery import process_workflow_for_missing_models, SearchCancelledException
from .downloader import (
    run_download,
    run_download_folder,
    run_download_url,
    get_remote_file_metadata,
    get_blob_paths,
    get_token,
    get_civitai_token,
    has_civitai_token,
    abort_direct_transfers,
    get_xet_live_progress,
    check_hf_repo_access,
)
from .civitai_client import (
    CIVITAI_HOSTS,
    CivitaiError,
    is_civitai_url,
    parse_civitai_url,
    resolve_civitai_target,
    search_civitai_variants,
    strip_token_from_url,
)
from .parse_link import parse_link
try:
    import folder_paths
except Exception:
    folder_paths = None

download_queue = []
download_queue_lock = threading.Lock()
download_status = {}
download_status_lock = threading.Lock()
download_worker_running = False
search_status = {}
search_status_lock = threading.Lock()
pending_verifications = []
pending_verifications_lock = threading.Lock()
cancel_requests = set()
cancel_requests_lock = threading.Lock()
paused_downloads = {}
pause_requests = set()
pause_requests_lock = threading.Lock()
_ws_broadcast_lock = threading.Lock()
_ws_last_sent_at: dict[str, float] = {}
_folder_structure_cache_lock = threading.Lock()
_folder_structure_cache: dict = {"timestamp": 0.0, "folders": None}
_FOLDER_STRUCTURE_CACHE_TTL_SECONDS = 5.0
_persist_state_lock = threading.Lock()
_persist_state_pending = False
_setup_targets_lock = threading.Lock()
_setup_registered_target_ids: set[int] = set()
_startup_recovery_started = False
SETTINGS_REL_PATH = os.path.join("user", "default", "comfy.settings.json")
MODEL_LIBRARY_CLOUD_CATALOG_PATH_CANDIDATES = [
    os.path.join(
        os.path.dirname(__file__),
        "metadata",
        "marketplace_extract",
        "from_dump",
        "cloud_marketplace_models.json",
    ),
    os.path.join(
        os.path.dirname(__file__),
        "metadata",
        "marketplace_extract",
        "cloud_marketplace_models.json",
    ),
]
MODEL_LIBRARY_PRIORITY_CATALOG_PATH = os.path.join(
    os.path.dirname(__file__), "metadata", "popular-models.json"
)
HUGGINGFACE_HOST = "huggingface.co"
MODEL_LIBRARY_EXTENSIONS = {
    ".safetensors",
    ".ckpt",
    ".pt",
    ".pth",
    ".bin",
    ".gguf",
    ".onnx",
    ".json",
    ".yaml",
    ".yml",
    ".torchscript",
    ".zip",
}
MODEL_EXPLORER_BASE_CANONICAL_SPACE_RE = re.compile(r"[\s_-]+")
MODEL_EXPLORER_BASE_CANONICAL_ALNUM_RE = re.compile(r"[^a-z0-9]+")
MODEL_EXPLORER_HUNYUAN_VIDEO_15_RE = re.compile(r"\b1(?:[.\s_-]?5)\b")
MODEL_LIBRARY_LOCAL_TYPE_MAP = {
    "checkpoints": "checkpoint",
    "diffusion_models": "diffusion_model",
    "loras": "lora",
    "controlnet": "controlnet",
    "vae": "vae",
    "text_encoders": "text_encoder",
    "clip_vision": "clip_vision",
    "upscale_models": "upscale",
    "embeddings": "embedding",
    "ipadapter": "ipadapter",
    "sam2": "sam2",
    "sam": "sam",
    "depthanything": "depthanything",
}
MODEL_LIBRARY_ASSET_ROUTE_BASE = "/api/hf_model_library_assets"
MODEL_LIBRARY_ASSET_CACHE_TTL_SECONDS = 2.0
MODEL_LIBRARY_PREVIEW_URL = (
    "data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%20320%20320'%3E"
    "%3Cdefs%3E%3ClinearGradient%20id='g'%20x1='0'%20y1='0'%20x2='1'%20y2='1'%3E"
    "%3Cstop%20offset='0%25'%20stop-color='%23d6d7dc'/%3E%3Cstop%20offset='100%25'%20stop-color='%2353555f'/%3E"
    "%3C/linearGradient%3E%3C/defs%3E%3Crect%20width='320'%20height='320'%20fill='url(%23g)'/%3E%3C/svg%3E"
)
MODEL_LIBRARY_CATEGORY_CANONICAL = {
    "checkpoint": "checkpoints",
    "checkpoints": "checkpoints",
    "diffusion_model": "diffusion_models",
    "diffusion_models": "diffusion_models",
    "lora": "loras",
    "loras": "loras",
    "vae": "vae",
    "controlnet": "controlnet",
    "upscale": "upscale_models",
    "upscaler": "upscale_models",
    "upscale_models": "upscale_models",
    "style_models": "style_models",
    "gligen": "gligen",
    "clip_vision": "clip_vision",
    "clip": "text_encoders",
    "text_encoder": "text_encoders",
    "text_encoders": "text_encoders",
    "audio_encoder": "audio_encoders",
    "audio_encoders": "audio_encoders",
    "model_patches": "model_patches",
    "animatediff_models": "animatediff_models",
    "animatediff_motion_lora": "animatediff_motion_lora",
    "chatterbox/chatterbox": "chatterbox/chatterbox",
    "chatterbox/chatterbox_turbo": "chatterbox/chatterbox_turbo",
    "chatterbox/chatterbox_multilingual": "chatterbox/chatterbox_multilingual",
    "chatterbox/chatterbox_vc": "chatterbox/chatterbox_vc",
    "latent_upscale_models": "latent_upscale_models",
    "sam2": "sams",
    "sam": "sams",
    "sams": "sams",
    "ultralytics": "ultralytics",
    "ultralytics/bbox": "ultralytics",
    "ultralytics/segm": "ultralytics",
    "depthanything": "depthanything",
    "ipadapter": "ipadapter",
    "frame_interpolation": "frame_interpolation",
    "background_removal": "background_removal",
    "segformer_b2_clothes": "segformer_b2_clothes",
    "segformer_b3_clothes": "segformer_b3_clothes",
    "segformer_b3_fashion": "segformer_b3_fashion",
    "flashvsr-v1.1": "FlashVSR-v1.1",
}

# --- Model Explorer Helpers ---

MODEL_EXPLORER_ALLOWED_CATEGORIES = {
    "diffusion_models",
    "text_encoders",
    "vae",
    "checkpoints",
    "loras",
    "upscale_models",
    "controlnet",
    "clip_vision",
    "model_patches",
    "style_models",
    "latent_upscale_models",
    "vae_approx",
    "animatediff_models",
    "animatediff_motion_lora",
    "ipadapter",
    "frame_interpolation",
    "background_removal",
}
MODEL_EXPLORER_OTHER_CATEGORY_KEY = "__other__"

MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES = {"checkpoints", "diffusion_models", "loras"}
MODEL_EXPLORER_VISIBLE_SOURCES = {
    "cloud_marketplace_export",
    "comfyui_manager_model_list",
}
MODEL_EXPLORER_PRIORITY_GGUF_VISIBLE_OWNERS = {"city96", "quantstack", "unsloth"}
MODEL_EXPLORER_DB_PATH = os.path.join(
    os.path.dirname(__file__),
    "metadata",
    "popular-models.json",
)
MODEL_EXPLORER_EXCLUDED_EXTENSIONS = {
    ".json",
    ".yaml",
    ".yml",
}

_model_explorer_catalog_cache = {"mtime": 0.0, "models": {}}
_model_explorer_catalog_lock = threading.Lock()
_model_explorer_missing_db_check_last_at = 0.0
_model_explorer_missing_db_check_lock = threading.Lock()


def _invalidate_model_explorer_catalog_cache() -> None:
    global _model_explorer_catalog_cache
    with _model_explorer_catalog_lock:
        _model_explorer_catalog_cache = {"mtime": 0.0, "models": {}}


def _trigger_missing_explorer_db_download() -> None:
    global _model_explorer_missing_db_check_last_at
    now = time.monotonic()
    with _model_explorer_missing_db_check_lock:
        if now - _model_explorer_missing_db_check_last_at < 60.0:
            return
        _model_explorer_missing_db_check_last_at = now

    def _worker():
        try:
            from .db_updater import check_and_update_database
            check_and_update_database()
        except Exception as e:
            print(f"[ComfyUI_HuggingFace_Downloader] On-demand DB download failed: {e}")

    threading.Thread(target=_worker, name="hf-downloader-db-selfheal", daemon=True).start()
_model_explorer_precision_pattern = re.compile(
    r"(?:^|[-_.])("
    r"fp(?:32|16|8|4)"
    r"|bf16"
    r"|int(?:8|4)"
    r"|convrot"
    r"|int8_convrot"
    r"|int4_convrot"
    r"|int8mixed"
    r"|int4mixed"
    r"|nvfp4"
    r"|mxfp8"
    r"|q\d(?:_[a-z0-9]+)*"
    r"|iq\d(?:_[a-z0-9]+)*"
    r")(?:$|[-_.])",
    re.IGNORECASE,
)
_model_explorer_filename_precision_pattern = re.compile(
    r"(fp32|fp16|bf16|fp8|int8_convrot|int4_convrot|convrot|int8|int4|fp4|nvfp4|mxfp8|q\d(?:_[a-z0-9]+)*|iq\d(?:_[a-z0-9]+)*)",
    re.IGNORECASE,
)
_model_explorer_fp8_compact_pattern = re.compile(
    r"(?:^|_)(fp8(?:mixed|scaled)|fp8_(?:mixed|scaled))(?:_|$)",
    re.IGNORECASE,
)


def _is_model_explorer_filename_allowed(filename: str) -> bool:
    name = str(filename or "").strip()
    if not name:
        return False
    ext = os.path.splitext(os.path.basename(name))[1].lower()
    if ext not in MODEL_LIBRARY_EXTENSIONS:
        return False
    if ext in MODEL_EXPLORER_EXCLUDED_EXTENSIONS:
        return False
    return True


def _model_explorer_extract_hf_owner(entry: dict) -> str:
    repo_id = str(entry.get("repo_id") or "").strip()
    if "/" in repo_id:
        return repo_id.split("/", 1)[0].strip().lower()
    url = str(entry.get("url") or "").strip()
    marker = "huggingface.co/"
    idx = url.lower().find(marker)
    if idx < 0:
        return ""
    tail = url[idx + len(marker):]
    parts = [p for p in tail.split("/") if p]
    if len(parts) >= 2:
        return parts[0].strip().lower()
    return ""


def _model_explorer_infer_wan_base(filename: str, base_value: str = "") -> str:
    text = f"{filename} {base_value}".lower().replace("_", "-")
    if not any(token in text for token in ("wan2.2", "wan2-2", "wan 2.2", "wan22")):
        return ""
    if "ti2v" in text and "5b" in text:
        return "Wab-5B TI2V"
    return "Wan2.2"

def _load_model_explorer_catalog() -> dict:
    global _model_explorer_catalog_cache
    if not os.path.exists(MODEL_EXPLORER_DB_PATH):
        _trigger_missing_explorer_db_download()
        return {}

    try:
        mtime = os.path.getmtime(MODEL_EXPLORER_DB_PATH)
    except Exception:
        return {}

    with _model_explorer_catalog_lock:
        if _model_explorer_catalog_cache["mtime"] == mtime:
            return _model_explorer_catalog_cache["models"]

    try:
        with open(MODEL_EXPLORER_DB_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            raw_models = data.get("models", {})
            filtered_models = {}
            for name, row in raw_models.items():
                if not isinstance(row, dict):
                    continue
                entry = dict(row)
                source = str(entry.get("source") or "").strip()

                entry["filename"] = str(entry.get("filename") or name or "").strip()
                if not entry["filename"]:
                    continue
                if not _is_model_explorer_filename_allowed(entry["filename"]):
                    continue

                category = str(entry.get("explorer_category") or "").strip()
                if not category:
                    # Self-heal older unified DB rows where explorer fields were not populated
                    # (e.g. manager "upscale" rows with save_path=default).
                    category = (
                        _canonical_model_library_category(entry.get("directory"))
                        or _canonical_model_library_category(entry.get("save_path"))
                        or _canonical_model_library_category(entry.get("manager_type"))
                        or _canonical_model_library_category(entry.get("type"))
                        or ""
                    )
                category = str(category or "").strip()
                if not category:
                    continue
                if category == "other":
                    dir_lower = _normalize_rel_path(str(entry.get("directory") or "")).lower()
                    dir_top = dir_lower.split("/", 1)[0] if dir_lower else ""
                    if dir_top in {"rife", "film", "interpolation", "frame_interpolation"}:
                        category = "frame_interpolation"
                    elif dir_top in {"rmbg", "birefnet", "transparent-background", "background_removal"}:
                        category = "background_removal"

                type_value = str(entry.get("type") or "").strip().lower()
                manager_type_value = str(entry.get("manager_type") or "").strip().lower()
                filename_lower = str(entry.get("filename") or "").strip().lower()
                is_gguf_variant = (
                    filename_lower.endswith(".gguf")
                    or type_value == "gguf"
                    or manager_type_value == "gguf"
                )
                priority_owner = _model_explorer_extract_hf_owner(entry)
                allow_priority_gguf = (
                    source == "priority_repo_scrape"
                    and is_gguf_variant
                    and priority_owner in MODEL_EXPLORER_PRIORITY_GGUF_VISIBLE_OWNERS
                )
                is_priority_source = source == "priority_repo_scrape"

                # Keep strict default source policy, but allow explicitly enabled
                # priority rows. Priority rows must be explicitly enabled by the
                # unified DB builder (no runtime self-enabling).
                if is_priority_source and not bool(entry.get("explorer_enabled")):
                    continue
                if (
                    source not in MODEL_EXPLORER_VISIBLE_SOURCES
                    and not bool(entry.get("explorer_enabled"))
                ):
                    continue

                entry["explorer_category"] = category
                if not bool(entry.get("explorer_category_verified")):
                    entry["explorer_category_verified"] = (
                        source == "cloud_marketplace_export" or source == "comfyui_manager_model_list"
                    )

                if category in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES:
                    base_value = _canonical_model_explorer_base(
                        str(entry.get("explorer_base") or "").strip() or str(entry.get("base") or "").strip()
                    )
                    inferred_wan_base = _model_explorer_infer_wan_base(entry.get("filename") or "", base_value)
                    if inferred_wan_base and (
                        not base_value
                        or base_value == "unknown"
                        or (base_value == "Wan2.2" and inferred_wan_base != "Wan2.2")
                    ):
                        base_value = inferred_wan_base
                    if not base_value:
                        base_value = "unknown"
                    entry["explorer_base"] = base_value
                    existing_base = _canonical_model_explorer_base(str(entry.get("base") or "").strip())
                    if inferred_wan_base and (
                        not existing_base
                        or existing_base == "unknown"
                        or (existing_base == "Wan2.2" and inferred_wan_base != "Wan2.2")
                    ):
                        existing_base = inferred_wan_base
                    if existing_base and existing_base != "unknown":
                        entry["base"] = existing_base
                    entry["explorer_base_applicable"] = True
                else:
                    entry["explorer_base_applicable"] = False

                if not bool(entry.get("explorer_enabled")):
                    library_gate = bool(entry.get("library_visible", True)) or allow_priority_gguf
                    entry["explorer_enabled"] = bool(
                        source in MODEL_EXPLORER_VISIBLE_SOURCES
                        and library_gate
                        and (
                            category not in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES
                            or bool(str(entry.get("explorer_base") or "").strip())
                        )
                    )
                if not bool(entry.get("explorer_enabled")):
                    continue
                filtered_models[entry["filename"]] = entry
            _model_explorer_apply_sibling_base_inference(filtered_models)
    except Exception as e:
        print(f"[ERROR] Failed to load unified Model Explorer DB: {e}")
        filtered_models = {}

    with _model_explorer_catalog_lock:
        _model_explorer_catalog_cache = {"mtime": mtime, "models": filtered_models}
    return filtered_models

PRIORITY_RECLASS_CATEGORY_UNKNOWN = "unknown"
PRIORITY_RECLASS_LORA_MARKERS = (
    " lora",
    "_lora",
    "-lora",
    "loras",
    "lycoris",
    "locon",
)
PRIORITY_RECLASS_VAE_MARKERS = (
    "vae",
    "tae",
    "taesd",
    "vae_approx",
)
PRIORITY_RECLASS_CONTROLNET_MARKERS = (
    "controlnet",
    "control-net",
    "t2i-adapter",
    "t2iadapter",
    "scribble",
    "lineart",
    "openpose",
    "depth-control",
    "canny-control",
    "pose-control",
)
PRIORITY_RECLASS_TEXT_ENCODER_MARKERS = (
    "text_encoder",
    "text-encoder",
    "text enc",
    "tokenizer",
    "embedder",
    "embeddings_connector",
    "clip_l",
    "clip_g",
    "umt5",
    "t5xxl",
)
PRIORITY_RECLASS_CLIP_VISION_MARKERS = (
    "clip_vision",
    "clipvision",
    "image_encoder",
    "vision_encoder",
)
PRIORITY_RECLASS_IPADAPTER_MARKERS = (
    "ipadapter",
    "ip-adapter",
    "ip_adapter",
)
PRIORITY_RECLASS_SAM_MARKERS = (
    "sam2",
    "segment-anything",
    "segment_anything",
    "mobile_sam",
    "sam_hiera",
    "hiera_",
)
PRIORITY_RECLASS_UPSCALE_MARKERS = (
    "upscale",
    "upscaler",
    "esrgan",
    "realesrgan",
    "swinir",
)
PRIORITY_RECLASS_DIFFUSION_MARKERS = (
    "diffusion",
    "unet",
    "transformer_only",
    "flux",
    "klein",
    "sdxl",
    "stable-diffusion",
    "sd3",
    "wan",
    "hunyuan",
    "qwen-image",
    "qwen_image",
    "ltx",
    "pixart",
    "kolors",
    "cogview",
    "svd",
    "zero123",
)
model_library_catalog_cache = {"signature": None, "entries": []}
model_library_catalog_cache_lock = threading.Lock()
model_library_local_cache = {
    "timestamp": 0.0,
    "entries": [],
    "name_map": {},
}
model_library_local_cache_lock = threading.Lock()
model_explorer_local_cache: dict[str, dict] = {}
model_explorer_local_cache_lock = threading.Lock()
model_library_assets_cache = {"timestamp": 0.0, "assets": [], "id_map": {}}
model_library_assets_cache_lock = threading.Lock()
model_library_asset_overrides = {}
model_library_asset_overrides_lock = threading.Lock()
settings_cache = {"path": None, "mtime": None, "settings": {}}
settings_cache_lock = threading.Lock()
MODEL_LIBRARY_LOCAL_CACHE_TTL_SECONDS = 3.0
MODEL_EXPLORER_LOCAL_CACHE_TTL_SECONDS = 30.0

# Defer verification until the download queue is empty (default on).
VERIFY_AFTER_QUEUE = True
# Minimum idle time before running deferred verification.
VERIFY_IDLE_SECONDS = 5
last_queue_activity = 0.0
last_queue_activity_lock = threading.Lock()
HF_REPO_URL_PATTERN = re.compile(r"https?://huggingface\.co/([A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*)")
HF_REPO_NAME_PATTERN = re.compile(r"(?:repository|model|repo)\s+['\"]([A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*)['\"]", re.IGNORECASE)

def _touch_queue_activity():
    global last_queue_activity
    with last_queue_activity_lock:
        last_queue_activity = time.time()


def _extract_repo_id_from_error(message: str) -> str:
    text = str(message or "")
    match = HF_REPO_URL_PATTERN.search(text)
    if match:
        return str(match.group(1) or "").strip()
    match = HF_REPO_NAME_PATTERN.search(text)
    if match:
        return str(match.group(1) or "").strip()
    return ""


def _repo_id_from_item(item: dict) -> str:
    repo_id = str(item.get("hf_repo") or "").strip()
    if repo_id:
        return repo_id
    url = str(item.get("url") or "").strip()
    if _is_supported_hf_link(url):
        try:
            parsed = parse_link(url)
            repo_id = str(parsed.get("repo") or "").strip()
            if repo_id:
                return repo_id
        except Exception:
            pass
    return ""


def _build_retry_payload(item: dict) -> dict:
    payload: dict = {
        "download_mode": str(item.get("download_mode") or "file").strip().lower() or "file",
        "folder": str(item.get("folder") or "checkpoints").strip() or "checkpoints",
    }
    filename = str(item.get("filename") or "").strip()
    if filename:
        payload["filename"] = filename
    display_name = _normalize_display_name(item.get("display_name"))
    if display_name:
        payload["display_name"] = display_name
    requested_path = _normalize_display_name(item.get("requested_path"))
    if requested_path:
        payload["requested_path"] = requested_path

    if payload["download_mode"] == "folder":
        url = str(item.get("url") or "").strip()
        if url:
            payload["url"] = url
        return payload

    url = str(item.get("url") or "").strip()
    if url:
        payload["url"] = url
    hf_repo = str(item.get("hf_repo") or "").strip()
    hf_path = str(item.get("hf_path") or "").strip()
    if hf_repo and hf_path:
        payload["hf_repo"] = hf_repo
        payload["hf_path"] = hf_path
    target_filename = _sanitize_filename_hint(item.get("target_filename"))
    if target_filename:
        payload["target_filename"] = target_filename
    if item.get("expected_size") is not None:
        payload["expected_size"] = item.get("expected_size")
    if item.get("expected_sha"):
        payload["expected_sha"] = str(item.get("expected_sha")).strip()
    if item.get("overwrite"):
        payload["overwrite"] = True
    return payload


def _download_destination_filename(item: dict) -> str:
    target_filename = _sanitize_filename_hint(item.get("target_filename"))
    if target_filename:
        return target_filename
    filename = _sanitize_filename_hint(item.get("filename"))
    if filename:
        return filename
    hf_path = _sanitize_filename_hint(item.get("hf_path"))
    if hf_path:
        return hf_path
    requested_path = _sanitize_filename_hint(item.get("requested_path"))
    if requested_path:
        return requested_path
    return ""


def _download_destination_folder(item: dict) -> str:
    folder_locked = bool(item.get("folder_locked"))
    locked_folder = str(item.get("locked_folder") or "").strip()
    folder = locked_folder if folder_locked and locked_folder else str(item.get("folder") or "checkpoints").strip()
    return _normalize_rel_path(folder or "checkpoints")


def _download_destination_key(item: dict) -> str:
    mode = str(item.get("download_mode") or "file").strip().lower() or "file"
    folder = _download_destination_folder(item).lower()
    if mode == "folder":
        repo_id = _repo_id_from_item(item).lower()
        url = str(item.get("url") or "").strip().lower()
        return f"folder|{folder}|{repo_id}|{url}"

    filename = _download_destination_filename(item).lower()
    if not filename:
        return ""
    return f"file|{folder}|{filename}"


def _find_existing_active_download(destination_key: str) -> dict | None:
    if not destination_key:
        return None

    with download_status_lock:
        status_snapshot = dict(download_status)

    for download_id, info in status_snapshot.items():
        if str(info.get("destination_key") or "").strip() != destination_key:
            continue
        status = str(info.get("status") or "").strip().lower()
        if status in {"failed", "cancelled", "completed"}:
            continue
        return {
            "download_id": download_id,
            "status": status,
            "filename": info.get("filename"),
        }

    with download_queue_lock:
        queue_snapshot = list(download_queue)

    for item in queue_snapshot:
        if _download_destination_key(item) != destination_key:
            continue
        download_id = str(item.get("download_id") or "").strip()
        if not download_id:
            continue
        return {
            "download_id": download_id,
            "status": "queued",
            "filename": item.get("filename"),
        }

    return None


def _classify_download_failure(item: dict, error_message: str) -> dict:
    message = str(error_message or "").strip()
    lowered = message.lower()
    repo_id = _repo_id_from_item(item) or _extract_repo_id_from_error(message)
    repo_url = f"https://huggingface.co/{repo_id}" if repo_id else ""
    result = {
        "retry_payload": _build_retry_payload(item),
        "retryable": True,
    }
    if repo_id:
        result["repo_id"] = repo_id
    if repo_url:
        result["repo_url"] = repo_url

    is_civitai_related = is_civitai_url(str(item.get("url") or "")) or "civitai" in lowered
    if is_civitai_related:
        if "early access" in lowered:
            result.update(
                {
                    "error_code": "civitai_early_access",
                    "action_hint": "unlock_civitai_early_access",
                    "needs_token": not has_civitai_token(),
                    "action_message": "This model is in Early Access on Civitai or requires account permission. Unlock it on Civitai, then retry.",
                }
            )
            return result
        if (
            "api key" in lowered
            or "401" in lowered
            or "403" in lowered
            or "unauthorized" in lowered
            or "forbidden" in lowered
            or "html" in lowered
        ):
            needs_key = not has_civitai_token()
            result.update(
                {
                    "error_code": "civitai_auth",
                    "action_hint": "check_civitai_api_key",
                    "needs_token": needs_key,
                    "action_message": (
                        "Add your Civitai API Key in Settings (Tokens -> Civitai API Key) or CIVITAI_API_KEY, then retry."
                        if needs_key
                        else "Check your Civitai API Key or model access on Civitai, then retry."
                    ),
                }
            )
            return result
        return result

    gated_markers = (
        "gated",
        "accept its terms",
        "accept the terms",
        "accept model agreement",
        "acceptance of its conditions",
        "agree to the license",
        "license agreement",
        "request access",
        "ask for access",
        "authorized list",
        "restricted",
        "gatedrepo",
        "403",
    )
    is_hf_related = bool(repo_id) or "huggingface.co" in lowered or _is_supported_hf_link(str(item.get("url") or ""))
    is_401_auth = any(
        m in lowered
        for m in ("invalid or expired", "invalid user token", "invalid credentials", "please log in", "401")
    )
    if is_hf_related and is_401_auth and (
        bool(get_token()) or "invalid or expired" in lowered or "invalid user token" in lowered
    ):
        result.update(
            {
                "error_code": "hf_invalid_token",
                "action_hint": "check_hf_token",
                "needs_token": True,
                "invalid_token": True,
                "action_message": "Your Hugging Face token is invalid or expired — update it in Settings, then retry.",
            }
        )
        return result

    if is_hf_related and any(marker in lowered for marker in gated_markers):
        needs_token = (
            "add your hugging face token" in lowered
            or "hf_token" in lowered
            or not bool(get_token())
        )
        action_message = (
            "Add a Hugging Face token in Settings and accept the model license."
            if needs_token
            else "Accept the license on Hugging Face, then retry."
        )
        result.update(
            {
                "error_code": "gated_repo",
                "action_hint": "accept_model_agreement",
                "needs_token": needs_token,
                "invalid_token": False,
                "action_message": action_message,
            }
        )
        return result

    if "invalid credentials" in lowered or "401" in lowered:
        result.update(
            {
                "error_code": "hf_auth",
                "action_hint": "check_hf_token",
                "needs_token": True,
                "invalid_token": False,
                "action_message": "Check Hugging Face token, then retry download.",
            }
        )
        return result

    return result

def _request_cancel(download_id: str):
    with cancel_requests_lock:
        cancel_requests.add(download_id)

def _is_cancel_requested(download_id: str) -> bool:
    with cancel_requests_lock:
        return download_id in cancel_requests

def _clear_cancel_request(download_id: str):
    with cancel_requests_lock:
        cancel_requests.discard(download_id)

def _request_pause(download_id: str):
    with pause_requests_lock:
        pause_requests.add(download_id)

def _is_pause_requested(download_id: str) -> bool:
    with pause_requests_lock:
        return download_id in pause_requests

def _clear_pause_request(download_id: str):
    with pause_requests_lock:
        pause_requests.discard(download_id)

def _should_stop_download(download_id: str) -> bool:
    return _is_cancel_requested(download_id) or _is_pause_requested(download_id)

def _mark_download_paused(download_id: str, item: dict):
    if item and isinstance(item, dict):
        with download_queue_lock:
            paused_downloads[download_id] = dict(item)
    _set_download_status(download_id, {
        "status": "paused",
        "phase": "paused",
        "speed_bps": 0,
        "eta_seconds": None,
        "message": "Paused",
        "updated_at": time.time(),
    })
    _clear_pause_request(download_id)

def _is_huggingface_url(url: str | None) -> bool:
    if not isinstance(url, str):
        return False
    value = url.strip()
    if not value:
        return False
    try:
        parsed = urlparse(value)
    except Exception:
        return False
    host = (parsed.netloc or "").lower()
    return host == HUGGINGFACE_HOST

def _is_supported_hf_link(value: str | None) -> bool:
    if _is_huggingface_url(value):
        return True
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or "://" in text:
        return False
    try:
        parsed = parse_link(text)
        return bool(parsed.get("repo"))
    except Exception:
        return False


def _is_direct_http_url(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
    except Exception:
        return False
    scheme = (parsed.scheme or "").lower()
    return scheme in ("http", "https") and bool(parsed.netloc)


def _sanitize_filename_hint(value: str | None) -> str:
    text = str(value or "").replace("\\", "/").strip().strip("/")
    if not text:
        return ""
    base = os.path.basename(text)
    if not base or base in (".", ".."):
        return ""
    return base


def _normalize_display_name(value: str | None) -> str:
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        return ""
    text = re.sub(r"/+", "/", text)
    return text.strip("/")


_BARE_MODEL_FOLDER_NAMES = frozenset({
    "checkpoints",
    "diffusion_models",
    "unet",
    "vae",
    "vae_approx",
    "loras",
    "text_encoders",
    "clip",
    "clip_vision",
    "controlnet",
    "upscale_models",
    "latent_upscale_models",
    "audio_encoders",
    "embeddings",
    "style_models",
    "detection",
    "ultralytics",
    "sams",
    "ipadapter",
    "animatediff_models",
    "photomaker",
})


def _is_bare_model_folder_name(value: str | None) -> bool:
    cleaned = os.path.basename(str(value or "").replace("\\", "/").strip()).lower()
    if not cleaned or "." in cleaned:
        return False
    return cleaned in _BARE_MODEL_FOLDER_NAMES


def _extract_filename_from_url(url: str | None) -> str:
    url_str = str(url or "").strip()
    if not url_str:
        return ""
    if _is_supported_hf_link(url_str):
        try:
            parsed = parse_link(url_str)
            parsed_file = _sanitize_filename_hint(parsed.get("file"))
            if parsed_file:
                return parsed_file
        except Exception:
            pass
    if _is_direct_http_url(url_str):
        try:
            parsed_url = urlparse(url_str)
            tail = _sanitize_filename_hint(unquote(os.path.basename((parsed_url.path or "").rstrip("/"))))
            if tail:
                return tail
        except Exception:
            pass
    return ""


def _derive_file_display_name(model: dict) -> str:
    url = str(model.get("url") or "").strip()
    url_filename = _extract_filename_from_url(url)

    for candidate in (
        _normalize_display_name(model.get("display_name")),
        _normalize_display_name(model.get("requested_path")),
        _sanitize_filename_hint(model.get("filename")),
        _sanitize_filename_hint(model.get("hf_path")),
    ):
        if not candidate:
            continue
        if _is_bare_model_folder_name(candidate) and url_filename:
            continue
        return candidate

    if url_filename:
        return url_filename

    if url and _is_direct_http_url(url):
        return "download"

    return ""


def _resolve_queued_file_identity(
    model: dict,
    folder: str,
    url: str,
    is_hf_file_download: bool,
    folder_locked: bool = False,
) -> tuple[str, str, str, str | None, str | None]:
    """Return (filename, folder, display_name, requested_path, target_filename), guarding bare folder names."""
    url_filename = _extract_filename_from_url(url)
    bare_folder_hint = ""
    for raw_hint in (
        model.get("target_filename"),
        model.get("filename"),
        model.get("requested_path"),
        model.get("display_name"),
    ):
        hint_clean = os.path.basename(str(raw_hint or "").replace("\\", "/").strip())
        if _is_bare_model_folder_name(hint_clean):
            bare_folder_hint = hint_clean.lower()
            break

    if (not folder_locked) and folder == "checkpoints" and bare_folder_hint:
        folder = sanitize_rel_folder(bare_folder_hint) or folder

    model_for_name = dict(model)
    if url:
        model_for_name["url"] = url
    filename = _derive_file_display_name(model_for_name) or "download"

    requested_filename = _sanitize_filename_hint(model.get("target_filename"))
    if not requested_filename and is_hf_file_download:
        requested_filename = _sanitize_filename_hint(model.get("filename"))
    if not requested_filename:
        requested_filename = _sanitize_filename_hint(model.get("hf_path"))
    if _is_bare_model_folder_name(requested_filename) and url_filename:
        requested_filename = url_filename

    display_name = _normalize_display_name(model.get("display_name"))
    if _is_bare_model_folder_name(display_name) and url_filename:
        display_name = filename
    display_name = display_name or filename

    requested_path = _normalize_display_name(model.get("requested_path")) or None
    if requested_path and _is_bare_model_folder_name(requested_path) and url_filename:
        requested_path = None

    return filename, folder, display_name, requested_path, requested_filename or None

def _build_parsed_download_info(model: dict) -> dict:
    """Build parsed download info for run_download using HF repo/path if provided."""
    hf_repo = model.get("hf_repo")
    hf_path = model.get("hf_path")
    if hf_repo and hf_path:
        subfolder = os.path.dirname(hf_path).replace("\\", "/")
        file_name = os.path.basename(hf_path)
        parsed = {"repo": hf_repo, "file": file_name}
        if subfolder and subfolder != ".":
            parsed["subfolder"] = subfolder
        return parsed

    url = model.get("url")
    if not url:
        raise ValueError("No URL or HuggingFace repo/path provided.")
    if not _is_supported_hf_link(url):
        raise ValueError("Only Hugging Face URLs are supported by this backend.")

    parsed = parse_link(url)
    if not parsed.get("file"):
        raise ValueError(
            "URL must point to a specific file (resolve/blob/file path). "
            "Folder/repo links are not valid for single-file download queue."
        )
    return parsed

def _build_parsed_folder_download_info(model: dict) -> dict:
    """Build parsed info for folder/repo download queue items."""
    url = model.get("url")
    if not url:
        raise ValueError("No URL provided for folder download.")
    if not _is_supported_hf_link(url):
        raise ValueError("Only Hugging Face URLs are supported by this backend.")

    parsed = parse_link(url)
    repo = str(parsed.get("repo") or "").strip()
    if not repo:
        raise ValueError("Link does not contain repository information.")

    remote_subfolder_path = str(parsed.get("subfolder") or "").replace("\\", "/").strip("/")
    if remote_subfolder_path:
        last_segment = os.path.basename(remote_subfolder_path)
    else:
        split_repo = repo.split("/", 1)
        last_segment = split_repo[1] if len(split_repo) > 1 else split_repo[0]

    if not last_segment:
        raise ValueError("Could not determine destination folder name from link.")

    return {
        "parsed": parsed,
        "remote_subfolder_path": remote_subfolder_path,
        "last_segment": last_segment,
        "display_name": f"{last_segment}",
    }

_DOWNLOAD_TRANSITION_STATUSES = {
    "queued", "downloading", "downloaded", "completed", "failed",
    "cancelled", "cancelling", "paused", "pausing", "verifying", "interrupted",
}


def _broadcast_ws_event(event_name: str, payload: dict, min_interval_sec: float = 0.25, force: bool = False) -> None:
    if not force and min_interval_sec > 0:
        now = time.monotonic()
        with _ws_broadcast_lock:
            last_ts = _ws_last_sent_at.get(event_name, 0.0)
            if (now - last_ts) < min_interval_sec:
                return
            _ws_last_sent_at[event_name] = now
    elif min_interval_sec >= 0:
        with _ws_broadcast_lock:
            _ws_last_sent_at[event_name] = time.monotonic()
    try:
        import server
        prompt_instance = getattr(server.PromptServer, "instance", None)
        if prompt_instance is not None and hasattr(prompt_instance, "send_sync"):
            prompt_instance.send_sync(event_name, payload)
    except Exception:
        pass


def _broadcast_download_status_ws(force: bool = False) -> None:
    if not force:
        now = time.monotonic()
        with _ws_broadcast_lock:
            last_ts = _ws_last_sent_at.get("hf_download_status", 0.0)
            if (now - last_ts) < 0.25:
                return
            _ws_last_sent_at["hf_download_status"] = now
    else:
        with _ws_broadcast_lock:
            _ws_last_sent_at["hf_download_status"] = time.monotonic()
    try:
        with download_status_lock:
            downloads_snapshot = {k: dict(v) for k, v in download_status.items()}
        backup_tasks = get_backup_tasks_snapshot()
        _broadcast_ws_event(
            "hf_download_status",
            {"downloads": downloads_snapshot, "backup_tasks": backup_tasks},
            min_interval_sec=0.0,
            force=True,
        )
    except Exception:
        pass


def _schedule_persist_download_state() -> None:
    global _persist_state_pending
    with _persist_state_lock:
        if _persist_state_pending:
            return
        _persist_state_pending = True

    def _writer():
        global _persist_state_pending
        time.sleep(0.05)
        with _persist_state_lock:
            _persist_state_pending = False
        _persist_download_state()

    threading.Thread(target=_writer, name="hf-dl-state-persist", daemon=True).start()


def _set_download_status(download_id: str, fields: dict):
    status_changed = False
    with download_status_lock:
        existing = download_status.get(download_id, {})
        existing_status = str(existing.get("status") or "").strip().lower()
        incoming_status = str(fields.get("status") or "").strip().lower()

        # Once a download is cancelling/cancelled, do not let progress callbacks
        # overwrite it back to active states like "downloading".
        if existing_status in ("cancelling", "cancelled"):
            if incoming_status and incoming_status not in ("cancelled", "failed"):
                fields = dict(fields)
                fields.pop("status", None)
                if existing_status == "cancelling":
                    fields["phase"] = "cancelling"
            elif existing_status == "cancelled" and incoming_status and incoming_status != "cancelled":
                fields = dict(fields)
                fields.pop("status", None)
        final_incoming = str(fields.get("status") or "").strip().lower()
        status_changed = bool(final_incoming and final_incoming != existing_status)
        existing.update(fields)
        download_status[download_id] = existing

    _incoming = str(fields.get("status") or "").strip().lower()
    if _incoming in ("queued", "downloading", "completed", "failed", "cancelled", "downloaded", "interrupted"):
        _schedule_persist_download_state()

    _broadcast_download_status_ws(force=status_changed or _incoming in _DOWNLOAD_TRANSITION_STATUSES)


def _set_search_status(request_id: str, fields: dict):
    if not request_id:
        return
    with search_status_lock:
        existing = search_status.get(request_id, {})
        existing.update(fields)
        existing["updated_at"] = time.time()
        snapshot = dict(existing)
        search_status[request_id] = existing
    source = str(snapshot.get("source") or "").strip().lower()
    _broadcast_ws_event(
        "hf_search_status",
        {"request_id": request_id, "status": snapshot},
        min_interval_sec=0.15,
        force=source in ("workflow", "complete", "cancelled"),
    )

def _coerce_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    normalized = str(value).strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    return default

def _safe_int(value: str | None, default: int, minimum: int = 0, maximum: int = 2000) -> int:
    try:
        number = int(value) if value is not None else default
    except Exception:
        number = default
    if number < minimum:
        number = minimum
    if number > maximum:
        number = maximum
    return number

def _extract_provider(entry: dict) -> str:
    provider = entry.get("provider")
    if isinstance(provider, str) and provider.strip():
        return provider.strip().lower()
    url = entry.get("url")
    if isinstance(url, str) and url.startswith("http"):
        try:
            return urlparse(url).netloc.lower()
        except Exception:
            return ""
    return ""

def _normalize_rel_path(path: str) -> str:
    return str(path or "").replace("\\", "/").lstrip("/")

def _candidate_settings_paths() -> list[str]:
    candidates = []
    base_path = getattr(folder_paths, "base_path", None) if folder_paths else None
    if base_path:
        candidates.append(os.path.join(base_path, SETTINGS_REL_PATH))
    candidates.append(os.path.join(os.getcwd(), SETTINGS_REL_PATH))
    candidates.append(SETTINGS_REL_PATH)

    unique = []
    seen = set()
    for path in candidates:
        normalized = os.path.abspath(path)
        if normalized in seen:
            continue
        seen.add(normalized)
        unique.append(normalized)
    return unique

def _read_settings_dict() -> dict:
    global settings_cache
    settings_path = None
    for candidate in _candidate_settings_paths():
        if os.path.exists(candidate):
            settings_path = candidate
            break
    if not settings_path:
        return {}

    try:
        mtime = os.path.getmtime(settings_path)
    except Exception:
        return {}

    with settings_cache_lock:
        if settings_cache.get("path") == settings_path and settings_cache.get("mtime") == mtime:
            data = settings_cache.get("settings", {})
            return data if isinstance(data, dict) else {}

    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        payload = {}

    if not isinstance(payload, dict):
        payload = {}

    with settings_cache_lock:
        settings_cache = {"path": settings_path, "mtime": mtime, "settings": payload}
    return payload

def _is_model_library_backend_enabled() -> bool:
    return False

def _get_models_root() -> str:
    if folder_paths and hasattr(folder_paths, "models_dir") and folder_paths.models_dir:
        return folder_paths.models_dir
    base_path = getattr(folder_paths, "base_path", None) if folder_paths else None
    if not base_path:
        from .file_manager import get_comfy_root
        base_path = get_comfy_root()
    return os.path.join(base_path, "models")

def _infer_local_type(directory: str) -> str:
    normalized = _normalize_rel_path(directory)
    root = normalized.split("/", 1)[0] if normalized else ""
    return MODEL_LIBRARY_LOCAL_TYPE_MAP.get(root, "checkpoint")

def _scan_local_models() -> tuple[list[dict], dict[str, list[dict]]]:
    global model_library_local_cache
    now = time.time()
    with model_library_local_cache_lock:
        if now - float(model_library_local_cache.get("timestamp", 0.0)) <= MODEL_LIBRARY_LOCAL_CACHE_TTL_SECONDS:
            return (
                model_library_local_cache.get("entries", []),
                model_library_local_cache.get("name_map", {}),
            )

    try:
        import folder_paths
    except ImportError:
        folder_paths = None

    models_root = _get_models_root()
    entries: list[dict] = []
    name_map: dict[str, list[dict]] = {}

    base_types = []
    if folder_paths and hasattr(folder_paths, "folder_names_and_paths"):
        for k in folder_paths.folder_names_and_paths.keys():
            if k not in ["custom_nodes", "user", "input", "output", "temp"]:
                base_types.append(k)
    else:
        base_types = ["checkpoints", "clip", "diffusion_models", "vae", "loras", "controlnet", "upscale_models", "text_encoders", "style_models", "embeddings"]

    seen_absolute_paths = set()

    for base_type in base_types:
        search_paths = []
        if folder_paths and hasattr(folder_paths, "get_folder_paths"):
            try:
                search_paths = folder_paths.get_folder_paths(base_type) or []
            except KeyError:
                pass
        
        default_path = os.path.join(models_root, base_type)
        if default_path not in search_paths:
            search_paths = list(search_paths) + [default_path]

        for search_path in search_paths:
            if not os.path.exists(search_path) or not os.path.isdir(search_path):
                continue

            for root, _, files in os.walk(search_path):
                for file in files:
                    ext = os.path.splitext(file)[1].lower()
                    if ext not in MODEL_LIBRARY_EXTENSIONS:
                        continue
                    
                    absolute_path = os.path.realpath(os.path.join(root, file))
                    if absolute_path in seen_absolute_paths:
                        continue
                    seen_absolute_paths.add(absolute_path)

                    rel_to_search = os.path.relpath(absolute_path, search_path)
                    rel_path = _normalize_rel_path(os.path.join(base_type, rel_to_search))
                    directory = _normalize_rel_path(os.path.dirname(rel_path))

                    stat = None
                    try:
                        stat = os.stat(absolute_path)
                    except Exception:
                        stat = None
                    record = {
                        "filename": file,
                        "filename_lower": file.lower(),
                        "absolute_path": absolute_path,
                        "rel_path": rel_path,
                        "directory": directory,
                        "size_bytes": int(stat.st_size) if stat else None,
                        "modified_at": float(stat.st_mtime) if stat else None,
                    }
                    entries.append(record)
                    name_map.setdefault(record["filename_lower"], []).append(record)

    entries.sort(key=lambda item: (item.get("filename_lower", ""), item.get("rel_path", "")))
    for key in list(name_map.keys()):
        name_map[key] = sorted(name_map[key], key=lambda item: item.get("rel_path", ""))

    with model_library_local_cache_lock:
        model_library_local_cache = {
            "timestamp": now,
            "entries": entries,
            "name_map": name_map,
        }
    return entries, name_map

def _scan_local_models_for_explorer(category_filter: str = "") -> tuple[list[dict], dict[str, list[dict]]]:
    models_root = _get_models_root()
    category = str(category_filter or "").strip()
    cache_key = category or "__all__"
    now = time.time()

    with model_explorer_local_cache_lock:
        cached = model_explorer_local_cache.get(cache_key)
        if cached and (now - float(cached.get("timestamp", 0.0)) <= MODEL_EXPLORER_LOCAL_CACHE_TTL_SECONDS):
            return cached.get("entries", []), cached.get("name_map", {})

    entries: list[dict] = []
    name_map: dict[str, list[dict]] = {}

    def _add_record(rel_path: str):
        rel_norm = _normalize_rel_path(rel_path)
        if not rel_norm:
            return
        filename = os.path.basename(rel_norm)
        if not filename:
            return
        ext = os.path.splitext(filename)[1].lower()
        if ext not in MODEL_LIBRARY_EXTENSIONS:
            return
        if ext in MODEL_EXPLORER_EXCLUDED_EXTENSIONS:
            return
        absolute_path = resolve_model_absolute_path(rel_norm)
        if not absolute_path:
            absolute_path = os.path.join(models_root, rel_norm)
        directory = _normalize_rel_path(os.path.dirname(rel_norm))
        stat = None
        try:
            if os.path.exists(absolute_path):
                stat = os.stat(absolute_path)
        except Exception:
            stat = None
        record = {
            "filename": filename,
            "filename_lower": filename.lower(),
            "absolute_path": absolute_path,
            "rel_path": rel_norm,
            "directory": directory,
            "size_bytes": int(stat.st_size) if stat else None,
            "modified_at": float(stat.st_mtime) if stat else None,
        }
        entries.append(record)
        name_map.setdefault(record["filename_lower"], []).append(record)
        # Also index by relative path and widget path to support local-only entries
        # where filename may include subfolders.
        rel_key = rel_norm.lower()
        name_map.setdefault(rel_key, []).append(record)
        root = directory.split("/", 1)[0] if directory else ""
        if root:
            widget_path = _strip_category_prefix(rel_norm, root).strip("/")
            if widget_path:
                name_map.setdefault(widget_path.lower(), []).append(record)

    used_folder_paths = False
    if folder_paths and hasattr(folder_paths, "get_filename_list") and category:
        categories = [category]
        for cat in categories:
            try:
                names = folder_paths.get_filename_list(cat) or []
            except Exception:
                continue
            used_folder_paths = True
            for rel_name in names:
                rel_in_category = _normalize_rel_path(str(rel_name or ""))
                if not rel_in_category:
                    continue
                rel_path = _normalize_rel_path(f"{cat}/{rel_in_category}")
                _add_record(rel_path)

    if not used_folder_paths:
        all_entries, all_name_map = _scan_local_models()
        if category:
            filtered_entries = []
            filtered_name_map: dict[str, list[dict]] = {}
            for item in all_entries:
                filename = str(item.get("filename") or "")
                ext = os.path.splitext(filename)[1].lower()
                if ext in MODEL_EXPLORER_EXCLUDED_EXTENSIONS:
                    continue
                directory = _normalize_rel_path(item.get("directory", ""))
                root = directory.split("/", 1)[0] if directory else ""
                if root != category:
                    continue
                filtered_entries.append(item)
                key = str(item.get("filename_lower") or "")
                if key:
                    filtered_name_map.setdefault(key, []).append(item)
            entries = filtered_entries
            name_map = filtered_name_map
        else:
            entries = []
            name_map = {}
            for item in all_entries:
                filename = str(item.get("filename") or "")
                ext = os.path.splitext(filename)[1].lower()
                if ext in MODEL_EXPLORER_EXCLUDED_EXTENSIONS:
                    continue
                entries.append(item)
                key = str(item.get("filename_lower") or "")
                if key:
                    name_map.setdefault(key, []).append(item)
                rel_norm = _normalize_rel_path(item.get("rel_path", ""))
                if rel_norm:
                    name_map.setdefault(rel_norm.lower(), []).append(item)
                    directory = _normalize_rel_path(item.get("directory", ""))
                    root = directory.split("/", 1)[0] if directory else ""
                    if root:
                        widget_path = _strip_category_prefix(rel_norm, root).strip("/")
                        if widget_path:
                            name_map.setdefault(widget_path.lower(), []).append(item)

    entries.sort(key=lambda item: (item.get("filename_lower", ""), item.get("rel_path", "")))
    for key in list(name_map.keys()):
        name_map[key] = sorted(name_map[key], key=lambda item: item.get("rel_path", ""))

    with model_explorer_local_cache_lock:
        model_explorer_local_cache[cache_key] = {
            "timestamp": now,
            "entries": entries,
            "name_map": name_map,
        }

    return entries, name_map

def _resolve_model_library_cloud_catalog_path() -> str | None:
    for candidate in MODEL_LIBRARY_CLOUD_CATALOG_PATH_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
    # Fallback for installs that only carry popular-models.json.
    if os.path.exists(MODEL_LIBRARY_PRIORITY_CATALOG_PATH):
        return MODEL_LIBRARY_PRIORITY_CATALOG_PATH
    return None

def _resolve_model_library_priority_catalog_path() -> str | None:
    if os.path.exists(MODEL_LIBRARY_PRIORITY_CATALOG_PATH):
        return MODEL_LIBRARY_PRIORITY_CATALOG_PATH
    return None

def _safe_mtime(path: str | None) -> float | None:
    if not path:
        return None
    try:
        return os.path.getmtime(path)
    except Exception:
        return None

def _load_models_dict_from_catalog_path(path: str | None) -> dict:
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception as e:
        print(f"[ERROR] Failed to load model library from {path}: {e}")
        return {}

    models = payload.get("models", {}) if isinstance(payload, dict) else {}
    if not isinstance(models, dict):
        return {}
    return models

def _build_model_library_catalog_entry(filename: str, meta: dict) -> dict | None:
    filename_clean = str(filename or "").strip()
    if not filename_clean:
        return None
    if not isinstance(meta, dict):
        return None

    entry = dict(meta)
    entry["filename"] = filename_clean
    entry["directory"] = _normalize_rel_path(entry.get("directory", ""))
    entry["provider"] = _extract_provider(entry)
    # Cloud export entries do not include library_visible, so default to visible.
    entry["library_visible"] = bool(entry.get("library_visible", True))
    entry["is_huggingface_url"] = _is_huggingface_url(entry.get("url"))
    return entry

def _contains_any_marker(signal: str, markers: tuple[str, ...]) -> bool:
    if not signal:
        return False
    for marker in markers:
        if marker and marker in signal:
            return True
    return False

def _build_priority_reclass_signal(entry: dict) -> str:
    fields = [
        entry.get("filename"),
        entry.get("name"),
        entry.get("url"),
        entry.get("repo_id"),
        entry.get("directory"),
        entry.get("type"),
        entry.get("manager_type"),
        entry.get("provider"),
    ]
    lowered = [
        str(value or "").strip().lower()
        for value in fields
        if str(value or "").strip()
    ]
    return " | ".join(lowered)

def _smart_reclass_priority_checkpoint_entry(entry: dict) -> str:
    signal = _build_priority_reclass_signal(entry)
    if not signal:
        return PRIORITY_RECLASS_CATEGORY_UNKNOWN

    if _contains_any_marker(signal, PRIORITY_RECLASS_LORA_MARKERS):
        return "loras"
    if _contains_any_marker(signal, PRIORITY_RECLASS_VAE_MARKERS):
        return "vae"
    if _contains_any_marker(signal, PRIORITY_RECLASS_CONTROLNET_MARKERS):
        return "controlnet"
    if _contains_any_marker(signal, PRIORITY_RECLASS_TEXT_ENCODER_MARKERS):
        return "text_encoders"
    if _contains_any_marker(signal, PRIORITY_RECLASS_CLIP_VISION_MARKERS):
        return "clip_vision"
    if _contains_any_marker(signal, PRIORITY_RECLASS_IPADAPTER_MARKERS):
        return "ipadapter"
    if _contains_any_marker(signal, PRIORITY_RECLASS_SAM_MARKERS):
        return "sams"
    if _contains_any_marker(signal, PRIORITY_RECLASS_UPSCALE_MARKERS):
        return "upscale_models"
    if _contains_any_marker(signal, PRIORITY_RECLASS_DIFFUSION_MARKERS):
        return "diffusion_models"
    return PRIORITY_RECLASS_CATEGORY_UNKNOWN

def _load_model_library_catalog_entries() -> list[dict]:
    global model_library_catalog_cache
    cloud_catalog_path = _resolve_model_library_cloud_catalog_path()
    priority_catalog_path = _resolve_model_library_priority_catalog_path()
    if not cloud_catalog_path and not priority_catalog_path:
        return []

    cache_signature = (
        cloud_catalog_path or "",
        _safe_mtime(cloud_catalog_path),
        priority_catalog_path or "",
        _safe_mtime(priority_catalog_path),
    )
    with model_library_catalog_cache_lock:
        if model_library_catalog_cache.get("signature") == cache_signature:
            return model_library_catalog_cache.get("entries", [])

    cloud_models = _load_models_dict_from_catalog_path(cloud_catalog_path)
    if priority_catalog_path and priority_catalog_path == cloud_catalog_path:
        priority_models = cloud_models
    else:
        priority_models = _load_models_dict_from_catalog_path(priority_catalog_path)

    entries_by_filename: dict[str, dict] = {}

    # Cloud entries are authoritative and win conflicts by filename.
    for filename, meta in cloud_models.items():
        if not isinstance(meta, dict):
            continue
        source_value = str(meta.get("source", "") or "").strip().lower()
        if source_value and source_value != "cloud_marketplace_export":
            continue
        entry = _build_model_library_catalog_entry(filename, meta)
        if not entry:
            continue
        filename_key = str(entry.get("filename", "")).lower()
        if not filename_key:
            continue
        entries_by_filename[filename_key] = entry

    # Add non-cloud entries from merged priority DB if cloud does not already
    # provide the filename. For priority checkpoint rows, run smart reclass.
    for filename, meta in priority_models.items():
        if not isinstance(meta, dict):
            continue
        filename_key = str(filename or "").strip().lower()
        if not filename_key or filename_key in entries_by_filename:
            continue
        source_value = str(meta.get("source", "") or "").strip().lower()
        if source_value == "cloud_marketplace_export":
            continue
        entry = _build_model_library_catalog_entry(filename, meta)
        if not entry:
            continue

        category = _resolve_model_library_category(entry)

        # Only smart-reclass checkpoint rows from priority source.
        if source_value == "priority_repo_scrape" and (
            not category or str(category).lower() == "checkpoints"
        ):
            reclassed = _smart_reclass_priority_checkpoint_entry(entry)
            if reclassed == PRIORITY_RECLASS_CATEGORY_UNKNOWN:
                entry["library_visible"] = False
                entry["_resolved_category"] = PRIORITY_RECLASS_CATEGORY_UNKNOWN
                continue
            entry["_resolved_category"] = reclassed
            category = reclassed

        if not category:
            continue
        if str(category).lower() in {"checkpoints", PRIORITY_RECLASS_CATEGORY_UNKNOWN}:
            continue
        entries_by_filename[filename_key] = entry

    entries = list(entries_by_filename.values())

    entries.sort(key=lambda item: str(item.get("filename", "")).lower())
    with model_library_catalog_cache_lock:
        model_library_catalog_cache = {"signature": cache_signature, "entries": entries}
    return entries

def _build_model_library_items(
    *,
    include_catalog: bool,
    include_local_only: bool,
    hf_only: bool,
    visible_only: bool,
) -> list[dict]:
    local_entries, local_name_map = _scan_local_models()
    catalog_entries = _load_model_library_catalog_entries() if include_catalog else []

    items: list[dict] = []
    matched_local_keys: set[tuple[str, str]] = set()
    for catalog in catalog_entries:
        if hf_only and not catalog.get("is_huggingface_url"):
            continue
        if visible_only and not catalog.get("library_visible", False):
            continue

        filename = str(catalog.get("filename", "")).strip()
        filename_lower = filename.lower()
        local_matches = local_name_map.get(filename_lower, [])
        for local in local_matches:
            matched_local_keys.add((local["filename_lower"], local["rel_path"]))

        installed_paths = [local["rel_path"] for local in local_matches]
        installed_bytes = [
            local.get("size_bytes")
            for local in local_matches
            if isinstance(local.get("size_bytes"), int)
        ]

        item = dict(catalog)
        item["source_kind"] = "catalog"
        item["installed"] = len(local_matches) > 0
        item["installed_count"] = len(local_matches)
        item["installed_paths"] = installed_paths
        item["installed_bytes_total"] = sum(installed_bytes) if installed_bytes else None
        item["local_files"] = [
            {
                "rel_path": local["rel_path"],
                "directory": local["directory"],
                "size_bytes": local.get("size_bytes"),
                "modified_at": local.get("modified_at"),
            }
            for local in local_matches
        ]
        item["downloadable"] = bool(item.get("url")) and bool(item.get("is_huggingface_url"))
        items.append(item)

    if include_local_only:
        for local in local_entries:
            key = (local["filename_lower"], local["rel_path"])
            if key in matched_local_keys:
                continue
            item = {
                "filename": local["filename"],
                "name": local["filename"],
                "directory": local["directory"],
                "type": _infer_local_type(local["directory"]),
                "provider": "",
                "url": None,
                "source": "local_scan",
                "source_kind": "local",
                "library_visible": True,
                "installed": True,
                "installed_count": 1,
                "installed_paths": [local["rel_path"]],
                "installed_bytes_total": local.get("size_bytes"),
                "local_files": [
                    {
                        "rel_path": local["rel_path"],
                        "directory": local["directory"],
                        "size_bytes": local.get("size_bytes"),
                        "modified_at": local.get("modified_at"),
                    }
                ],
                "downloadable": False,
                "is_huggingface_url": False,
            }
            items.append(item)

    items.sort(key=lambda item: str(item.get("filename", "")).lower())
    return items

def _to_iso8601(value) -> str | None:
    if isinstance(value, (int, float)):
        try:
            if float(value) <= 0:
                return None
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
        except Exception:
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).isoformat()
        except Exception:
            return None
    return None

def _canonical_model_library_category(value: str | None) -> str | None:
    normalized = _normalize_rel_path(value or "").strip("/")
    if not normalized:
        return None
    lowered = normalized.lower()
    direct = MODEL_LIBRARY_CATEGORY_CANONICAL.get(lowered)
    if direct:
        return direct
    top_level = lowered.split("/", 1)[0]
    return MODEL_LIBRARY_CATEGORY_CANONICAL.get(top_level)

def _resolve_model_library_category(entry: dict) -> str | None:
    resolved_override = str(
        entry.get("_resolved_category", "") or entry.get("resolved_category", "")
    ).strip()
    if resolved_override:
        return resolved_override

    explorer_category = str(entry.get("explorer_category", "") or "").strip()
    if explorer_category and explorer_category != "other":
        category = _canonical_model_library_category(explorer_category)
        if category:
            return category

    manager_type = str(entry.get("manager_type", "") or "").strip()
    model_type = str(entry.get("type", "") or "").strip()
    directory = _normalize_rel_path(str(entry.get("directory", "") or "").strip())
    directory_top_level = directory.split("/", 1)[0] if directory else ""
    manager_category = _canonical_model_library_category(manager_type) if manager_type else None
    manager_is_checkpoint_like = manager_category == "checkpoints"
    # 1) Trust explicit non-checkpoint manager_type first.
    if manager_type and not manager_is_checkpoint_like:
        category = _canonical_model_library_category(manager_type)
        if category:
            return category

    # 2) Prefer directory category over checkpoint-like type/manager values.
    if directory:
        category = _canonical_model_library_category(directory)
        if category:
            return category
        category = _canonical_model_library_category(directory_top_level)
        if category:
            return category
        if directory_top_level and directory_top_level.lower() not in {"checkpoint", "checkpoints"}:
            return directory_top_level

    # 3) Fall back to manager/type if directory could not classify.
    if manager_type:
        category = _canonical_model_library_category(manager_type)
        if category:
            return category
    if model_type:
        category = _canonical_model_library_category(model_type)
        if category:
            return category

    if directory_top_level:
        return directory_top_level
    return None


def _canonical_model_explorer_base(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    lowered = raw.lower().strip()
    if lowered == "unknown":
        return "unknown"

    normalized = MODEL_EXPLORER_BASE_CANONICAL_SPACE_RE.sub(" ", lowered).strip()
    compact = normalized.replace(" ", "")
    alnum = MODEL_EXPLORER_BASE_CANONICAL_ALNUM_RE.sub("", lowered)

    if "qwen" in normalized:
        if (
            "imageedit" in compact
            or "umageedit" in compact
            or (("image" in normalized or "umage" in normalized) and "edit" in normalized)
        ):
            return "Qwen Image Edit"
        if "image" in normalized or "umage" in normalized:
            return "Qwen Image"

    if "pixart" in compact:
        return "PixArt"

    if "hunyuanvideo15" in alnum:
        return "HunyuanVideo-1.5"
    if "hunyuanvideo" in compact or "hunyuan video" in normalized:
        if MODEL_EXPLORER_HUNYUAN_VIDEO_15_RE.search(normalized) or normalized in {"hunyuan video", "hunyuanvideo"}:
            return "HunyuanVideo-1.5"

    if "minimax" in compact:
        return "MiniMax-H3"

    return raw

def _split_csv_query(value: str | None) -> list[str]:
    if not isinstance(value, str):
        return []
    parts = [x.strip() for x in value.split(",")]
    return [x for x in parts if x]

def _guess_mime_type(filename: str) -> str:
    guessed, _ = mimetypes.guess_type(filename or "")
    return guessed or "application/octet-stream"

def _strip_category_prefix(path: str, category: str) -> str:
    normalized = _normalize_rel_path(path)
    if not normalized:
        return normalized
    category_norm = _normalize_rel_path(category)
    if not category_norm:
        return normalized
    normalized_lower = normalized.lower()
    category_lower = category_norm.lower()
    if normalized_lower == category_lower:
        return ""
    prefix = f"{category_lower}/"
    if normalized_lower.startswith(prefix):
        return normalized[len(category_norm) + 1 :]
    return normalized

def _resolve_model_relative_path(entry: dict, category: str, filename: str) -> str:
    filename_clean = str(filename or "").strip()
    if not filename_clean:
        return ""

    installed_paths = entry.get("installed_paths") or []
    candidate = ""
    if isinstance(installed_paths, list):
        for value in installed_paths:
            text = _normalize_rel_path(str(value or "").strip())
            if text:
                candidate = text
                break
    if not candidate:
        directory = _normalize_rel_path(str(entry.get("directory", "") or "").strip())
        if directory:
            candidate = f"{directory}/{filename_clean}"
        else:
            candidate = filename_clean

    candidate = _normalize_rel_path(candidate)
    if candidate:
        tail = candidate.split("/")[-1].lower()
        if tail != filename_clean.lower():
            candidate = f"{candidate.rstrip('/')}/{filename_clean}"
    else:
        candidate = filename_clean

    relative = _strip_category_prefix(candidate, category).strip("/")
    return relative or filename_clean

def _extract_base_models(entry: dict) -> list[str]:
    raw_values = [
        entry.get("base_models"),
        entry.get("base_model"),
        entry.get("compatible_base_models"),
    ]
    values = []
    for raw in raw_values:
        if isinstance(raw, str) and raw.strip():
            values.extend([x.strip() for x in raw.split(",") if x.strip()])
        elif isinstance(raw, list):
            values.extend([str(x).strip() for x in raw if str(x).strip()])
    deduped = []
    seen = set()
    for value in values:
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(value)
    return deduped

def _extract_additional_tags(entry: dict) -> list[str]:
    raw = entry.get("additional_tags")
    if isinstance(raw, list):
        tags = [str(x).strip() for x in raw if str(x).strip()]
        deduped = []
        seen = set()
        for tag in tags:
            key = tag.lower()
            if key in seen:
                continue
            seen.add(key)
            deduped.append(tag)
        return deduped
    return []

def _normalize_asset_tags(raw_tags) -> list[str]:
    if not isinstance(raw_tags, list):
        return []
    tags = []
    seen = set()
    for value in raw_tags:
        tag = str(value or "").strip()
        if not tag:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        tags.append(tag)
    return tags

def _apply_model_library_asset_override(asset: dict, override: dict) -> dict:
    updated = dict(asset)
    name = override.get("name")
    if isinstance(name, str) and name.strip():
        updated["name"] = name.strip()

    tags = _normalize_asset_tags(override.get("tags"))
    if tags:
        updated["tags"] = tags

    if isinstance(override.get("user_metadata"), dict):
        merged_meta = dict(updated.get("user_metadata") or {})
        merged_meta.update(override.get("user_metadata") or {})
        updated["user_metadata"] = merged_meta

    updated_at = override.get("updated_at")
    if isinstance(updated_at, str) and updated_at:
        updated["updated_at"] = updated_at
        updated["last_access_time"] = updated_at
    return updated

def _invalidate_model_library_assets_cache():
    global model_library_assets_cache
    with model_library_assets_cache_lock:
        model_library_assets_cache = {"timestamp": 0.0, "assets": [], "id_map": {}}

def _build_model_library_asset_index() -> tuple[list[dict], dict[str, dict]]:
    global model_library_assets_cache

    now = time.time()
    with model_library_assets_cache_lock:
        cached_ts = float(model_library_assets_cache.get("timestamp", 0.0))
        if now - cached_ts <= MODEL_LIBRARY_ASSET_CACHE_TTL_SECONDS:
            return (
                model_library_assets_cache.get("assets", []),
                model_library_assets_cache.get("id_map", {}),
            )

    entries = _build_model_library_items(
        include_catalog=True,
        include_local_only=True,
        hf_only=True,
        visible_only=True,
    )
    with model_library_asset_overrides_lock:
        overrides = dict(model_library_asset_overrides)

    assets = []
    id_map = {}
    for entry in entries:
        category = _resolve_model_library_category(entry)
        if not category or str(category).lower() == PRIORITY_RECLASS_CATEGORY_UNKNOWN:
            continue

        filename = str(entry.get("filename", "") or "").strip()
        if not filename:
            continue

        model_rel_path = _resolve_model_relative_path(entry, category, filename)
        provider = str(entry.get("provider", "") or "").strip()
        source_url = str(entry.get("url", "") or "").strip() or None
        preview_url = str(entry.get("preview_url", "") or "").strip() or None
        installed_size = entry.get("installed_bytes_total")
        size_value = installed_size if isinstance(installed_size, int) and installed_size >= 0 else None

        local_files = entry.get("local_files") if isinstance(entry.get("local_files"), list) else []
        local_times = []
        for file_meta in local_files:
            if not isinstance(file_meta, dict):
                continue
            modified = file_meta.get("modified_at")
            if isinstance(modified, (int, float)):
                local_times.append(float(modified))
        latest_local_ts = max(local_times) if local_times else None

        created_at = _to_iso8601(entry.get("created_at")) or _to_iso8601(latest_local_ts)
        updated_at = _to_iso8601(entry.get("updated_at")) or _to_iso8601(latest_local_ts)

        user_metadata = {
            "filename": model_rel_path or filename,
        }
        display_name = str(entry.get("name", "") or "").strip()
        if display_name and display_name != filename:
            user_metadata["name"] = display_name
        if source_url:
            user_metadata["source_url"] = source_url
        if provider:
            user_metadata["provider"] = provider

        base_models = _extract_base_models(entry)
        if base_models:
            user_metadata["base_model"] = base_models
        additional_tags = _extract_additional_tags(entry)
        if additional_tags:
            user_metadata["additional_tags"] = additional_tags

        description = str(entry.get("description", "") or "").strip()
        if description:
            user_metadata["user_description"] = description

        installed = bool(entry.get("installed"))

        metadata = {
            "filename": model_rel_path or filename,
            "model_category": category,
            "source_kind": str(entry.get("source_kind", "") or ""),
            "installed": installed,
        }
        if source_url:
            metadata["repo_url"] = source_url
        if provider:
            metadata["provider"] = provider
        directory = _normalize_rel_path(str(entry.get("directory", "") or "").strip())
        if directory:
            metadata["directory"] = directory
            user_metadata["directory"] = directory

        seed = "|".join(
            [
                str(entry.get("source_kind", "") or ""),
                category,
                filename,
                directory,
                model_rel_path,
                source_url or "",
            ]
        )
        asset_id = str(uuid.uuid5(uuid.NAMESPACE_URL, seed))

        asset = {
            "id": asset_id,
            "name": filename,
            "asset_hash": None,
            "mime_type": _guess_mime_type(filename),
            "tags": ["models", category],
            "preview_url": preview_url or MODEL_LIBRARY_PREVIEW_URL,
            # Native Asset API treats non-immutable assets as "Imported".
            # Locally-installed files should be visible there.
            "is_immutable": not installed,
            "metadata": metadata,
            "user_metadata": user_metadata,
        }
        asset["user_metadata"]["installed"] = installed
        if size_value is not None:
            asset["size"] = size_value
        if created_at:
            asset["created_at"] = created_at
        if updated_at:
            asset["updated_at"] = updated_at
            asset["last_access_time"] = updated_at

        if asset_id in overrides and isinstance(overrides[asset_id], dict):
            asset = _apply_model_library_asset_override(asset, overrides[asset_id])

        assets.append(asset)
        id_map[asset_id] = {
            "asset": asset,
            "entry": entry,
            "category": category,
        }

    assets.sort(key=lambda item: str(item.get("name", "")).lower())

    with model_library_assets_cache_lock:
        model_library_assets_cache = {
            "timestamp": now,
            "assets": assets,
            "id_map": id_map,
        }
    return assets, id_map

def _find_model_library_asset_for_downloaded_file(path: str) -> dict | None:
    if not path:
        return None
    abs_path = os.path.abspath(path)
    models_root = os.path.abspath(_get_models_root())
    try:
        rel_path = _normalize_rel_path(os.path.relpath(abs_path, models_root))
    except Exception:
        rel_path = _normalize_rel_path(os.path.basename(abs_path))
    rel_lower = rel_path.lower()

    _, id_map = _build_model_library_asset_index()
    for row in id_map.values():
        asset = row.get("asset") if isinstance(row, dict) else None
        category = str(row.get("category", "") or "").strip() if isinstance(row, dict) else ""
        if not isinstance(asset, dict):
            continue
        filename_rel = _normalize_rel_path(str((asset.get("user_metadata") or {}).get("filename", "") or ""))
        combined = f"{category}/{filename_rel}".strip("/") if filename_rel else filename_rel
        combined_lower = combined.lower()
        if combined_lower and combined_lower == rel_lower:
            return asset
        if filename_rel and filename_rel.lower() == rel_lower:
            return asset
        if filename_rel and os.path.basename(filename_rel).lower() == os.path.basename(rel_lower):
            return asset
    return None

def _download_worker():
    global download_worker_running
    while download_worker_running:
        item = None
        with download_queue_lock:
            if download_queue:
                item = download_queue.pop(0)
        if item:
            _touch_queue_activity()

        if not item:
            if VERIFY_AFTER_QUEUE:
                with last_queue_activity_lock:
                    idle_for = time.time() - last_queue_activity
                if idle_for >= VERIFY_IDLE_SECONDS:
                    with pending_verifications_lock:
                        to_verify = pending_verifications[:]
                        pending_verifications.clear()
                    for entry in to_verify:
                        download_id = entry.get("download_id")
                        dest_path = entry.get("dest_path")
                        expected_size = entry.get("expected_size")
                        expected_sha = entry.get("expected_sha")
                        if not download_id or not dest_path:
                            continue
                        if _is_cancel_requested(download_id):
                            _set_download_status(download_id, {
                                "status": "cancelled",
                                "message": "Cancelled",
                                "finished_at": time.time()
                            })
                            _clear_cancel_request(download_id)
                            continue
                        _set_download_status(download_id, {
                            "status": "verifying",
                            "updated_at": time.time()
                        })
                        try:
                            from .downloader import _verify_file_integrity
                            _verify_file_integrity(dest_path, expected_size, expected_sha)
                            _set_download_status(download_id, {
                                "status": "completed",
                                "finished_at": time.time(),
                                "message": entry.get("message"),
                                "path": dest_path
                            })
                        except Exception as e:
                            try:
                                if os.path.exists(dest_path):
                                    os.remove(dest_path)
                            except Exception:
                                pass
                            _set_download_status(download_id, {
                                "status": "failed",
                                "error": f"Verification failed: {e}",
                                "finished_at": time.time()
                            })
            time.sleep(0.2)
            continue

        download_id = item["download_id"]
        if _is_cancel_requested(download_id):
            _set_download_status(download_id, {
                "status": "cancelled",
                "message": "Cancelled before download started",
                "finished_at": time.time()
            })
            _clear_cancel_request(download_id)
            continue
        if _is_pause_requested(download_id):
            _mark_download_paused(download_id, item)
            continue
        _set_download_status(download_id, {"status": "downloading", "started_at": time.time()})

        stop_event = None
        try:
            download_mode = str(item.get("download_mode") or "").strip().lower()
            if download_mode == "folder":
                folder_info = _build_parsed_folder_download_info(item)
                def folder_status_cb(phase_text: str):
                    if _should_stop_download(download_id):
                        return
                    phase_value = str(phase_text or "").strip()
                    _set_download_status(download_id, {
                        "status": "downloading",
                        "phase": phase_value or "downloading",
                        "updated_at": time.time()
                    })
                msg, path = run_download_folder(
                    folder_info["parsed"],
                    item.get("folder", ""),
                    remote_subfolder_path=folder_info["remote_subfolder_path"],
                    last_segment=folder_info["last_segment"],
                    sync=True,
                    status_cb=folder_status_cb,
                    cancel_check=lambda: _should_stop_download(download_id),
                )
                if _is_pause_requested(download_id) and not _is_cancel_requested(download_id):
                    _mark_download_paused(download_id, item)
                    _touch_queue_activity()
                    continue
                if _is_cancel_requested(download_id):
                    _set_download_status(download_id, {
                        "status": "cancelled",
                        "message": "Cancelled",
                        "finished_at": time.time()
                    })
                    _clear_cancel_request(download_id)
                    _touch_queue_activity()
                    continue
                if not path:
                    raise RuntimeError(msg or "Folder download failed.")
                _set_download_status(download_id, {
                    "status": "completed",
                    "message": msg,
                    "path": path,
                    "finished_at": time.time()
                })
                _touch_queue_activity()
                continue

            overwrite = bool(item.get("overwrite"))
            item_url = str(item.get("url") or "").strip()
            is_hf_file_download = bool(item.get("hf_repo") and item.get("hf_path"))
            if not is_hf_file_download and item_url:
                is_hf_file_download = _is_supported_hf_link(item_url)

            if not is_hf_file_download:
                if not _is_direct_http_url(item_url):
                    raise RuntimeError("URL must be a valid http(s) link for direct file downloads.")

                _set_download_status(download_id, {
                    "status": "downloading",
                    "downloaded_bytes": 0,
                    "total_bytes": None,
                    "updated_at": time.time()
                })

                def direct_status_cb(phase: str):
                    if _should_stop_download(download_id):
                        return
                    phase_text = str(phase or "").strip()
                    phase_lower = phase_text.lower()
                    status_value = "downloading"
                    if phase_lower in ("finalizing", "cancelling", "cancelled", "failed"):
                        status_value = phase_lower
                    _set_download_status(download_id, {
                        "status": status_value,
                        "phase": phase_text or status_value,
                        "updated_at": time.time()
                    })

                def direct_progress_cb(payload: dict):
                    if _should_stop_download(download_id):
                        return
                    data = payload if isinstance(payload, dict) else {}
                    phase_text = str(data.get("phase") or "downloading").strip()
                    phase_lower = phase_text.lower()
                    status_value = "downloading" if phase_lower not in ("finalizing", "cancelling") else phase_lower
                    _set_download_status(download_id, {
                        "status": status_value,
                        "downloaded_bytes": data.get("downloaded_bytes", 0),
                        "total_bytes": data.get("total_bytes"),
                        "speed_bps": data.get("speed_bps"),
                        "eta_seconds": data.get("eta_seconds"),
                        "phase": phase_text,
                        "updated_at": time.time()
                    })

                if VERIFY_AFTER_QUEUE:
                    msg, path, info = run_download_url(
                        item_url,
                        item["folder"],
                        sync=True,
                        overwrite=overwrite,
                        target_filename=item.get("target_filename"),
                        status_cb=direct_status_cb,
                        progress_cb=direct_progress_cb,
                        cancel_check=lambda: _should_stop_download(download_id),
                        pause_check=lambda: _is_pause_requested(download_id) and not _is_cancel_requested(download_id),
                        return_info=True,
                        expected_size=item.get("expected_size"),
                        expected_sha=item.get("expected_sha"),
                    )
                else:
                    msg, path = run_download_url(
                        item_url,
                        item["folder"],
                        sync=True,
                        overwrite=overwrite,
                        target_filename=item.get("target_filename"),
                        status_cb=direct_status_cb,
                        progress_cb=direct_progress_cb,
                        cancel_check=lambda: _should_stop_download(download_id),
                        pause_check=lambda: _is_pause_requested(download_id) and not _is_cancel_requested(download_id),
                        return_info=False,
                        expected_size=item.get("expected_size"),
                        expected_sha=item.get("expected_sha"),
                    )
                    info = {}

                if _is_pause_requested(download_id) and not _is_cancel_requested(download_id):
                    _mark_download_paused(download_id, item)
                    _touch_queue_activity()
                    continue
                if _is_cancel_requested(download_id):
                    try:
                        if path and os.path.exists(path):
                            os.remove(path)
                    except Exception:
                        pass
                    _set_download_status(download_id, {
                        "status": "cancelled",
                        "message": "Cancelled",
                        "finished_at": time.time()
                    })
                    _clear_cancel_request(download_id)
                    _touch_queue_activity()
                    continue
                if not path:
                    raise RuntimeError(msg or "Direct URL download failed.")
                should_enqueue_verify = bool(VERIFY_AFTER_QUEUE and path and not bool(info.get("skip_verify")) and info.get("expected_sha"))
                if should_enqueue_verify:
                    _set_download_status(download_id, {
                        "status": "downloaded",
                        "message": msg,
                        "path": path,
                        "updated_at": time.time()
                    })
                    with pending_verifications_lock:
                        pending_verifications.append({
                            "download_id": download_id,
                            "dest_path": path,
                            "expected_size": info.get("expected_size"),
                            "expected_sha": info.get("expected_sha"),
                            "message": msg
                        })
                else:
                    _set_download_status(download_id, {
                        "status": "completed",
                        "message": msg,
                        "path": path,
                        "finished_at": time.time()
                    })
                _touch_queue_activity()
                continue

            parsed = _build_parsed_download_info(item)
            token = get_token()
            remote_filename = parsed["file"]
            if parsed.get("subfolder"):
                remote_filename = f"{parsed['subfolder'].strip('/')}/{parsed['file']}"
            expected_size, _, etag = get_remote_file_metadata(
                parsed["repo"],
                remote_filename,
                revision=parsed.get("revision"),
                token=token or None
            )
            _set_download_status(download_id, {
                "status": "downloading",
                "downloaded_bytes": 0,
                "total_bytes": expected_size,
                "updated_at": time.time()
            })

            def monitor_progress(stop_event, download_id, expected_size, blob_path, incomplete_path, filename, defer_verify):
                last_bytes = None
                last_time = time.time()
                ema_speed = None
                last_report = time.time()
                last_change = time.time()
                last_stall_log = time.time()
                waiting_logged = False
                try:
                    while not stop_event.is_set():
                        if _should_stop_download(download_id):
                            return
                        bytes_now = None
                        used_incomplete_path = incomplete_path
                        if incomplete_path and os.path.exists(incomplete_path):
                            bytes_now = os.path.getsize(incomplete_path)
                        else:
                            # Try to find a temporary file like <blob_path>.<uuid>.incomplete
                            # or <blob_path>*.incomplete in the parent directory
                            if blob_path:
                                blob_dir = os.path.dirname(blob_path)
                                etag = os.path.basename(blob_path)
                                if os.path.isdir(blob_dir) and etag:
                                    try:
                                        candidates = []
                                        for name in os.listdir(blob_dir):
                                            if name.startswith(etag) and name.endswith(".incomplete"):
                                                full_path = os.path.join(blob_dir, name)
                                                if os.path.isfile(full_path):
                                                    candidates.append(full_path)
                                        if candidates:
                                            # Use the most recently modified candidate
                                            latest_candidate = max(candidates, key=os.path.getmtime)
                                            bytes_now = os.path.getsize(latest_candidate)
                                            used_incomplete_path = latest_candidate
                                    except Exception:
                                        pass
                        if bytes_now is None and blob_path and os.path.exists(blob_path):
                            bytes_now = os.path.getsize(blob_path)

                        disk_bytes = bytes_now
                        xet_prog = get_xet_live_progress(expected_size)
                        xet_transfer_bytes = int(xet_prog.get("transfer_bytes", 0) or 0) if xet_prog else 0
                        xet_recon_bytes = int(xet_prog.get("reconstructed_bytes", 0) or 0) if xet_prog else 0
                        xet_in_flight = max(xet_transfer_bytes, xet_recon_bytes)
                        if disk_bytes is None and xet_in_flight > 0:
                            disk_bytes = 0

                        if disk_bytes is not None:
                            now = time.time()
                            if expected_size and disk_bytes >= expected_size:
                                _set_download_status(download_id, {
                                    "status": "downloading" if defer_verify else "verifying",
                                    "downloaded_bytes": disk_bytes,
                                    "total_bytes": expected_size,
                                    "speed_bps": 0,
                                    "eta_seconds": None,
                                    "phase": "finalizing" if defer_verify else "verifying",
                                    "updated_at": now
                                })
                                return

                            effective_bytes = max(disk_bytes, xet_in_flight)
                            if expected_size and disk_bytes < expected_size:
                                effective_bytes = min(effective_bytes, max(0, expected_size - 1))

                            if now - last_report >= 5:
                                blob_label = "incomplete" if (used_incomplete_path and os.path.exists(used_incomplete_path)) else "blob"
                                total_label = expected_size if expected_size is not None else "unknown"
                                if xet_in_flight > disk_bytes:
                                    print(f"[DEBUG] monitor_progress {filename}: disk={disk_bytes}/{total_label} bytes (in-flight={effective_bytes}, {blob_label})")
                                else:
                                    print(f"[DEBUG] monitor_progress {filename}: {disk_bytes}/{total_label} bytes ({blob_label})")
                                last_report = now

                            if last_bytes is None or effective_bytes != last_bytes:
                                last_change = now

                            if expected_size:
                                near_done = expected_size - disk_bytes <= max(8 * 1024 * 1024, int(expected_size * 0.0005))
                                stalled = (now - last_change) >= 15
                                if near_done and stalled:
                                    print(f"[DEBUG] monitor_progress {filename}: stalled near completion, switching to verifying")
                                    _set_download_status(download_id, {
                                        "status": "downloading" if defer_verify else "verifying",
                                        "downloaded_bytes": disk_bytes,
                                        "total_bytes": expected_size,
                                        "speed_bps": 0,
                                        "eta_seconds": None,
                                        "phase": "finalizing" if defer_verify else "verifying",
                                        "updated_at": now
                                    })
                                    return

                            if last_bytes is None:
                                inst_speed = 0
                            else:
                                delta = max(0, effective_bytes - last_bytes)
                                dt = now - last_time
                                inst_speed = (delta / dt) if dt > 0 else 0
                            ema_speed = inst_speed if ema_speed is None else (0.2 * inst_speed + 0.8 * ema_speed)
                            stalled_for = now - last_change

                            if stalled_for >= 30 and not waiting_logged:
                                print(f"[DEBUG] monitor_progress {filename}: waiting for data (no progress for {stalled_for:.0f}s)")
                                waiting_logged = True
                            if effective_bytes != last_bytes:
                                waiting_logged = False
                            if effective_bytes == last_bytes and stalled_for >= 30 and (now - last_stall_log) >= 30:
                                total_label = expected_size if expected_size is not None else "unknown"
                                print(f"[DEBUG] monitor_progress {filename}: stalled at {effective_bytes}/{total_label} (disk={disk_bytes}) for {stalled_for:.0f}s")
                                last_stall_log = now
                            eta_seconds = None
                            if expected_size and ema_speed and ema_speed > 0:
                                eta_seconds = max(0, (expected_size - effective_bytes) / ema_speed)
                            if stalled_for >= 30:
                                ema_speed = 0
                                eta_seconds = None
                            _set_download_status(download_id, {
                                "status": "downloading",
                                "downloaded_bytes": effective_bytes,
                                "total_bytes": expected_size,
                                "speed_bps": ema_speed,
                                "eta_seconds": eta_seconds,
                                "phase": "waiting_for_data" if stalled_for >= 30 else "downloading",
                                "updated_at": now
                            })
                            last_bytes = effective_bytes
                            last_time = now
                        time.sleep(0.5)
                except Exception:
                    return

            if etag:
                stop_event = threading.Event()
                blob_path, incomplete_path = get_blob_paths(parsed["repo"], etag)
                threading.Thread(
                    target=monitor_progress,
                    args=(stop_event, download_id, expected_size, blob_path, incomplete_path, remote_filename, VERIFY_AFTER_QUEUE),
                    daemon=True
                ).start()

            def status_cb(phase: str):
                if _should_stop_download(download_id):
                    return
                _set_download_status(download_id, {
                    "status": phase,
                    "phase": phase,
                    "updated_at": time.time()
                })
            if VERIFY_AFTER_QUEUE:
                msg, path, info = run_download(
                    parsed,
                    item["folder"],
                    sync=True,
                    defer_verify=True,
                    overwrite=overwrite,
                    return_info=True,
                    target_filename=item.get("target_filename"),
                    status_cb=status_cb,
                    cancel_check=lambda: _should_stop_download(download_id),
                    pause_check=lambda: _is_pause_requested(download_id) and not _is_cancel_requested(download_id),
                )
                if _is_pause_requested(download_id) and not _is_cancel_requested(download_id):
                    _mark_download_paused(download_id, item)
                    _touch_queue_activity()
                    continue
                if _is_cancel_requested(download_id):
                    try:
                        if path and os.path.exists(path):
                            os.remove(path)
                    except Exception:
                        pass
                    _set_download_status(download_id, {
                        "status": "cancelled",
                        "message": "Cancelled",
                        "finished_at": time.time()
                    })
                    _clear_cancel_request(download_id)
                    _touch_queue_activity()
                    continue
                _set_download_status(download_id, {
                    "status": "downloaded",
                    "message": msg,
                    "path": path,
                    "updated_at": time.time()
                })
                _touch_queue_activity()
                should_enqueue_verify = bool(path) and not bool(info.get("skip_verify"))
                if should_enqueue_verify:
                    with pending_verifications_lock:
                        pending_verifications.append({
                            "download_id": download_id,
                            "dest_path": path,
                            "expected_size": info.get("expected_size"),
                            "expected_sha": info.get("expected_sha"),
                            "message": msg
                        })
            else:
                msg, path = run_download(
                    parsed,
                    item["folder"],
                    sync=True,
                    overwrite=overwrite,
                    target_filename=item.get("target_filename"),
                    status_cb=status_cb,
                    cancel_check=lambda: _should_stop_download(download_id),
                    pause_check=lambda: _is_pause_requested(download_id) and not _is_cancel_requested(download_id),
                )
                if _is_pause_requested(download_id) and not _is_cancel_requested(download_id):
                    _mark_download_paused(download_id, item)
                    _touch_queue_activity()
                    continue
                if _is_cancel_requested(download_id):
                    try:
                        if path and os.path.exists(path):
                            os.remove(path)
                    except Exception:
                        pass
                    _set_download_status(download_id, {
                        "status": "cancelled",
                        "message": "Cancelled",
                        "finished_at": time.time()
                    })
                    _clear_cancel_request(download_id)
                    _touch_queue_activity()
                    continue
                _set_download_status(download_id, {
                    "status": "completed",
                    "message": msg,
                    "path": path,
                    "finished_at": time.time()
                })
                _touch_queue_activity()
        except Exception as e:
            if _is_pause_requested(download_id) and not _is_cancel_requested(download_id):
                _mark_download_paused(download_id, item)
                _touch_queue_activity()
                continue
            if _is_cancel_requested(download_id):
                _set_download_status(download_id, {
                    "status": "cancelled",
                    "message": "Cancelled",
                    "finished_at": time.time()
                })
                _clear_cancel_request(download_id)
                continue
            failure_fields = {
                "status": "failed",
                "error": str(e),
                "finished_at": time.time()
            }
            try:
                failure_fields.update(_classify_download_failure(item, str(e)))
            except Exception:
                pass
            _set_download_status(download_id, failure_fields)
        finally:
            if stop_event:
                stop_event.set()

def _start_download_worker():
    global download_worker_running
    if download_worker_running:
        return
    download_worker_running = True
    threading.Thread(target=_download_worker, daemon=True).start()

def _get_cached_model_subfolders() -> list:
    now = time.time()
    with _folder_structure_cache_lock:
        cached_folders = _folder_structure_cache.get("folders")
        if cached_folders is not None and (now - float(_folder_structure_cache.get("timestamp", 0.0))) <= _FOLDER_STRUCTURE_CACHE_TTL_SECONDS:
            return list(cached_folders)
    folders = get_model_subfolders()
    with _folder_structure_cache_lock:
        _folder_structure_cache["timestamp"] = time.time()
        _folder_structure_cache["folders"] = list(folders)
    return folders


async def folder_structure(request):
    """Return the list of model subfolders without blocking the aiohttp event loop."""
    try:
        folders = await asyncio.to_thread(_get_cached_model_subfolders)
        return web.json_response(folders)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


_IN_PROGRESS_DOWNLOAD_STATUSES = {
    "queued",
    "downloading",
    "pausing",
    "paused",
    "copying",
    "verifying",
    "cleaning_cache",
    "finalizing",
}


def _canonical_model_destination(folder: str, raw_path: str) -> str:
    """Return canonical lowercase 'folder/sub/file.ext' relative path under models/."""
    f = str(folder or "").strip().replace("\\", "/")
    f = re.sub(r"/+", "/", f).strip("/").lower()
    if f.startswith("models/"):
        f = f[len("models/"):]

    p = str(raw_path or "").strip().replace("\\", "/")
    p = re.sub(r"/+", "/", p).strip("/").lower()
    if not p:
        return ""

    # Handle absolute disk paths like /workspace/ComfyUI/models/loras/wan/foo.safetensors
    padded = f"/{p}"
    models_marker = "/models/"
    if models_marker in padded:
        idx = padded.find(models_marker)
        tail = padded[idx + len(models_marker):].strip("/")
        if tail:
            return tail

    if p.startswith("models/"):
        p = p[len("models/"):]

    if not f:
        return p

    if p == f or p.startswith(f + "/"):
        return p

    p_dir, _, p_base = p.rpartition("/")
    if not p_dir:
        return f"{f}/{p}"

    # Avoid duplicating trailing subfolder segments (e.g. folder="loras/wan", raw_path="wan/foo.safetensors")
    if f == p_dir or f.endswith("/" + p_dir):
        return f"{f}/{p_base}"

    return f"{f}/{p}"


def _extract_active_download_targets(active_items: list[dict]) -> dict[str, set[str]]:
    """Build normalized path, folder, destination key, and bare-name sets from active downloads."""
    paths: set[str] = set()
    bare_names: set[str] = set()
    folders: set[str] = set()
    dest_keys: set[str] = set()

    for info in active_items:
        if not isinstance(info, dict):
            continue
        mode = str(info.get("download_mode") or "file").strip().lower()
        dest_key = str(info.get("destination_key") or "").strip().lower()
        retry_payload = info.get("retry_payload") if isinstance(info.get("retry_payload"), dict) else {}
        folder = str(info.get("folder") or retry_payload.get("folder") or "").strip()

        if mode == "folder":
            norm_folder = re.sub(r"/+", "/", folder.replace("\\", "/")).strip("/").lower()
            if norm_folder.startswith("models/"):
                norm_folder = norm_folder[len("models/"):]
            if norm_folder:
                folders.add(norm_folder)
            if dest_key:
                dest_keys.add(dest_key)
            continue

        matched_specific = False
        if dest_key.startswith("file|"):
            parts = dest_key.split("|", 2)
            if len(parts) == 3 and parts[2]:
                canonical_dk = _canonical_model_destination(parts[1], parts[2])
                if canonical_dk:
                    paths.add(canonical_dk)
                    matched_specific = True

        disk_path = str(info.get("path") or "").strip()
        if disk_path:
            canonical_disk = _canonical_model_destination("", disk_path)
            if canonical_disk:
                paths.add(canonical_disk)
                matched_specific = True

        if not matched_specific:
            explicit_target = str(info.get("target_filename") or retry_payload.get("target_filename") or "").strip()
            name_hint = (
                explicit_target
                or str(info.get("filename") or "").strip()
                or str(info.get("requested_path") or "").strip()
                or str(info.get("display_name") or "").strip()
            )
            if folder and name_hint:
                rel = os.path.basename(name_hint.replace("\\", "/")) if explicit_target else name_hint
                canonical = _canonical_model_destination(folder, rel)
                if canonical:
                    paths.add(canonical)
            elif name_hint:
                norm_hint = _canonical_model_destination("", name_hint)
                if "/" in norm_hint:
                    paths.add(norm_hint)
                elif norm_hint:
                    bare_names.add(os.path.basename(norm_hint).lower())

    return {
        "paths": paths,
        "bare_names": bare_names,
        "folders": folders,
        "dest_keys": dest_keys,
    }


def _entry_matches_active_downloads(entry: dict, targets: dict[str, set[str]]) -> bool:
    """Return True if a missing-model entry targets a path currently being downloaded."""
    mode = str(entry.get("download_mode") or "file").strip().lower()
    folder = str(
        entry.get("locked_folder")
        or entry.get("folder")
        or entry.get("suggested_folder")
        or entry.get("directory")
        or ""
    ).strip()

    if mode == "folder":
        norm_folder = re.sub(r"/+", "/", folder.replace("\\", "/")).strip("/").lower()
        if norm_folder.startswith("models/"):
            norm_folder = norm_folder[len("models/"):]
        if norm_folder and norm_folder in targets["folders"]:
            return True
        repo_id = str(entry.get("repo_id") or "").strip().lower()
        url = str(entry.get("url") or "").strip().lower()
        dk = f"folder|{norm_folder}|{repo_id}|{url}"
        return dk in targets["dest_keys"]

    raw_entry_path = str(
        entry.get("requested_path")
        or entry.get("filename")
        or entry.get("display_name")
        or ""
    ).strip()
    if not raw_entry_path:
        return False

    canonical_entry = _canonical_model_destination(folder, raw_entry_path)
    if not canonical_entry:
        return False
    if canonical_entry in targets["paths"]:
        return True

    base = os.path.basename(canonical_entry).lower()
    if base and base in targets["bare_names"]:
        return True

    if not folder and "/" not in canonical_entry and base:
        suffix = f"/{base}"
        if any(p.endswith(suffix) for p in targets["paths"]):
            return True

    return False


def _filter_active_downloads_from_missing(result: dict) -> dict:
    """Exclude models that are currently queued or actively downloading to the same path from missing results."""
    if not isinstance(result, dict):
        return result
    missing = result.get("missing")
    if not isinstance(missing, list) or not missing:
        return result

    with download_status_lock:
        active_items = [
            dict(info)
            for info in download_status.values()
            if isinstance(info, dict)
            and str(info.get("status") or "").strip().lower() in _IN_PROGRESS_DOWNLOAD_STATUSES
        ]
        known_ids = set(download_status.keys())

    with download_queue_lock:
        for q_item in download_queue:
            if not isinstance(q_item, dict):
                continue
            qid = str(q_item.get("download_id") or "").strip()
            if qid and qid in known_ids:
                continue
            active_items.append(dict(q_item))

    if not active_items:
        return result

    targets = _extract_active_download_targets(active_items)
    if not any(targets.values()):
        return result

    found = result.setdefault("found", [])
    existing_found_keys = set()
    for f in found:
        if not isinstance(f, dict):
            continue
        f_folder = str(f.get("folder") or f.get("suggested_folder") or "").strip()
        f_raw = str(f.get("requested_path") or f.get("filename") or "").strip()
        f_key = _canonical_model_destination(f_folder, f_raw)
        if f_key:
            existing_found_keys.add(f_key)

    remaining_missing = []
    for entry in missing:
        if not isinstance(entry, dict):
            remaining_missing.append(entry)
            continue
        if _entry_matches_active_downloads(entry, targets):
            canonical_name = str(entry.get("filename") or entry.get("requested_path") or "").strip()
            entry_folder = str(
                entry.get("locked_folder")
                or entry.get("folder")
                or entry.get("suggested_folder")
                or entry.get("directory")
                or ""
            ).strip()
            found_key = _canonical_model_destination(
                entry_folder,
                str(entry.get("requested_path") or canonical_name).strip(),
            )
            if found_key and found_key not in existing_found_keys:
                existing_found_keys.add(found_key)
                found.append({
                    "filename": canonical_name,
                    "requested_path": entry.get("requested_path") or canonical_name,
                    "folder": entry_folder,
                    "node_id": entry.get("node_id"),
                    "node_title": entry.get("node_title"),
                    "in_progress": True,
                })
        else:
            remaining_missing.append(entry)

    result["missing"] = remaining_missing
    return result

async def check_missing_models(request):
    """
    Analyzes the workflow JSON to find missing models.
    Returns: { "missing": [...], "found": [...] }
    """
    request_id = ""
    try:
        print("[DEBUG] check_missing_models called")
        data = await request.json()
        request_id = data.get("request_id") or uuid.uuid4().hex
        _set_search_status(request_id, {"message": "Scanning workflow", "source": "workflow"})

        def status_cb(payload):
            if not payload:
                return
            if isinstance(payload, str):
                _set_search_status(request_id, {"message": payload})
                return
            if isinstance(payload, dict):
                _set_search_status(request_id, payload)

        result = await asyncio.to_thread(
            process_workflow_for_missing_models,
            data,
            status_cb
        )
        _filter_active_downloads_from_missing(result)
        _set_search_status(request_id, {"message": "Done", "source": "complete"})
        result["request_id"] = request_id
        return web.json_response(result)
    except SearchCancelledException as sce:
        print(f"[DEBUG] check_missing_models: search {request_id} was cancelled/aborted: {sce}")
        _set_search_status(request_id, {"message": "Cancelled", "source": "cancelled"})
        return web.json_response({"cancelled": True, "missing": [], "found": [], "request_id": request_id})
    except Exception as e:
        print(f"[ERROR] check_missing_models failed: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        return web.json_response({"error": str(e)}, status=500)
async def cancel_search_endpoint(request):
    try:
        data = await request.json()
        request_id = data.get("request_id")
        if not request_id:
            return web.json_response({"error": "Missing request_id"}, status=400)
        from .model_discovery import cancel_search
        cancel_search(request_id)
        _set_search_status(request_id, {"message": "Cancelled", "source": "cancelled"})
        return web.json_response({"status": "cancelled", "request_id": request_id})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def skip_search_model_endpoint(request):
    try:
        data = await request.json()
        request_id = data.get("request_id")
        filename = data.get("filename")
        if not request_id:
            return web.json_response({"error": "Missing request_id"}, status=400)
        from .model_discovery import skip_search_model
        skip_search_model(request_id, filename)
        return web.json_response({"status": "skipped", "request_id": request_id, "filename": filename})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


def _is_path_like(value: str) -> bool:
    return ("/" in value) or ("\\" in value)


def _resolve_model_search_paths(folder_hint: str) -> list[str]:
    raw_folder = str(folder_hint or "checkpoints").strip() or "checkpoints"
    safe_folder = sanitize_rel_folder(raw_folder) or "checkpoints"
    search_paths = []
    if folder_paths is not None:
        try:
            search_paths = folder_paths.get_folder_paths(raw_folder) or []
        except (KeyError, Exception):
            search_paths = []
        if not search_paths and safe_folder != raw_folder:
            try:
                search_paths = folder_paths.get_folder_paths(safe_folder) or []
            except (KeyError, Exception):
                search_paths = []
        if not search_paths and ("/" in safe_folder or "\\" in safe_folder):
            norm_f = safe_folder.replace("\\", "/")
            for alt_key in [norm_f.replace("/", "_"), norm_f.split("/")[0]]:
                try:
                    search_paths = folder_paths.get_folder_paths(alt_key) or []
                    if search_paths:
                        break
                except (KeyError, Exception):
                    continue

    if not search_paths:
        models_root = _get_models_root()
        fallback = os.path.join(models_root, safe_folder)
        search_paths = [fallback]
        if "/" in safe_folder.replace("\\", "/"):
            parent_rel = safe_folder.replace("\\", "/").split("/")[0]
            parent_fallback = os.path.join(models_root, parent_rel)
            if parent_fallback not in search_paths:
                search_paths.append(parent_fallback)

    normalized = []
    seen = set()
    for path in search_paths:
        abs_path = os.path.realpath(os.path.abspath(path))
        if abs_path in seen:
            continue
        if is_path_within_allowed_roots(abs_path):
            seen.add(abs_path)
            normalized.append(abs_path)

    if not normalized:
        normalized.append(_get_models_root())

    return normalized


def _is_within_directory(base_dir: str, candidate_path: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(base_dir), os.path.abspath(candidate_path)]) == os.path.abspath(base_dir)
    except Exception:
        return False


def _invalidate_model_library_local_cache() -> None:
    global model_library_local_cache, model_explorer_local_cache
    with model_library_local_cache_lock:
        model_library_local_cache = {"timestamp": 0.0, "entries": [], "name_map": {}}
    with model_explorer_local_cache_lock:
        model_explorer_local_cache = {}
    with _folder_structure_cache_lock:
        _folder_structure_cache["timestamp"] = 0.0
        _folder_structure_cache["folders"] = None


def _sync_relocate_model_file(found_path_raw: str, requested_path_raw: str, suggested_folder: str) -> tuple[dict, int]:
    if not found_path_raw:
        return {"error": "Missing found_path."}, 400

    source_path = os.path.abspath(found_path_raw)
    if not os.path.exists(source_path):
        return {"error": f"Source not found: {source_path}"}, 404

    if not is_path_within_allowed_roots(source_path):
        return {"error": "Refusing to relocate file outside registered model directories."}, 400

    requested_path = _normalize_rel_path(requested_path_raw)
    if not requested_path:
        requested_path = _normalize_rel_path(os.path.basename(source_path))
    if not requested_path:
        return {"error": "Could not determine destination filename/path."}, 400

    search_roots = _resolve_model_search_paths(suggested_folder)
    if not search_roots:
        return {"error": "Could not resolve destination search paths."}, 500

    preferred_root = None
    for root in search_roots:
        if _is_within_directory(root, source_path):
            preferred_root = root
            break

    ordered_roots = [preferred_root, *search_roots] if preferred_root else search_roots
    dedup_roots = []
    seen_roots = set()
    for root in ordered_roots:
        if not root or root in seen_roots:
            continue
        seen_roots.add(root)
        dedup_roots.append(root)

    destination_path = None
    destination_root = None
    for root in dedup_roots:
        candidate = os.path.abspath(os.path.join(root, requested_path))
        if not _is_within_directory(root, candidate):
            continue
        destination_path = candidate
        destination_root = root
        break

    if not destination_path or not destination_root:
        return {"error": "Could not resolve a safe destination path."}, 400

    if os.path.abspath(destination_path) == source_path:
        clean_path = _normalize_rel_path(os.path.relpath(source_path, destination_root))
        return {
            "status": "already_in_place",
            "from": source_path,
            "to": source_path,
            "clean_path": clean_path,
        }, 200

    if os.path.exists(destination_path):
        return {
            "error": f"Destination already exists: {destination_path}",
            "status": "destination_exists",
        }, 409

    os.makedirs(os.path.dirname(destination_path), exist_ok=True)
    shutil.move(source_path, destination_path)
    _invalidate_model_library_local_cache()

    clean_path = _normalize_rel_path(os.path.relpath(destination_path, destination_root))
    return {
        "status": "moved",
        "from": source_path,
        "to": destination_path,
        "clean_path": clean_path,
    }, 200


async def relocate_model_file(request):
    """Move an already-downloaded model into the requested path under the suggested model folder root."""
    try:
        data = await request.json()
    except Exception:
        data = {}

    found_path_raw = str(data.get("found_path") or "").strip()
    requested_path_raw = str(data.get("requested_path") or data.get("filename") or "").strip()
    suggested_folder = str(data.get("suggested_folder") or "checkpoints").strip() or "checkpoints"
    payload, status = await asyncio.to_thread(
        _sync_relocate_model_file,
        found_path_raw,
        requested_path_raw,
        suggested_folder,
    )
    return web.json_response(payload, status=status)


def _sync_install_models(models_to_install: list) -> list:
    results = []
    for model in models_to_install:
        url = model.get("url")
        filename = model.get("filename")
        target_filename = _sanitize_filename_hint(model.get("target_filename")) or _sanitize_filename_hint(filename)
        folder_locked = bool(model.get("folder_locked"))
        locked_folder = str(model.get("locked_folder") or "").strip()
        folder_raw = locked_folder if folder_locked and locked_folder else model.get("folder", "checkpoints")
        folder = sanitize_rel_folder(folder_raw) or "checkpoints"

        if not url and not (model.get("hf_repo") and model.get("hf_path")):
            results.append({"filename": filename, "status": "failed", "error": "No URL provided"})
            continue

        try:
            has_hf_repo_path = bool(model.get("hf_repo") and model.get("hf_path"))
            is_hf_url = _is_supported_hf_link(url) if url else False
            overwrite = bool(model.get("overwrite"))

            if has_hf_repo_path or is_hf_url:
                parsed = _build_parsed_download_info(model)
                msg, path = run_download(
                    parsed,
                    folder,
                    sync=True,
                    overwrite=overwrite,
                    target_filename=target_filename,
                )
            else:
                if not _is_direct_http_url(url):
                    raise ValueError("URL must be a valid http(s) link or Hugging Face file link.")
                msg, path = run_download_url(
                    url,
                    folder,
                    sync=True,
                    overwrite=overwrite,
                    target_filename=target_filename,
                )
            results.append({"filename": filename, "status": "success", "path": path, "message": msg})
        except Exception as e:
            print(f"[ERROR] Failed to download {filename}: {e}")
            results.append({"filename": filename, "status": "failed", "error": str(e)})
    return results


async def install_models(request):
    """
    Downloads a list of models off the event loop.
    Expects JSON: { "models": [ { "url": "...", "filename": "...", "folder": "..." }, ... ] }
    """
    try:
        print("[DEBUG] install_models called")
        data = await request.json()
        models_to_install = data.get("models", [])
        results = await asyncio.to_thread(_sync_install_models, models_to_install)
        return web.json_response({"results": results})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

def _read_backup_repo_name() -> str:
    try:
        settings = _read_settings_dict()
        repo = settings.get("downloaderbackup.repo_name", "").strip()
        if repo:
            return repo
    except Exception:
        pass
    return os.getenv("COMFYUI_BACKUP", "").strip()


def _parse_size_limit(value, default=5.0) -> float:
    try:
        return float(value)
    except Exception:
        return float(default)


async def create_hf_backup_repo_endpoint(request):
    data = await request.json()
    repo_name = data.get("repo_name", "").strip()
    if not repo_name:
        return web.json_response({"status": "error", "message": "Repository name cannot be empty."}, status=400)
    try:
        new_repo_id = await asyncio.to_thread(create_hf_backup_repo, repo_name)
        return web.json_response({"status": "ok", "repo_name": new_repo_id})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def backup_browser_tree(request):
    query_repo = request.rel_url.query.get("repo_name", "").strip()
    repo_name = query_repo or await asyncio.to_thread(_read_backup_repo_name)
    try:
        payload = await asyncio.to_thread(get_backup_browser_tree, repo_name)
        
        # Check if running on RunPod
        runpod_id = os.getenv("RUNPOD_POD_ID", "").strip()
        is_runpod = bool(runpod_id)
        comfyui_backup_env = os.getenv("COMFYUI_BACKUP", "").strip()
        
        payload["is_runpod"] = is_runpod
        payload["comfyui_backup_env"] = comfyui_backup_env
        
        return web.json_response({"status": "ok", **payload})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def backup_to_hf(request):
    data = await request.json()
    folders = data.get("folders", [])
    size_limit_gb = _parse_size_limit(data.get("size_limit_gb", 5), default=5)
    repo_name = _read_backup_repo_name()
    if not repo_name:
        return web.json_response({"status": "error", "message": "No repo name set in settings."}, status=400)
    try:
        await asyncio.to_thread(backup_to_huggingface, repo_name, folders, size_limit_gb=size_limit_gb)
        return web.json_response({"status": "ok"})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def backup_selected_to_hf_endpoint(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    selections = data.get("items", [])
    size_limit_gb = _parse_size_limit(data.get("size_limit_gb", 5), default=5)
    repo_name = _read_backup_repo_name()
    if not repo_name:
        return web.json_response({"status": "error", "message": "No repo name set in settings."}, status=400)
    try:
        result = await asyncio.to_thread(
            backup_selected_to_huggingface,
            repo_name,
            selections,
            size_limit_gb=size_limit_gb,
        )
        return web.json_response({"status": "ok", **result})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def restore_from_hf(request):
    repo_name = _read_backup_repo_name()
    if not repo_name:
        return web.json_response({"status": "error", "message": "No repo name set in settings."}, status=400)
    try:
        await asyncio.to_thread(restore_from_huggingface, repo_name)
        return web.json_response({"status": "ok", "restart_required": True})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def restore_selected_from_hf_endpoint(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    selections = data.get("items", [])
    repo_name = _read_backup_repo_name()
    if not repo_name:
        return web.json_response({"status": "error", "message": "No repo name set in settings."}, status=400)
    try:
        result = await asyncio.to_thread(restore_selected_from_huggingface, repo_name, selections)
        return web.json_response({"status": "ok", **result})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def delete_from_hf_backup_endpoint(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    selections = data.get("items", [])
    repo_name = await asyncio.to_thread(_read_backup_repo_name)
    if not repo_name:
        return web.json_response({"status": "error", "message": "No repo name set in settings."}, status=400)
    try:
        result = await asyncio.to_thread(delete_selected_from_huggingface, repo_name, selections)
        return web.json_response({"status": "ok", **result})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


def _sync_get_disk_space() -> dict:
    path = _get_models_root()
    if not os.path.exists(path):
        from .file_manager import get_comfy_root
        path = get_comfy_root()
    total, used, free = shutil.disk_usage(path)
    return {
        "total": total,
        "used": used,
        "free": free,
    }


async def get_disk_space(request):
    try:
        payload = await asyncio.to_thread(_sync_get_disk_space)
        return web.json_response(payload)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


def _sync_write_upload_chunk(upload_id: str, filename: str, folder: str, chunk_index: int, total_chunks: int, chunk_data: bytes) -> tuple[dict, int]:
    folder = sanitize_rel_folder(folder) or "loras"
    roots = _resolve_model_search_paths(folder)
    if not roots:
        return {"error": f"Invalid folder category: {folder}"}, 400

    target_dir = roots[0]
    if not is_path_within_allowed_roots(target_dir):
        return {"error": "Target directory outside allowed model roots"}, 400
    os.makedirs(target_dir, exist_ok=True)

    clean_filename = os.path.basename(filename)
    temp_file_path = os.path.realpath(os.path.abspath(os.path.join(target_dir, f".upload-{upload_id}.tmp")))
    if not is_path_within_allowed_roots(temp_file_path):
        return {"error": "Temporary file path outside allowed model roots"}, 400

    mode = "wb" if chunk_index == 0 else "ab"
    with open(temp_file_path, mode) as f:
        f.write(chunk_data)

    if chunk_index + 1 == total_chunks:
        final_file_path = os.path.realpath(os.path.abspath(os.path.join(target_dir, clean_filename)))
        if not is_path_within_allowed_roots(final_file_path):
            try:
                os.remove(temp_file_path)
            except Exception:
                pass
            return {"error": "Final file path outside allowed model roots"}, 400
        if os.path.exists(final_file_path):
            try:
                os.remove(final_file_path)
            except Exception:
                pass
        os.rename(temp_file_path, final_file_path)
        _invalidate_model_library_local_cache()

    return {"status": "ok", "chunk_index": chunk_index}, 200


async def upload_chunk(request):
    try:
        reader = await request.multipart()
        upload_id = None
        filename = None
        folder = None
        chunk_index = None
        total_chunks = None
        chunk_data = None

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == 'upload_id':
                upload_id = (await part.read()).decode('utf-8').strip()
            elif part.name == 'filename':
                filename = (await part.read()).decode('utf-8').strip()
            elif part.name == 'folder':
                folder = (await part.read()).decode('utf-8').strip()
            elif part.name == 'chunk_index':
                chunk_index = int((await part.read()).decode('utf-8').strip())
            elif part.name == 'total_chunks':
                total_chunks = int((await part.read()).decode('utf-8').strip())
            elif part.name == 'chunk':
                chunk_data = await part.read()

        if not upload_id or not filename or not folder or chunk_index is None or not total_chunks or chunk_data is None:
            return web.json_response({"error": "Missing required chunk upload fields"}, status=400)

        payload, status = await asyncio.to_thread(
            _sync_write_upload_chunk,
            upload_id,
            filename,
            folder,
            chunk_index,
            total_chunks,
            chunk_data,
        )
        return web.json_response(payload, status=status)
    except Exception as e:
        print(f"[ERROR] upload_chunk failed: {e}")
        return web.json_response({"error": str(e)}, status=500)


def _bind_route_target(target, method: str, path: str, handler):
    if target is None:
        raise RuntimeError("Route target is None.")

    # aiohttp Application
    router = getattr(target, "router", None)
    if router is not None and hasattr(router, "add_route"):
        router.add_route(method, path, handler)
        return

    # PromptServer instance (has .routes RouteTableDef)
    routes_obj = getattr(target, "routes", None)
    if routes_obj is None:
        routes_obj = target

    route_adder = getattr(routes_obj, method.lower(), None)
    if callable(route_adder):
        route_adder(path)(handler)
        return

    raise RuntimeError("Unsupported route target type.")


DOWNLOAD_STATE_PATH = os.path.join("user", "default", "hf_download_queue.json")
DOWNLOAD_STATE_VERSION = 1
_ORPHAN_TEMP_SUFFIXES = (".tmp_copy", ".part")
_ORPHAN_MODEL_EXTENSIONS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf")

def _cleanup_orphaned_download_files():
    """Remove temp and 0-byte placeholder files left by interrupted downloads."""
    try:
        try:
            import folder_paths as _fp
        except ImportError:
            _fp = None

        base_types = []
        if _fp and hasattr(_fp, "folder_names_and_paths"):
            for k in _fp.folder_names_and_paths.keys():
                if k not in ("custom_nodes", "user", "input", "output", "temp"):
                    base_types.append(k)
        else:
            base_types = ["checkpoints", "clip", "diffusion_models", "vae", "loras", "controlnet",
                          "upscale_models", "text_encoders", "style_models", "embeddings"]

        dirs_to_scan = set()
        for bt in base_types:
            if _fp and hasattr(_fp, "get_folder_paths"):
                try:
                    for p in _fp.get_folder_paths(bt):
                        if os.path.isdir(p):
                            dirs_to_scan.add(p)
                except Exception:
                    pass

        # Always check default models root too
        dirs_to_scan.add(_get_models_root())

        cleaned = 0
        for scan_dir in dirs_to_scan:
            try:
                for dirpath, dirnames, filenames in os.walk(scan_dir):
                    # Limit depth: only top-level + one level of subdirectories
                    rel = os.path.relpath(dirpath, scan_dir)
                    if rel != "." and rel.count(os.sep) >= 1:
                        dirnames.clear()
                        continue
                    for fname in filenames:
                        fpath = os.path.join(dirpath, fname)
                        try:
                            lower_name = fname.lower()
                            # Remove orphaned temp files
                            if any(lower_name.endswith(s) for s in _ORPHAN_TEMP_SUFFIXES):
                                os.remove(fpath)
                                print(f"[DEBUG] Startup cleanup: removed orphaned temp file {fpath}")
                                cleaned += 1
                                continue
                            # Remove 0-byte model placeholders
                            if any(lower_name.endswith(ext) for ext in _ORPHAN_MODEL_EXTENSIONS):
                                if os.path.getsize(fpath) == 0:
                                    os.remove(fpath)
                                    print(f"[DEBUG] Startup cleanup: removed 0-byte placeholder {fpath}")
                                    cleaned += 1
                        except Exception as e:
                            print(f"[DEBUG] Startup cleanup: failed to process {fpath}: {e}")
            except Exception as e:
                print(f"[DEBUG] Startup cleanup: failed to scan {scan_dir}: {e}")
        if cleaned:
            print(f"[DEBUG] Startup cleanup: removed {cleaned} orphaned file(s)")
    except Exception as e:
        print(f"[DEBUG] Startup orphan cleanup failed: {e}")


def _persist_download_state():
    """Save active (non-terminal) downloads to disk for crash recovery."""
    try:
        with download_status_lock:
            active_items = []
            for did, info in download_status.items():
                status = str(info.get("status") or "").strip().lower()
                if status in ("queued", "downloading", "paused", "pausing", "copying", "cleaning_cache", "finalizing"):
                    active_items.append({
                        "download_id": did,
                        "retry_payload": info.get("retry_payload"),
                        "folder": info.get("folder"),
                        "download_mode": info.get("download_mode"),
                        "filename": info.get("filename"),
                        "display_name": info.get("display_name"),
                        "destination_key": info.get("destination_key"),
                        "total_bytes": info.get("total_bytes"),
                        "status": status,
                        "started_at": info.get("started_at"),
                    })
        if not active_items:
            try:
                if os.path.exists(DOWNLOAD_STATE_PATH):
                    os.remove(DOWNLOAD_STATE_PATH)
            except Exception:
                pass
            return
        state = {
            "version": DOWNLOAD_STATE_VERSION,
            "saved_at": time.time(),
            "items": active_items,
        }
        os.makedirs(os.path.dirname(DOWNLOAD_STATE_PATH), exist_ok=True)
        tmp_path = DOWNLOAD_STATE_PATH + ".tmp"
        with open(tmp_path, "w") as f:
            json.dump(state, f)
        os.replace(tmp_path, DOWNLOAD_STATE_PATH)
    except Exception as e:
        print(f"[DEBUG] Failed to persist download state: {e}")


def _load_interrupted_downloads():
    """Load previously active downloads as 'interrupted' entries for the UI."""
    if not os.path.exists(DOWNLOAD_STATE_PATH):
        return
    try:
        with open(DOWNLOAD_STATE_PATH, "r") as f:
            state = json.load(f)
        items = state.get("items", [])
        if not items:
            return
        with download_status_lock:
            for item in items:
                old_id = item.get("download_id", "")
                new_id = f"resumed_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
                download_status[new_id] = {
                    "status": "interrupted",
                    "filename": item.get("filename", ""),
                    "display_name": item.get("display_name", ""),
                    "folder": item.get("folder", ""),
                    "download_mode": item.get("download_mode", "file"),
                    "destination_key": item.get("destination_key", ""),
                    "total_bytes": item.get("total_bytes"),
                    "retry_payload": item.get("retry_payload"),
                    "interrupted_at": time.time(),
                    "original_download_id": old_id,
                }
        print(f"[DEBUG] Loaded {len(items)} interrupted download(s) from previous session")
    except Exception as e:
        print(f"[DEBUG] Failed to load interrupted downloads: {e}")
    finally:
        try:
            os.remove(DOWNLOAD_STATE_PATH)
        except Exception:
            pass


def _run_startup_recovery():
    global _startup_recovery_started
    if _startup_recovery_started:
        return
    _startup_recovery_started = True
    _cleanup_orphaned_download_files()
    _load_interrupted_downloads()


def setup(app_or_server):
    if app_or_server is None:
        return
    with _setup_targets_lock:
        target_id = id(app_or_server)
        if target_id in _setup_registered_target_ids:
            return
        _setup_registered_target_ids.add(target_id)

    set_backup_status_notifier(_broadcast_download_status_ws)
    threading.Thread(
        target=_run_startup_recovery,
        name="hf-dl-startup-recovery",
        daemon=True,
    ).start()

    def _external_backup_watcher():
        import tempfile as _tf
        ipc_dir = os.path.join(_tf.gettempdir(), "hf_downloader_backup_tasks")
        own_name = f"{os.getpid()}.json"
        last_sig = None
        while True:
            try:
                if os.path.isdir(ipc_dir):
                    entries = []
                    for fname in sorted(os.listdir(ipc_dir)):
                        if not fname.endswith(".json") or fname == own_name:
                            continue
                        fpath = os.path.join(ipc_dir, fname)
                        try:
                            st = os.stat(fpath)
                            entries.append((fname, st.st_mtime_ns, st.st_size))
                        except OSError:
                            pass
                    sig = tuple(entries)
                    if sig != last_sig:
                        last_sig = sig
                        _broadcast_download_status_ws(force=True)
                elif last_sig:
                    last_sig = None
                    _broadcast_download_status_ws(force=True)
            except Exception:
                pass
            time.sleep(1.0)

    threading.Thread(
        target=_external_backup_watcher,
        name="hf-dl-external-backup-watcher",
        daemon=True,
    ).start()

    def _safe_add_route(method: str, path: str, handler):
        try:
            _bind_route_target(app_or_server, method, path, handler)
        except Exception as e:
            # Allow extension reload / duplicate installs without aborting setup.
            print(f"[ComfyUI_HuggingFace_Downloader] Route register skipped: {method} {path} ({e})")

    # Register Model Explorer routes first so this feature still works even if later
    # route groups collide with other extensions or prior registrations.
    _safe_add_route("GET", "/hf_downloader_model_explorer_v2/categories", model_explorer_list_categories)
    _safe_add_route("GET", "/hf_downloader_model_explorer_v2/filters", model_explorer_get_filters)
    _safe_add_route("GET", "/hf_downloader_model_explorer_v2/groups", model_explorer_list_groups)
    _safe_add_route("GET", "/hf_downloader_model_explorer_v2/hf_search", model_explorer_hf_search)
    _safe_add_route("POST", "/hf_downloader_model_explorer_v2/use", model_explorer_use)
    _safe_add_route("POST", "/hf_downloader_model_explorer_v2/delete", model_explorer_delete)
    _safe_add_route("POST", "/hf_downloader_model_explorer_v2/move", model_explorer_move)
    _safe_add_route("GET", "/hf_model_explorer/categories", model_explorer_list_categories)
    _safe_add_route("GET", "/hf_model_explorer/filters", model_explorer_get_filters)
    _safe_add_route("GET", "/hf_model_explorer/groups", model_explorer_list_groups)
    _safe_add_route("GET", "/hf_model_explorer/hf_search", model_explorer_hf_search)
    _safe_add_route("POST", "/hf_model_explorer/use", model_explorer_use)
    _safe_add_route("POST", "/hf_model_explorer/delete", model_explorer_delete)
    _safe_add_route("POST", "/hf_model_explorer/move", model_explorer_move)
    _safe_add_route("GET", "/api/hf_downloader/model_explorer/categories", model_explorer_list_categories)
    _safe_add_route("GET", "/api/hf_downloader/model_explorer/filters", model_explorer_get_filters)
    _safe_add_route("GET", "/api/hf_downloader/model_explorer/groups", model_explorer_list_groups)
    _safe_add_route("GET", "/api/hf_downloader/model_explorer/hf_search", model_explorer_hf_search)
    _safe_add_route("POST", "/api/hf_downloader/model_explorer/use", model_explorer_use)
    _safe_add_route("POST", "/api/hf_downloader/model_explorer/delete", model_explorer_delete)
    _safe_add_route("POST", "/api/hf_downloader/model_explorer/move", model_explorer_move)
    _safe_add_route("GET", "/api/model_explorer/categories", model_explorer_list_categories)
    _safe_add_route("GET", "/api/model_explorer/filters", model_explorer_get_filters)
    _safe_add_route("GET", "/api/model_explorer/groups", model_explorer_list_groups)
    _safe_add_route("GET", "/api/model_explorer/hf_search", model_explorer_hf_search)
    _safe_add_route("POST", "/api/model_explorer/use", model_explorer_use)
    _safe_add_route("POST", "/api/model_explorer/delete", model_explorer_delete)
    _safe_add_route("POST", "/api/model_explorer/move", model_explorer_move)

    _safe_add_route("GET", "/folder_structure", folder_structure)
    _safe_add_route("GET", "/backup_browser_tree", backup_browser_tree)
    _safe_add_route("POST", "/create_hf_backup_repo", create_hf_backup_repo_endpoint)
    _safe_add_route("POST", "/backup_to_hf", backup_to_hf)
    _safe_add_route("POST", "/backup_selected_to_hf", backup_selected_to_hf_endpoint)
    _safe_add_route("POST", "/restore_from_hf", restore_from_hf)
    _safe_add_route("POST", "/restore_selected_from_hf", restore_selected_from_hf_endpoint)
    _safe_add_route("POST", "/delete_from_hf_backup", delete_from_hf_backup_endpoint)
    _safe_add_route("POST", "/check_missing_models", check_missing_models)
    _safe_add_route("POST", "/cancel_search", cancel_search_endpoint)
    _safe_add_route("POST", "/skip_search_model", skip_search_model_endpoint)
    _safe_add_route("POST", "/relocate_model_file", relocate_model_file)
    _safe_add_route("POST", "/install_models", install_models)

    def _sync_queue_download(models: list) -> tuple[list, list]:
        queued = []
        rejected = []
        for model in models:
            filename = model.get("filename")
            url = model.get("url")
            download_mode = str(model.get("download_mode") or "").strip().lower()
            folder_locked = bool(model.get("folder_locked"))
            locked_folder = str(model.get("locked_folder") or "").strip()
            is_hf_file_download = False

            if download_mode == "folder":
                folder = (
                    locked_folder
                    if folder_locked and locked_folder
                    else str(model.get("folder", "") or "")
                ).replace("\\", "/").strip().strip("/")
                if not url:
                    rejected.append({
                        "filename": filename or "",
                        "error": "Missing URL",
                    })
                    continue
                try:
                    folder_info = _build_parsed_folder_download_info(model)
                except Exception as e:
                    rejected.append({
                        "filename": filename or "",
                        "error": str(e),
                    })
                    continue
                if not filename:
                    filename = folder_info.get("display_name") or ""
            else:
                download_mode = "file"
                folder_raw = locked_folder if folder_locked and locked_folder else model.get("folder", "checkpoints")
                folder = sanitize_rel_folder(folder_raw) or "checkpoints"
                has_hf_repo_path = bool(model.get("hf_repo") and model.get("hf_path"))
                is_hf_file_download = has_hf_repo_path or (url and _is_supported_hf_link(url))
                if not url and not has_hf_repo_path:
                    rejected.append({
                        "filename": filename or "",
                        "error": "Missing URL",
                    })
                    continue
                if url and not (_is_supported_hf_link(url) or _is_direct_http_url(url)):
                    rejected.append({
                        "filename": filename or "",
                        "error": "URL must be a valid http(s) link or Hugging Face file link.",
                    })
                    continue

                resolved_expected_size = model.get("expected_size")
                resolved_expected_sha = model.get("expected_sha")
                if url and is_civitai_url(url):
                    clean_civitai_url = strip_token_from_url(url)
                    parsed_civitai = parse_civitai_url(clean_civitai_url)
                    if parsed_civitai and parsed_civitai.get("kind") != "download":
                        try:
                            civitai_meta = resolve_civitai_target(
                                clean_civitai_url,
                                token=get_civitai_token(),
                                include_versions=False,
                            )
                            url = civitai_meta["download_url"]
                            if not filename:
                                filename = civitai_meta.get("filename") or filename
                            if not model.get("target_filename") and not model.get("filename"):
                                model = dict(model)
                                model["target_filename"] = civitai_meta.get("filename")
                            if resolved_expected_size is None:
                                resolved_expected_size = civitai_meta.get("size_bytes")
                            if not resolved_expected_sha:
                                resolved_expected_sha = civitai_meta.get("sha256")
                            if (not folder_locked) and (not model.get("folder") or model.get("folder") == "checkpoints") and civitai_meta.get("folder"):
                                folder = sanitize_rel_folder(civitai_meta["folder"]) or folder
                        except Exception as e:
                            rejected.append({
                                "filename": filename or "",
                                "error": str(e),
                            })
                            continue
                    else:
                        url = clean_civitai_url

                model_for_name = dict(model)
                if url:
                    model_for_name["url"] = url
                if filename and not model_for_name.get("filename"):
                    model_for_name["filename"] = filename
                (
                    filename,
                    folder,
                    resolved_display_name,
                    resolved_requested_path,
                    requested_filename,
                ) = _resolve_queued_file_identity(
                    model_for_name,
                    folder,
                    url,
                    is_hf_file_download,
                    folder_locked=folder_locked,
                )

            download_id = f"dl_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
            item = dict(model)
            if url:
                item["url"] = url
            if download_mode == "file":
                if resolved_expected_size is not None:
                    item["expected_size"] = resolved_expected_size
                if resolved_expected_sha:
                    item["expected_sha"] = resolved_expected_sha
            else:
                resolved_display_name = _normalize_display_name(model.get("display_name")) or filename
                resolved_requested_path = _normalize_display_name(model.get("requested_path")) or None
                requested_filename = _sanitize_filename_hint(model.get("target_filename")) or None
            item["download_id"] = download_id
            item["filename"] = filename
            item["display_name"] = resolved_display_name
            item["requested_path"] = resolved_requested_path
            item["target_filename"] = requested_filename
            item["folder"] = folder
            item["download_mode"] = download_mode
            destination_key = _download_destination_key(item)
            existing_active = _find_existing_active_download(destination_key)
            if existing_active:
                queued.append({
                    "download_id": existing_active["download_id"],
                    "filename": existing_active.get("filename") or filename,
                    "deduplicated": True,
                })
                continue
            item["destination_key"] = destination_key
            retry_payload = _build_retry_payload(item)

            with download_queue_lock:
                download_queue.append(item)
            _set_download_status(download_id, {
                "status": "queued",
                "filename": filename,
                "target_filename": item.get("target_filename"),
                "display_name": item.get("display_name") or filename,
                "requested_path": item.get("requested_path"),
                "folder": folder,
                "download_mode": download_mode,
                "destination_key": destination_key,
                "retry_payload": retry_payload,
                "queued_at": time.time()
            })
            queued.append({"download_id": download_id, "filename": filename})

        if queued:
            _touch_queue_activity()
        _start_download_worker()
        return queued, rejected

    async def queue_download(request):
        """Queue background downloads with status tracking (off event loop)."""
        try:
            data = await request.json()
            models = data.get("models", [])
            queued, rejected = await asyncio.to_thread(_sync_queue_download, models)
            return web.json_response({"queued": queued, "rejected": rejected})
        except Exception as e:
            return web.json_response({"error": str(e)}, status=500)

    def _sync_check_hf_access(payload: dict) -> dict:
        force_refresh = bool(payload.get("force_refresh"))
        token = get_token()
        raw_urls: list[str] = []
        for u in (payload.get("urls") or []):
            if isinstance(u, str) and u.strip():
                raw_urls.append(u.strip())
        for model in (payload.get("models") or []):
            if isinstance(model, dict):
                u = str(model.get("url") or "").strip()
                if u:
                    raw_urls.append(u)
        explicit_repos: list[str] = []
        for r in (payload.get("repos") or []):
            if isinstance(r, str) and r.strip():
                explicit_repos.append(r.strip().strip("/"))

        url_to_repo: dict[str, str] = {}
        ordered_repos: list[str] = []
        seen_repos: set[str] = set()

        def _add_repo(repo_name: str):
            clean = str(repo_name or "").strip().strip("/")
            if not clean or "/" not in clean:
                return
            key = clean.lower()
            if key not in seen_repos:
                seen_repos.add(key)
                ordered_repos.append(clean)

        for url in raw_urls:
            repo_name = ""
            if _is_supported_hf_link(url):
                try:
                    parsed = parse_link(url)
                    repo_name = str(parsed.get("repo") or "").strip().strip("/")
                except Exception:
                    repo_name = ""
            if repo_name and "/" in repo_name:
                url_to_repo[url] = repo_name
                _add_repo(repo_name)

        for repo_name in explicit_repos:
            _add_repo(repo_name)

        repo_results: dict[str, dict] = {}
        if ordered_repos:
            max_workers = min(6, len(ordered_repos))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                future_map = {
                    pool.submit(check_hf_repo_access, repo_name, token, force_refresh): repo_name
                    for repo_name in ordered_repos
                }
                for future, repo_name in future_map.items():
                    try:
                        repo_results[repo_name] = future.result()
                    except Exception:
                        repo_results[repo_name] = {
                            "repo_id": repo_name,
                            "repo_url": f"https://huggingface.co/{repo_name}",
                            "accessible": True,
                            "gated": False,
                            "needs_token": False,
                            "invalid_token": False,
                            "status": "unknown",
                        }

        results = []
        for url in raw_urls:
            repo_name = url_to_repo.get(url, "")
            if repo_name and repo_name in repo_results:
                info = dict(repo_results[repo_name])
                info["url"] = url
                results.append(info)
            else:
                results.append({
                    "url": url,
                    "repo_id": repo_name,
                    "repo_url": f"https://huggingface.co/{repo_name}" if repo_name else "",
                    "accessible": True,
                    "gated": False,
                    "needs_token": False,
                    "invalid_token": False,
                    "status": "ok" if not repo_name else "unknown",
                })

        return {
            "has_token": bool(token),
            "repos": repo_results,
            "results": results,
        }

    async def hf_check_access(request):
        """Pre-check Hugging Face repository access before starting downloads."""
        try:
            data = await request.json()
        except Exception:
            data = {}
        try:
            payload = data if isinstance(data, dict) else {}
            res = await asyncio.to_thread(_sync_check_hf_access, payload)
            return web.json_response(res)
        except Exception as e:
            return web.json_response({"error": str(e)}, status=500)

    def _extract_hf_repo_for_entry(entry: dict | None) -> str:
        if not isinstance(entry, dict):
            return ""
        hf_repo = str(entry.get("hf_repo") or "").strip()
        if hf_repo:
            return hf_repo
        url = str(entry.get("url") or "").strip()
        if url and _is_supported_hf_link(url):
            try:
                parsed = _build_parsed_download_info(entry)
                return str(parsed.get("repo") or "").strip()
            except Exception:
                return ""
        return ""

    def _cleanup_cancelled_download_artifacts(
        download_id: str,
        item: dict | None = None,
        status_entry: dict | None = None,
        extra_dest_path: str | None = None,
    ) -> None:
        """Remove cached HF repo data and placeholder/unverified files for a cancelled download."""
        payload = item if isinstance(item, dict) else (
            status_entry.get("retry_payload") if isinstance(status_entry, dict) and isinstance(status_entry.get("retry_payload"), dict) else {}
        )

        # Remove unverified downloaded file (e.g. cancelled while pending verification)
        if extra_dest_path:
            try:
                resolved_extra = os.path.realpath(os.path.abspath(extra_dest_path))
                if is_path_within_allowed_roots(resolved_extra) and os.path.isfile(resolved_extra):
                    os.remove(resolved_extra)
                    print(f"[DEBUG] Removed cancelled unverified file: {resolved_extra}")
            except Exception as e:
                print(f"[DEBUG] Failed to remove cancelled unverified file {extra_dest_path}: {e}")

        # Remove 0-byte placeholder file created when queuing
        folder = str((payload.get("folder") if isinstance(payload, dict) else "") or (status_entry.get("folder") if isinstance(status_entry, dict) else "") or "").strip()
        download_mode = str((payload.get("download_mode") if isinstance(payload, dict) else "") or (status_entry.get("download_mode") if isinstance(status_entry, dict) else "") or "file").strip().lower()
        target_name = str(
            (payload.get("requested_path") if isinstance(payload, dict) else "")
            or (payload.get("target_filename") if isinstance(payload, dict) else "")
            or (payload.get("filename") if isinstance(payload, dict) else "")
            or (status_entry.get("requested_path") if isinstance(status_entry, dict) else "")
            or (status_entry.get("filename") if isinstance(status_entry, dict) else "")
            or ""
        ).strip()
        if download_mode == "file" and folder and target_name:
            try:
                target_dir = resolve_target_dir(folder)
                base_target = os.path.basename(target_name)
                placeholder_path = os.path.realpath(os.path.abspath(os.path.join(target_dir, base_target)))
                if is_path_within_allowed_roots(placeholder_path) and os.path.isfile(placeholder_path) and os.path.getsize(placeholder_path) == 0:
                    os.remove(placeholder_path)
                    print(f"[DEBUG] Removed 0-byte placeholder for cancelled download: {placeholder_path}")
                part_path = os.path.realpath(os.path.abspath(os.path.join(target_dir, f".{base_target}.part")))
                if is_path_within_allowed_roots(part_path) and os.path.isfile(part_path):
                    os.remove(part_path)
                    print(f"[DEBUG] Removed cancelled partial download: {part_path}")
            except Exception as e:
                print(f"[DEBUG] Failed to remove placeholder for cancelled download {download_id}: {e}")

        repo_id = _extract_hf_repo_for_entry(payload)
        if not repo_id:
            return

        # Avoid deleting cache if another non-terminal download still uses the same repo
        repo_in_use = False
        with download_status_lock:
            for other_id, other_info in download_status.items():
                if other_id == download_id or not isinstance(other_info, dict):
                    continue
                other_status = str(other_info.get("status") or "").strip().lower()
                if other_status in ("completed", "failed", "cancelled"):
                    continue
                other_repo = _extract_hf_repo_for_entry(other_info.get("retry_payload"))
                if other_repo and other_repo.lower() == repo_id.lower():
                    repo_in_use = True
                    break

        if not repo_in_use:
            def _bg_clear_cache():
                try:
                    from .downloader import clear_cache_for_repo
                    clear_cache_for_repo(repo_id)
                except Exception as e:
                    print(f"[DEBUG] Failed to clear cache for cancelled download {download_id} ({repo_id}): {e}")
            threading.Thread(target=_bg_clear_cache, name=f"hf-cancel-cache-{download_id[:8]}", daemon=True).start()

    def _cancel_single_download(download_id: str) -> str:
        _clear_pause_request(download_id)
        _request_cancel(download_id)

        removed_item = None
        removed_from_queue = False
        removed_from_paused = False
        with download_queue_lock:
            if download_queue:
                kept = []
                for item in download_queue:
                    if item.get("download_id") == download_id:
                        removed_from_queue = True
                        removed_item = dict(item)
                        continue
                    kept.append(item)
                if removed_from_queue:
                    download_queue[:] = kept
            if download_id in paused_downloads:
                popped = paused_downloads.pop(download_id, None)
                if removed_item is None and isinstance(popped, dict):
                    removed_item = dict(popped)
                removed_from_paused = True

        with download_status_lock:
            current = dict(download_status.get(download_id, {}))

        if removed_from_queue or removed_from_paused:
            _set_download_status(download_id, {
                "status": "cancelled",
                "phase": "cancelled",
                "message": "Cancelled",
                "finished_at": time.time()
            })
            _clear_cancel_request(download_id)
            _cleanup_cancelled_download_artifacts(download_id, item=removed_item, status_entry=current)
            return "cancelled"

        removed_verify_entries = []
        with pending_verifications_lock:
            kept_verify = []
            for entry in pending_verifications:
                if entry.get("download_id") == download_id:
                    removed_verify_entries.append(dict(entry))
                else:
                    kept_verify.append(entry)
            removed_from_verify = len(removed_verify_entries) > 0
            if removed_from_verify:
                pending_verifications[:] = kept_verify
        if removed_from_verify:
            _set_download_status(download_id, {
                "status": "cancelled",
                "phase": "cancelled",
                "message": "Cancelled before verification",
                "finished_at": time.time()
            })
            _clear_cancel_request(download_id)
            for v_entry in removed_verify_entries:
                _cleanup_cancelled_download_artifacts(
                    download_id,
                    status_entry=current,
                    extra_dest_path=v_entry.get("dest_path"),
                )
            return "cancelled"

        current_status = current.get("status")
        if current_status in ("cancelled", "failed", "completed"):
            _clear_cancel_request(download_id)
            return str(current_status)

        if current_status == "cancelling":
            return "cancelling"

        if current_status in ("downloading", "pausing", "copying", "cleaning_cache", "finalizing", "verifying", "downloaded"):
            _set_download_status(download_id, {
                "status": "cancelling",
                "phase": "cancelling",
                "updated_at": time.time()
            })
            try:
                from .downloader import abort_hf_transfer
                abort_hf_transfer()
            except Exception:
                pass
            return "cancelling"

        if current_status == "paused":
            _set_download_status(download_id, {
                "status": "cancelled",
                "phase": "cancelled",
                "message": "Cancelled",
                "finished_at": time.time()
            })
            _clear_cancel_request(download_id)
            _cleanup_cancelled_download_artifacts(download_id, status_entry=current)
            return "cancelled"

        # Fallback when status entry is missing or still queued in race window.
        _set_download_status(download_id, {
            "status": "cancelled",
            "phase": "cancelled",
            "message": "Cancelled",
            "finished_at": time.time()
        })
        _clear_cancel_request(download_id)
        _cleanup_cancelled_download_artifacts(download_id, status_entry=current)
        return "cancelled"

    async def cancel_download(request):
        """Cancel one or all downloads (and optionally active backup tasks)."""
        try:
            data = await request.json()
        except Exception:
            data = {}
        cancel_all = bool(data.get("cancel_all", False))
        include_backups = bool(data.get("include_backups", True))

        if cancel_all:
            with download_status_lock:
                candidate_ids = [
                    did for did, info in download_status.items()
                    if str((info or {}).get("status") or "").strip().lower() not in ("completed", "failed", "cancelled")
                ]
            with download_queue_lock:
                for item in download_queue:
                    did = item.get("download_id")
                    if did and did not in candidate_ids:
                        candidate_ids.append(did)
                for did in paused_downloads.keys():
                    if did and did not in candidate_ids:
                        candidate_ids.append(did)

            cancelled = []
            cancelling = []
            for did in candidate_ids:
                res_status = _cancel_single_download(did)
                if res_status == "cancelling":
                    cancelling.append(did)
                else:
                    cancelled.append(did)

            cancelled_backups = cancel_backup_task(cancel_all=True) if include_backups else []
            return web.json_response({
                "status": "cancelled",
                "cancelled": cancelled,
                "cancelling": cancelling,
                "cancelled_backups": cancelled_backups,
            })

        download_id = (data.get("download_id") or "").strip()
        if not download_id:
            return web.json_response({"error": "download_id is required"}, status=400)
        res_status = _cancel_single_download(download_id)
        return web.json_response({"status": res_status, "download_id": download_id})

    async def pause_download(request):
        """Pause a queued/active download or all active/queued downloads."""
        try:
            data = await request.json()
        except Exception:
            data = {}
        pause_all = bool(data.get("pause_all", False))
        download_id = (data.get("download_id") or "").strip()
        if not pause_all and not download_id:
            return web.json_response({"error": "download_id is required"}, status=400)

        target_ids = []
        if pause_all:
            with download_status_lock:
                target_ids = [
                    did for did, info in download_status.items()
                    if str((info or {}).get("status") or "").strip().lower() in (
                        "queued", "downloading", "copying", "cleaning_cache", "finalizing", "verifying"
                    )
                ]
            with download_queue_lock:
                for item in download_queue:
                    did = item.get("download_id")
                    if did and did not in target_ids:
                        target_ids.append(did)
        else:
            target_ids = [download_id]

        paused_ids = []
        pausing_ids = []
        need_abort = False

        for did in target_ids:
            queued_item = None
            with download_queue_lock:
                kept = []
                for item in download_queue:
                    if item.get("download_id") == did and queued_item is None:
                        queued_item = item
                    else:
                        kept.append(item)
                if queued_item is not None:
                    download_queue[:] = kept

            if queued_item is not None:
                _mark_download_paused(did, queued_item)
                paused_ids.append(did)
                continue

            with download_status_lock:
                current = dict(download_status.get(did, {}))
            current_status = str(current.get("status") or "").strip().lower()
            if current_status == "paused":
                paused_ids.append(did)
                continue
            if current_status in ("downloading", "copying", "cleaning_cache", "finalizing", "verifying"):
                _request_pause(did)
                _set_download_status(did, {
                    "status": "pausing",
                    "phase": "pausing",
                    "speed_bps": 0,
                    "eta_seconds": None,
                    "updated_at": time.time(),
                })
                pausing_ids.append(did)
                need_abort = True
            elif current_status == "pausing":
                pausing_ids.append(did)

        if need_abort:
            try:
                from .downloader import abort_hf_transfer
                abort_hf_transfer()
            except Exception:
                pass

        return web.json_response({"paused": paused_ids, "pausing": pausing_ids})

    async def resume_download(request):
        """Resume a paused download or all paused downloads."""
        try:
            data = await request.json()
        except Exception:
            data = {}
        resume_all = bool(data.get("resume_all", False))
        download_id = (data.get("download_id") or "").strip()
        if not resume_all and not download_id:
            return web.json_response({"error": "download_id is required"}, status=400)

        with download_status_lock:
            status_snapshot = {k: dict(v) for k, v in download_status.items()}

        if resume_all:
            target_ids = [
                did for did, info in status_snapshot.items()
                if str((info or {}).get("status") or "").strip().lower() in ("paused", "pausing")
            ]
        else:
            target_ids = [download_id]

        resumed_ids = []
        for did in target_ids:
            info = status_snapshot.get(did) or {}
            st = str(info.get("status") or "").strip().lower()
            if st not in ("paused", "pausing"):
                continue
            _clear_pause_request(did)
            _clear_cancel_request(did)

            item = None
            with download_queue_lock:
                item = paused_downloads.pop(did, None)
                if item is None:
                    payload = info.get("retry_payload")
                    if isinstance(payload, dict):
                        item = dict(payload)
                        item["download_id"] = did
                        item["filename"] = item.get("filename") or info.get("filename") or "download"
                        item["display_name"] = item.get("display_name") or info.get("display_name") or item["filename"]
                        item["folder"] = item.get("folder") or info.get("folder") or "checkpoints"
                        item["download_mode"] = item.get("download_mode") or info.get("download_mode") or "file"
                        item["destination_key"] = info.get("destination_key") or _download_destination_key(item)
                if item is not None:
                    already_queued = any(q.get("download_id") == did for q in download_queue)
                    if not already_queued:
                        download_queue.append(item)

            if item is not None:
                _set_download_status(did, {
                    "status": "queued",
                    "phase": "queued",
                    "message": "Resumed",
                    "speed_bps": 0,
                    "eta_seconds": None,
                    "updated_at": time.time(),
                })
                resumed_ids.append(did)

        if resumed_ids:
            _touch_queue_activity()
            _start_download_worker()

        return web.json_response({"resumed": resumed_ids})

    async def cancel_backup_task_endpoint(request):
        """Cancel one or all active/queued backup upload or restore tasks."""
        try:
            data = await request.json()
        except Exception:
            data = {}
        cancel_all = bool(data.get("cancel_all", False))
        task_id = str(data.get("task_id") or "").strip()
        if not cancel_all and not task_id:
            return web.json_response({"error": "task_id or cancel_all is required"}, status=400)
        cancelled = cancel_backup_task(task_id=task_id, cancel_all=cancel_all)
        return web.json_response({"cancelled": cancelled})

    async def download_status_endpoint(request):
        """Get current status of downloads and background backup tasks."""
        ids_param = request.query.get("ids", "")
        ids = [x for x in ids_param.split(",") if x]
        with download_status_lock:
            if ids:
                filtered = {i: download_status.get(i) for i in ids if i in download_status}
            else:
                filtered = dict(download_status)
        backup_tasks = get_backup_tasks_snapshot()
        return web.json_response({"downloads": filtered, "backup_tasks": backup_tasks})

    async def search_status_endpoint(request):
        request_id = request.query.get("request_id", "")
        with search_status_lock:
            status = search_status.get(request_id, {}) if request_id else {}
        return web.json_response({"status": status})

    async def model_library_endpoint(request):
        """
        Return local model-library items (catalog + installed models).
        Query params:
        - visible_only: true|false (default: true); applies to catalog entries
        - include_catalog: true|false (default: true)
        - include_local_only: true|false (default: true)
        - hf_only: ignored (backend is always HuggingFace-only)
        - installed_only: true|false (default: false)
        - missing_only: true|false (default: false)
        - q: substring search over filename/url/type/directory/provider/source
        - type: exact match against manager_type or type
        - directory: exact directory match
        - provider: exact provider host match
        - sort: name|installed|size|updated (default: name)
        - offset: pagination offset (default 0)
        - limit: page size (default 200, max 2000)
        """
        backend_enabled = _is_model_library_backend_enabled()
        if not backend_enabled:
            return web.json_response(
                {
                    "backend_enabled": False,
                    "error": "Model library backend is disabled.",
                },
                status=403,
            )

        visible_only = _coerce_bool(request.query.get("visible_only"), default=True)
        include_catalog = _coerce_bool(request.query.get("include_catalog"), default=True)
        include_local_only = _coerce_bool(request.query.get("include_local_only"), default=True)
        # Current backend scope is HuggingFace-only by design.
        hf_only = True
        installed_only = _coerce_bool(request.query.get("installed_only"), default=False)
        missing_only = _coerce_bool(request.query.get("missing_only"), default=False)
        query = (request.query.get("q", "") or "").strip().lower()
        type_filter = (request.query.get("type", "") or "").strip().lower()
        directory_filter = (request.query.get("directory", "") or "").strip().lower()
        provider_filter = (request.query.get("provider", "") or "").strip().lower()
        sort = (request.query.get("sort", "name") or "name").strip().lower()
        offset = _safe_int(request.query.get("offset"), default=0, minimum=0, maximum=5_000_000)
        limit = _safe_int(request.query.get("limit"), default=200, minimum=1, maximum=2000)

        entries = _build_model_library_items(
            include_catalog=include_catalog,
            include_local_only=include_local_only,
            hf_only=hf_only,
            visible_only=visible_only,
        )
        filtered = []
        for entry in entries:
            installed = bool(entry.get("installed"))
            if installed_only and not installed:
                continue
            if missing_only and installed:
                continue

            manager_type = str(entry.get("manager_type", "") or "").strip().lower()
            model_type = str(entry.get("type", "") or "").strip().lower()
            if type_filter and type_filter not in (manager_type, model_type):
                continue

            directory = _normalize_rel_path(str(entry.get("directory", "") or "")).lower()
            if directory_filter and directory_filter != directory:
                continue

            provider = str(entry.get("provider", "") or "").strip().lower()
            if provider_filter and provider_filter != provider:
                continue

            if query:
                haystack = " ".join(
                    [
                        str(entry.get("filename", "") or ""),
                        str(entry.get("url", "") or ""),
                        str(entry.get("type", "") or ""),
                        str(entry.get("manager_type", "") or ""),
                        str(entry.get("directory", "") or ""),
                        str(entry.get("source", "") or ""),
                        provider,
                    ]
                ).lower()
                if query not in haystack:
                    continue

            filtered.append(entry)

        if sort == "installed":
            filtered.sort(
                key=lambda item: (
                    0 if item.get("installed") else 1,
                    str(item.get("filename", "")).lower(),
                )
            )
        elif sort == "size":
            filtered.sort(
                key=lambda item: (
                    -(item.get("installed_bytes_total") or 0),
                    str(item.get("filename", "")).lower(),
                )
            )
        elif sort == "updated":
            def _updated_key(item: dict):
                files = item.get("local_files") or []
                timestamps = [x.get("modified_at") for x in files if isinstance(x, dict)]
                numeric = [t for t in timestamps if isinstance(t, (int, float))]
                latest = max(numeric) if numeric else 0
                return (-latest, str(item.get("filename", "")).lower())
            filtered.sort(key=_updated_key)
        else:
            filtered.sort(key=lambda item: str(item.get("filename", "")).lower())

        directory_counts = {}
        type_counts = {}
        provider_counts = {}
        stats = {
            "total": len(filtered),
            "installed": 0,
            "missing": 0,
            "catalog": 0,
            "local_only": 0,
            "downloadable": 0,
        }
        for entry in filtered:
            if entry.get("installed"):
                stats["installed"] += 1
            else:
                stats["missing"] += 1
            if entry.get("source_kind") == "local":
                stats["local_only"] += 1
            else:
                stats["catalog"] += 1
            if entry.get("downloadable"):
                stats["downloadable"] += 1
            directory = _normalize_rel_path(str(entry.get("directory", "") or ""))
            if directory:
                directory_counts[directory] = directory_counts.get(directory, 0) + 1
            manager_type = str(entry.get("manager_type", "") or "").strip()
            model_type = str(entry.get("type", "") or "").strip()
            type_name = manager_type or model_type
            if type_name:
                type_counts[type_name] = type_counts.get(type_name, 0) + 1
            provider = str(entry.get("provider", "") or "").strip()
            if provider:
                provider_counts[provider] = provider_counts.get(provider, 0) + 1

        total = len(filtered)
        items = filtered[offset : offset + limit]
        return web.json_response(
            {
                "backend_enabled": True,
                "hf_only": hf_only,
                "visible_only": visible_only,
                "include_catalog": include_catalog,
                "include_local_only": include_local_only,
                "installed_only": installed_only,
                "missing_only": missing_only,
                "sort": sort,
                "total": total,
                "offset": offset,
                "limit": limit,
                "stats": stats,
                "facets": {
                    "directories": directory_counts,
                    "types": type_counts,
                    "providers": provider_counts,
                },
                "items": items,
            }
        )

    def _asset_api_error(status: int, code: str, message: str):
        return web.json_response({"code": code, "message": message}, status=status)

    async def hf_model_library_assets_list(request):
        if not _is_model_library_backend_enabled():
            return web.json_response(
                {
                    "error": "Model library backend is disabled.",
                },
                status=403,
            )

        include_tags = [x.lower() for x in _split_csv_query(request.query.get("include_tags"))]
        exclude_tags = [x.lower() for x in _split_csv_query(request.query.get("exclude_tags"))]
        name_contains = str(request.query.get("name_contains", "") or "").strip().lower()
        # Native model library UI expects both marketplace and imported model assets.
        # Ownership filtering is handled in the frontend via is_immutable.
        limit = _safe_int(request.query.get("limit"), default=500, minimum=1, maximum=2000)
        offset = _safe_int(request.query.get("offset"), default=0, minimum=0, maximum=5_000_000)

        assets, _ = _build_model_library_asset_index()
        filtered = []
        for asset in assets:
            tags = [str(x or "").strip() for x in (asset.get("tags") or [])]
            tags_lower = {x.lower() for x in tags if x}
            if include_tags and any(tag not in tags_lower for tag in include_tags):
                continue
            if exclude_tags and any(tag in tags_lower for tag in exclude_tags):
                continue
            if name_contains and name_contains not in str(asset.get("name", "") or "").lower():
                display_name = str((asset.get("user_metadata") or {}).get("name", "") or "").lower()
                if name_contains not in display_name:
                    continue
            filtered.append(asset)

        total = len(filtered)
        page = filtered[offset : offset + limit]
        return web.json_response(
            {
                "assets": page,
                "total": total,
                "has_more": (offset + limit) < total,
            }
        )

    async def hf_model_library_asset_detail(request):
        if not _is_model_library_backend_enabled():
            return web.json_response({"error": "Model library backend disabled."}, status=403)
        asset_id = str(request.match_info.get("asset_id", "") or "").strip()
        _, id_map = _build_model_library_asset_index()
        row = id_map.get(asset_id)
        if not row:
            return web.json_response({"error": "Asset not found."}, status=404)
        return web.json_response(row.get("asset", {}))

    async def hf_model_library_asset_update(request):
        if not _is_model_library_backend_enabled():
            return web.json_response({"error": "Model library backend disabled."}, status=403)
        asset_id = str(request.match_info.get("asset_id", "") or "").strip()
        _, id_map = _build_model_library_asset_index()
        row = id_map.get(asset_id)
        if not row:
            return web.json_response({"error": "Asset not found."}, status=404)

        try:
            data = await request.json()
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}

        current_asset = row.get("asset") if isinstance(row, dict) else {}
        if not isinstance(current_asset, dict):
            current_asset = {}

        category = ""
        tags_now = _normalize_asset_tags(current_asset.get("tags"))
        if len(tags_now) >= 2:
            category = str(tags_now[1] or "").strip()

        override = {}
        with model_library_asset_overrides_lock:
            existing = model_library_asset_overrides.get(asset_id)
            if isinstance(existing, dict):
                override = dict(existing)

            incoming_name = data.get("name")
            if isinstance(incoming_name, str) and incoming_name.strip():
                override["name"] = incoming_name.strip()

            incoming_tags = _normalize_asset_tags(data.get("tags"))
            if incoming_tags:
                normalized = list(incoming_tags)
                lower_tags = {x.lower() for x in normalized}
                if "models" not in lower_tags:
                    normalized.insert(0, "models")
                    lower_tags.add("models")
                if category and category.lower() not in lower_tags:
                    normalized.append(category)
                override["tags"] = normalized

            incoming_user_metadata = data.get("user_metadata")
            if isinstance(incoming_user_metadata, dict):
                previous_meta = override.get("user_metadata")
                merged_meta = dict(previous_meta) if isinstance(previous_meta, dict) else {}
                merged_meta.update(incoming_user_metadata)
                override["user_metadata"] = merged_meta

            now_iso = datetime.now(tz=timezone.utc).isoformat()
            override["updated_at"] = now_iso
            model_library_asset_overrides[asset_id] = override

        _invalidate_model_library_assets_cache()
        _, id_map = _build_model_library_asset_index()
        updated = id_map.get(asset_id, {}).get("asset", {})
        return web.json_response(updated)

    async def hf_model_library_asset_add_tags(request):
        if not _is_model_library_backend_enabled():
            return web.json_response({"error": "Model library backend disabled."}, status=403)
        asset_id = str(request.match_info.get("asset_id", "") or "").strip()
        _, id_map = _build_model_library_asset_index()
        row = id_map.get(asset_id)
        if not row:
            return web.json_response({"error": "Asset not found."}, status=404)
        try:
            data = await request.json()
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}

        current_asset = row.get("asset") if isinstance(row, dict) else {}
        current_tags = _normalize_asset_tags((current_asset or {}).get("tags"))
        requested = _normalize_asset_tags(data.get("tags"))

        lower_existing = {x.lower() for x in current_tags}
        added = []
        already_present = []
        for tag in requested:
            if tag.lower() in lower_existing:
                already_present.append(tag)
                continue
            current_tags.append(tag)
            lower_existing.add(tag.lower())
            added.append(tag)

        with model_library_asset_overrides_lock:
            existing = model_library_asset_overrides.get(asset_id)
            override = dict(existing) if isinstance(existing, dict) else {}
            override["tags"] = current_tags
            override["updated_at"] = datetime.now(tz=timezone.utc).isoformat()
            model_library_asset_overrides[asset_id] = override

        _invalidate_model_library_assets_cache()
        return web.json_response(
            {
                "total_tags": current_tags,
                "added": added,
                "already_present": already_present,
            }
        )

    async def hf_model_library_asset_remove_tags(request):
        if not _is_model_library_backend_enabled():
            return web.json_response({"error": "Model library backend disabled."}, status=403)
        asset_id = str(request.match_info.get("asset_id", "") or "").strip()
        _, id_map = _build_model_library_asset_index()
        row = id_map.get(asset_id)
        if not row:
            return web.json_response({"error": "Asset not found."}, status=404)
        try:
            data = await request.json()
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}

        current_asset = row.get("asset") if isinstance(row, dict) else {}
        current_tags = _normalize_asset_tags((current_asset or {}).get("tags"))
        requested = _normalize_asset_tags(data.get("tags"))

        protected = {"models"}
        if len(current_tags) >= 2:
            protected.add(current_tags[1].lower())

        removed = []
        not_present = []
        for tag in requested:
            tag_lower = tag.lower()
            if tag_lower in protected:
                not_present.append(tag)
                continue
            index = next((i for i, item in enumerate(current_tags) if item.lower() == tag_lower), -1)
            if index == -1:
                not_present.append(tag)
                continue
            removed.append(current_tags.pop(index))

        with model_library_asset_overrides_lock:
            existing = model_library_asset_overrides.get(asset_id)
            override = dict(existing) if isinstance(existing, dict) else {}
            override["tags"] = current_tags
            override["updated_at"] = datetime.now(tz=timezone.utc).isoformat()
            model_library_asset_overrides[asset_id] = override

        _invalidate_model_library_assets_cache()
        return web.json_response(
            {
                "total_tags": current_tags,
                "removed": removed,
                "not_present": not_present,
            }
        )

    async def hf_model_library_remote_metadata(request):
        if not _is_model_library_backend_enabled():
            return _asset_api_error(403, "SERVICE_UNAVAILABLE", "Model library backend disabled.")

        source_url = str(request.query.get("url", "") or "").strip()
        if not source_url:
            return _asset_api_error(400, "INVALID_URL", "Missing URL.")
        if not _is_supported_hf_link(source_url):
            return _asset_api_error(400, "UNSUPPORTED_SOURCE", "Only Hugging Face URLs are supported.")

        try:
            parsed = parse_link(source_url)
        except Exception:
            return _asset_api_error(400, "INVALID_URL_FORMAT", "Invalid Hugging Face URL.")

        if not parsed.get("repo") or not parsed.get("file"):
            return _asset_api_error(
                400,
                "INVALID_URL_FORMAT",
                "URL must target a specific Hugging Face file (resolve/blob/file).",
            )

        remote_filename = parsed["file"]
        if parsed.get("subfolder"):
            remote_filename = f"{parsed['subfolder'].strip('/')}/{parsed['file']}"
        size, _, _ = await asyncio.to_thread(
            get_remote_file_metadata,
            parsed["repo"],
            remote_filename,
            revision=parsed.get("revision"),
            token=get_token() or None,
        )

        filename = os.path.basename(remote_filename)
        return web.json_response(
            {
                "content_length": int(size) if isinstance(size, int) else 0,
                "final_url": source_url,
                "content_type": _guess_mime_type(filename),
                "filename": filename,
                "name": filename,
                "tags": ["models"],
                "validation": {
                    "is_valid": True,
                    "errors": [],
                    "warnings": [],
                },
            }
        )

    async def hf_model_library_download(request):
        if not _is_model_library_backend_enabled():
            return _asset_api_error(403, "SERVICE_UNAVAILABLE", "Model library backend disabled.")

        try:
            data = await request.json()
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}

        source_url = str(data.get("source_url", "") or data.get("url", "") or "").strip()
        if not source_url:
            return _asset_api_error(400, "INVALID_URL", "Missing source URL.")
        if not _is_supported_hf_link(source_url):
            return _asset_api_error(400, "UNSUPPORTED_SOURCE", "Only Hugging Face URLs are supported.")

        tags = _normalize_asset_tags(data.get("tags"))
        user_metadata = data.get("user_metadata") if isinstance(data.get("user_metadata"), dict) else {}

        requested_category = ""
        if len(tags) >= 2 and tags[0].lower() == "models":
            requested_category = tags[1]
        if not requested_category and isinstance(user_metadata.get("model_type"), str):
            requested_category = user_metadata.get("model_type", "")
        if not requested_category and isinstance(user_metadata.get("directory"), str):
            requested_category = user_metadata.get("directory", "")

        normalized_requested_category = _normalize_rel_path(requested_category).split("/", 1)[0]
        category = (
            _canonical_model_library_category(requested_category)
            or normalized_requested_category
            or "checkpoints"
        )
        model_payload = {
            "url": source_url,
            "folder": category,
        }

        try:
            parsed = _build_parsed_download_info(model_payload)
            _, path = await asyncio.to_thread(run_download, parsed, category, sync=True, overwrite=False)
        except Exception as e:
            message = str(e) or "Download failed."
            if "Invalid credentials" in message or "401" in message:
                return _asset_api_error(422, "UNAUTHORIZED_SOURCE", message)
            if "404" in message:
                return _asset_api_error(422, "RESOURCE_NOT_FOUND", message)
            if "403" in message:
                return _asset_api_error(422, "ACCESS_FORBIDDEN", message)
            return _asset_api_error(500, "INTERNAL_ERROR", message)

        _invalidate_model_library_assets_cache()
        asset = _find_model_library_asset_for_downloaded_file(path)
        if not asset:
            filename = os.path.basename(path or "")
            now_iso = datetime.now(tz=timezone.utc).isoformat()
            rel_path = filename
            try:
                rel_path = _normalize_rel_path(os.path.relpath(path, _get_models_root()))
            except Exception:
                rel_path = filename
            rel_for_widget = _strip_category_prefix(rel_path, category).strip("/") or filename
            seed = f"download|{category}|{filename}|{rel_for_widget}"
            asset = {
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, seed)),
                "name": filename,
                "asset_hash": None,
                "mime_type": _guess_mime_type(filename),
                "tags": ["models", category],
                "preview_url": MODEL_LIBRARY_PREVIEW_URL,
                "is_immutable": False,
                "user_metadata": {
                    "filename": rel_for_widget,
                    "source_url": source_url,
                },
                "metadata": {
                    "filename": rel_for_widget,
                    "model_category": category,
                    "repo_url": source_url,
                    "source_kind": "download",
                },
                "created_at": now_iso,
                "updated_at": now_iso,
                "last_access_time": now_iso,
            }
            try:
                if path and os.path.exists(path):
                    asset["size"] = int(os.path.getsize(path))
            except Exception:
                pass

        return web.json_response(asset, status=200)
    
    async def restart(request):
        """Restart ComfyUI server"""
        import sys
        import os
        
        # Schedule the restart after sending response
        def restart_server():
            python = sys.executable
            os.execl(python, python, *sys.argv)
            
        app.loop.call_later(1, restart_server)
        return web.json_response({"status": "ok"})

    async def dismiss_interrupted(request):
        """Dismiss interrupted download entries."""
        try:
            data = await request.json()
        except Exception:
            data = {}
        download_id = str(data.get("download_id", "")).strip()
        dismiss_all = bool(data.get("dismiss_all", False))
        dismissed = []
        with download_status_lock:
            if dismiss_all:
                to_remove = [did for did, info in download_status.items() if info.get("status") == "interrupted"]
            elif download_id:
                to_remove = [download_id] if download_status.get(download_id, {}).get("status") == "interrupted" else []
            else:
                to_remove = []
            for did in to_remove:
                download_status.pop(did, None)
                dismissed.append(did)
        # Clean up the state file if no interrupted items remain
        _schedule_persist_download_state()
        _broadcast_download_status_ws(force=True)
        return web.json_response({"dismissed": dismissed})

    async def resume_interrupted(request):
        """Re-queue interrupted downloads."""
        try:
            data = await request.json()
        except Exception:
            data = {}
        download_id = str(data.get("download_id", "")).strip()
        resume_all = bool(data.get("resume_all", False))
        to_resume = []
        with download_status_lock:
            if resume_all:
                candidates = [(did, dict(info)) for did, info in download_status.items() if info.get("status") == "interrupted"]
            elif download_id:
                info = download_status.get(download_id)
                candidates = [(download_id, dict(info))] if info and info.get("status") == "interrupted" else []
            else:
                candidates = []
            for did, info in candidates:
                payload = info.get("retry_payload")
                if payload and isinstance(payload, dict):
                    to_resume.append((did, payload))
                    download_status.pop(did, None)
        queued_ids = []
        for old_id, payload in to_resume:
            new_id = f"dl_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
            item = dict(payload)
            item["download_id"] = new_id
            item["filename"] = item.get("filename") or item.get("display_name") or "download"
            item["display_name"] = item.get("display_name") or item.get("filename") or "download"
            item["folder"] = item.get("folder") or "checkpoints"
            item["download_mode"] = item.get("download_mode") or "file"
            destination_key = _download_destination_key(item)
            item["destination_key"] = destination_key
            retry_payload = _build_retry_payload(item)
            with download_queue_lock:
                download_queue.append(item)
            _set_download_status(new_id, {
                "status": "queued",
                "filename": item["filename"],
                "display_name": item["display_name"],
                "folder": item["folder"],
                "download_mode": item["download_mode"],
                "destination_key": destination_key,
                "retry_payload": retry_payload,
                "queued_at": time.time(),
            })
            queued_ids.append({"download_id": new_id, "original_id": old_id})
        if queued_ids:
            _start_download_worker()
        return web.json_response({"queued": queued_ids})

    async def model_explorer_download_proxy(request):
        # Reuse the existing queue-based downloader contract.
        return await queue_download(request)
        
    def _sync_resolve_model_url(payload: dict) -> tuple[dict, int]:
        raw_url = str(payload.get("url") or "").strip()
        version_id = str(payload.get("version_id") or "").strip() or None
        if not raw_url:
            return {"ok": False, "error": "Missing URL."}, 400
        if not _is_direct_http_url(raw_url):
            return {"ok": False, "error": "Please enter a valid http(s) URL."}, 400
        if not is_civitai_url(raw_url):
            return {
                "ok": True,
                "provider": urlparse(raw_url).netloc.lower(),
                "has_civitai_key": has_civitai_token(),
            }, 200
        try:
            target = resolve_civitai_target(
                raw_url,
                token=get_civitai_token(),
                preferred_version_id=version_id,
                include_versions=True,
            )
            return {
                "ok": True,
                "has_civitai_key": has_civitai_token(),
                **target,
            }, 200
        except CivitaiError as ce:
            return {
                "ok": False,
                "error": str(ce),
                "error_code": ce.error_code,
                "has_civitai_key": has_civitai_token(),
            }, ce.status_code
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Failed to resolve Civitai URL: {exc}",
                "has_civitai_key": has_civitai_token(),
            }, 500

    async def resolve_model_url_endpoint(request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        payload, status = await asyncio.to_thread(_sync_resolve_model_url, data if isinstance(data, dict) else {})
        return web.json_response(payload, status=status)

    _safe_add_route("POST", "/restart", restart)
    _safe_add_route("POST", "/api/resolve_model_url", resolve_model_url_endpoint)
    _safe_add_route("POST", "/api/hf_downloader/resolve_model_url", resolve_model_url_endpoint)
    _safe_add_route("POST", "/queue_download", queue_download)
    _safe_add_route("POST", "/hf_check_access", hf_check_access)
    _safe_add_route("POST", "/api/model_explorer/download", model_explorer_download_proxy)
    _safe_add_route("POST", "/api/hf_downloader/model_explorer/download", model_explorer_download_proxy)
    _safe_add_route("POST", "/cancel_download", cancel_download)
    _safe_add_route("POST", "/pause_download", pause_download)
    _safe_add_route("POST", "/resume_download", resume_download)
    _safe_add_route("POST", "/cancel_backup_task", cancel_backup_task_endpoint)
    _safe_add_route("POST", "/dismiss_interrupted", dismiss_interrupted)
    _safe_add_route("POST", "/resume_interrupted", resume_interrupted)
    _safe_add_route("GET", "/download_status", download_status_endpoint)
    _safe_add_route("GET", "/search_status", search_status_endpoint)
    _safe_add_route("GET", "/model_library", model_library_endpoint)
    _safe_add_route("GET", MODEL_LIBRARY_ASSET_ROUTE_BASE, hf_model_library_assets_list)
    _safe_add_route("GET", f"{MODEL_LIBRARY_ASSET_ROUTE_BASE}/remote-metadata", hf_model_library_remote_metadata)
    _safe_add_route("POST", f"{MODEL_LIBRARY_ASSET_ROUTE_BASE}/download", hf_model_library_download)
    _safe_add_route("GET", f"{MODEL_LIBRARY_ASSET_ROUTE_BASE}/{{asset_id}}", hf_model_library_asset_detail)
    _safe_add_route("PUT", f"{MODEL_LIBRARY_ASSET_ROUTE_BASE}/{{asset_id}}", hf_model_library_asset_update)
    _safe_add_route("POST", f"{MODEL_LIBRARY_ASSET_ROUTE_BASE}/{{asset_id}}/tags", hf_model_library_asset_add_tags)
    _safe_add_route("DELETE", f"{MODEL_LIBRARY_ASSET_ROUTE_BASE}/{{asset_id}}/tags", hf_model_library_asset_remove_tags)

    # --- Model Explorer Extra Routes (non-duplicate endpoints) ---
    _safe_add_route("GET", "/hf_downloader_model_explorer_v2/disk_space", get_disk_space)
    _safe_add_route("POST", "/hf_downloader_model_explorer_v2/upload_chunk", upload_chunk)
    _safe_add_route("POST", "/hf_downloader_model_explorer_v2/download", model_explorer_download_proxy)
    _safe_add_route("POST", "/hf_model_explorer/download", model_explorer_download_proxy)


def _model_explorer_normalize_text(value: str) -> str:
    return str(value or "").lower().replace("_", " ").replace("-", " ").replace(".", " ").strip()


def _model_explorer_compact_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _model_explorer_search_matches(query: str, fields: list[str]) -> bool:
    query_normalized = _model_explorer_normalize_text(query)
    if not query_normalized:
        return True

    searchable = " ".join(
        _model_explorer_normalize_text(value) for value in fields if str(value or "").strip()
    ).strip()
    if not searchable:
        return False

    # Fast path: contiguous match.
    if query_normalized in searchable:
        return True

    # Fuzzy token match: all query tokens must appear, not necessarily adjacent.
    tokens = [token for token in query_normalized.split() if token]
    if tokens and all(token in searchable for token in tokens):
        return True

    # Compact match to bridge separator differences (e.g. "qwenedit" vs "qwen-image-edit").
    query_compact = _model_explorer_compact_text(query_normalized)
    searchable_compact = _model_explorer_compact_text(searchable)
    if query_compact and query_compact in searchable_compact:
        return True

    return False


def _model_explorer_precision(filename: str) -> str:
    lowered = os.path.basename(str(filename or "")).lower().replace("-", "_")
    if lowered.endswith(".gguf"):
        return "gguf"
    if "convrot" in lowered:
        if "int4" in lowered or "int_4" in lowered or "fp4" in lowered:
            return "int4 convrot"
        return "int8 convrot"
    if "nvfp4" in lowered:
        return "nvfp4"
    if "mxfp8" in lowered:
        return "mxfp8"
    if "fp8" in lowered:
        if "mixed" in lowered:
            return "fp8 mixed"
        if "scaled" in lowered:
            return "fp8 scaled"
        return "fp8"
    match = _model_explorer_filename_precision_pattern.search(lowered)
    if match:
        precision = str(match.group(1)).lower()
        if precision.startswith("iq") or precision.startswith("q"):
            return "gguf"
        return precision
    return "unknown"


def _model_explorer_normalize_group_stem(filename: str) -> str:
    stem = os.path.splitext(str(filename or ""))[0].lower().replace("-", "_")
    stem = _model_explorer_fp8_compact_pattern.sub("_", stem)
    stem = _model_explorer_precision_pattern.sub("_", stem)
    stem = re.sub(r"(?:^|_)(?:mixed|scaled|convrot|int8mixed|int4mixed|int8_convrot|int4_convrot|nvfp4|mxfp8)(?:_|$)", "_", stem)
    stem = re.sub(r"(?<=[a-z])_(?=\d)", "", stem)
    stem = re.sub(r"(?<=\d)_(?=[a-z])", "", stem)
    stem = re.sub(r"_+", "_", stem).strip("_")
    return stem or os.path.splitext(str(filename or ""))[0].lower()


def _model_explorer_group_stem(entry: dict) -> str:
    filename = str(entry.get("filename") or "").strip()
    return _model_explorer_normalize_group_stem(filename)


def _model_explorer_variant_format_rank(filename: str) -> int:
    ext = os.path.splitext(os.path.basename(str(filename or "")))[1].lower()
    if ext == ".safetensors":
        return 0
    if ext == ".gguf":
        return 2
    return 1


def _model_explorer_variant_precision_rank(precision: str) -> int:
    normalized = str(precision or "").strip().lower()
    if normalized == "fp8 mixed":
        return 0
    if normalized == "fp8 scaled":
        return 1
    if normalized == "fp8":
        return 2
    if normalized.startswith("fp8") or normalized == "mxfp8":
        return 3
    if normalized in {"bf16", "fp16", "fp32"}:
        return 10
    if normalized in {"int8", "int8 convrot", "int4", "int4 convrot", "fp4", "nvfp4"}:
        return 12
    if normalized == "gguf":
        return 50
    if normalized == "unknown":
        return 60
    return 40


def _model_explorer_apply_sibling_base_inference(rows: dict[str, dict]) -> None:
    known_bases: dict[tuple[str, str], set[str]] = {}
    for entry in rows.values():
        if not isinstance(entry, dict):
            continue
        category = str(entry.get("explorer_category") or "").strip()
        if category not in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES:
            continue
        stem = _model_explorer_group_stem(entry)
        if not stem:
            continue
        base_value = _canonical_model_explorer_base(str(entry.get("explorer_base") or "").strip())
        if not base_value or base_value == "unknown":
            continue
        known_bases.setdefault((category, stem), set()).add(base_value)

    for entry in rows.values():
        if not isinstance(entry, dict):
            continue
        category = str(entry.get("explorer_category") or "").strip()
        if category not in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES:
            continue
        current_base = _canonical_model_explorer_base(str(entry.get("explorer_base") or "").strip())
        if current_base and current_base != "unknown":
            continue
        stem = _model_explorer_group_stem(entry)
        if not stem:
            continue
        family_bases = known_bases.get((category, stem)) or set()
        if len(family_bases) != 1:
            continue
        inferred_base = next(iter(family_bases))
        entry["explorer_base"] = inferred_base
        existing_base = _canonical_model_explorer_base(str(entry.get("base") or "").strip())
        if not existing_base or existing_base == "unknown":
            entry["base"] = inferred_base


def _model_explorer_resolve_installed_info(entry: dict, local_name_map: dict[str, list[dict]]) -> dict:
    filename = str(entry.get("filename") or "").strip()
    category = str(entry.get("explorer_category") or "").strip()
    if not filename:
        return {"installed": False}

    filename_norm = _normalize_rel_path(filename)
    basename = os.path.basename(filename_norm).strip() or filename_norm
    entry_dir = _normalize_rel_path(str(entry.get("directory") or "").strip())
    expected_rel = ""
    if entry_dir and basename:
        expected_rel = _normalize_rel_path(f"{entry_dir}/{basename}")

    candidates = list(local_name_map.get(filename_norm.lower()) or [])
    if not candidates and basename:
        candidates = list(local_name_map.get(basename.lower()) or [])
    if not candidates:
        return {"installed": False}

    preferred = []
    fallback = []
    for candidate in candidates:
        directory = _normalize_rel_path(candidate.get("directory", ""))
        root = directory.split("/", 1)[0] if directory else ""
        if category and root != category:
            continue
        rel_path = _normalize_rel_path(candidate.get("rel_path", ""))
        candidate_payload = {
            "installed": True,
            "absolute_path": candidate.get("absolute_path"),
            "rel_path": rel_path,
            "widget_path": _strip_category_prefix(rel_path, category).strip("/") or basename or filename,
            "directory": directory,
            "size_bytes": candidate.get("size_bytes"),
        }
        if expected_rel and rel_path.lower() == expected_rel.lower():
            preferred.append(candidate_payload)
            continue
        fallback.append(candidate_payload)
    if preferred:
        return preferred[0]
    if fallback:
        return fallback[0]
    return {"installed": False}


def _model_explorer_collect_rows() -> list[dict]:
    rows = _load_model_explorer_catalog()
    civitai_enabled = has_civitai_token()
    collected: list[dict] = []
    for v in rows.values():
        if not isinstance(v, dict):
            continue
        provider = _extract_provider(v)
        url = str(v.get("url") or "")
        is_civitai_row = provider in CIVITAI_HOSTS or is_civitai_url(url)
        if is_civitai_row and not civitai_enabled:
            continue
        collected.append(dict(v))
    return collected


def _model_explorer_category_from_local_record(record: dict) -> str:
    directory = _normalize_rel_path(record.get("directory", ""))
    root = directory.split("/", 1)[0] if directory else ""
    if root:
        mapped = _canonical_model_library_category(root)
        return mapped or root
    rel_path = _normalize_rel_path(record.get("rel_path", ""))
    rel_root = rel_path.split("/", 1)[0] if rel_path else ""
    if rel_root:
        mapped = _canonical_model_library_category(rel_root)
        return mapped or rel_root
    return ""


def _model_explorer_filename_from_local_record(record: dict, category: str) -> str:
    rel_path = _normalize_rel_path(record.get("rel_path", ""))
    filename = str(record.get("filename") or "").strip()
    if rel_path and category:
        widget_path = _strip_category_prefix(rel_path, category).strip("/")
        if widget_path:
            return widget_path
    return filename


def _model_explorer_matches_category_filter(category: str, category_filter: str) -> bool:
    if not category_filter:
        return True
    if category_filter == MODEL_EXPLORER_OTHER_CATEGORY_KEY:
        return bool(category) and category not in MODEL_EXPLORER_ALLOWED_CATEGORIES
    return category == category_filter


def _model_explorer_collect_local_only_rows(
    catalog_rows: list[dict],
    local_entries: list[dict],
    local_name_map: dict[str, list[dict]],
    category_filter: str = "",
) -> list[dict]:
    matched_rel_paths = set()
    for row in catalog_rows:
        if not isinstance(row, dict):
            continue
        installed = _model_explorer_resolve_installed_info(row, local_name_map)
        if installed.get("installed"):
            rel_path = _normalize_rel_path(installed.get("rel_path", ""))
            if rel_path:
                matched_rel_paths.add(rel_path.lower())

    out: list[dict] = []
    seen = set()
    for record in local_entries:
        if not isinstance(record, dict):
            continue
        rel_path = _normalize_rel_path(record.get("rel_path", ""))
        if not rel_path or rel_path.lower() in matched_rel_paths:
            continue
        category = _model_explorer_category_from_local_record(record)
        if not category:
            continue
        if not _model_explorer_matches_category_filter(category, category_filter):
            continue
        filename = _model_explorer_filename_from_local_record(record, category)
        if not filename:
            continue
        key = (category, filename.lower(), rel_path.lower())
        if key in seen:
            continue
        seen.add(key)
        base_value = "unknown" if category in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES else None
        out.append({
            "filename": filename,
            "source": "local_scan",
            "provider": "local",
            "type": _infer_local_type(record.get("directory", "")),
            "directory": _normalize_rel_path(record.get("directory", "")),
            "explorer_category": category,
            "explorer_category_verified": True,
            "explorer_base": base_value,
            "explorer_base_verified": False,
            "explorer_base_applicable": category in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES,
            "explorer_enabled": True,
            "local_only": True,
        })
    return out


def _model_explorer_find_row(filename: str, category: str = "") -> dict | None:
    rows = _load_model_explorer_catalog()
    row = rows.get(filename)
    if isinstance(row, dict):
        if category and str(row.get("explorer_category") or "") != category:
            return None
        return dict(row)
    return None


def _sync_model_explorer_list_categories() -> dict:
    rows = _model_explorer_collect_rows()
    counts = Counter()
    for row in rows:
        category = str(row.get("explorer_category") or "").strip()
        if category:
            counts[category] += 1
    local_entries, _ = _scan_local_models_for_explorer("")
    for record in local_entries:
        category = _model_explorer_category_from_local_record(record)
        if category:
            counts[category] += 1
    categories = [
        {"id": category, "count": int(count)}
        for category, count in sorted(counts.items(), key=lambda item: item[0])
    ]
    return {"categories": categories}


async def model_explorer_list_categories(request):
    try:
        payload = await asyncio.to_thread(_sync_model_explorer_list_categories)
        return web.json_response(payload)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


def _sync_model_explorer_get_filters(category_filter: str, installed_only: bool) -> dict:
    rows = _model_explorer_collect_rows()
    precisions = set()
    bases = set()
    scan_category = "" if category_filter == MODEL_EXPLORER_OTHER_CATEGORY_KEY else category_filter
    local_entries, local_name_map = _scan_local_models_for_explorer(scan_category)
    local_only_rows = _model_explorer_collect_local_only_rows(rows, local_entries, local_name_map, category_filter)
    rows_for_filters = rows + local_only_rows

    for row in rows_for_filters:
        category = str(row.get("explorer_category") or "").strip()
        if not _model_explorer_matches_category_filter(category, category_filter):
            continue
        if installed_only:
            installed_info = _model_explorer_resolve_installed_info(row, local_name_map)
            if not installed_info.get("installed"):
                continue
        precisions.add(_model_explorer_precision(str(row.get("filename") or "")))
        if category in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES:
            base_value = _canonical_model_explorer_base(str(row.get("explorer_base") or "").strip()) or "unknown"
            bases.add(base_value)

    known_precisions = sorted([x for x in precisions if x and x != "unknown"])
    precision_values = known_precisions[:]
    if known_precisions and "unknown" in precisions:
        precision_values.append("unknown")

    return {
        "precisions": precision_values,
        "bases": sorted(bases) if category_filter in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES else [],
    }


async def model_explorer_get_filters(request):
    try:
        category_filter = str(request.query.get("category") or "").strip()
        installed_only = _coerce_bool(request.query.get("installed_only"), default=False)
        payload = await asyncio.to_thread(_sync_model_explorer_get_filters, category_filter, installed_only)
        return web.json_response(payload)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


def _sync_model_explorer_list_groups(
    category_filter: str,
    base_filter: str,
    precision_filter: str,
    installed_only: bool,
    search_query: str,
    offset: int,
    limit: int,
    installed_first: bool,
) -> dict:
    rows = _model_explorer_collect_rows()
    scan_category = "" if category_filter == MODEL_EXPLORER_OTHER_CATEGORY_KEY else category_filter
    local_entries, local_name_map = _scan_local_models_for_explorer(scan_category)
    local_only_rows = _model_explorer_collect_local_only_rows(rows, local_entries, local_name_map, category_filter)
    all_rows = rows + local_only_rows

    grouped: dict[str, dict] = {}
    for row in all_rows:
        filename = str(row.get("filename") or "").strip()
        if not filename:
            continue

        category = str(row.get("explorer_category") or "").strip()
        if not _model_explorer_matches_category_filter(category, category_filter):
            continue

        base_value = _canonical_model_explorer_base(str(row.get("explorer_base") or "").strip()) or (
            "unknown" if category in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES else ""
        )
        if base_filter and category in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES and base_value != base_filter:
            continue

        precision = _model_explorer_precision(filename)
        if precision_filter and precision_filter != "any" and precision != precision_filter:
            continue

        if search_query and not _model_explorer_search_matches(
            search_query,
            [
                filename,
                base_value,
                category,
                str(row.get("provider") or ""),
                str(row.get("repo_id") or ""),
                str(row.get("directory") or ""),
            ],
        ):
            continue

        installed_info = _model_explorer_resolve_installed_info(row, local_name_map)
        if installed_only and not installed_info.get("installed"):
            continue
        stem = _model_explorer_group_stem(row)
        group_key = f"{stem}|{category}|{base_value}"
        group_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"model-explorer|{group_key}"))

        if group_key not in grouped:
            grouped[group_key] = {
                "group_id": group_id,
                "group_name": stem,
                "category": category,
                "base": base_value if category in MODEL_EXPLORER_BASE_APPLICABLE_CATEGORIES else None,
                "installed": False,
                "variants": [],
            }

        variant = {
            "filename": filename,
            "url": row.get("url"),
            "precision": precision,
            "source": row.get("source"),
            "provider": row.get("provider"),
            "preview_url": row.get("preview_url"),
            "content_length": row.get("content_length"),
            "size_bytes": installed_info.get("size_bytes") if installed_info.get("installed") else row.get("content_length"),
            "repo_id": row.get("repo_id"),
            "directory": row.get("directory"),
            "local_only": bool(row.get("local_only")),
            "installed": bool(installed_info.get("installed")),
            "model_path": installed_info.get("widget_path"),
        }
        grouped[group_key]["variants"].append(variant)
        if variant["installed"]:
            grouped[group_key]["installed"] = True

    groups = list(grouped.values())
    for group in groups:
        group["variants"].sort(
            key=lambda item: (
                0 if item.get("installed") else 1,
                _model_explorer_variant_format_rank(str(item.get("filename") or "")),
                _model_explorer_variant_precision_rank(str(item.get("precision") or "")),
                str(item.get("filename") or "").lower(),
            )
        )
        first_name = str(group["variants"][0].get("filename") or "").strip() if group["variants"] else ""
        if first_name:
            group["group_name"] = first_name

    groups.sort(
        key=lambda group: (
            0 if (installed_first and group.get("installed")) else 1,
            str(group.get("group_name") or "").lower(),
        )
    )

    total = len(groups)
    page = groups[offset : offset + limit]
    has_more = offset + len(page) < total

    return {
        "groups": page,
        "offset": offset,
        "limit": limit,
        "total_groups": total,
        "has_more": has_more,
    }


async def model_explorer_list_groups(request):
    try:
        category_filter = str(request.query.get("category") or "").strip()
        base_filter = str(request.query.get("base") or "").strip()
        precision_filter = str(request.query.get("precision") or "").strip().lower()
        installed_only = _coerce_bool(request.query.get("installed_only"), default=False)
        search_query = _model_explorer_normalize_text(str(request.query.get("search") or ""))
        offset = _safe_int(request.query.get("offset"), default=0, minimum=0, maximum=5_000_000)
        limit = _safe_int(request.query.get("limit"), default=150, minimum=1, maximum=2000)
        installed_first = _coerce_bool(request.query.get("installed_first"), default=True)

        payload = await asyncio.to_thread(
            _sync_model_explorer_list_groups,
            category_filter,
            base_filter,
            precision_filter,
            installed_only,
            search_query,
            offset,
            limit,
            installed_first,
        )
        return web.json_response(payload)
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"error": str(e)}, status=500)


def _sync_model_explorer_use(filename: str, category: str) -> tuple[dict, int]:
    row = _model_explorer_find_row(filename, category=category)
    _, local_name_map = _scan_local_models_for_explorer(category)
    if not row:
        row = {
            "filename": filename,
            "explorer_category": category,
            "directory": category,
            "local_only": True,
        }
    installed_info = _model_explorer_resolve_installed_info(row, local_name_map)
    if not installed_info.get("installed"):
        return {"error": "Model is not installed locally."}, 400
    model_filename = str(row.get("filename") or filename or "").strip()
    type_value = str(row.get("type") or "").strip().lower()
    manager_type_value = str(row.get("manager_type") or "").strip().lower()
    is_gguf = (
        model_filename.lower().endswith(".gguf")
        or type_value in {"gguf", "gguf_model"}
        or manager_type_value == "gguf"
    )

    return {
        "status": "ok",
        "filename": filename,
        "category": row.get("explorer_category"),
        "model_path": installed_info.get("widget_path"),
        "node_hint": {
            "category": row.get("explorer_category"),
            "is_gguf": bool(is_gguf),
            "type": row.get("type"),
            "manager_type": row.get("manager_type"),
        },
    }, 200


async def model_explorer_use(request):
    try:
        data = await request.json()
    except Exception:
        data = {}

    filename = str(data.get("filename") or "").strip()
    category = str(data.get("category") or "").strip()
    if not filename:
        return web.json_response({"error": "Missing filename."}, status=400)

    payload, status = await asyncio.to_thread(_sync_model_explorer_use, filename, category)
    return web.json_response(payload, status=status)


def _resolve_model_explorer_local_file(
    filename: str,
    category: str,
    requested_model_path: str,
) -> tuple[dict | None, tuple[dict, int] | None]:
    _, local_name_map = _scan_local_models_for_explorer(category)
    filename_norm = _normalize_rel_path(filename)
    basename = os.path.basename(filename_norm).strip() or filename_norm
    row = _model_explorer_find_row(filename, category=category)
    row_directory = _normalize_rel_path(str((row or {}).get("directory") or "").strip())
    expected_rel = ""
    if row_directory and basename:
        expected_rel = _normalize_rel_path(f"{row_directory}/{basename}")

    candidates = list(local_name_map.get(filename_norm.lower()) or [])
    if not candidates and basename:
        candidates = list(local_name_map.get(basename.lower()) or [])
    if not candidates:
        return None, ({"error": "Model file not found locally."}, 404)

    chosen = None
    preferred = []
    fallback = []
    for candidate in candidates:
        directory = _normalize_rel_path(candidate.get("directory", ""))
        root = directory.split("/", 1)[0] if directory else ""
        if category and root != category:
            continue
        rel_path = _normalize_rel_path(candidate.get("rel_path", ""))
        widget_path = _strip_category_prefix(rel_path, category or root).strip("/") or basename or filename
        if requested_model_path and requested_model_path != _normalize_rel_path(widget_path):
            continue
        payload = (candidate, rel_path, widget_path)
        if expected_rel and rel_path.lower() == expected_rel.lower():
            preferred.append(payload)
            continue
        fallback.append(payload)

    if preferred:
        chosen = preferred[0]
    elif fallback:
        chosen = fallback[0]

    if chosen is None:
        return None, ({"error": "No matching installed model path found."}, 404)

    candidate, rel_path, widget_path = chosen
    absolute_path = os.path.abspath(str(candidate.get("absolute_path") or ""))
    if not absolute_path or not os.path.isfile(absolute_path):
        return None, ({"error": "Resolved model path is not a file."}, 404)
    try:
        import folder_paths
    except ImportError:
        folder_paths = None

    allowed = False
    search_paths = []
    if folder_paths and hasattr(folder_paths, "folder_names_and_paths"):
        for base_type in folder_paths.folder_names_and_paths.keys():
            if base_type not in ["custom_nodes", "user", "input", "output", "temp"]:
                try:
                    paths = folder_paths.get_folder_paths(base_type) or []
                    search_paths.extend(paths)
                except Exception:
                    pass

    search_paths.append(_get_models_root())

    for root_path in search_paths:
        if _is_within_directory(root_path, absolute_path):
            allowed = True
            break

    if not allowed:
        return None, ({"error": "Refusing to modify path outside registered model paths."}, 400)

    return {
        "absolute_path": absolute_path,
        "rel_path": rel_path,
        "widget_path": widget_path,
    }, None


def _sync_model_explorer_delete(filename: str, category: str, requested_model_path: str) -> tuple[dict, int]:
    resolved, err = _resolve_model_explorer_local_file(filename, category, requested_model_path)
    if err is not None:
        return err

    absolute_path = resolved["absolute_path"]
    rel_path = resolved["rel_path"]
    widget_path = resolved["widget_path"]

    try:
        os.remove(absolute_path)
    except Exception as e:
        return {"error": f"Delete failed: {e}"}, 500

    _invalidate_model_library_local_cache()
    return {
        "status": "deleted",
        "filename": filename,
        "rel_path": rel_path,
        "model_path": widget_path,
    }, 200


def _sync_model_explorer_move(
    filename: str,
    category: str,
    requested_model_path: str,
    target_folder: str,
) -> tuple[dict, int]:
    safe_target = sanitize_rel_folder(target_folder)
    if not safe_target:
        return {"error": "Invalid target folder."}, 400

    resolved, err = _resolve_model_explorer_local_file(filename, category, requested_model_path)
    if err is not None:
        return err

    source_path = resolved["absolute_path"]
    source_basename = os.path.basename(source_path)
    if not source_basename:
        return {"error": "Could not determine source filename."}, 400

    norm_target = _normalize_rel_path(safe_target)
    top_folder, _, sub_folder = norm_target.partition("/")
    search_roots = _resolve_model_search_paths(top_folder)
    if not search_roots:
        return {"error": "Could not resolve target folder path."}, 500

    models_root = os.path.abspath(_get_models_root())
    preferred_root = None
    for root in search_roots:
        if _is_within_directory(models_root, source_path) and _is_within_directory(models_root, root):
            preferred_root = root
            break
    if preferred_root is None:
        preferred_root = search_roots[0]

    dest_dir = os.path.abspath(os.path.join(preferred_root, sub_folder)) if sub_folder else os.path.abspath(preferred_root)
    if not _is_within_directory(preferred_root, dest_dir) or not is_path_within_allowed_roots(dest_dir):
        return {"error": "Refusing to move outside registered model paths."}, 400

    dest_path = os.path.abspath(os.path.join(dest_dir, source_basename))
    if not _is_within_directory(dest_dir, dest_path):
        return {"error": "Invalid destination path."}, 400

    if dest_path == source_path:
        return {
            "status": "already_in_place",
            "filename": filename,
            "from": source_path,
            "to": dest_path,
            "target_folder": norm_target,
        }, 200

    if os.path.exists(dest_path):
        return {
            "error": f"Destination already exists: {dest_path}",
            "status": "destination_exists",
        }, 409

    try:
        os.makedirs(dest_dir, exist_ok=True)
        shutil.move(source_path, dest_path)
    except Exception as e:
        return {"error": f"Move failed: {e}"}, 500

    _invalidate_model_library_local_cache()
    if folder_paths is not None and hasattr(folder_paths, "clear_cache"):
        try:
            folder_paths.clear_cache()
        except Exception:
            pass

    return {
        "status": "moved",
        "filename": filename,
        "from": source_path,
        "to": dest_path,
        "target_folder": norm_target,
    }, 200


async def model_explorer_delete(request):
    try:
        data = await request.json()
    except Exception:
        data = {}

    filename = str(data.get("filename") or "").strip()
    category = str(data.get("category") or "").strip()
    requested_model_path = _normalize_rel_path(str(data.get("model_path") or "").strip())
    if not filename:
        return web.json_response({"error": "Missing filename."}, status=400)

    payload, status = await asyncio.to_thread(_sync_model_explorer_delete, filename, category, requested_model_path)
    return web.json_response(payload, status=status)


async def model_explorer_move(request):
    try:
        data = await request.json()
    except Exception:
        data = {}

    filename = str(data.get("filename") or "").strip()
    category = str(data.get("category") or "").strip()
    requested_model_path = _normalize_rel_path(str(data.get("model_path") or "").strip())
    target_folder = str(data.get("target_folder") or "").strip()
    if not filename:
        return web.json_response({"error": "Missing filename."}, status=400)
    if not target_folder:
        return web.json_response({"error": "Missing target_folder."}, status=400)

    payload, status = await asyncio.to_thread(
        _sync_model_explorer_move,
        filename,
        category,
        requested_model_path,
        target_folder,
    )
    return web.json_response(payload, status=status)


async def model_explorer_hf_search(request):
    query = str(request.query.get("q") or "").strip()
    category = str(request.query.get("category") or "").strip() or None
    try:
        limit = int(request.query.get("limit") or 15)
    except (TypeError, ValueError):
        limit = 15
    limit = max(1, min(limit, 30))

    if len(query) < 2:
        return web.json_response({"ok": False, "error": "Query must be at least 2 characters.", "results": []}, status=400)

    def _run_unified_search() -> tuple[list[dict], bool]:
        civitai_token = get_civitai_token()
        civitai_enabled = bool(civitai_token)

        def _search_hf():
            return model_discovery.search_huggingface_variants(
                query,
                category=category,
                limit=limit,
            ) or []

        def _search_civitai():
            if not civitai_token:
                return []
            try:
                return search_civitai_variants(
                    query,
                    category=category,
                    limit=limit,
                    token=civitai_token,
                ) or []
            except Exception as civ_err:
                print(f"[DEBUG] Civitai online search failed for '{query}': {civ_err}")
                return []

        if not civitai_enabled:
            return _search_hf(), False

        with ThreadPoolExecutor(max_workers=2) as pool:
            hf_fut = pool.submit(_search_hf)
            civ_fut = pool.submit(_search_civitai)
            hf_results = hf_fut.result()
            civ_results = civ_fut.result()

        q_lower = query.lower()
        merged: list[dict] = []
        seen_keys: set[tuple[str, str]] = set()
        for item in hf_results + civ_results:
            if not isinstance(item, dict):
                continue
            fn = str(item.get("filename") or "").strip()
            url = str(item.get("url") or "").strip()
            key = (fn.lower(), url.lower())
            if not fn or not url or key in seen_keys:
                continue
            seen_keys.add(key)
            merged.append(item)

        merged.sort(
            key=lambda r: (
                1 if str(r.get("filename") or "").lower() == q_lower else 0,
                1 if r.get("is_priority_author") else 0,
                1 if q_lower in str(r.get("filename") or "").lower() else 0,
                int(r.get("likes") or 0),
                int(r.get("downloads") or 0),
            ),
            reverse=True,
        )
        return merged[:limit], True

    try:
        results, civitai_enabled = await asyncio.to_thread(_run_unified_search)
        return web.json_response({
            "ok": True,
            "query": query,
            "civitai_enabled": civitai_enabled,
            "results": results or [],
        })
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e), "results": []}, status=500)
