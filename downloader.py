import os
import sys
import shutil
import tempfile
import time
import json
import zipfile
import hashlib
import re
import socket
import yaml
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional, Tuple, Callable

from .file_manager import resolve_target_dir, is_path_within_allowed_roots, sanitize_rel_folder


from huggingface_hub import (
    HfApi,
    hf_hub_download,
    snapshot_download,
    scan_cache_dir,
    list_repo_files
)

token_override = os.getenv("HF_TOKEN")
_sha_max_env = os.getenv("HF_DOWNLOADER_SHA_MAX_BYTES", "0")
try:
    _sha_max_val = int(_sha_max_env)
except Exception:
    _sha_max_val = 0
SHA_VERIFY_MAX_BYTES = _sha_max_val if _sha_max_val > 0 else None

def _env_flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}

VERIFY_EXISTING_DOWNLOADS = _env_flag("HF_DOWNLOADER_VERIFY_EXISTING", default=False)

_XET_PROGRESS_LOCK = threading.Lock()
_XET_ACTIVE_REPORTERS: dict[int, dict] = {}
_XET_HOOK_INSTALLED = False


def _install_xet_progress_hook() -> None:
    global _XET_HOOK_INSTALLED
    if _XET_HOOK_INSTALLED:
        return
    try:
        import huggingface_hub.utils._xet_progress_reporting as _xet_pr
        cls = getattr(_xet_pr, "XetDownloadProgressReporter", None)
        if cls is None or getattr(cls, "_hfd_hooked", False):
            _XET_HOOK_INSTALLED = True
            return

        orig_update = cls.update_progress
        orig_close = cls.close

        def _hooked_update(self, group_report, _item_reports=None):
            try:
                now = time.time()
                entry = {
                    "reconstructed_bytes": int(getattr(group_report, "total_bytes_completed", 0) or 0),
                    "transfer_bytes": int(getattr(group_report, "total_transfer_bytes_completed", 0) or 0),
                    "reconstructed_rate": float(getattr(group_report, "total_bytes_completion_rate", 0.0) or 0.0),
                    "transfer_rate": float(getattr(group_report, "total_transfer_bytes_completion_rate", 0.0) or 0.0),
                    "total_bytes": int(getattr(group_report, "total_bytes", 0) or getattr(self, "total", 0) or 0),
                    "updated_at": now,
                }
                with _XET_PROGRESS_LOCK:
                    _XET_ACTIVE_REPORTERS[id(self)] = entry
            except Exception:
                pass
            return orig_update(self, group_report, _item_reports)

        def _hooked_close(self):
            try:
                with _XET_PROGRESS_LOCK:
                    _XET_ACTIVE_REPORTERS.pop(id(self), None)
            except Exception:
                pass
            return orig_close(self)

        cls.update_progress = _hooked_update
        cls.close = _hooked_close
        cls._hfd_hooked = True
        _XET_HOOK_INSTALLED = True
    except Exception:
        pass


def get_xet_live_progress(expected_size: Optional[int] = None) -> Optional[dict]:
    """Return the latest in-memory Xet download progress dictionary, if active."""
    _install_xet_progress_hook()
    now = time.time()
    with _XET_PROGRESS_LOCK:
        if not _XET_ACTIVE_REPORTERS:
            return None
        stale_ids = [k for k, v in _XET_ACTIVE_REPORTERS.items() if now - v.get("updated_at", 0) > 120]
        for k in stale_ids:
            _XET_ACTIVE_REPORTERS.pop(k, None)
        if not _XET_ACTIVE_REPORTERS:
            return None
        if expected_size:
            matching = [v for v in _XET_ACTIVE_REPORTERS.values() if v.get("total_bytes") == expected_size]
            if matching:
                return dict(max(matching, key=lambda v: v.get("updated_at", 0)))
        return dict(max(_XET_ACTIVE_REPORTERS.values(), key=lambda v: v.get("updated_at", 0)))


def _configure_xet_concurrency() -> None:
    """
    Configure HF_XET_FIXED_DOWNLOAD_CONCURRENCY to 8 streams by default.
    - 8 streams fit within xet-core's default max_idle_connections (16), preventing DNS storms.
    - Prevents xet-core's adaptive controller from ramping to 64 streams (which causes
      head-of-line blocking on 61MB xorbs and subsequent collapse to 1 stream).
    """
    if "HF_XET_FIXED_DOWNLOAD_CONCURRENCY" not in os.environ:
        os.environ["HF_XET_FIXED_DOWNLOAD_CONCURRENCY"] = "8"
    _install_xet_progress_hook()


_configure_xet_concurrency()

def folder_size(directory: str) -> int:
    total = 0
    for dirpath, _, filenames in os.walk(directory):
        for f in filenames:
            try:
                fp = os.path.join(dirpath, f)
                if os.path.isfile(fp):
                    total += os.path.getsize(fp)
            except Exception:
                pass
    return total


def traverse_subfolders(root_folder: str, segments: list[str]) -> str:
    current = root_folder
    for seg in segments:
        current = os.path.join(current, seg)
    return current


def clear_cache_for_path(downloaded_path: str):
    print(f"[DEBUG] Attempting to clean cache for {downloaded_path}")
    try:
        cache_info = scan_cache_dir()
        for repo in cache_info.repos:
            for revision in repo.revisions:
                # Match snapshot folder or file path
                if str(revision.snapshot_path) == downloaded_path or any(
                    str(f.file_path) == downloaded_path for f in revision.files
                ):
                    delete_strategy = cache_info.delete_revisions(revision.commit_hash)
                    print(f"[DEBUG] Deleting cached revision: {revision.commit_hash}")
                    delete_strategy.execute()
                    print("[DEBUG] Cache cleaned.")
                    return
    except Exception as e:
        print(f"[DEBUG] Cache cleaning failed: {e}")


def _remove_file_with_retry(path: str, attempts: int = 8, delay: float = 0.25) -> bool:
    """Remove a single file, retrying briefly on Windows file-lock errors (WinError 32)."""
    for idx in range(max(1, attempts)):
        try:
            os.remove(path)
            return True
        except FileNotFoundError:
            return True
        except PermissionError as e:
            if idx + 1 >= attempts:
                print(f"[DEBUG] Failed to remove {path}: {e}")
                return False
            time.sleep(delay)
        except Exception as e:
            print(f"[DEBUG] Failed to remove {path}: {e}")
            return False
    return False


def _remove_tree_with_retry(path: str, attempts: int = 8, delay: float = 0.25) -> bool:
    """Remove a directory tree, retrying briefly on Windows file-lock errors (WinError 32)."""
    if not os.path.exists(path):
        return True
    last_err = None
    for idx in range(max(1, attempts)):
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except PermissionError as e:
            last_err = e
            if idx + 1 < attempts:
                time.sleep(delay)
        except Exception as e:
            last_err = e
            break
    if os.path.exists(path):
        shutil.rmtree(path, ignore_errors=True)
        if os.path.exists(path) and last_err is not None:
            print(f"[DEBUG] Failed to fully remove directory {path}: {last_err}")
            return False
    return True


_ACTIVE_DIRECT_RESPONSES_LOCK = threading.Lock()
_ACTIVE_DIRECT_RESPONSES: set = set()


def abort_direct_transfers():
    """Close any active direct HTTP(S) / Civitai response streams so reads unblock immediately."""
    with _ACTIVE_DIRECT_RESPONSES_LOCK:
        active = list(_ACTIVE_DIRECT_RESPONSES)
        _ACTIVE_DIRECT_RESPONSES.clear()
    for resp in active:
        try:
            resp.close()
        except Exception:
            pass


def abort_hf_transfer():
    """Abort any in-flight huggingface_hub HTTP, Xet, and direct HTTP network transfers."""
    abort_direct_transfers()
    try:
        from huggingface_hub.utils._xet import abort_xet_session
        abort_xet_session()
    except Exception:
        pass
    try:
        from huggingface_hub.utils._http import close_session
        close_session()
        return
    except ImportError:
        pass
    except Exception:
        pass
    # Fallback for older huggingface_hub (requests.Session) without close_session();
    # never close an httpx.Client directly via get_session() as it stays cached as closed.
    try:
        from huggingface_hub.utils._http import get_session
        sess = get_session()
        if sess and hasattr(sess, "close") and not hasattr(sess, "is_closed"):
            sess.close()
    except Exception:
        pass


def cleanup_repo_locks(repo_id: str):
    """Remove any stale .lock files for a given repository."""
    normalized_repo = str(repo_id or "").strip()
    if not normalized_repo:
        return
    try:
        repo_folder = f"models--{normalized_repo.replace('/', '--')}"
        locks_repo_dir = os.path.join(_get_hf_cache_dir(), ".locks", repo_folder)
        if os.path.isdir(locks_repo_dir):
            for name in os.listdir(locks_repo_dir):
                if name.endswith(".lock"):
                    _remove_file_with_retry(os.path.join(locks_repo_dir, name))
            _remove_tree_with_retry(locks_repo_dir)
            print(f"[DEBUG] Cleaned locks for {normalized_repo}")
    except Exception as e:
        print(f"[DEBUG] Failed to clean locks for {normalized_repo}: {e}")


def clear_cache_for_repo(repo_id: str):
    """Remove cached snapshots/blobs for a specific HF model repo."""
    normalized_repo = str(repo_id or "").strip()
    if not normalized_repo:
        return
    print(f"[DEBUG] Attempting to clean cache for repo {normalized_repo}")

    # Ensure any active connections and locks for this repo are terminated
    abort_hf_transfer()
    cleanup_repo_locks(normalized_repo)

    try:
        repo_folder = f"models--{normalized_repo.replace('/', '--')}"
        repo_cache_dir = os.path.join(_get_hf_cache_dir(), repo_folder)
        blobs_dir = os.path.join(repo_cache_dir, "blobs")
        if os.path.isdir(blobs_dir):
            for name in os.listdir(blobs_dir):
                if name.endswith(".incomplete"):
                    _remove_file_with_retry(os.path.join(blobs_dir, name))
        if os.path.isdir(repo_cache_dir):
            _remove_tree_with_retry(repo_cache_dir)
        print(f"[DEBUG] Repo cache cleaned for {normalized_repo}")
    except Exception as e:
        print(f"[DEBUG] Repo cache directory cleanup failed: {e}")


def _move_file_into_place(src: str, dst: str, cancel_check: Optional[Callable[[], bool]] = None) -> bool:
    """
    Move src to dst (dst may already exist and is replaced). A rename when both are on the
    same filesystem, so no data is copied and no extra space is used. Otherwise (another
    drive, or the rename is refused, e.g. a file locked on Windows) falls back to a
    cancellable chunked copy followed by deleting src. Returns True if it was a rename.
    """
    try:
        os.replace(src, dst)
        return True
    except OSError as e:
        print(f"[DEBUG] Rename into place not possible ({e}); copying instead.")

    with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
        while True:
            if cancel_check and cancel_check():
                raise InterruptedError("Download cancelled")
            chunk = fsrc.read(8 * 1024 * 1024)
            if not chunk:
                break
            fdst.write(chunk)
    _safe_remove(src)
    return False


def _remove_cache_entry(cache_path: str):
    """
    Clean up after a file has been moved out of the HF cache: remove its snapshot entry
    (a symlink to the moved blob, or nothing on Windows where the file itself was moved),
    then any snapshot folders left empty. The repo's cache folder is removed only once no
    snapshot files remain, so other cached files of the same repo are left alone.
    """
    try:
        cache_root = os.path.realpath(_get_hf_cache_dir())
        # Resolve the folders but not the file itself (it is a symlink into blobs/).
        path = os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(cache_path))), os.path.basename(cache_path))
        try:
            rel_parts = os.path.relpath(path, cache_root).split(os.sep)
        except ValueError:
            return  # Different drive than the cache (Windows); not a cache path.
        # Expected layout: <cache_root>/<repo folder>/snapshots/<revision>/<path in repo>
        if len(rel_parts) < 4 or rel_parts[0] == ".." or rel_parts[1] != "snapshots":
            return  # Not a cache path (e.g. the direct-download fallback); nothing to clean.
        repo_cache_dir = os.path.join(cache_root, rel_parts[0])
        snapshots_dir = os.path.join(repo_cache_dir, "snapshots")

        if os.path.islink(path) or os.path.isfile(path):
            os.remove(path)

        current = os.path.dirname(path)
        while os.path.normpath(current) != os.path.normpath(snapshots_dir) and os.path.isdir(current) and not os.listdir(current):
            os.rmdir(current)
            current = os.path.dirname(current)

        has_files = any(files for _, _, files in os.walk(snapshots_dir)) if os.path.isdir(snapshots_dir) else False
        if not has_files:
            shutil.rmtree(repo_cache_dir, ignore_errors=True)
        print("[DEBUG] Cache entry cleaned:", cache_path)
    except Exception as e:
        print(f"[DEBUG] Cache entry cleanup failed for {cache_path}: {e}")


def _get_candidate_settings_paths() -> list[str]:
    candidates = []
    try:
        import folder_paths
        get_user_dir = getattr(folder_paths, "get_user_directory", None)
        if callable(get_user_dir):
            user_dir = get_user_dir()
            if user_dir:
                candidates.append(os.path.join(user_dir, "default", "comfy.settings.json"))
                candidates.append(os.path.join(user_dir, "comfy.settings.json"))
        base_path = getattr(folder_paths, "base_path", None)
        if base_path:
            candidates.append(os.path.join(base_path, "user", "default", "comfy.settings.json"))
            candidates.append(os.path.join(base_path, "comfy.settings.json"))
    except Exception:
        pass

    try:
        curr = os.path.abspath(os.path.dirname(__file__))
        while curr != os.path.dirname(curr):
            if os.path.isdir(os.path.join(curr, "custom_nodes")):
                candidates.append(os.path.join(curr, "user", "default", "comfy.settings.json"))
                candidates.append(os.path.join(curr, "comfy.settings.json"))
                break
            curr = os.path.dirname(curr)
    except Exception:
        pass

    cwd = os.getcwd()
    candidates.append(os.path.join(cwd, "user", "default", "comfy.settings.json"))
    candidates.append(os.path.join(cwd, "comfy.settings.json"))
    candidates.append(os.path.join("user", "default", "comfy.settings.json"))

    unique = []
    seen = set()
    for path in candidates:
        normalized = os.path.abspath(path)
        if normalized not in seen:
            seen.add(normalized)
            unique.append(normalized)
    return unique


def _load_comfy_settings_dict() -> dict:
    for path in _get_candidate_settings_paths():
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
            except Exception:
                pass
    return {}


def get_token():
    """
    Load the Hugging Face token from comfy.settings.json, environment variables, or huggingface_hub cache.
    """
    settings = _load_comfy_settings_dict()
    token = str(settings.get("downloader.hf_token", "") or "").strip()
    if not token:  # Fallback to HF_TOKEN environment variable
        token = str(os.getenv("HF_TOKEN", "") or "").strip()
    if not token:  # Fallback to huggingface_hub cached CLI login token
        try:
            from huggingface_hub import get_token as hf_hub_get_token  # type: ignore
            token = str(hf_hub_get_token() or "").strip()
        except Exception:
            token = ""
    return token if token else None


def get_civitai_token() -> Optional[str]:
    """
    Load the Civitai API key from comfy.settings.json or environment variables.
    """
    settings = _load_comfy_settings_dict()
    token = str(settings.get("downloader.civitai_api_key", "") or "").strip()
    if not token:
        token = str(os.getenv("CIVITAI_API_KEY", "") or "").strip()
    if not token:
        token = str(os.getenv("CIVITAI_TOKEN", "") or "").strip()
    return token if token else None


def has_civitai_token() -> bool:
    """Return True when a Civitai API key is configured in settings or environment."""
    return bool(get_civitai_token())


def _safe_remove(path: str):
    try:
        os.remove(path)
    except FileNotFoundError:
        return
    except Exception as e:
        print(f"[DEBUG] Failed to remove {path}: {e}")


def _extract_lfs_value(lfs, key: str):
    if not lfs:
        return None
    if isinstance(lfs, dict):
        return lfs.get(key)
    return getattr(lfs, key, None)


def get_remote_file_metadata(repo_id: str,
                             remote_filename: str,
                             revision: str = None,
                             token: str = None) -> Tuple[Optional[int], Optional[str], Optional[str]]:
    try:
        api = HfApi()
        info = api.model_info(repo_id, revision=revision, token=token, files_metadata=True)
        siblings = getattr(info, "siblings", []) or []
        for sibling in siblings:
            if getattr(sibling, "rfilename", None) != remote_filename:
                continue
            size = getattr(sibling, "size", None)
            blob_id = getattr(sibling, "blob_id", None)
            etag = getattr(sibling, "etag", None)
            lfs = getattr(sibling, "lfs", None)
            if lfs:
                sha = _extract_lfs_value(lfs, "sha256") or _extract_lfs_value(lfs, "oid")
                size = _extract_lfs_value(lfs, "size") or size
                etag = sha or blob_id or etag
            else:
                sha = None
                etag = blob_id or etag
            return size, sha, etag
    except Exception as e:
        print(f"[DEBUG] Failed to fetch metadata for {repo_id}/{remote_filename}: {e}")
    return None, None, None


_HF_ACCESS_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_HF_ACCESS_CACHE_LOCK = threading.Lock()
_HF_ACCESS_CACHE_TTL_SECONDS = 30.0

_GATED_ACCESS_ERROR_MARKERS = (
    "gated",
    "request access",
    "ask for access",
    "authorized list",
    "restricted",
    "agreement",
    "agree",
    "accept its terms",
    "accept the terms",
    "accept model agreement",
    "acceptance of its conditions",
    "gatedrepo",
    "403",
)


def check_hf_repo_access(
    repo_id: str,
    token: Optional[str] = None,
    force_refresh: bool = False,
) -> dict:
    """Check whether the current token (or public access) can access a Hugging Face repo."""
    clean_repo = str(repo_id or "").strip().strip("/")
    if not clean_repo or "/" not in clean_repo:
        return {
            "repo_id": clean_repo,
            "repo_url": f"https://huggingface.co/{clean_repo}" if clean_repo else "",
            "accessible": True,
            "gated": False,
            "needs_token": False,
            "invalid_token": False,
            "status": "ok",
        }

    effective_token = token if token is not None else get_token()
    token_str = str(effective_token or "").strip()
    cache_key = (clean_repo.lower(), token_str)
    repo_url = f"https://huggingface.co/{clean_repo}"

    if not force_refresh:
        with _HF_ACCESS_CACHE_LOCK:
            cached = _HF_ACCESS_CACHE.get(cache_key)
            if cached and (time.time() - cached[0]) < _HF_ACCESS_CACHE_TTL_SECONDS:
                return dict(cached[1])

    try:
        from huggingface_hub.utils import GatedRepoError  # type: ignore
    except Exception:
        GatedRepoError = None  # type: ignore

    def _gated_result(needs_tok: bool) -> dict:
        return {
            "repo_id": clean_repo,
            "repo_url": repo_url,
            "accessible": False,
            "gated": True,
            "needs_token": bool(needs_tok),
            "invalid_token": False,
            "error_code": "gated_repo",
            "status": "gated",
        }

    def _invalid_token_result() -> dict:
        return {
            "repo_id": clean_repo,
            "repo_url": repo_url,
            "accessible": False,
            "gated": True,
            "needs_token": True,
            "invalid_token": True,
            "error_code": "hf_invalid_token",
            "status": "invalid_token",
        }

    def _ok_result() -> dict:
        return {
            "repo_id": clean_repo,
            "repo_url": repo_url,
            "accessible": True,
            "gated": False,
            "needs_token": False,
            "invalid_token": False,
            "status": "ok",
        }

    def _unknown_result() -> dict:
        return {
            "repo_id": clean_repo,
            "repo_url": repo_url,
            "accessible": True,
            "gated": False,
            "needs_token": False,
            "invalid_token": False,
            "status": "unknown",
        }

    def _is_auth_401(err: Exception) -> bool:
        status_code = getattr(getattr(err, "response", None), "status_code", None)
        lower = str(err or "").lower()
        return (
            status_code == 401
            or "401" in lower
            or "invalid credentials" in lower
            or "invalid user token" in lower
            or "please log in" in lower
        )

    api = HfApi()
    result: dict
    try:
        api.auth_check(clean_repo, token=token_str if token_str else None)
        result = _ok_result()
    except Exception as exc:
        is_401 = _is_auth_401(exc)
        if GatedRepoError is not None and isinstance(exc, GatedRepoError):
            if is_401:
                result = _invalid_token_result() if token_str else _gated_result(True)
            else:
                result = _gated_result(False)
        else:
            err_lower = str(exc or "").lower()
            resp_status = getattr(getattr(exc, "response", None), "status_code", None)
            if is_401 and token_str:
                try:
                    api.auth_check(clean_repo, token=False)
                    result = _ok_result()
                except Exception as exc2:
                    if GatedRepoError is not None and isinstance(exc2, GatedRepoError):
                        result = _invalid_token_result()
                    else:
                        err2_lower = str(exc2 or "").lower()
                        resp2_status = getattr(getattr(exc2, "response", None), "status_code", None)
                        if (
                            resp2_status in (401, 403)
                            or "401" in err2_lower
                            or "403" in err2_lower
                            or any(marker in err2_lower for marker in _GATED_ACCESS_ERROR_MARKERS)
                        ):
                            result = _invalid_token_result()
                        else:
                            result = _unknown_result()
            elif resp_status == 403 or any(marker in err_lower for marker in _GATED_ACCESS_ERROR_MARKERS):
                result = _gated_result(not bool(token_str))
            elif is_401:
                result = _gated_result(True)
            else:
                result = _unknown_result()

    if result.get("status") != "unknown":
        with _HF_ACCESS_CACHE_LOCK:
            _HF_ACCESS_CACHE[cache_key] = (time.time(), dict(result))

    return dict(result)


def format_download_error(e: Exception | str, repo_name: str = "", token: Optional[str] = None) -> str:
    raw_error = str(e or "").strip()
    raw_error_lower = raw_error.lower()
    clean_repo = str(repo_name or "").strip()
    repo_url = f"https://huggingface.co/{clean_repo}" if clean_repo else "https://huggingface.co"

    is_auth_401 = any(
        m in raw_error_lower
        for m in ("invalid credentials", "invalid user token", "please log in", "401")
    )

    if is_auth_401 and token:
        if clean_repo:
            return (
                f"Your Hugging Face token is invalid or expired (repository '{clean_repo}').\n"
                "Please update your Hugging Face token in ComfyUI Settings (or HF_TOKEN) "
                "at https://huggingface.co/settings/tokens/ and retry the download."
            )
        return (
            "Your Hugging Face token is invalid or expired. "
            "Please update your token in ComfyUI Settings (or HF_TOKEN) "
            "at https://huggingface.co/settings/tokens/ and retry the download."
        )

    is_gated = any(
        m in raw_error_lower
        for m in (
            "gated",
            "request access",
            "ask for access",
            "authorized list",
            "restricted",
            "agreement",
            "agree",
            "accept its terms",
            "accept the terms",
            "accept model agreement",
            "acceptance of its conditions",
            "gatedrepo",
            "403",
        )
    )

    if is_gated and clean_repo:
        if token:
            return (
                f"The repository '{clean_repo}' is gated and requires agreeing to its license.\n"
                f"Please visit {repo_url} to accept the model license agreement, then retry the download."
            )
        else:
            return (
                f"The repository '{clean_repo}' is gated and requires agreeing to its license.\n"
                f"1. Visit {repo_url} to accept the model license agreement.\n"
                f"2. Add your Hugging Face token in ComfyUI settings or set the HF_TOKEN environment variable."
            )

    if is_auth_401:
        if clean_repo:
            return (
                f"Invalid or missing Hugging Face token for repository '{clean_repo}'. "
                "Please add a valid token in the ComfyUI settings or set the HF_TOKEN environment variable. "
                "You can create or manage your tokens at https://huggingface.co/settings/tokens/"
            )
        return (
            "Invalid or missing Hugging Face token. "
            "Please add a valid token in the ComfyUI settings or set the HF_TOKEN environment variable. "
            "You can create or manage your tokens at https://huggingface.co/settings/tokens/"
        )

    return f"Download failed: {e}"


def _get_hf_cache_dir() -> str:
    try:
        from huggingface_hub.constants import HF_HUB_CACHE
        return HF_HUB_CACHE
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".cache", "huggingface", "hub")


def get_blob_paths(repo_id: str, etag: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if not etag:
        return None, None
    repo_folder = f"models--{repo_id.replace('/', '--')}"
    blob_dir = os.path.join(_get_hf_cache_dir(), repo_folder, "blobs")
    blob_path = os.path.join(blob_dir, etag)
    return blob_path, blob_path + ".incomplete"


def _verify_file_integrity(dest_path: str,
                           expected_size: Optional[int],
                           expected_sha: Optional[str]):
    if expected_size is not None:
        actual_size = os.path.getsize(dest_path)
        if actual_size != expected_size:
            raise RuntimeError(
                f"Size mismatch (expected {expected_size} bytes, got {actual_size} bytes)"
            )
    if expected_sha:
        size_for_sha = expected_size if expected_size is not None else os.path.getsize(dest_path)
        if SHA_VERIFY_MAX_BYTES is not None and size_for_sha > SHA_VERIFY_MAX_BYTES:
            print(f"[DEBUG] Skipping SHA256 for large file ({size_for_sha} bytes).")
            return
        sha256 = hashlib.sha256()
        with open(dest_path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                sha256.update(chunk)
        actual_sha = sha256.hexdigest().lower()
        if actual_sha != expected_sha.lower():
            raise RuntimeError("SHA256 mismatch")


def _existing_file_result(
    dest_path: str,
    target_name: str,
    *,
    sync: bool,
    return_info: bool,
    expected_size: Optional[int] = None,
    expected_sha: Optional[str] = None,
    skip_verify: bool = False,
) -> tuple:
    size_gb = os.path.getsize(dest_path) / (1024 ** 3)
    message = f"{target_name} already exists | {size_gb:.3f} GB"
    print("[DEBUG]", message)
    if return_info:
        return (
            message,
            dest_path,
            {
                "expected_size": expected_size,
                "expected_sha": expected_sha,
                "skip_verify": skip_verify,
                "existing_file": True,
            },
        )
    return (message, dest_path) if sync else ("", "")


def _sanitize_download_filename(value: str) -> str:
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        return ""
    name = os.path.basename(text)
    if not name or name in (".", ".."):
        return ""
    return name


def _filename_from_content_disposition(header_value: str) -> str:
    if not header_value:
        return ""
    text = str(header_value)
    # RFC 5987 form: filename*=UTF-8''encoded-name
    match_star = re.search(r"filename\*\s*=\s*([^;]+)", text, flags=re.IGNORECASE)
    if match_star:
        raw = match_star.group(1).strip().strip("\"'")
        if "''" in raw:
            raw = raw.split("''", 1)[1]
        try:
            return _sanitize_download_filename(urllib.parse.unquote(raw))
        except Exception:
            return _sanitize_download_filename(raw)

    match = re.search(r"filename\s*=\s*([^;]+)", text, flags=re.IGNORECASE)
    if match:
        raw = match.group(1).strip().strip("\"'")
        try:
            return _sanitize_download_filename(urllib.parse.unquote(raw))
        except Exception:
            return _sanitize_download_filename(raw)
    return ""


def _filename_from_url_path(url_value: str) -> str:
    if not url_value:
        return ""
    try:
        parsed = urllib.parse.urlparse(url_value)
        path = parsed.path or ""
    except Exception:
        path = str(url_value).split("?", 1)[0].split("#", 1)[0]
    tail = os.path.basename(path.rstrip("/"))
    if not tail:
        return ""
    try:
        tail = urllib.parse.unquote(tail)
    except Exception:
        pass
    return _sanitize_download_filename(tail)


def _parse_content_length(header_value: str) -> Optional[int]:
    if header_value is None:
        return None
    try:
        size = int(str(header_value).strip())
        return size if size >= 0 else None
    except Exception:
        return None


def _is_retryable_url_error(error: Exception) -> bool:
    if isinstance(error, urllib.error.HTTPError):
        return int(getattr(error, "code", 0) or 0) in (408, 416, 425, 429, 500, 502, 503, 504)
    if isinstance(error, urllib.error.URLError):
        reason = getattr(error, "reason", None)
        if isinstance(reason, socket.timeout):
            return True
        text = str(reason or "").lower()
        return any(token in text for token in ("timeout", "temporarily", "reset", "refused", "unreachable"))
    text = str(error).lower()
    if any(m in text for m in ("401", "403", "unauthorized", "forbidden", "early access", "api key", "html")):
        return False
    return "timeout" in text or "temporarily unavailable" in text or "incomplete download" in text


def _parse_content_range_total(header_value: str) -> Optional[int]:
    if not header_value:
        return None
    match = re.search(r"bytes\s+\d+-\d+/(\d+|\*)", str(header_value), flags=re.IGNORECASE)
    if not match:
        return None
    total_str = match.group(1)
    if total_str == "*":
        return None
    try:
        val = int(total_str)
        return val if val >= 0 else None
    except Exception:
        return None


class _CrossOriginAuthStripRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Preserve Authorization only on allowed hosts; strip it on S3/R2 CDN redirects."""

    def __init__(self, allowed_hosts: set[str], user_agent: str):
        super().__init__()
        self.allowed_hosts = {h.lower() for h in allowed_hosts}
        self.user_agent = user_agent

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        new_host = (urllib.parse.urlparse(newurl).hostname or "").lower()
        if new_host not in self.allowed_hosts:
            for hdr_name in list(new_req.headers.keys()):
                if hdr_name.lower() == "authorization":
                    new_req.headers.pop(hdr_name, None)
            for hdr_name in list(new_req.unredirected_hdrs.keys()):
                if hdr_name.lower() == "authorization":
                    new_req.unredirected_hdrs.pop(hdr_name, None)
        else:
            for k, v in list(req.headers.items()) + list(req.unredirected_hdrs.items()):
                if k.lower() == "authorization":
                    new_req.add_unredirected_header("Authorization", v)
                    break

        for k, v in list(req.headers.items()) + list(req.unredirected_hdrs.items()):
            if k.lower() == "range":
                new_req.add_unredirected_header("Range", v)
                break
        new_req.add_header("User-Agent", self.user_agent)
        return new_req


def run_download(parsed_data: dict,
                 final_folder: str,
                 sync: bool = False,
                 defer_verify: bool = False,
                 overwrite: bool = False,
                 return_info: bool = False,
                 target_filename: Optional[str] = None,
                 status_cb: Optional[Callable[[str], None]] = None,
                 cancel_check: Optional[Callable[[], bool]] = None,
                 pause_check: Optional[Callable[[], bool]] = None) -> tuple:
    """
    Downloads a single file from Hugging Face Hub and moves it to models/<final_folder>
    (a rename when the HF cache is on the same drive, otherwise a copy), then removes its
    cache entry.
    """
    token = get_token()
    print("[DEBUG] run_download (single-file) started")

    _is_paused = lambda: bool(pause_check and pause_check())
    _is_stopped = lambda: bool((cancel_check and cancel_check()) or _is_paused())

    file_name = parsed_data.get("file", "unknown.bin").strip("/")
    sub = parsed_data.get("subfolder", "").strip("/")
    remote_filename = f"{sub}/{file_name}" if sub else file_name
    remote_filename = remote_filename.replace("\\", "/")
    target_name = os.path.basename(str(target_filename or "").replace("\\", "/").strip())
    if not target_name:
        target_name = os.path.basename(remote_filename)
    expected_size = None
    expected_sha = None
    metadata_loaded = False

    def ensure_remote_metadata() -> tuple[Optional[int], Optional[str]]:
        nonlocal expected_size, expected_sha, metadata_loaded
        if metadata_loaded:
            return expected_size, expected_sha
        expected_size, expected_sha, _ = get_remote_file_metadata(
            parsed_data["repo"],
            remote_filename,
            revision=parsed_data.get("revision"),
            token=token or None
        )
        metadata_loaded = True
        return expected_size, expected_sha

    dest_path = ""
    copy_tmp_path = ""
    try:
        target_dir = resolve_target_dir(final_folder)
        os.makedirs(target_dir, exist_ok=True)
        dest_path = os.path.realpath(os.path.abspath(os.path.join(target_dir, target_name)))
        if not is_path_within_allowed_roots(dest_path):
            raise RuntimeError(f"Destination path '{dest_path}' is outside allowed model directories.")

        if os.path.exists(dest_path):
            if os.path.getsize(dest_path) == 0:
                print("[DEBUG] Empty placeholder found, deleting before download.")
                _safe_remove(dest_path)
            elif overwrite:
                print("[DEBUG] Overwrite requested, deleting existing file before download.")
                _safe_remove(dest_path)
            else:
                if not VERIFY_EXISTING_DOWNLOADS:
                    return _existing_file_result(
                        dest_path,
                        target_name,
                        sync=sync,
                        return_info=return_info,
                        skip_verify=True,
                    )
                try:
                    ensure_remote_metadata()
                    _verify_file_integrity(dest_path, expected_size, expected_sha)
                    return _existing_file_result(
                        dest_path,
                        target_name,
                        sync=sync,
                        return_info=return_info,
                        expected_size=expected_size,
                        expected_sha=expected_sha,
                    )
                except Exception as e:
                    print(f"[DEBUG] Existing file failed verification, re-downloading: {e}")
                    _safe_remove(dest_path)

        if not defer_verify or return_info:
            ensure_remote_metadata()

        def run_file_download_with_cancel(download_kwargs: dict) -> str:
            # We try to run the download in two configurations:
            # 1. First with Xet enabled (xet_flag="1"). This is required for Xet-backed repos (e.g. black-forest-labs/FLUX.2-klein-9b-fp8)
            #    because cas-bridge.xethub.hf.co blocks standard HTTP downloads without the Xet client authentication flow.
            # 2. If that fails, we retry with Xet disabled (xet_flag="0") as a fallback to handle normal repos and fine-grained token issues.

            comfy_temp = os.path.join(os.getcwd(), "temp")
            os.makedirs(comfy_temp, exist_ok=True)
            repo_id = str(download_kwargs.get("repo_id") or "").strip()
            if repo_id:
                cleanup_repo_locks(repo_id)

            def _stream_response_to_file(response, dest_file: str) -> None:
                with open(dest_file, "wb") as f:
                    while True:
                        if _is_stopped():
                            raise InterruptedError("Download cancelled")
                        chunk = response.read(8 * 1024 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)

            def _run_download_attempt(kwargs: dict, use_xet: bool) -> dict:
                if _is_stopped():
                    raise InterruptedError("Download cancelled")

                if use_xet:
                    _configure_xet_concurrency()
                    os.environ["HF_HUB_DISABLE_XET"] = "0"
                    os.environ["HF_HUB_ENABLE_HF_XET"] = "1"
                else:
                    os.environ["HF_HUB_DISABLE_XET"] = "1"
                    os.environ["HF_HUB_ENABLE_HF_XET"] = "0"

                try:
                    # Stage 1: huggingface_hub download with token
                    path = hf_hub_download(**kwargs)
                    return {"ok": True, "path": path}
                except Exception as e1:
                    if _is_stopped():
                        raise InterruptedError("Download cancelled")
                    err1_low = str(e1).lower()
                    is_gated1 = any(
                        m in err1_low
                        for m in [
                            "gated",
                            "restricted",
                            "authorized list",
                            "ask for access",
                            "request access",
                            "agreement",
                            "terms",
                            "conditions",
                            "403",
                        ]
                    )
                    if is_gated1:
                        return {"ok": False, "error": str(e1)}

                    try:
                        if _is_stopped():
                            raise InterruptedError("Download cancelled")
                        # Stage 2: huggingface_hub download without token (handles restricted fine-grained tokens on public repos)
                        no_tok_kwargs = kwargs.copy()
                        no_tok_kwargs["token"] = False
                        path = hf_hub_download(**no_tok_kwargs)
                        return {"ok": True, "path": path}
                    except Exception as e2:
                        if _is_stopped():
                            raise InterruptedError("Download cancelled")
                        repo_id_kw = kwargs.get("repo_id")
                        filename = kwargs.get("filename")
                        revision = kwargs.get("revision") or "main"
                        tok = kwargs.get("token")
                        url = f"https://huggingface.co/{repo_id_kw}/resolve/{revision}/{filename}"
                        ua = (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                        )

                        class NoAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
                            def redirect_request(self, req, fp, code, msg, headers, newurl):
                                new_req = urllib.request.Request(newurl)
                                new_req.add_header("User-Agent", ua)
                                return new_req

                        opener = urllib.request.build_opener(NoAuthRedirectHandler)
                        dest_file = os.path.join(comfy_temp, os.path.basename(str(filename or "download.bin")))
                        try:
                            if _is_stopped():
                                raise InterruptedError("Download cancelled")
                            # Stage 3: manual redirect download with token
                            req = urllib.request.Request(url)
                            req.add_header("User-Agent", ua)
                            if tok:
                                req.add_header("Authorization", f"Bearer {tok}")
                            with opener.open(req, timeout=60) as response:
                                _stream_response_to_file(response, dest_file)
                            return {"ok": True, "path": dest_file}
                        except InterruptedError:
                            _safe_remove(dest_file)
                            raise
                        except Exception as e3:
                            if _is_stopped():
                                _safe_remove(dest_file)
                                raise InterruptedError("Download cancelled")
                            try:
                                # Stage 4: manual redirect download without token
                                req = urllib.request.Request(url)
                                req.add_header("User-Agent", ua)
                                with opener.open(req, timeout=60) as response:
                                    _stream_response_to_file(response, dest_file)
                                return {"ok": True, "path": dest_file}
                            except InterruptedError:
                                _safe_remove(dest_file)
                                raise
                            except Exception as e4:
                                _safe_remove(dest_file)
                                return {
                                    "ok": False,
                                    "error": f"All download stages failed. Stage 1: {e1}. Stage 2: {e2}. Stage 3: {e3}. Stage 4: {e4}",
                                }

            last_error = "Unknown error"
            for xet_flag in ["1", "0"]:
                if _is_stopped():
                    abort_hf_transfer()
                    if repo_id and not _is_paused():
                        cleanup_repo_locks(repo_id)
                    raise InterruptedError("Download cancelled")

                attempt_result = {}

                def _worker(flag=xet_flag):
                    try:
                        attempt_result.update(_run_download_attempt(download_kwargs, flag == "1"))
                    except InterruptedError as ie:
                        attempt_result.update({"ok": False, "cancelled": True, "error": str(ie)})
                    except Exception as exc:
                        if _is_stopped():
                            attempt_result.update({"ok": False, "cancelled": True, "error": "Download cancelled"})
                        else:
                            attempt_result.update({"ok": False, "error": str(exc)})

                worker_thread = threading.Thread(target=_worker, daemon=True)
                worker_thread.start()

                while worker_thread.is_alive():
                    if _is_stopped():
                        abort_hf_transfer()
                        worker_thread.join(timeout=10.0)
                        if repo_id:
                            cleanup_repo_locks(repo_id)
                        raise InterruptedError("Download cancelled")
                    time.sleep(0.1)

                if attempt_result.get("cancelled") or _is_stopped():
                    abort_hf_transfer()
                    if repo_id:
                        cleanup_repo_locks(repo_id)
                    raise InterruptedError("Download cancelled")

                if attempt_result.get("ok"):
                    return str(attempt_result.get("path") or "")

                last_error = attempt_result.get("error") or "Unknown download error"

            raise RuntimeError(last_error)

        download_start = time.time()
        file_path_in_cache = run_file_download_with_cancel({
            "repo_id": parsed_data["repo"],
            "filename": remote_filename,
            "revision": parsed_data.get("revision"),
            "token": token or None,
        })
        if not file_path_in_cache:
            raise RuntimeError("hf_hub_download did not return a cache path.")
        if _is_stopped():
            raise InterruptedError("Download cancelled")

        if status_cb:
            status_cb("copying")
        copy_tmp_fd, copy_tmp_path = tempfile.mkstemp(
            prefix=f".{target_name}.",
            suffix=".tmp_copy",
            dir=target_dir,
        )
        os.close(copy_tmp_fd)
        # The returned cache path is usually a relative symlink into the cache's blobs/, so
        # move the file it resolves to; moving the link itself would leave a broken symlink.
        source_file = os.path.realpath(file_path_in_cache)
        moved = _move_file_into_place(source_file, copy_tmp_path, _is_stopped)
        os.replace(copy_tmp_path, dest_path)
        copy_tmp_path = ""
        if _is_stopped():
            raise InterruptedError("Download cancelled")
        print(f"[DEBUG] File {'moved' if moved else 'copied'} to:", dest_path)

        if status_cb:
            status_cb("cleaning_cache")
        _remove_cache_entry(file_path_in_cache)

        if not defer_verify:
            try:
                if status_cb:
                    status_cb("verifying")
                if _is_stopped():
                    raise InterruptedError("Download cancelled")
                _verify_file_integrity(dest_path, expected_size, expected_sha)
            except InterruptedError:
                raise
            except Exception as e:
                _safe_remove(dest_path)
                raise RuntimeError(f"Download verification failed: {e}") from e

        size_gb = os.path.getsize(dest_path) / (1024 ** 3)
        source_name = os.path.basename(remote_filename)
        if target_name != source_name:
            final_message = f"Downloaded {target_name} (from {source_name}) | {size_gb:.3f} GB"
        else:
            final_message = f"Downloaded {target_name} | {size_gb:.3f} GB"
        print("[DEBUG]", final_message)
        if return_info:
            return (final_message, dest_path, {"expected_size": expected_size, "expected_sha": expected_sha})
        return (final_message, dest_path) if sync else ("", "")
    except InterruptedError:
        abort_hf_transfer()
        if copy_tmp_path:
            _safe_remove(copy_tmp_path)
        paused_only = _is_paused()
        repo_id_clean = str(parsed_data.get("repo") or "").strip()
        if not paused_only:
            if dest_path and os.path.exists(dest_path):
                _safe_remove(dest_path)
            clear_cache_for_repo(repo_id_clean)
        else:
            if repo_id_clean:
                cleanup_repo_locks(repo_id_clean)
        stop_msg = "Download paused" if paused_only else "Download cancelled"
        print("[DEBUG]", stop_msg)
        if return_info:
            return (stop_msg, "", {"expected_size": expected_size, "expected_sha": expected_sha})
        return (stop_msg, "") if sync else ("", "")
    except Exception as e:
        print(f"[DEBUG] Download exception (raw): {e}")
        error_msg = format_download_error(e, parsed_data.get("repo", ""), token)
        print("[DEBUG]", error_msg)
        # Raise so ComfyUI shows the standard error dialog, not just console output
        raise RuntimeError(error_msg)


def run_download_url(url: str,
                     final_folder: str,
                     sync: bool = False,
                     overwrite: bool = False,
                     target_filename: Optional[str] = None,
                     status_cb: Optional[Callable[[str], None]] = None,
                     progress_cb: Optional[Callable[[dict], None]] = None,
                     cancel_check: Optional[Callable[[], bool]] = None,
                     pause_check: Optional[Callable[[], bool]] = None,
                     return_info: bool = False,
                     expected_size: Optional[int] = None,
                     expected_sha: Optional[str] = None,
                     max_retries: int = 3) -> tuple:
    """
    Download a single file from a direct HTTP(S) or Civitai URL into models/<final_folder>.
    Supports Civitai catalog URL resolution, cross-origin Auth stripping on S3/R2 redirects,
    HTML paywall detection, HTTP Range resume on pause/retry, and atomic writes.
    """
    raw_url = str(url or "").strip()
    parsed_url = urllib.parse.urlparse(raw_url)
    if parsed_url.scheme.lower() not in ("http", "https") or not parsed_url.netloc:
        raise RuntimeError("URL must be a valid http(s) link.")

    target_dir = resolve_target_dir(final_folder)
    os.makedirs(target_dir, exist_ok=True)

    from .civitai_client import (
        CIVITAI_HOSTS,
        CIVITAI_USER_AGENT,
        is_civitai_url,
        parse_civitai_url,
        resolve_civitai_target,
        strip_token_from_url,
    )

    is_civitai = is_civitai_url(raw_url)
    civitai_token = get_civitai_token() if is_civitai else None
    effective_url = strip_token_from_url(raw_url) if is_civitai else raw_url
    explicit_target = _sanitize_download_filename(target_filename or "")
    resolved_civitai_name = ""

    if is_civitai:
        civitai_parsed = parse_civitai_url(raw_url)
        if civitai_parsed and civitai_parsed.get("kind") != "download":
            resolved_meta = resolve_civitai_target(raw_url, token=civitai_token, include_versions=False)
            effective_url = resolved_meta["download_url"]
            resolved_civitai_name = _sanitize_download_filename(resolved_meta.get("filename") or "")
            if expected_size is None:
                expected_size = resolved_meta.get("size_bytes")
            if not expected_sha:
                expected_sha = resolved_meta.get("sha256")

    preknown_name = explicit_target or resolved_civitai_name
    if preknown_name:
        preknown_dest = os.path.realpath(os.path.abspath(os.path.join(target_dir, preknown_name)))
        if not is_path_within_allowed_roots(preknown_dest):
            raise RuntimeError(f"Destination path '{preknown_dest}' is outside allowed model directories.")
        if os.path.exists(preknown_dest):
            if os.path.getsize(preknown_dest) == 0:
                _safe_remove(preknown_dest)
            elif overwrite:
                _safe_remove(preknown_dest)
            else:
                return _existing_file_result(
                    preknown_dest,
                    preknown_name,
                    sync=sync,
                    return_info=return_info,
                    expected_size=expected_size,
                    expected_sha=expected_sha,
                    skip_verify=not bool(expected_sha),
                )

    ua = CIVITAI_USER_AGENT if is_civitai else "ComfyUI-HuggingFace-Downloader/1.0"
    opener = (
        urllib.request.build_opener(_CrossOriginAuthStripRedirectHandler(CIVITAI_HOSTS, ua))
        if is_civitai
        else None
    )

    if overwrite and preknown_name:
        _safe_remove(os.path.join(target_dir, f".{preknown_name}.part"))

    retry_count = max(0, int(max_retries))
    last_error = None

    def _is_paused() -> bool:
        return bool(pause_check and pause_check())

    def _is_stopped() -> bool:
        return bool((cancel_check and cancel_check()) or _is_paused())

    def _civitai_access_message(detail: str = "") -> str:
        if not civitai_token:
            return (
                "Civitai requires an API key to download this model. "
                "Add your Civitai API Key in ComfyUI Settings (Tokens -> Civitai API Key) "
                "or set the CIVITAI_API_KEY environment variable."
            )
        return (
            "Civitai denied access to this model (requires Early Access unlock, "
            "creator permission/login agreement on Civitai, or a valid API key)."
            + (f" ({detail})" if detail else "")
        )

    for attempt in range(retry_count + 1):
        if _is_stopped():
            msg = "Download paused" if _is_paused() else "Download cancelled"
            print("[DEBUG]", msg)
            if return_info:
                return (msg, "", {"expected_size": expected_size, "expected_sha": expected_sha, "skip_verify": True})
            return (msg, "") if sync else ("", "")

        part_path = ""
        dest_path = ""
        existing_part_size = 0
        if preknown_name:
            candidate_part = os.path.join(target_dir, f".{preknown_name}.part")
            if os.path.isfile(candidate_part):
                existing_part_size = os.path.getsize(candidate_part)

        request_headers = {
            "User-Agent": ua,
            "Accept": "*/*",
        }
        if is_civitai and civitai_token:
            request_headers["Authorization"] = f"Bearer {civitai_token}"
        if existing_part_size > 0 and not overwrite:
            request_headers["Range"] = f"bytes={existing_part_size}-"

        active_resp = None
        try:
            if status_cb:
                status_cb("downloading")

            request = urllib.request.Request(effective_url, headers=request_headers, method="GET")
            response = opener.open(request, timeout=60) if opener else urllib.request.urlopen(request, timeout=60)
            active_resp = response
            with _ACTIVE_DIRECT_RESPONSES_LOCK:
                _ACTIVE_DIRECT_RESPONSES.add(response)

            with response:
                final_url = str(getattr(response, "geturl", lambda: effective_url)() or effective_url)
                resp_status = int(getattr(response, "status", None) or getattr(response, "getcode", lambda: 200)() or 200)
                headers = getattr(response, "headers", {}) or {}
                content_type = ""
                content_disposition = ""
                content_length = None
                content_range = ""
                try:
                    content_type = str(headers.get("Content-Type", "") or "").lower()
                    content_disposition = str(headers.get("Content-Disposition", "") or "")
                    content_length = _parse_content_length(headers.get("Content-Length"))
                    content_range = str(headers.get("Content-Range", "") or "")
                except Exception:
                    pass

                if is_civitai and ("text/html" in content_type or "/login" in final_url.lower()):
                    raise RuntimeError(_civitai_access_message("received HTML login/gate page"))

                resolved_name = (
                    explicit_target
                    or resolved_civitai_name
                    or _filename_from_content_disposition(content_disposition)
                    or _filename_from_url_path(final_url)
                    or _filename_from_url_path(effective_url)
                    or "download.bin"
                )
                target_name = _sanitize_download_filename(resolved_name) or "download.bin"
                dest_path = os.path.realpath(os.path.abspath(os.path.join(target_dir, target_name)))
                if not is_path_within_allowed_roots(dest_path):
                    raise RuntimeError(f"Destination path '{dest_path}' is outside allowed model directories.")

                if os.path.exists(dest_path):
                    if os.path.getsize(dest_path) == 0:
                        print("[DEBUG] Empty placeholder found, deleting before direct URL download.")
                        _safe_remove(dest_path)
                    elif overwrite:
                        print("[DEBUG] Overwrite requested, deleting existing file before direct URL download.")
                        _safe_remove(dest_path)
                    else:
                        return _existing_file_result(
                            dest_path,
                            target_name,
                            sync=sync,
                            return_info=return_info,
                            expected_size=expected_size,
                            expected_sha=expected_sha,
                            skip_verify=not bool(expected_sha),
                        )

                part_path = os.path.join(target_dir, f".{target_name}.part")
                is_resumed_206 = (resp_status == 206 and existing_part_size > 0 and os.path.isfile(part_path))
                if is_resumed_206:
                    downloaded_bytes = existing_part_size
                    range_total = _parse_content_range_total(content_range)
                    if range_total is not None:
                        total_bytes = range_total
                    elif content_length is not None:
                        total_bytes = existing_part_size + content_length
                    else:
                        total_bytes = expected_size
                    file_mode = "ab"
                else:
                    downloaded_bytes = 0
                    total_bytes = content_length if content_length is not None else expected_size
                    file_mode = "wb"

                last_bytes = downloaded_bytes
                last_time = time.time()
                last_progress_emit = 0.0
                ema_speed = None
                chunk_size = 1 * 1024 * 1024

                if progress_cb and total_bytes:
                    progress_cb({
                        "downloaded_bytes": downloaded_bytes,
                        "total_bytes": total_bytes,
                        "speed_bps": 0,
                        "eta_seconds": None,
                        "phase": "downloading",
                    })

                with open(part_path, file_mode) as out:
                    while True:
                        if _is_stopped():
                            raise InterruptedError("Download stopped")
                        chunk = response.read(chunk_size)
                        if not chunk:
                            break
                        out.write(chunk)
                        downloaded_bytes += len(chunk)

                        now = time.time()
                        dt = now - last_time
                        if dt > 0:
                            inst_speed = (downloaded_bytes - last_bytes) / dt
                            ema_speed = inst_speed if ema_speed is None else (0.2 * inst_speed + 0.8 * ema_speed)
                            last_time = now
                            last_bytes = downloaded_bytes

                        should_emit = False
                        if now - last_progress_emit >= 0.25:
                            should_emit = True
                        if total_bytes is not None and downloaded_bytes >= total_bytes:
                            should_emit = True
                        if should_emit and progress_cb:
                            eta_seconds = None
                            if total_bytes and ema_speed and ema_speed > 0:
                                eta_seconds = max(0, (total_bytes - downloaded_bytes) / ema_speed)
                            progress_cb({
                                "downloaded_bytes": downloaded_bytes,
                                "total_bytes": total_bytes,
                                "speed_bps": ema_speed or 0,
                                "eta_seconds": eta_seconds,
                                "phase": "downloading",
                            })
                            last_progress_emit = now

                if _is_stopped():
                    raise InterruptedError("Download stopped")

                if total_bytes is not None and downloaded_bytes != total_bytes:
                    raise RuntimeError(
                        f"Incomplete download (expected {total_bytes} bytes, got {downloaded_bytes} bytes)"
                    )

                if status_cb:
                    status_cb("finalizing")
                os.replace(part_path, dest_path)
                part_path = ""

                final_size = os.path.getsize(dest_path)
                size_gb = final_size / (1024 ** 3)
                if progress_cb:
                    progress_cb({
                        "downloaded_bytes": final_size,
                        "total_bytes": total_bytes if total_bytes is not None else final_size,
                        "speed_bps": 0,
                        "eta_seconds": 0,
                        "phase": "finalizing",
                    })

                final_message = f"Downloaded {target_name} | {size_gb:.3f} GB"
                print("[DEBUG]", final_message)
                if return_info:
                    return (
                        final_message,
                        dest_path,
                        {
                            "expected_size": total_bytes if total_bytes is not None else final_size,
                            "expected_sha": expected_sha,
                            "skip_verify": not bool(expected_sha),
                        },
                    )
                return (final_message, dest_path) if sync else ("", "")
        except InterruptedError:
            if part_path and not _is_paused():
                _safe_remove(part_path)
            if status_cb:
                status_cb("pausing" if _is_paused() else "cancelling")
            stop_msg = "Download paused" if _is_paused() else "Download cancelled"
            print("[DEBUG]", stop_msg)
            if return_info:
                return (stop_msg, "", {"expected_size": expected_size, "expected_sha": expected_sha, "skip_verify": True})
            return (stop_msg, "") if sync else ("", "")
        except urllib.error.HTTPError as e:
            code = int(getattr(e, "code", 0) or 0)
            if code == 416 and part_path:
                _safe_remove(part_path)
                last_error = e
                if attempt < retry_count:
                    continue
            if is_civitai and code in (401, 403):
                if part_path:
                    _safe_remove(part_path)
                raise RuntimeError(_civitai_access_message(f"HTTP {code}")) from e
            last_error = e
            if attempt >= retry_count or not _is_retryable_url_error(e):
                if part_path and not _is_paused():
                    _safe_remove(part_path)
                break
            backoff_seconds = min(8.0, float(2 ** attempt))
            print(
                f"[DEBUG] Direct URL download retry {attempt + 1}/{retry_count} "
                f"after {backoff_seconds:.1f}s: {e}"
            )
            time.sleep(backoff_seconds)
        except Exception as e:
            if _is_stopped():
                if part_path and not _is_paused():
                    _safe_remove(part_path)
                stop_msg = "Download paused" if _is_paused() else "Download cancelled"
                if return_info:
                    return (stop_msg, "", {"expected_size": expected_size, "expected_sha": expected_sha, "skip_verify": True})
                return (stop_msg, "") if sync else ("", "")
            last_error = e
            if attempt >= retry_count or not _is_retryable_url_error(e):
                if part_path:
                    _safe_remove(part_path)
                break
            backoff_seconds = min(8.0, float(2 ** attempt))
            print(
                f"[DEBUG] Direct URL download retry {attempt + 1}/{retry_count} "
                f"after {backoff_seconds:.1f}s: {e}"
            )
            time.sleep(backoff_seconds)
        finally:
            if active_resp is not None:
                with _ACTIVE_DIRECT_RESPONSES_LOCK:
                    _ACTIVE_DIRECT_RESPONSES.discard(active_resp)

    raise RuntimeError(f"Download failed: {last_error}")


def run_download_folder(parsed_data: dict,
                        final_folder: str,
                        remote_subfolder_path: str = "",
                        last_segment: str = "",
                        sync: bool = False,
                        status_cb: Optional[Callable[[str], None]] = None,
                        cancel_check: Optional[Callable[[], bool]] = None) -> tuple[str, str]:
    """
    Downloads a folder or subfolder from Hugging Face Hub using snapshot_download.
    The result is placed in:
    - models/<final_folder>/<repo_name> if downloading entire repo
    - models/<final_folder>/<last_segment> if downloading specific subfolder
    """
    token = get_token()
    print("[DEBUG] run_download_folder started")
    if status_cb:
        status_cb("Resolving folder contents")

    # Get repository name from the parsed data
    repo_name = parsed_data["repo"].split("/")[-1] if "/" in parsed_data["repo"] else parsed_data["repo"]

    # Create base directory
    base_dir = resolve_target_dir(final_folder)
    os.makedirs(base_dir, exist_ok=True)
    
    # Determine destination folder name based on whether it's a subfolder or root link
    if remote_subfolder_path and last_segment:
        safe_segment = sanitize_rel_folder(last_segment) or "subfolder"
        dest_path = os.path.realpath(os.path.abspath(os.path.join(base_dir, safe_segment)))
    else:
        safe_repo = sanitize_rel_folder(repo_name) or "repo"
        dest_path = os.path.realpath(os.path.abspath(os.path.join(base_dir, safe_repo)))

    if not is_path_within_allowed_roots(dest_path):
        raise RuntimeError(f"Destination folder '{dest_path}' is outside allowed model directories.")

    if os.path.exists(dest_path) and os.listdir(dest_path):
        fz = folder_size(dest_path)
        fg = fz / (1024 ** 3)
        final_message = f"{os.path.basename(dest_path)} already exists | {fg:.3f} GB"
        print("[DEBUG]", final_message)
        return (final_message, dest_path) if sync else ("", "")

    comfy_temp = os.path.join(os.getcwd(), "temp")
    os.makedirs(comfy_temp, exist_ok=True)
    temp_dir = tempfile.mkdtemp(prefix="hf_dl_", dir=comfy_temp)
    print("[DEBUG] Temp folder =>", temp_dir)

    file_count = None
    try:
        repo_files = list_repo_files(
            parsed_data["repo"],
            revision=parsed_data.get("revision"),
            token=token or None
        )
        if remote_subfolder_path:
            prefix = remote_subfolder_path.strip("/") + "/"
            file_count = sum(1 for item in repo_files if str(item).startswith(prefix))
        else:
            file_count = len(repo_files)
    except Exception as e:
        print(f"[DEBUG] Could not count repository files: {e}")

    if status_cb:
        if isinstance(file_count, int) and file_count >= 0:
            status_cb(f"Fetching {file_count} files")
        else:
            status_cb("Fetching files")

    allow_patterns = [f"{remote_subfolder_path}/**"] if remote_subfolder_path else None
    kwargs = {
        "repo_id": parsed_data["repo"],
        "local_dir": temp_dir,
        "token": token or None
    }
    if parsed_data.get("revision"):
        kwargs["revision"] = parsed_data["revision"]
    if allow_patterns:
        kwargs["allow_patterns"] = allow_patterns

    repo_id_snapshot = str(parsed_data.get("repo") or "").strip()
    if repo_id_snapshot:
        cleanup_repo_locks(repo_id_snapshot)

    def run_snapshot_with_cancel(download_kwargs: dict) -> str:
        os.environ["HF_HUB_DISABLE_XET"] = "1"
        os.environ["HF_HUB_ENABLE_HF_XET"] = "0"
        attempt_result = {}

        def _worker():
            try:
                path = snapshot_download(**download_kwargs)
                attempt_result.update({"ok": True, "path": path})
            except InterruptedError as ie:
                attempt_result.update({"ok": False, "cancelled": True, "error": str(ie)})
            except Exception as e:
                if cancel_check and cancel_check():
                    attempt_result.update({"ok": False, "cancelled": True, "error": "Folder download cancelled"})
                else:
                    attempt_result.update({"ok": False, "error": str(e)})

        worker_thread = threading.Thread(target=_worker, daemon=True)
        worker_thread.start()

        while worker_thread.is_alive():
            if cancel_check and cancel_check():
                abort_hf_transfer()
                worker_thread.join(timeout=3.0)
                if repo_id_snapshot:
                    cleanup_repo_locks(repo_id_snapshot)
                raise InterruptedError("Folder download cancelled")
            time.sleep(0.1)

        if attempt_result.get("cancelled") or (cancel_check and cancel_check()):
            abort_hf_transfer()
            if repo_id_snapshot:
                cleanup_repo_locks(repo_id_snapshot)
            raise InterruptedError("Folder download cancelled")

        if attempt_result.get("ok"):
            return str(attempt_result.get("path") or temp_dir)

        error = attempt_result.get("error") or "snapshot_download failed."
        raise RuntimeError(error)

    start_time = time.time()
    stage_dir = tempfile.mkdtemp(prefix="hf_stage_", dir=base_dir)
    downloaded_folder = ""
    try:
        if status_cb:
            status_cb("Downloading files")
        downloaded_folder = run_snapshot_with_cancel(kwargs)
        print("[DEBUG] snapshot_download =>", downloaded_folder)

        source_folder = traverse_subfolders(downloaded_folder, remote_subfolder_path.split("/")) \
            if remote_subfolder_path else downloaded_folder
        if not os.path.isdir(source_folder):
            raise RuntimeError("Downloaded folder path not found.")

        if status_cb:
            status_cb("Copying files")
        for item in os.listdir(source_folder):
            if item == ".cache":
                continue
            if cancel_check and cancel_check():
                raise InterruptedError("Folder download cancelled")
            src_item = os.path.join(source_folder, item)
            dst_item = os.path.join(stage_dir, item)
            shutil.move(src_item, dst_item)

        if cancel_check and cancel_check():
            raise InterruptedError("Folder download cancelled")

        if os.path.exists(dest_path):
            shutil.rmtree(dest_path, ignore_errors=True)
        os.replace(stage_dir, dest_path)
        stage_dir = ""
    except InterruptedError:
        abort_hf_transfer()
        clear_cache_for_repo(parsed_data.get("repo", ""))
        cancel_msg = "Folder download cancelled"
        print("[DEBUG]", cancel_msg)
        return (cancel_msg, "") if sync else ("", "")
    except Exception as e:
        print(f"[DEBUG] Download folder exception (raw): {e}")
        err = format_download_error(e, parsed_data.get("repo", ""), token)
        print("[DEBUG]", err)
        return (err, "") if sync else ("", "")
    finally:
        if stage_dir and os.path.isdir(stage_dir):
            shutil.rmtree(stage_dir, ignore_errors=True)
        shutil.rmtree(temp_dir, ignore_errors=True)
        print("[DEBUG] Removed temp folder:", temp_dir)

    elapsed = time.time() - start_time
    fsz = folder_size(dest_path)
    fgb = fsz / (1024 ** 3)
    final_message = f"Folder downloaded: {os.path.basename(dest_path)} | {fgb:.3f} GB in {elapsed:.1f}s"
    print("[DEBUG]", final_message)

    if status_cb:
        status_cb("Finalizing")
    clear_cache_for_path(downloaded_folder)

    return (final_message, dest_path) if sync else ("", "")


def scan_repo_root(repo_id: str, token: str = None) -> tuple[list[str], list[str]]:
    """
    Scan a repository's root folder for subfolders and files.
    Returns (folders, files) where each is a list of names found at root level.
    """
    try:
        all_files = list_repo_files(repo_id, token=token)
        folders = set()
        root_files = set()
        
        for path in all_files:
            parts = path.split('/')
            if len(parts) > 1:
                folders.add(parts[0])
            else:
                root_files.add(path)
                
        return sorted(list(folders)), sorted(list(root_files))
    except Exception as e:
        print(f"[ERROR] Failed to scan repository root: {e}")
        raise

def extract_custom_nodes(zip_path: str, comfy_root: str) -> str:
    """
    Extract custom_nodes.zip to the custom_nodes folder in ComfyUI root.
    Returns the path to the extracted folder.
    """
    custom_nodes_dir = os.path.join(comfy_root, "custom_nodes")
    os.makedirs(custom_nodes_dir, exist_ok=True)
    
    real_custom_nodes = os.path.realpath(os.path.abspath(custom_nodes_dir))
    with zipfile.ZipFile(zip_path, 'r') as zipf:
        for member in zipf.infolist():
            member_path = os.path.realpath(os.path.abspath(os.path.join(real_custom_nodes, member.filename)))
            if os.path.commonpath([real_custom_nodes, member_path]) != real_custom_nodes:
                raise RuntimeError(f"Zip Slip detected: '{member.filename}' escapes destination directory")
            zipf.extract(member, real_custom_nodes)
    
    return custom_nodes_dir

def download_repo_contents(parsed_data: dict, comfy_root: str, sync: bool = True) -> tuple[str, list[str]]:
    """
    Download all contents from a repository's root level:
    1. Scan for subfolders and files
    2. Download each folder to ComfyUI root
    3. Handle custom_nodes.zip specially if it exists
    
    Returns (message, list of downloaded paths)
    """
    token = get_token()
    downloaded_paths = []
    
    try:
        folders, files = scan_repo_root(parsed_data["repo"], token)
        print(f"[INFO] Found {len(folders)} folders and {len(files)} files at root level")
        
        # First handle folders
        for folder in folders:
            if folder == ".git":  # Skip git metadata
                continue
                
            folder_parsed = parsed_data.copy()
            folder_parsed["subfolder"] = folder
            
            message, folder_path = run_download_folder(
                folder_parsed,
                folder,  # Use the folder name as the final folder
                remote_subfolder_path=folder,
                sync=True  # Always sync for better control
            )
            
            if folder_path:
                downloaded_paths.append(folder_path)
                print(f"[INFO] Downloaded folder: {message}")
        
        # Then handle root files
        for file in files:
            if file == "custom_nodes.zip":
                # Special handling for custom_nodes.zip
                file_parsed = parsed_data.copy()
                file_parsed["file"] = file
                
                message, zip_path = run_download(
                    file_parsed,
                    "temp",  # Temporary location
                    sync=True
                )
                
                if zip_path:
                    custom_nodes_dir = extract_custom_nodes(zip_path, comfy_root)
                    downloaded_paths.append(custom_nodes_dir)
                    print(f"[INFO] Extracted custom_nodes.zip")
                    # Clean up the temporary zip file
                    try:
                        os.remove(zip_path)
                    except:
                        pass
            else:
                # Regular file download to root
                file_parsed = parsed_data.copy()
                file_parsed["file"] = file
                
                message, file_path = run_download(
                    file_parsed,
                    "",  # Empty for root
                    sync=True
                )
                
                if file_path:
                    downloaded_paths.append(file_path)
                    print(f"[INFO] Downloaded file: {message}")
        
        final_message = f"Downloaded {len(downloaded_paths)} items from repository root"
        return (final_message, downloaded_paths) if sync else ("", [])
    except Exception as e:
        error_msg = f"Failed to download repository contents: {e}"
        print("[ERROR]", error_msg)
        raise RuntimeError(error_msg)

def merge_and_update_yaml(repo_id: str, token: str, local_snapshot: dict, yaml_filename: str = "custom_nodes_snapshot.yaml"):
    """
    Merge the `cnr_custom_nodes` list from the existing YAML file in the repo with the local snapshot.
    Clean the `pips` section and upload the updated YAML file back to the repository.
    """
    try:
        # Import HfApi here to avoid circular imports
        from huggingface_hub import HfApi

        print("[DEBUG] Starting YAML merge process...")

        # Check if the YAML file exists in the repository
        files = list_repo_files(repo_id, token=token)
        if yaml_filename in files:
            print(f"[DEBUG] Found existing YAML file: {yaml_filename}")
            # Download the existing YAML file
            yaml_path = hf_hub_download(repo_id=repo_id, filename=yaml_filename, token=token)
            with open(yaml_path, "r") as f:
                existing_data = yaml.safe_load(f)
                print(f"[DEBUG] Loaded existing data from {yaml_filename}")
        else:
            print(f"[DEBUG] No existing YAML file found. Creating new one.")
            existing_data = {}

        # Merge `cnr_custom_nodes` with priority to local versions
        existing_nodes = existing_data.get("cnr_custom_nodes", {})
        local_nodes = local_snapshot.get("cnr_custom_nodes", {})
        print(f"[DEBUG] Merging cnr_custom_nodes (existing: {len(existing_nodes)}, local: {len(local_nodes)})")
        merged_nodes = {**existing_nodes, **local_nodes}  # Local nodes take priority

        # Merge `git_custom_nodes` with priority to local versions
        existing_git_nodes = existing_data.get("git_custom_nodes", {})
        local_git_nodes = local_snapshot.get("git_custom_nodes", {})
        print(f"[DEBUG] Merging git_custom_nodes (existing: {len(existing_git_nodes)}, local: {len(local_git_nodes)})")
        merged_git_nodes = {**existing_git_nodes, **local_git_nodes}  # Local git nodes take priority

        # Create new data structure with empty pips
        updated_data = {
            "comfyui": local_snapshot.get("comfyui", ""),
            "git_custom_nodes": merged_git_nodes,
            "cnr_custom_nodes": merged_nodes,
            "file_custom_nodes": local_snapshot.get("file_custom_nodes", []),
            "pips": {}  # Explicitly empty dictionary
        }

        print("[DEBUG] Final structure:")
        print(f"- git_custom_nodes: {len(updated_data['git_custom_nodes'])} entries")
        print(f"- cnr_custom_nodes: {len(updated_data['cnr_custom_nodes'])} entries")
        print(f"- file_custom_nodes: {len(updated_data['file_custom_nodes'])} entries")
        print("- pips: empty dictionary")

        # Save to temp file
        temp_dir = tempfile.mkdtemp(prefix="comfyui_snapshot_")
        temp_path = os.path.join(temp_dir, yaml_filename)
        
        with open(temp_path, "w") as f:
            yaml.safe_dump(updated_data, f, sort_keys=False)
        
        print(f"[DEBUG] Saved updated YAML to: {temp_path}")

        # Upload back to repo
        api = HfApi()
        api.upload_file(
            path_or_fileobj=temp_path,
            path_in_repo=yaml_filename,
            repo_id=repo_id,
            token=token
        )
        print(f"[INFO] Successfully uploaded updated {yaml_filename} to repository")

        # Cleanup
        try:
            shutil.rmtree(temp_dir)
        except Exception as e:
            print(f"[WARNING] Failed to cleanup temp directory: {e}")

    except Exception as e:
        print(f"[ERROR] Failed to merge and update YAML: {e}")
        raise
