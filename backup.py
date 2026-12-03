import os
import json
import yaml
import tempfile
import shutil
import time
import configparser
import copy
import re
import sys
import threading
import uuid
import concurrent.futures
from collections import OrderedDict
from importlib import metadata
from huggingface_hub import HfApi
from .parse_link import parse_link
from .file_manager import get_comfy_root, get_models_root, sanitize_rel_folder, is_path_within_allowed_roots

PLACEHOLDER_MODEL_FILE_RE = re.compile(r"^put[\s._-]*models?[\s._-]*here(?:\.[^/\\]+)?$", re.IGNORECASE)
LOCAL_SUBGRAPH_PATHS = (
    "user/default/workflows/.subgraphs",
    "user/default/subgraphs",
)
REPO_SUBGRAPH_PATHS = tuple(f"ComfyUI/{p}" for p in LOCAL_SUBGRAPH_PATHS)
CUSTOM_NODES_SNAPSHOT_PATH = "ComfyUI/custom_nodes_snapshot.yaml"
CUSTOM_NODES_SNAPSHOT_MAX_ATTEMPTS = 4
CUSTOM_NODES_SNAPSHOT_RETRY_DELAY_SECONDS = 5

_BACKUP_TASK_RETENTION_SECONDS = 300
_BACKUP_TERMINAL_STATUSES = {"completed", "cancelled", "failed"}
_BACKUP_IPC_DIR = os.path.join(tempfile.gettempdir(), "hf_downloader_backup_tasks")
_backup_tasks = {}
_backup_cancel_events = {}
_backup_tasks_lock = threading.Lock()
_backup_status_notifier = None


def _is_pid_alive(pid: int, updated_at: float | None = None) -> bool:
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.path.isdir("/proc"):
        return os.path.isdir(f"/proc/{pid}")
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except Exception:
            return False
    return bool(updated_at and (time.time() - float(updated_at)) < 3600)


def _is_external_task_cancelled(task_id: str) -> bool:
    if not task_id:
        return False
    try:
        return os.path.exists(os.path.join(_BACKUP_IPC_DIR, f"cancel_{task_id}"))
    except Exception:
        return False


def _persist_process_backup_tasks_locked() -> None:
    try:
        path = os.path.join(_BACKUP_IPC_DIR, f"{os.getpid()}.json")
        if not _backup_tasks:
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass
            return
        os.makedirs(_BACKUP_IPC_DIR, exist_ok=True)
        tmp_path = f"{path}.tmp.{threading.get_ident()}"
        payload = {
            "pid": os.getpid(),
            "updated_at": time.time(),
            "tasks": _backup_tasks,
        }
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp_path, path)
    except Exception:
        pass


def set_backup_status_notifier(callback) -> None:
    global _backup_status_notifier
    _backup_status_notifier = callback if callable(callback) else None


def _notify_backup_status_change(force: bool = False) -> None:
    notifier = _backup_status_notifier
    if callable(notifier):
        try:
            notifier(force=force)
        except Exception:
            pass


class BackupCancelledError(Exception):
    """Raised when a background backup upload or download task is cancelled."""


def _prune_old_backup_tasks_locked(now: float) -> None:
    to_delete = []
    for task_id, info in _backup_tasks.items():
        status = str(info.get("status") or "").strip().lower()
        finished_at = info.get("finished_at")
        if status in _BACKUP_TERMINAL_STATUSES and finished_at and (now - finished_at) > _BACKUP_TASK_RETENTION_SECONDS:
            to_delete.append(task_id)
    for task_id in to_delete:
        _backup_tasks.pop(task_id, None)
        _backup_cancel_events.pop(task_id, None)
        try:
            cancel_marker = os.path.join(_BACKUP_IPC_DIR, f"cancel_{task_id}")
            if os.path.exists(cancel_marker):
                os.remove(cancel_marker)
        except Exception:
            pass


def _register_backup_task(kind: str, folder: str, repo_name: str, total_files: int = 0, display_name: str = "") -> tuple[str, threading.Event]:
    now = time.time()
    prefix = "up" if kind == "backup_upload" else "dl"
    task_id = f"bkp_{prefix}_{int(now * 1000)}_{uuid.uuid4().hex[:6]}"
    ev = threading.Event()
    folder_label = str(folder or "").strip().replace("\\", "/") or "backup"
    display_label = str(display_name or "").strip() or folder_label
    with _backup_tasks_lock:
        _prune_old_backup_tasks_locked(now)
        _backup_tasks[task_id] = {
            "id": task_id,
            "kind": kind,
            "folder": folder_label,
            "display_name": display_label,
            "repo_name": str(repo_name or "").strip(),
            "status": "queued",
            "phase": "queued",
            "completed_files": 0,
            "total_files": int(total_files or 0),
            "error": None,
            "queued_at": now,
            "started_at": None,
            "updated_at": now,
            "finished_at": None,
        }
        _backup_cancel_events[task_id] = ev
        _persist_process_backup_tasks_locked()
    _notify_backup_status_change(force=True)
    return task_id, ev


def _register_or_reuse_backup_folder_task(
    kind: str,
    folder: str,
    repo_name: str,
    add_files: int = 0,
) -> tuple[str, threading.Event, int, int]:
    """Reuse an existing task for the same (kind, folder, repo_name) in this process if present."""
    now = time.time()
    folder_label = str(folder or "").strip().replace("\\", "/") or "backup"
    repo_clean = str(repo_name or "").strip()
    add_count = max(0, int(add_files or 0))
    with _backup_tasks_lock:
        _prune_old_backup_tasks_locked(now)
        for existing_id, info in _backup_tasks.items():
            if (
                info.get("kind") == kind
                and info.get("folder") == folder_label
                and info.get("repo_name") == repo_clean
            ):
                ev = _backup_cancel_events.get(existing_id)
                if ev is None:
                    ev = threading.Event()
                    _backup_cancel_events[existing_id] = ev
                base_completed = int(info.get("completed_files") or 0)
                new_total = int(info.get("total_files") or 0) + add_count
                status = str(info.get("status") or "").strip().lower()
                if status in ("cancelled", "cancelling") or _is_external_task_cancelled(existing_id):
                    ev.set()
                    return existing_id, ev, base_completed, new_total
                info["total_files"] = new_total
                info["status"] = "queued"
                info["phase"] = "queued"
                info["finished_at"] = None
                info["updated_at"] = now
                _persist_process_backup_tasks_locked()
                _notify_backup_status_change(force=True)
                return existing_id, ev, base_completed, new_total

    tid, ev = _register_backup_task(kind, folder_label, repo_clean, total_files=add_count)
    return tid, ev, 0, add_count


def _update_backup_task(task_id: str, fields: dict) -> None:
    if not task_id or not isinstance(fields, dict):
        return
    now = time.time()
    status_changed = False
    with _backup_tasks_lock:
        existing = _backup_tasks.get(task_id)
        if not existing:
            return
        if _is_external_task_cancelled(task_id):
            ev = _backup_cancel_events.get(task_id)
            if ev:
                ev.set()
        prev_status = existing.get("status")
        for key, value in fields.items():
            if value is not None:
                existing[key] = value
        existing["updated_at"] = now
        status_changed = ("status" in fields and fields.get("status") != prev_status)
        _persist_process_backup_tasks_locked()
    _notify_backup_status_change(force=status_changed)


def get_backup_tasks_snapshot() -> dict:
    now = time.time()
    with _backup_tasks_lock:
        _prune_old_backup_tasks_locked(now)
        snapshot = {task_id: dict(info) for task_id, info in _backup_tasks.items()}

    # Merge backup tasks registered by external processes (e.g. startup CLI restore)
    try:
        if os.path.isdir(_BACKUP_IPC_DIR):
            own_file = f"{os.getpid()}.json"
            for name in os.listdir(_BACKUP_IPC_DIR):
                if not name.endswith(".json") or name == own_file:
                    continue
                stem = name[:-5]
                if not stem.isdigit():
                    continue
                fpath = os.path.join(_BACKUP_IPC_DIR, name)
                try:
                    with open(fpath, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                ext_pid = data.get("pid")
                ext_tasks = data.get("tasks")
                if not isinstance(ext_tasks, dict):
                    continue
                pid_alive = _is_pid_alive(ext_pid, data.get("updated_at"))
                kept_any = False
                for tid, info in ext_tasks.items():
                    if not isinstance(info, dict):
                        continue
                    status = str(info.get("status") or "").strip().lower()
                    finished_at = info.get("finished_at")
                    if status in _BACKUP_TERMINAL_STATUSES:
                        if finished_at and (now - finished_at) > _BACKUP_TASK_RETENTION_SECONDS:
                            continue
                        kept_any = True
                        if tid not in snapshot:
                            snapshot[tid] = dict(info)
                    elif pid_alive:
                        kept_any = True
                        if tid not in snapshot:
                            entry = dict(info)
                            if _is_external_task_cancelled(tid):
                                entry["status"] = "cancelling"
                                entry["phase"] = "cancelling"
                            snapshot[tid] = entry
                if not kept_any and not pid_alive:
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass
    except Exception:
        pass

    return snapshot


def cancel_backup_task(task_id: str = "", cancel_all: bool = False) -> list[str]:
    now = time.time()
    cancelled_ids = []
    abort_transfer_needed = False
    target_id = str(task_id or "").strip()

    with _backup_tasks_lock:
        target_ids = list(_backup_tasks.keys()) if cancel_all else ([target_id] if target_id in _backup_tasks else [])
        for tid in target_ids:
            info = _backup_tasks.get(tid)
            if not info:
                continue
            status = str(info.get("status") or "").strip().lower()
            if status in _BACKUP_TERMINAL_STATUSES:
                continue
            ev = _backup_cancel_events.get(tid)
            if ev:
                ev.set()
            if status == "queued":
                info["status"] = "cancelled"
                info["phase"] = "cancelled"
                info["finished_at"] = now
            else:
                info["status"] = "cancelling"
                info["phase"] = "cancelling"
                abort_transfer_needed = True
            info["updated_at"] = now
            cancelled_ids.append(tid)
        if cancelled_ids:
            _persist_process_backup_tasks_locked()

    # Also signal cancellation to any live external process tasks
    try:
        if os.path.isdir(_BACKUP_IPC_DIR):
            own_file = f"{os.getpid()}.json"
            for name in os.listdir(_BACKUP_IPC_DIR):
                if not name.endswith(".json") or name == own_file:
                    continue
                stem = name[:-5]
                if not stem.isdigit():
                    continue
                fpath = os.path.join(_BACKUP_IPC_DIR, name)
                try:
                    with open(fpath, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                except Exception:
                    continue
                if not isinstance(data, dict) or not _is_pid_alive(data.get("pid"), data.get("updated_at")):
                    continue
                ext_tasks = data.get("tasks") or {}
                for tid, info in ext_tasks.items():
                    if not cancel_all and tid != target_id:
                        continue
                    if not isinstance(info, dict):
                        continue
                    status = str(info.get("status") or "").strip().lower()
                    if status in _BACKUP_TERMINAL_STATUSES:
                        continue
                    try:
                        os.makedirs(_BACKUP_IPC_DIR, exist_ok=True)
                        with open(os.path.join(_BACKUP_IPC_DIR, f"cancel_{tid}"), "w", encoding="utf-8") as cf:
                            cf.write("1")
                        if tid not in cancelled_ids:
                            cancelled_ids.append(tid)
                    except Exception:
                        pass
    except Exception:
        pass

    if abort_transfer_needed:
        try:
            from .downloader import abort_hf_transfer
            abort_hf_transfer()
        except Exception:
            pass

    if cancelled_ids:
        _notify_backup_status_change(force=True)

    return cancelled_ids


def _backup_folder_group_for_repo_file(repo_file: str) -> str:
    raw = str(repo_file or "").replace("\\", "/").strip()
    if raw.startswith("ComfyUI/"):
        raw = raw.split("ComfyUI/", 1)[1]
    parts = [p for p in raw.split("/") if p]
    if not parts:
        return "backup"
    if parts[0] == "models" and len(parts) >= 2:
        return f"models/{parts[1]}"
    return parts[0]


def _normalize_local_path(path: str) -> str:
    """Normalize a local ComfyUI-relative path and reject traversal."""
    parts = []
    for part in str(path or "").replace("\\", "/").split("/"):
        part = part.strip()
        if not part or part == ".":
            continue
        if part == "..":
            raise ValueError(f"Invalid path segment '..' in '{path}'")
        parts.append(part)
    return "/".join(parts)


def _normalize_repo_path(path: str) -> str:
    """Normalize a repo path and enforce ComfyUI prefix."""
    clean = _normalize_local_path(path)
    if not clean:
        return "ComfyUI"
    if clean == "ComfyUI" or clean.startswith("ComfyUI/"):
        return clean
    return f"ComfyUI/{clean}"


def _to_os_path(path: str) -> str:
    """Convert a normalized '/' path to an OS-native path relative to ComfyUI root."""
    if not path:
        return path
    norm = os.path.normpath(path.replace("/", os.sep))
    if os.path.isabs(norm):
        return norm
    return os.path.join(get_comfy_root(), norm)


def _is_placeholder_model_file(filename: str) -> bool:
    if not filename:
        return False
    return bool(PLACEHOLDER_MODEL_FILE_RE.match(filename.strip().lower()))


def _is_settings_file_path(path: str) -> bool:
    normalized = _normalize_local_path(path).lower()
    return normalized.endswith("comfy.settings.json")


def _is_transient_custom_nodes_snapshot_error(message: str) -> bool:
    lowered = str(message or "").lower()
    return (
        "cm-cli" in lowered and "not available" in lowered
    ) or "comfyui-manager not found" in lowered


def _find_manager_cli_script(comfy_dir: str) -> str:
    custom_nodes_dir = os.path.join(comfy_dir, "custom_nodes")
    candidates = [
        os.path.join(custom_nodes_dir, "ComfyUI-Manager", "cm-cli.py"),
        os.path.join(custom_nodes_dir, "comfyui-manager", "cm-cli.py"),
    ]

    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate

    if os.path.isdir(custom_nodes_dir):
        for name in os.listdir(custom_nodes_dir):
            node_dir = os.path.join(custom_nodes_dir, name)
            script_path = os.path.join(node_dir, "cm-cli.py")
            if os.path.isfile(script_path) and "manager" in name.lower():
                return script_path

    try:
        dist = metadata.distribution("comfyui-manager")
        for file in dist.files or []:
            if os.path.basename(str(file)) != "cm-cli.py":
                continue
            candidate = os.fspath(dist.locate_file(file))
            if os.path.isfile(candidate):
                return candidate
    except metadata.PackageNotFoundError:
        pass
    except Exception:
        pass

    raise RuntimeError("ComfyUI-Manager cm-cli.py could not be located")


def _parse_repo_name(repo_name_or_link: str) -> str:
    try:
        parsed = parse_link(repo_name_or_link)
        return parsed.get("repo", repo_name_or_link)
    except Exception:
        return repo_name_or_link


def _settings_file_exists(path: str = "user/default/comfy.settings.json") -> bool:
    try:
        return os.path.isfile(_to_os_path(_normalize_local_path(path)))
    except Exception:
        return False


def _get_local_files(path: str, include_hidden: bool = True) -> list:
    """
    Return local file paths relative to ComfyUI root.
    If path is a file, returns [path]. If it's a folder, returns all files recursively.
    """
    rel = _normalize_local_path(path)
    if not rel:
        return []

    comfy_root = get_comfy_root()
    abs_path = _to_os_path(rel)

    search_paths = []
    if os.path.exists(abs_path):
        search_paths.append(abs_path)

    # Check if rel corresponds to a model base type (e.g. 'models/checkpoints' -> base_type 'checkpoints')
    if rel.startswith("models/"):
        base_type = rel[len("models/"):].split("/")[0]
        try:
            import folder_paths
            if hasattr(folder_paths, "get_folder_paths"):
                fp_paths = folder_paths.get_folder_paths(base_type) or []
                for p in fp_paths:
                    p_abs = os.path.abspath(p)
                    if p_abs not in search_paths and os.path.isdir(p_abs):
                        search_paths.append(p_abs)
        except Exception:
            pass

    if not search_paths:
        return []

    files = []
    seen = set()
    for s_path in search_paths:
        if os.path.isfile(s_path):
            rel_file = _normalize_local_path(os.path.relpath(s_path, comfy_root))
            if rel_file not in seen:
                seen.add(rel_file)
                files.append(rel_file)
        elif os.path.isdir(s_path):
            for root, _, names in os.walk(s_path):
                for name in names:
                    if (not include_hidden) and name.startswith("."):
                        continue
                    full = os.path.join(root, name)
                    # If file is inside s_path, format relative path as <rel>/<subpath>
                    rel_sub = os.path.relpath(full, s_path).replace("\\", "/")
                    formatted_rel = _normalize_local_path(f"{rel}/{rel_sub}")
                    if formatted_rel not in seen:
                        seen.add(formatted_rel)
                        files.append(formatted_rel)

    return files


def _filter_real_model_files(files: list) -> list:
    """Drop placeholder marker files (for example, put_model_here.txt)."""
    return [f for f in files if not _is_placeholder_model_file(os.path.basename(f))]


def _order_model_folders(folders: list) -> list:
    unique = sorted(set(folders))
    if "loras" in unique:
        return ["loras"] + [f for f in unique if f != "loras"]
    return unique


def _make_tree_node(node_id: str, label: str, node_type: str, selectable=False, default_checked=False, action=None, children=None):
    return {
        "id": node_id,
        "label": label,
        "node_type": node_type,
        "selectable": bool(selectable),
        "default_checked": bool(default_checked),
        "action": action,
        "children": children or []
    }


def _build_path_tree(side: str, base_path: str, rel_files: list, default_checked=False) -> list:
    """
    Build nested folder/file nodes from files relative to base_path.
    rel_files: list like ["a.txt", "dir/b.txt"].
    """
    tree = {"dirs": {}, "files": set()}
    for rel in rel_files:
        clean = _normalize_local_path(rel)
        if not clean:
            continue
        parts = clean.split("/")
        current = tree
        for idx, part in enumerate(parts):
            is_last = idx == len(parts) - 1
            if is_last:
                current["files"].add(part)
            else:
                current = current["dirs"].setdefault(part, {"dirs": {}, "files": set()})

    def recurse(branch: dict, current_path: str) -> list:
        nodes = []
        for dirname in sorted(branch["dirs"].keys()):
            folder_path = f"{current_path}/{dirname}" if current_path else dirname
            children = recurse(branch["dirs"][dirname], folder_path)
            nodes.append(_make_tree_node(
                node_id=f"{side}:folder:{folder_path}",
                label=dirname,
                node_type="folder",
                selectable=True,
                default_checked=default_checked,
                action={"kind": "path", "path": folder_path, "entry_type": "folder"},
                children=children
            ))
        for filename in sorted(branch["files"]):
            file_path = f"{current_path}/{filename}" if current_path else filename
            nodes.append(_make_tree_node(
                node_id=f"{side}:file:{file_path}",
                label=filename,
                node_type="file",
                selectable=True,
                default_checked=default_checked,
                action={"kind": "path", "path": file_path, "entry_type": "file"},
                children=[]
            ))
        return nodes

    return recurse(tree, _normalize_local_path(base_path))


def _empty_panel_structure(side: str) -> list:
    defaults = [
        ("Settings", False),
        ("Custom Nodes", side == "local"),
        ("Workflows", side == "local"),
        ("Subgraphs", side == "local"),
        ("Input", False),
        ("Output", False),
    ]
    return [
        _make_tree_node(
            node_id=f"{side}:category:{label.lower().replace(' ', '_')}",
            label=label,
            node_type="category",
            selectable=False,
            default_checked=checked,
            action=None,
            children=[]
        )
        for label, checked in defaults
    ]


def _safe_yaml_load(path: str):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _snapshot_file_key(entry) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        if "path" in entry:
            return str(entry["path"])
        if "filename" in entry:
            return str(entry["filename"])
        if "name" in entry:
            return str(entry["name"])
        return json.dumps(entry, sort_keys=True)
    return str(entry)


def _snapshot_git_label(repo_url: str, node_data) -> str:
    if isinstance(node_data, dict):
        label = node_data.get("title") or node_data.get("name")
        if label:
            return str(label)
    cleaned = repo_url.rstrip("/").rsplit("/", 1)[-1]
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned or repo_url


def _extract_snapshot_entries(snapshot_data: dict) -> list:
    entries = []

    git_nodes = snapshot_data.get("git_custom_nodes", {}) or {}
    if isinstance(git_nodes, dict):
        for repo_url, node_data in git_nodes.items():
            entries.append({
                "node_type": "git",
                "key": str(repo_url),
                "label": _snapshot_git_label(str(repo_url), node_data)
            })

    cnr_nodes = snapshot_data.get("cnr_custom_nodes", {}) or {}
    if isinstance(cnr_nodes, dict):
        for node_name, version in cnr_nodes.items():
            label = str(node_name)
            if version not in (None, "", {}):
                label = f"{label} ({version})"
            entries.append({
                "node_type": "cnr",
                "key": str(node_name),
                "label": label
            })

    file_nodes = snapshot_data.get("file_custom_nodes", []) or []
    if isinstance(file_nodes, list):
        for entry in file_nodes:
            key = _snapshot_file_key(entry)
            label = os.path.basename(key) or key
            entries.append({
                "node_type": "file",
                "key": key,
                "label": label
            })

    entries.sort(key=lambda item: item["label"].lower())
    return entries


def _filter_snapshot_entries(snapshot_data: dict, selected_entries: set) -> dict:
    """
    Keep only selected custom-node entries from snapshot_data.
    selected_entries: set of tuples {(node_type, key), ...}
    """
    kept = copy.deepcopy(snapshot_data or {})
    kept.setdefault("comfyui", snapshot_data.get("comfyui", "") if isinstance(snapshot_data, dict) else "")
    kept.setdefault("pips", {})

    git_nodes = snapshot_data.get("git_custom_nodes", {}) if isinstance(snapshot_data, dict) else {}
    if isinstance(git_nodes, dict):
        kept["git_custom_nodes"] = {
            k: v for k, v in git_nodes.items()
            if ("git", str(k)) in selected_entries
        }
    else:
        kept["git_custom_nodes"] = {}

    cnr_nodes = snapshot_data.get("cnr_custom_nodes", {}) if isinstance(snapshot_data, dict) else {}
    if isinstance(cnr_nodes, dict):
        kept["cnr_custom_nodes"] = {
            k: v for k, v in cnr_nodes.items()
            if ("cnr", str(k)) in selected_entries
        }
    else:
        kept["cnr_custom_nodes"] = {}

    file_nodes = snapshot_data.get("file_custom_nodes", []) if isinstance(snapshot_data, dict) else []
    if isinstance(file_nodes, list):
        kept["file_custom_nodes"] = [
            entry for entry in file_nodes
            if ("file", _snapshot_file_key(entry)) in selected_entries
        ]
    else:
        kept["file_custom_nodes"] = []

    return kept


def _remove_snapshot_entries(snapshot_data: dict, removed_entries: set) -> dict:
    """Remove selected entries from snapshot_data."""
    existing = _extract_snapshot_entries(snapshot_data or {})
    keep_entries = {
        (entry["node_type"], entry["key"])
        for entry in existing
        if (entry["node_type"], entry["key"]) not in removed_entries
    }
    return _filter_snapshot_entries(snapshot_data, keep_entries)


def _snapshot_has_entries(snapshot_data: dict) -> bool:
    if not isinstance(snapshot_data, dict):
        return False
    if snapshot_data.get("git_custom_nodes"):
        return True
    if snapshot_data.get("cnr_custom_nodes"):
        return True
    if snapshot_data.get("file_custom_nodes"):
        return True
    return False


SECRET_SETTINGS_KEYS = ("downloader.hf_token", "downloader.civitai_api_key")


def _copy_settings_without_token(src_file: str, temp_dir: str) -> str:
    dst_file = os.path.join(temp_dir, os.path.basename(src_file))
    shutil.copy2(src_file, dst_file)
    try:
        with open(dst_file, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            removed = False
            for secret_key in SECRET_SETTINGS_KEYS:
                if secret_key in data:
                    del data[secret_key]
                    removed = True
            if removed:
                with open(dst_file, "w", encoding="utf-8") as handle:
                    json.dump(data, handle, indent=2)
    except Exception as e:
        print(f"[WARNING] Failed to sanitize settings file '{src_file}': {e}")
    return dst_file

def _get_candidate_settings_paths() -> list[str]:
    candidates = []
    try:
        import folder_paths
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


def get_token_and_size_limit():
    """
    Load the Hugging Face token and backup file size limit from comfy.settings.json.
    If not found or empty, fall back to the HF_TOKEN environment variable and default size limit 5.
    """
    settings = _load_comfy_settings_dict()
    token = settings.get("downloader.hf_token", "").strip()
    size_limit_gb = None
    size_raw = settings.get("downloaderbackup.file_size_limit")
    if size_raw is not None:
        try:
            size_limit_gb = float(size_raw)
        except Exception:
            pass

    if not token:
        token = os.getenv("HF_TOKEN", "").strip()
    if size_limit_gb is None:
        size_limit_gb = 5.0
    return (token if token else None), size_limit_gb


def _copy_and_strip_token(src_folder, temp_dir):
    """
    Copy src_folder to temp_dir, removing 'downloader.hf_token' from any comfy.settings.json found.
    Also migrates ComfyUI-Manager legacy paths to the new structure.
    Returns the path to the copied folder.
    """
    dst_folder = os.path.join(temp_dir, os.path.basename(src_folder))
    shutil.copytree(src_folder, dst_folder)

    # Migrate legacy ComfyUI-Manager path if it exists:
    # user/default/ComfyUI-Manager -> user/__manager
    legacy_mgr = os.path.join(dst_folder, "default", "ComfyUI-Manager")
    new_mgr = os.path.join(dst_folder, "__manager")
    
    if os.path.exists(legacy_mgr):
        print(f"[INFO] Migrating legacy ComfyUI-Manager path in backup: {legacy_mgr} -> {new_mgr}")
        if os.path.exists(new_mgr):
             # If both exist, merge legacy into new (new takes precedence for conflicts)
             _safe_move_or_copy(legacy_mgr, new_mgr)
             shutil.rmtree(legacy_mgr)
        else:
             shutil.move(legacy_mgr, new_mgr)

        # Cleanup empty default folder if it was only holding ComfyUI-Manager
        default_dir = os.path.join(dst_folder, "default")
        if os.path.exists(default_dir) and not os.listdir(default_dir):
            os.rmdir(default_dir)

    for root, _, files in os.walk(dst_folder):
        for fname in files:
            if fname == "comfy.settings.json":
                fpath = os.path.join(root, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        stripped_keys = [k for k in SECRET_SETTINGS_KEYS if k in data]
                        if stripped_keys:
                            for k in stripped_keys:
                                del data[k]
                            with open(fpath, "w", encoding="utf-8") as f:
                                json.dump(data, f, indent=2)
                            print(f"[INFO] Stripped {', '.join(stripped_keys)} from {fpath}")
                except Exception as e:
                    print(f"[WARNING] Could not clean token from {fpath}: {e}")
    return dst_folder

def _move_big_files(root_dir, size_limit_gb):
    """
    Move files larger than size_limit_gb into a .skipbigtmp subfolder within their parent directory.
    Returns a list of (original_path, skip_path) tuples for restoration.
    """
    moved = []
    for dirpath, _, files in os.walk(root_dir):
        for fname in files:
            fpath = os.path.join(dirpath, fname)
            try:
                if os.path.getsize(fpath) > size_limit_gb * 1024 ** 3:
                    skip_dir = os.path.join(dirpath, ".skipbigtmp")
                    os.makedirs(skip_dir, exist_ok=True)
                    skip_path = os.path.join(skip_dir, fname)
                    shutil.move(fpath, skip_path)
                    moved.append((fpath, skip_path))
                    print(f"[INFO] Temporarily moved big file '{fpath}' to '{skip_path}'")
            except Exception as e:
                print(f"[WARNING] Could not check/move '{fpath}': {e}")
    return moved

def _restore_big_files(moved):
    """
    Move files back from .skipbigtmp to their original location and remove empty .skipbigtmp folders.
    """
    for orig, skip in moved:
        try:
            shutil.move(skip, orig)
            print(f"[INFO] Restored big file '{orig}'")
        except Exception as e:
            print(f"[WARNING] Could not restore '{orig}': {e}")
    # Remove empty .skipbigtmp folders
    skip_dirs = set(os.path.dirname(skip) for _, skip in moved)
    for d in skip_dirs:
        try:
            if os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
        except Exception:
            pass

def _retry_upload(api, upload_path, repo_name, token, path_in_repo, ignore_patterns=None, max_retries=3, initial_delay=1, cancel_check=None):
    """Helper function to retry uploads with exponential backoff"""
    delay = initial_delay
    last_error = None
    
    for attempt in range(max_retries):
        if cancel_check and cancel_check():
            raise BackupCancelledError("Backup upload cancelled")
        try:
            # Handle single file vs directory upload differently
            if os.path.isfile(upload_path):
                api.upload_file(
                    path_or_fileobj=upload_path,
                    path_in_repo=path_in_repo,
                    repo_id=repo_name,
                    token=token
                )
            else:
                kwargs = {
                    "folder_path": upload_path,
                    "repo_id": repo_name,
                    "token": token,
                    "path_in_repo": path_in_repo
                }
                if ignore_patterns:
                    kwargs["ignore_patterns"] = ignore_patterns
                api.upload_folder(**kwargs)
            if cancel_check and cancel_check():
                raise BackupCancelledError("Backup upload cancelled")
            return True
        except BackupCancelledError:
            raise
        except Exception as e:
            if cancel_check and cancel_check():
                raise BackupCancelledError("Backup upload cancelled")
            last_error = e
            if attempt < max_retries - 1:
                print(f"[WARNING] Upload attempt {attempt + 1} failed: {str(e)}")
                print(f"[INFO] Retrying in {delay} seconds...")
                sleep_end = time.time() + delay
                while time.time() < sleep_end:
                    if cancel_check and cancel_check():
                        raise BackupCancelledError("Backup upload cancelled")
                    time.sleep(min(0.2, max(0.0, sleep_end - time.time())))
                delay *= 2
            
    raise RuntimeError(f"Upload failed after {max_retries} attempts. Last error: {str(last_error)}")

def find_comfy_root() -> str:
    """
    Dynamically locate the ComfyUI root directory.
    Returns the path to the ComfyUI root directory.
    """
    return get_comfy_root()

def _read_git_dir(repo_path: str) -> str | None:
    dot_git = os.path.join(repo_path, ".git")
    if os.path.isdir(dot_git):
        return dot_git
    if os.path.isfile(dot_git):
        try:
            with open(dot_git, "r", encoding="utf-8", errors="ignore") as f:
                first_line = f.readline().strip()
            if first_line.lower().startswith("gitdir:"):
                rel_dir = first_line.split(":", 1)[1].strip()
                resolved = os.path.normpath(os.path.join(repo_path, rel_dir))
                if os.path.isdir(resolved):
                    return resolved
        except Exception:
            pass
    return None


def _read_git_commit_hash(repo_path: str) -> str:
    git_dir = _read_git_dir(repo_path)
    if not git_dir:
        return ""
    head_file = os.path.join(git_dir, "HEAD")
    if not os.path.isfile(head_file):
        return ""
    try:
        with open(head_file, "r", encoding="utf-8", errors="ignore") as f:
            head_val = f.read().strip()
        if not head_val.startswith("ref:"):
            return head_val
        ref_rel = head_val.split(":", 1)[1].strip().lstrip("/")
        ref_path = os.path.join(git_dir, *ref_rel.split("/"))
        if os.path.isfile(ref_path):
            with open(ref_path, "r", encoding="utf-8", errors="ignore") as rf:
                return rf.read().strip()
        packed_refs = os.path.join(git_dir, "packed-refs")
        if os.path.isfile(packed_refs):
            with open(packed_refs, "r", encoding="utf-8", errors="ignore") as pf:
                for line in pf:
                    line = line.strip()
                    if not line or line.startswith("#") or line.startswith("^"):
                        continue
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] == ref_rel:
                        return parts[0]
    except Exception:
        pass
    return ""


def _read_git_remote_url(repo_path: str) -> str:
    git_dir = _read_git_dir(repo_path)
    if not git_dir:
        return ""
    config_file = os.path.join(git_dir, "config")
    if not os.path.isfile(config_file):
        return ""
    try:
        parser = configparser.ConfigParser(strict=False)
        parser.read(config_file, encoding="utf-8")
        for section in ('remote "origin"',):
            if parser.has_section(section) and parser.has_option(section, "url"):
                return parser.get(section, "url").strip()
        for section in parser.sections():
            if section.startswith("remote ") and parser.has_option(section, "url"):
                return parser.get(section, "url").strip()
    except Exception:
        pass
    return ""


def _read_pyproject_cnr_info(node_dir: str) -> tuple[str, str] | None:
    pyproject_path = os.path.join(node_dir, "pyproject.toml")
    if not os.path.isfile(pyproject_path):
        return None
    try:
        with open(pyproject_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        name_match = re.search(r'(?m)^\s*name\s*=\s*["\']([^"\']+)["\']', text)
        ver_match = re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']', text)
        if name_match and ver_match:
            return name_match.group(1).strip(), ver_match.group(1).strip()
    except Exception:
        pass
    return None


def _backup_custom_nodes(target_dir: str):
    """
    Create a snapshot of installed custom nodes in pure Python without spawning subprocesses.
    Returns the path to the snapshot file and temp dir.
    """
    temp_dir = tempfile.mkdtemp(prefix="comfyui_nodes_snapshot_")

    try:
        comfy_dir = get_comfy_root()
        custom_nodes_dir = os.path.join(comfy_dir, "custom_nodes")
        if not os.path.isdir(custom_nodes_dir):
            raise RuntimeError(f"Could not locate custom_nodes folder in ComfyUI root directory '{comfy_dir}'")

        comfyui_hash = _read_git_commit_hash(comfy_dir)
        git_custom_nodes = {}
        cnr_custom_nodes = {}
        file_custom_nodes = []

        entries = []
        for name in sorted(os.listdir(custom_nodes_dir)):
            if name in (".disabled", "__pycache__", ".DS_Store"):
                continue
            entries.append((os.path.join(custom_nodes_dir, name), name.endswith(".disabled")))

        disabled_dir = os.path.join(custom_nodes_dir, ".disabled")
        if os.path.isdir(disabled_dir):
            for name in sorted(os.listdir(disabled_dir)):
                if name in ("__pycache__", ".DS_Store"):
                    continue
                entries.append((os.path.join(disabled_dir, name), True))

        for fullpath, is_disabled in entries:
            name = os.path.basename(fullpath)
            if os.path.isdir(fullpath):
                remote_url = _read_git_remote_url(fullpath)
                if remote_url:
                    if remote_url.endswith("/"):
                        remote_url = remote_url[:-1]
                    commit_hash = _read_git_commit_hash(fullpath)
                    git_custom_nodes[remote_url] = {
                        "hash": commit_hash,
                        "disabled": bool(is_disabled),
                    }
                    continue

                cnr_info = _read_pyproject_cnr_info(fullpath)
                if cnr_info and not is_disabled:
                    node_id, node_ver = cnr_info
                    cnr_custom_nodes[node_id] = node_ver
            elif name.endswith(".py") or name.endswith(".py.disabled"):
                file_custom_nodes.append({
                    "filename": name,
                    "disabled": bool(is_disabled or name.endswith(".py.disabled")),
                })

        cleaned_data = {
            "comfyui": comfyui_hash,
            "git_custom_nodes": git_custom_nodes,
            "cnr_custom_nodes": cnr_custom_nodes,
            "file_custom_nodes": file_custom_nodes,
            "pips": {},  # Explicitly empty dictionary
        }

        snapshot_dest = os.path.join(temp_dir, "custom_nodes_snapshot.yaml")
        with open(snapshot_dest, "w", encoding="utf-8") as f:
            yaml.safe_dump(cleaned_data, f, sort_keys=False, allow_unicode=True, default_flow_style=False)

        with open(snapshot_dest, "r", encoding="utf-8") as f:
            verify_data = yaml.safe_load(f)
            if verify_data.get("pips", None) != {}:
                raise RuntimeError("Failed to clean pips section in the snapshot file")

        print(f"[INFO] Created and verified cleaned nodes snapshot at '{snapshot_dest}'")
        print("[DEBUG] Snapshot structure:")
        print(f"- git_custom_nodes: {len(cleaned_data['git_custom_nodes'])} entries")
        print(f"- cnr_custom_nodes: {len(cleaned_data['cnr_custom_nodes'])} entries")
        print(f"- file_custom_nodes: {len(cleaned_data['file_custom_nodes'])} entries")
        print("- pips: verified empty dictionary")

        return snapshot_dest, temp_dir

    except Exception as e:
        print(f"[WARNING] Failed to create nodes snapshot: {str(e)}")
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise

def _restore_custom_nodes_from_snapshot(snapshot_file: str):
    """
    Safely stages custom nodes snapshot into ComfyUI-Manager's snapshots directory.
    Prevents arbitrary remote execution (RCE) by avoiding unauthorized git clone / subprocess execution.
    Users can safely review and apply the snapshot in ComfyUI-Manager.
    """
    comfy_dir = get_comfy_root()
    snapshot_targets = [
        os.path.join(comfy_dir, "user", "__manager", "snapshots"),
        os.path.join(comfy_dir, "custom_nodes", "ComfyUI-Manager", "snapshots")
    ]
    saved_paths = []
    base_name = os.path.basename(snapshot_file)
    if not base_name.endswith((".yaml", ".yml", ".json")):
        base_name = "restored_custom_nodes_snapshot.yaml"

    for target_dir in snapshot_targets:
        try:
            os.makedirs(target_dir, exist_ok=True)
            dst = os.path.join(target_dir, base_name)
            shutil.copy2(snapshot_file, dst)
            saved_paths.append(dst)
            print(f"[INFO] Saved custom nodes snapshot to: {dst}")
        except Exception as e:
            print(f"[DEBUG] Could not save snapshot to {target_dir}: {e}")

    print("[INFO] Custom nodes snapshot safely saved. To install or restore these nodes, open ComfyUI-Manager -> Snapshot Manager and click Restore.")

def _copy_and_restore_token(src_folder, temp_dir):
    """
    Copy src_folder to temp_dir, ensuring 'downloader.hf_token' in comfy.settings.json is preserved.
    Returns the path to the copied folder.
    """
    dst_folder = os.path.join(temp_dir, os.path.basename(src_folder))
    shutil.copytree(src_folder, dst_folder)
    for root, _, files in os.walk(dst_folder):
        for fname in files:
            if fname == "comfy.settings.json":
                fpath = os.path.join(root, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    original_token = data.get("downloader.hf_token")
                    if original_token:
                        print(f"[INFO] Preserving downloader.hf_token in {fpath}")
                    else:
                        print(f"[INFO] No downloader.hf_token found in {fpath}")
                except Exception as e:
                    print(f"[WARNING] Could not process token in {fpath}: {e}")
    return dst_folder

def create_hf_backup_repo(repo_name_or_link: str) -> str:
    """
    Creates a new private Hugging Face repository for backups.
    """
    token, _ = get_token_and_size_limit()
    if not token:
        raise ValueError("Hugging Face token not found. Please create a token with 'Write' permissions at https://huggingface.co/settings/tokens and set it in ComfyUI settings.")

    try:
        api = HfApi(token=token)
        repo_id = _parse_repo_name(repo_name_or_link)
        
        # If the repository ID doesn't contain a namespace (e.g. 'my-backup'),
        # resolve it dynamically using whoami() so it becomes 'username/my-backup'
        if "/" not in repo_id:
            try:
                user_info = api.whoami(token=token)
                username = user_info.get("name")
                if username:
                    repo_id = f"{username}/{repo_id}"
            except Exception as e:
                print(f"[WARNING] Failed to fetch Hugging Face username using whoami: {e}")

        # Create repo (exist_ok=True just in case it already exists but we want to make sure we have access)
        api.create_repo(repo_id=repo_id, repo_type="model", exist_ok=True, private=True, token=token)
        return repo_id
    except Exception as e:
        error_msg = str(e)
        if "401" in error_msg or "403" in error_msg or "Unauthorized" in error_msg or "Forbidden" in error_msg:
            raise ValueError(f"Permission denied. Your Hugging Face token may be invalid or missing 'Write' permissions.\n\nPlease create a new token with 'Write' permissions at https://huggingface.co/settings/tokens and set it in ComfyUI settings.")
        else:
            raise ValueError(f"Failed to create repository: {error_msg}")

def backup_to_huggingface(repo_name_or_link, folders, size_limit_gb=None, on_backup_start=None, on_backup_progress=None, *args, **kwargs):
    """
    Backup specified folders to a Hugging Face repository under a single 'ComfyUI' root.
    Uses retry logic for better reliability.
    
    Args:
        repo_name_or_link: Repository name or link
        folders: List of folders to backup
        size_limit_gb: Maximum size in GB for individual files to backup (overrides settings)
        on_backup_start(): Called when backup starts 
        on_backup_progress(folder, progress_pct): Called during backup with current folder and progress
    """
    token, default_size_limit = get_token_and_size_limit()
    if not token:
        raise ValueError("Hugging Face token not found. Please set it in the settings.")
    api = HfApi(token=token)

    # Use provided size_limit_gb if set, otherwise use the one from settings
    size_limit_gb = size_limit_gb if size_limit_gb is not None else default_size_limit

    if on_backup_start:
        try:
            on_backup_start()
        except Exception as e:
            print(f"[WARNING] Backup start callback failed: {e}")

    repo_name = _parse_repo_name(repo_name_or_link)

    temp_dirs = []
    moved_big_files = []
    registered_tasks = []
    for folder_raw in folders or []:
        folder_candidate = str(folder_raw or "").strip()
        if not folder_candidate or not os.path.exists(folder_candidate):
            continue
        norm_folder = os.path.normpath(folder_candidate)
        if os.path.isabs(norm_folder):
            try:
                display_rel = os.path.relpath(norm_folder, os.getcwd())
            except ValueError:
                path_parts = norm_folder.strip(os.sep).split(os.sep)
                if "models" in path_parts:
                    models_idx = path_parts.index("models")
                    display_rel = os.path.join(*path_parts[models_idx:])
                else:
                    display_rel = os.path.basename(norm_folder)
        else:
            display_rel = norm_folder
        display_label = _normalize_local_path(display_rel) or os.path.basename(norm_folder) or "backup"
        task_id, cancel_event = _register_backup_task("backup_upload", display_label, repo_name)
        registered_tasks.append((norm_folder, display_rel, task_id, cancel_event))

    try:
        total_folders = len(registered_tasks)
        for i, (folder, path_in_repo, task_id, cancel_event) in enumerate(registered_tasks, 1):
            if cancel_event.is_set():
                _update_backup_task(task_id, {
                    "status": "cancelled",
                    "phase": "cancelled",
                    "finished_at": time.time(),
                })
                continue

            _update_backup_task(task_id, {
                "status": "uploading",
                "phase": "uploading",
                "started_at": time.time(),
            })

            normalized_folder = _normalize_local_path(folder)
            is_user_dir = os.path.isdir(folder) and (
                folder == "user" or folder.startswith("user" + os.sep)
            )
            # Keep snapshot behavior for the custom_nodes root only.
            # Subfolders are uploaded as normal paths so users can select specific nodes.
            is_custom_nodes_root = normalized_folder == "custom_nodes"
            is_settings_file = os.path.isfile(folder) and _is_settings_file_path(folder)
            upload_path = folder
            temp_dir = None

            # Handle special cases: user folder and custom_nodes
            if is_user_dir:
                temp_dir = tempfile.mkdtemp(prefix="comfyui_user_strip_")
                upload_path = _copy_and_strip_token(folder, temp_dir)
                temp_dirs.append(temp_dir)
                print(f"[INFO] Created sanitized copy of '{folder}' at '{upload_path}' for upload.")
            elif is_custom_nodes_root:
                # Prefer the compact snapshot export, but fall back to a raw folder backup
                # when ComfyUI-Manager snapshot export is unavailable.
                try:
                    snapshot_file, temp_dir = _backup_custom_nodes(folder)
                except Exception as e:
                    print(f"[WARNING] Could not create custom nodes snapshot for '{folder}': {e}")
                    print("[WARNING] Falling back to uploading the raw 'custom_nodes' folder.")
                else:
                    temp_dirs.append(temp_dir)
                    print(f"[INFO] Created nodes snapshot at '{snapshot_file}'")
                    try:
                        _retry_upload(
                            api=api,
                            upload_path=snapshot_file,
                            repo_name=repo_name,
                            token=token,
                            path_in_repo=CUSTOM_NODES_SNAPSHOT_PATH,
                            cancel_check=cancel_event.is_set,
                        )
                        _update_backup_task(task_id, {
                            "status": "completed",
                            "phase": "completed",
                            "finished_at": time.time(),
                        })
                        print(f"[INFO] Upload of nodes snapshot complete.")
                    except BackupCancelledError:
                        _update_backup_task(task_id, {
                            "status": "cancelled",
                            "phase": "cancelled",
                            "finished_at": time.time(),
                        })
                        print(f"[INFO] Cancelled upload of custom_nodes snapshot.")
                    except Exception as e:
                        _update_backup_task(task_id, {
                            "status": "failed",
                            "phase": "failed",
                            "error": str(e),
                            "finished_at": time.time(),
                        })
                        raise
                    continue
            elif is_settings_file:
                temp_dir = tempfile.mkdtemp(prefix="comfyui_settings_strip_")
                upload_path = _copy_settings_without_token(folder, temp_dir)
                temp_dirs.append(temp_dir)
                print(f"[INFO] Created sanitized settings copy at '{upload_path}' for upload.")

            print(f"[INFO] Uploading '{upload_path}' to repo '{repo_name}' with path '{path_in_repo}'...")
            print(f"[INFO] Upload started. File size limit: {size_limit_gb} GB. Check the console for status updates.")

            if on_backup_progress:
                try:
                    on_backup_progress(path_in_repo, (i / total_folders) * 100)
                except Exception as e:
                    print(f"[WARNING] Progress callback failed: {e}")

            # Move big files to .skipbigtmp folders
            folder_moved = _move_big_files(upload_path, size_limit_gb)
            moved_big_files.extend(folder_moved)

            try:
                _retry_upload(
                    api=api,
                    upload_path=upload_path,
                    repo_name=repo_name,
                    token=token,
                    path_in_repo=os.path.join("ComfyUI", path_in_repo),
                    ignore_patterns=["**/.cache/**", "**/.cache*", ".cache", ".cache*", "**/.skipbigtmp/**", ".skipbigtmp/"],
                    cancel_check=cancel_event.is_set,
                )
                _update_backup_task(task_id, {
                    "status": "completed",
                    "phase": "completed",
                    "finished_at": time.time(),
                })
                print(f"[INFO] Upload of '{upload_path}' complete.")
            except BackupCancelledError:
                _update_backup_task(task_id, {
                    "status": "cancelled",
                    "phase": "cancelled",
                    "finished_at": time.time(),
                })
                print(f"[INFO] Upload cancelled for '{path_in_repo}'.")
                continue
            except Exception as e:
                _update_backup_task(task_id, {
                    "status": "failed",
                    "phase": "failed",
                    "error": str(e),
                    "finished_at": time.time(),
                })
                print(f"[ERROR] Upload failed for '{upload_path}': {str(e)}")
                if "Stream" in str(e) and "reset by remote peer" in str(e):
                    print("[INFO] This appears to be a connection issue. You may want to:")
                    print("1. Check your internet connection")
                    print("2. Try uploading fewer/smaller files at once")
                    print("3. Ensure you have sufficient permissions on Hugging Face")
                raise
    except Exception as e:
        now = time.time()
        for _, _, tid, _ in registered_tasks:
            snap = get_backup_tasks_snapshot().get(tid, {})
            if snap.get("status") in ("queued", "uploading", "cancelling"):
                _update_backup_task(tid, {
                    "status": "failed",
                    "phase": "failed",
                    "error": str(e),
                    "finished_at": now,
                })
        print(f"[ERROR] Backup failed: {e}")
        raise
    finally:
        # Restore moved files even if upload failed
        _restore_big_files(moved_big_files)
        for temp_dir in temp_dirs:
            shutil.rmtree(temp_dir, ignore_errors=True)
            print(f"[INFO] Removed temporary sanitized folder '{temp_dir}'.")

def _safe_move_or_copy(src, dst):
    """Helper to move files when possible, fall back to copy if on different devices"""
    try:
        # Try to move first (more efficient)
        shutil.move(src, dst)
    except OSError:
        # If move fails (e.g., across devices), fall back to copy
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)

def _extract_custom_nodes_archive(src_file, target_dir):
    """
    Safely extract custom_nodes.zip to the target directory with Zip Slip protection.
    """
    custom_nodes_dir = os.path.join(target_dir, "custom_nodes")
    print(f"[INFO] Extracting custom_nodes archive to '{custom_nodes_dir}'")
    
    real_custom_nodes = os.path.realpath(os.path.abspath(custom_nodes_dir))
    with zipfile.ZipFile(src_file, 'r') as zipf:
        for member in zipf.infolist():
            member_path = os.path.realpath(os.path.abspath(os.path.join(real_custom_nodes, member.filename)))
            if os.path.commonpath([real_custom_nodes, member_path]) != real_custom_nodes:
                raise RuntimeError(f"Zip Slip security error: '{member.filename}' escapes target directory")
            zipf.extract(member, real_custom_nodes)
    
    print(f"[INFO] Successfully extracted custom_nodes archive")
    return custom_nodes_dir

def restore_from_huggingface(repo_name_or_link, target_dir=None):
    """
    Restore the 'ComfyUI' folder from a Hugging Face repository.
    Uses snapshot_download for faster parallel downloads.
    """
    # Must be set BEFORE importing huggingface_hub so hf_xet reads it at import time.
    os.environ["HF_HUB_ENABLE_HF_XET"] = "0"
    os.environ["HF_HUB_DISABLE_XET"] = "1"

    from huggingface_hub import snapshot_download, hf_hub_download
    import requests.exceptions
    from collections import defaultdict
    from .downloader import clear_cache_for_path
    
    token, _ = get_token_and_size_limit()
    if not token:
        raise ValueError("Hugging Face token not found. Please set it in the settings.")
    api = HfApi(token=token)

    parsed = parse_link(repo_name_or_link)
    repo_name = parsed.get("repo", repo_name_or_link)

    if target_dir is None:
        target_dir = get_comfy_root()

    print(f"[INFO] Starting download from '{repo_name}' (using parallel download)...")
    try:
        # Validate repo access first
        try:
            repo_info = api.repo_info(repo_id=repo_name, token=token)
            if not repo_info:
                raise ValueError(f"Repository {repo_name} not found or not accessible")
        except requests.exceptions.HTTPError as e:
            status_code = getattr(e.response, 'status_code', None)
            if (status_code == 401):
                raise ValueError(f"Invalid token for repository '{repo_name}'. Please check your token in settings.")
            elif (status_code == 403):
                raise ValueError(f"Access denied to repository '{repo_name}'. Please verify permissions and token.")
            elif (status_code == 404):
                raise ValueError(f"Repository '{repo_name}' not found. Please verify the repository name/link.")
            else:
                raise ValueError(f"Error accessing repository: {str(e)}")
        except Exception as e:
            if isinstance(e, (ValueError, RuntimeError)) and "<!DOCTYPE" in str(e):
                raise ValueError("Network error or invalid response from Hugging Face. Please check your internet connection.")
            raise

        # Get list of files to download
        try:
            repo_files = api.list_repo_files(repo_id=repo_name, token=token)
            print(f"[INFO] Found {len(repo_files)} files in the repository")
        except Exception as e:
            raise ValueError(f"Failed to list repository files: {str(e)}")

        comfy_files = [f for f in repo_files if f.startswith("ComfyUI/")]
        print(f"[INFO] Found {len(comfy_files)} files in ComfyUI folder")
        
        if not comfy_files:
            raise ValueError("No ComfyUI folder found in backup")

        # Map ComfyUI folders
        folder_structure = {}
        for f in comfy_files:
            # Split the path after "ComfyUI/" prefix
            rel_path = f.split("ComfyUI/", 1)[1]
            parts = rel_path.split("/")
            current = folder_structure
            for i, part in enumerate(parts):
                if i == len(parts) - 1:  # This is a file
                    if "files" not in current:
                        current["files"] = []
                    current["files"].append(f)  # Store full path for download
                else:  # This is a directory
                    if part not in current:
                        current[part] = {}
                    current = current[part]
        
        # Print folder structure
        def print_structure(struct, level=0, prefix=""):
            for key, value in struct.items():
                if key != "files":
                    file_count = sum(1 for _ in walk_files(value))
                    print(f"{'  ' * level}[INFO] {prefix}{key}/: {file_count} files")
                    print_structure(value, level + 1)

        def walk_files(struct):
            if "files" in struct:
                yield from struct["files"]
            for key, value in struct.items():
                if key != "files":
                    yield from walk_files(value)

        print("\n[INFO] Found the following structure in backup:")
        print_structure(folder_structure)

        # Check for nodes snapshot first
        snapshot_task_id = None
        snapshot_cancel_event = None
        if any(f.endswith("custom_nodes_snapshot.yaml") for f in comfy_files):
            snapshot_task_id, snapshot_cancel_event = _register_backup_task(
                "backup_download",
                "custom_nodes",
                repo_name,
                total_files=1,
            )
            if snapshot_cancel_event.is_set():
                _update_backup_task(snapshot_task_id, {
                    "status": "cancelled",
                    "phase": "cancelled",
                    "finished_at": time.time(),
                })
            else:
                _update_backup_task(snapshot_task_id, {
                    "status": "downloading",
                    "phase": "downloading",
                    "started_at": time.time(),
                })
                try:
                    # Download and process nodes snapshot
                    print("\n[INFO] Found nodes snapshot, restoring custom nodes...")
                    snapshot_file = hf_hub_download(
                        repo_id=repo_name,
                        filename="ComfyUI/custom_nodes_snapshot.yaml",
                        token=token
                    )
                    print(f"[DEBUG] Downloaded snapshot file location: {snapshot_file}")
                    try:
                        with open(snapshot_file, 'r') as f:
                            snapshot_content = f.read()
                        print(f"[DEBUG] Content of downloaded snapshot file:\n{snapshot_content}")
                    except Exception as e:
                        print(f"[ERROR] Failed to read downloaded snapshot file: {e}")
                    if snapshot_cancel_event.is_set():
                        _update_backup_task(snapshot_task_id, {
                            "status": "cancelled",
                            "phase": "cancelled",
                            "finished_at": time.time(),
                        })
                    else:
                        _restore_custom_nodes_from_snapshot(snapshot_file)
                        _update_backup_task(snapshot_task_id, {
                            "status": "completed",
                            "phase": "completed",
                            "completed_files": 1,
                            "finished_at": time.time(),
                        })
                        print("[INFO] Custom nodes restoration complete")
                except Exception as e:
                    _update_backup_task(snapshot_task_id, {
                        "status": "failed",
                        "phase": "failed",
                        "error": str(e),
                        "finished_at": time.time(),
                    })
                    raise
        
        # Download the rest of the files grouped by backup folder so each folder can be tracked & cancelled
        print("\n[INFO] Downloading model folders and other files...")
        files_to_restore = sorted([
            f for f in comfy_files
            if not f.endswith("custom_nodes_snapshot.yaml")
        ])
        if files_to_restore:
            _restore_backup_file_groups(repo_name, token, files_to_restore, target_dir)
        print(f"\n[SUCCESS] Successfully restored backup to {target_dir}")
        return target_dir

    except Exception as e:
        print(f"[ERROR] Failed to restore: {e}")
        raise


def _build_local_panel_nodes() -> list:
    nodes = []

    settings_path = "user/default/comfy.settings.json"
    settings_exists = _settings_file_exists(settings_path)
    nodes.append(_make_tree_node(
        node_id="local:category:settings",
        label="Settings",
        node_type="category",
        selectable=settings_exists,
        default_checked=settings_exists,
        action={"kind": "path", "path": settings_path, "entry_type": "file"} if settings_exists else None,
        children=[]
    ))

    workflows_base = "user/default/workflows"
    workflows_dir_exists = os.path.isdir(_to_os_path(workflows_base))
    workflow_files = _get_local_files(workflows_base)
    workflow_prefix = f"{workflows_base}/"
    workflow_rel = [
        f[len(workflow_prefix):]
        for f in workflow_files
        if f.startswith(workflow_prefix)
    ]
    workflow_rel = [f for f in workflow_rel if not f.startswith(".subgraphs/")]
    workflow_children = _build_path_tree("local", workflows_base, workflow_rel)
    nodes.append(_make_tree_node(
        node_id="local:category:workflows",
        label="Workflows",
        node_type="category",
        selectable=workflows_dir_exists,
        default_checked=workflows_dir_exists,
        action={"kind": "path", "path": workflows_base, "entry_type": "folder"} if workflows_dir_exists else None,
        children=workflow_children
    ))

    existing_subgraph_roots = [p for p in LOCAL_SUBGRAPH_PATHS if os.path.isdir(_to_os_path(p))]
    subgraph_roots = existing_subgraph_roots or [LOCAL_SUBGRAPH_PATHS[0]]
    subgraph_children = []
    if len(subgraph_roots) == 1:
        base = subgraph_roots[0]
        files = _get_local_files(base)
        prefix = f"{base}/"
        rel = [f[len(prefix):] for f in files if f.startswith(prefix)]
        subgraph_children = _build_path_tree("local", base, rel)
    else:
        for base in subgraph_roots:
            files = _get_local_files(base)
            prefix = f"{base}/"
            rel = [f[len(prefix):] for f in files if f.startswith(prefix)]
            children = _build_path_tree("local", base, rel)
            label = ".subgraphs" if base.endswith(".subgraphs") else os.path.basename(base)
            subgraph_children.append(_make_tree_node(
                node_id=f"local:folder:{base}",
                label=label,
                node_type="folder",
                selectable=True,
                default_checked=False,
                action={"kind": "path", "path": base, "entry_type": "folder"},
                children=children
            ))

    subgraphs_selectable = bool(existing_subgraph_roots)
    subgraphs_action = None
    if subgraphs_selectable:
        if len(existing_subgraph_roots) == 1:
            subgraphs_action = {"kind": "path", "path": existing_subgraph_roots[0], "entry_type": "folder"}
        else:
            subgraphs_action = {"kind": "paths", "paths": existing_subgraph_roots, "entry_type": "folder"}
    nodes.append(_make_tree_node(
        node_id="local:category:subgraphs",
        label="Subgraphs",
        node_type="category",
        selectable=subgraphs_selectable,
        default_checked=subgraphs_selectable,
        action=subgraphs_action,
        children=subgraph_children
    ))

    for category_label, base in (("Input", "input"), ("Output", "output")):
        exists = os.path.isdir(_to_os_path(base))
        files = _get_local_files(base)
        prefix = f"{base}/"
        rel = [f[len(prefix):] for f in files if f.startswith(prefix)]
        children = _build_path_tree("local", base, rel)
        nodes.append(_make_tree_node(
            node_id=f"local:category:{category_label.lower()}",
            label=category_label,
            node_type="category",
            selectable=exists,
            default_checked=False,
            action={"kind": "path", "path": base, "entry_type": "folder"} if exists else None,
            children=children
        ))

    custom_nodes_dir = _to_os_path("custom_nodes")
    custom_nodes_exists = os.path.isdir(custom_nodes_dir)
    custom_nodes_children = []
    if custom_nodes_exists:
        names = []
        for name in os.listdir(custom_nodes_dir):
            full = os.path.join(custom_nodes_dir, name)
            if not os.path.isdir(full):
                continue
            if name.startswith(".") or name in ("__pycache__",):
                continue
            names.append(name)
        for name in sorted(names):
            node_path = f"custom_nodes/{name}"
            custom_nodes_children.append(_make_tree_node(
                node_id=f"local:custom-node:{node_path}",
                label=name,
                node_type="custom_node",
                selectable=True,
                default_checked=False,
                action={"kind": "path", "path": node_path, "entry_type": "folder"},
                children=[]
            ))

    nodes.insert(1, _make_tree_node(
        node_id="local:category:custom_nodes",
        label="Custom Nodes",
        node_type="category",
        selectable=custom_nodes_exists,
        default_checked=custom_nodes_exists,
        action={"kind": "local_custom_nodes_all"} if custom_nodes_exists else None,
        children=custom_nodes_children
    ))

    models_root = _to_os_path("models")
    model_dirs = []
    if os.path.isdir(models_root):
        for name in os.listdir(models_root):
            full = os.path.join(models_root, name)
            if os.path.isdir(full):
                model_dirs.append(name)

    try:
        import folder_paths
        if hasattr(folder_paths, "folder_names_and_paths"):
            for k in folder_paths.folder_names_and_paths.keys():
                if k not in ["custom_nodes", "user", "input", "output", "temp"]:
                    if k not in model_dirs:
                        model_dirs.append(k)
    except Exception:
        pass

    for folder in _order_model_folders(model_dirs):
        base = f"models/{folder}"
        files = _get_local_files(base)
        prefix = f"{base}/"
        rel = [f[len(prefix):] for f in files if f.startswith(prefix)]
        rel = _filter_real_model_files(rel)
        if not rel:
            continue
        nodes.append(_make_tree_node(
            node_id=f"local:category:model:{folder}",
            label=folder,
            node_type="category",
            selectable=True,
            default_checked=(folder == "loras"),
            action={"kind": "path", "path": base, "entry_type": "folder"},
            children=_build_path_tree("local", base, rel)
        ))

    return nodes


def _build_backup_panel_nodes(repo_name: str, token: str, comfy_files: list) -> list:
    from huggingface_hub import hf_hub_download

    nodes = []
    comfy_set = set(comfy_files)

    settings_repo_path = "ComfyUI/user/default/comfy.settings.json"
    settings_exists = settings_repo_path in comfy_set
    nodes.append(_make_tree_node(
        node_id="backup:category:settings",
        label="Settings",
        node_type="category",
        selectable=settings_exists,
        default_checked=False,
        action={"kind": "path", "path": settings_repo_path, "entry_type": "file"} if settings_exists else None,
        children=[]
    ))

    workflows_base = "ComfyUI/user/default/workflows"
    workflow_prefix = f"{workflows_base}/"
    workflow_rel = [
        path[len(workflow_prefix):]
        for path in comfy_files
        if path.startswith(workflow_prefix) and not path.startswith(f"{workflow_prefix}.subgraphs/")
    ]
    nodes.append(_make_tree_node(
        node_id="backup:category:workflows",
        label="Workflows",
        node_type="category",
        selectable=bool(workflow_rel),
        default_checked=False,
        action={"kind": "path", "path": workflows_base, "entry_type": "folder"} if workflow_rel else None,
        children=_build_path_tree("backup", workflows_base, workflow_rel)
    ))

    existing_subgraph_roots = []
    for base in REPO_SUBGRAPH_PATHS:
        prefix = f"{base}/"
        if any(path.startswith(prefix) for path in comfy_files):
            existing_subgraph_roots.append(base)

    subgraph_roots = existing_subgraph_roots or [REPO_SUBGRAPH_PATHS[0]]
    subgraph_children = []
    if len(subgraph_roots) == 1:
        base = subgraph_roots[0]
        prefix = f"{base}/"
        rel = [path[len(prefix):] for path in comfy_files if path.startswith(prefix)]
        subgraph_children = _build_path_tree("backup", base, rel)
    else:
        for base in subgraph_roots:
            prefix = f"{base}/"
            rel = [path[len(prefix):] for path in comfy_files if path.startswith(prefix)]
            children = _build_path_tree("backup", base, rel)
            label = ".subgraphs" if base.endswith(".subgraphs") else os.path.basename(base)
            subgraph_children.append(_make_tree_node(
                node_id=f"backup:folder:{base}",
                label=label,
                node_type="folder",
                selectable=True,
                default_checked=False,
                action={"kind": "path", "path": base, "entry_type": "folder"},
                children=children
            ))

    subgraphs_selectable = bool(existing_subgraph_roots)
    subgraphs_action = None
    if subgraphs_selectable:
        if len(existing_subgraph_roots) == 1:
            subgraphs_action = {"kind": "path", "path": existing_subgraph_roots[0], "entry_type": "folder"}
        else:
            subgraphs_action = {"kind": "paths", "paths": existing_subgraph_roots, "entry_type": "folder"}
    nodes.append(_make_tree_node(
        node_id="backup:category:subgraphs",
        label="Subgraphs",
        node_type="category",
        selectable=subgraphs_selectable,
        default_checked=False,
        action=subgraphs_action,
        children=subgraph_children
    ))

    for category_label, base in (("Input", "ComfyUI/input"), ("Output", "ComfyUI/output")):
        prefix = f"{base}/"
        rel = [path[len(prefix):] for path in comfy_files if path.startswith(prefix)]
        nodes.append(_make_tree_node(
            node_id=f"backup:category:{category_label.lower()}",
            label=category_label,
            node_type="category",
            selectable=bool(rel),
            default_checked=False,
            action={"kind": "path", "path": base, "entry_type": "folder"} if rel else None,
            children=_build_path_tree("backup", base, rel)
        ))

    custom_children = []
    snapshot_exists = CUSTOM_NODES_SNAPSHOT_PATH in comfy_set
    if snapshot_exists:
        try:
            snapshot_file = hf_hub_download(
                repo_id=repo_name,
                filename=CUSTOM_NODES_SNAPSHOT_PATH,
                token=token
            )
            snapshot_data = _safe_yaml_load(snapshot_file)
            snapshot_entries = _extract_snapshot_entries(snapshot_data)
            for entry in snapshot_entries:
                custom_children.append(_make_tree_node(
                    node_id=f"backup:snapshot-node:{entry['node_type']}:{entry['key']}",
                    label=entry["label"],
                    node_type="custom_node",
                    selectable=True,
                    default_checked=False,
                    action={
                        "kind": "snapshot_custom_node",
                        "node_type": entry["node_type"],
                        "key": entry["key"]
                    },
                    children=[]
                ))
        except Exception as e:
            print(f"[WARNING] Failed to parse custom_nodes snapshot: {e}")

    custom_prefix = "ComfyUI/custom_nodes/"
    custom_dirs = set()
    custom_root_files = set()
    for path in comfy_files:
        if not path.startswith(custom_prefix):
            continue
        rel = path[len(custom_prefix):]
        if not rel:
            continue
        if "/" in rel:
            custom_dirs.add(rel.split("/", 1)[0])
        else:
            custom_root_files.add(rel)

    for dirname in sorted(custom_dirs):
        node_path = f"ComfyUI/custom_nodes/{dirname}"
        custom_children.append(_make_tree_node(
            node_id=f"backup:custom-node-path:{node_path}",
            label=dirname,
            node_type="custom_node",
            selectable=True,
            default_checked=False,
            action={"kind": "path", "path": node_path, "entry_type": "folder"},
            children=[]
        ))

    for filename in sorted(custom_root_files):
        node_path = f"ComfyUI/custom_nodes/{filename}"
        custom_children.append(_make_tree_node(
            node_id=f"backup:file:{node_path}",
            label=filename,
            node_type="file",
            selectable=True,
            default_checked=False,
            action={"kind": "path", "path": node_path, "entry_type": "file"},
            children=[]
        ))

    nodes.insert(1, _make_tree_node(
        node_id="backup:category:custom_nodes",
        label="Custom Nodes",
        node_type="category",
        selectable=bool(snapshot_exists or custom_dirs or custom_root_files),
        default_checked=False,
        action={"kind": "custom_nodes_all"} if (snapshot_exists or custom_dirs or custom_root_files) else None,
        children=custom_children
    ))

    model_map = {}
    model_prefix = "ComfyUI/models/"
    for path in comfy_files:
        if not path.startswith(model_prefix):
            continue
        rel = path[len(model_prefix):]
        if "/" not in rel:
            continue
        folder, file_rel = rel.split("/", 1)
        model_map.setdefault(folder, []).append(file_rel)

    for folder in _order_model_folders(list(model_map.keys())):
        rel_files = _filter_real_model_files(model_map.get(folder, []))
        if not rel_files:
            continue
        base = f"ComfyUI/models/{folder}"
        nodes.append(_make_tree_node(
            node_id=f"backup:category:model:{folder}",
            label=folder,
            node_type="category",
            selectable=True,
            default_checked=False,
            action={"kind": "path", "path": base, "entry_type": "folder"},
            children=_build_path_tree("backup", base, rel_files)
        ))

    return nodes


def get_backup_browser_tree(repo_name_or_link: str) -> dict:
    local_nodes = _build_local_panel_nodes()
    backup_nodes = _empty_panel_structure("backup")
    backup_total_size_bytes = None

    if not repo_name_or_link:
        return {
            "local": local_nodes,
            "backup": backup_nodes,
            "backup_error": "No backup repository configured in settings.",
            "repo_name": "",
            "backup_total_size_bytes": backup_total_size_bytes,
        }

    token, _ = get_token_and_size_limit()
    if not token:
        return {
            "local": local_nodes,
            "backup": backup_nodes,
            "backup_error": "No Hugging Face token configured.",
            "repo_name": repo_name_or_link,
            "backup_total_size_bytes": backup_total_size_bytes,
        }

    try:
        repo_name = _parse_repo_name(repo_name_or_link)
    except Exception:
        repo_name = repo_name_or_link

    try:
        api = HfApi(token=token)
        comfy_files = []
        siblings = None
        try:
            try:
                repo_info = api.repo_info(repo_id=repo_name, token=token, files_metadata=True)
            except TypeError:
                repo_info = api.repo_info(repo_id=repo_name, token=token)
            siblings = getattr(repo_info, "siblings", None)
        except Exception as e:
            print(f"[WARNING] Could not fetch repo metadata for size info: {e}")

        if siblings:
            size_acc = 0
            has_size_data = False
            for sibling in siblings:
                if isinstance(sibling, dict):
                    rfilename = sibling.get("rfilename", "")
                    size = sibling.get("size")
                else:
                    rfilename = getattr(sibling, "rfilename", "") or ""
                    size = getattr(sibling, "size", None)
                if not rfilename.startswith("ComfyUI/"):
                    continue
                comfy_files.append(rfilename)
                if isinstance(size, (int, float)):
                    size_acc += int(size)
                    has_size_data = True
            comfy_files = sorted(set(comfy_files))
            if has_size_data:
                backup_total_size_bytes = size_acc

        if not comfy_files:
            repo_files = api.list_repo_files(repo_id=repo_name, token=token)
            comfy_files = sorted([path for path in repo_files if path.startswith("ComfyUI/")])

        backup_nodes = _build_backup_panel_nodes(repo_name, token, comfy_files)
        return {
            "local": local_nodes,
            "backup": backup_nodes,
            "backup_error": None,
            "repo_name": repo_name,
            "backup_total_size_bytes": backup_total_size_bytes,
        }
    except Exception as e:
        error_msg = str(e)
        user_friendly_error = error_msg
        if "404" in error_msg or "Repository Not Found" in error_msg:
            user_friendly_error = f"Repository '{repo_name}' does not exist on Hugging Face. You can click 'Create new backup repo' to create it."
        elif "401" in error_msg or "403" in error_msg or "Unauthorized" in error_msg:
            user_friendly_error = "Permission denied / Unauthorized access. Check your token permissions. Create a 'Write' token at huggingface.co/settings/tokens."

        return {
            "local": local_nodes,
            "backup": backup_nodes,
            "backup_error": user_friendly_error,
            "repo_name": repo_name,
            "backup_total_size_bytes": backup_total_size_bytes,
        }


def _expand_repo_files_by_path(repo_files: list, path: str, entry_type: str = None) -> list:
    normalized_path = _normalize_repo_path(path)
    repo_set = set(repo_files)
    if entry_type == "file":
        return [normalized_path] if normalized_path in repo_set else []

    prefix = f"{normalized_path.rstrip('/')}/"
    matches = [item for item in repo_files if item == normalized_path or item.startswith(prefix)]
    return matches


def _collapse_paths(paths: list) -> list:
    collapsed = []
    for path in sorted(set(paths), key=lambda p: (p.count("/"), p)):
        if any(path == kept or path.startswith(f"{kept}/") for kept in collapsed):
            continue
        collapsed.append(path)
    return collapsed


def _path_has_uploadable_content(path: str) -> bool:
    os_path = _to_os_path(path)
    if os.path.isfile(os_path):
        return True
    if not os.path.isdir(os_path):
        return False
    for _, _, files in os.walk(os_path):
        if files:
            return True
    return False


def _copy_repo_file_to_target(src_file: str, repo_file: str, target_dir: str, token: str):
    raw_rel = repo_file.split("ComfyUI/", 1)[1] if repo_file.startswith("ComfyUI/") else repo_file
    rel_path = sanitize_rel_folder(raw_rel)
    if not rel_path:
        return

    if "user/default/ComfyUI-Manager/" in raw_rel:
        rel_path = rel_path.replace("user/default/ComfyUI-Manager/", "user/__manager/")

    real_target = os.path.realpath(os.path.abspath(target_dir))
    dst_file = os.path.realpath(os.path.abspath(os.path.join(real_target, rel_path)))
    if os.path.commonpath([real_target, dst_file]) != real_target:
        raise RuntimeError(f"Path traversal detected in backup file: {repo_file}")

    os.makedirs(os.path.dirname(dst_file), exist_ok=True)

    if rel_path == "user/default/comfy.settings.json":
        existing_settings = {}
        if os.path.exists(dst_file):
            try:
                with open(dst_file, "r", encoding="utf-8") as handle:
                    existing_settings = json.load(handle)
            except Exception:
                existing_settings = {}
        with open(src_file, "r", encoding="utf-8") as handle:
            new_settings = json.load(handle)
        if isinstance(existing_settings, dict) and "downloader.hf_token" in existing_settings:
            new_settings["downloader.hf_token"] = existing_settings["downloader.hf_token"]
        else:
            new_settings["downloader.hf_token"] = token
        if isinstance(existing_settings, dict) and "downloader.civitai_api_key" in existing_settings:
            new_settings["downloader.civitai_api_key"] = existing_settings["downloader.civitai_api_key"]
        with open(dst_file, "w", encoding="utf-8") as handle:
            json.dump(new_settings, handle, indent=2)
        return

    shutil.copy2(src_file, dst_file)


def _restore_backup_file_groups(repo_name: str, token: str, sorted_files: list, target_dir: str) -> tuple[int, bool]:
    """Download backup files grouped by folder so each folder can be tracked and cancelled independently."""
    os.environ["HF_HUB_ENABLE_HF_XET"] = "0"
    os.environ["HF_HUB_DISABLE_XET"] = "1"
    from huggingface_hub import hf_hub_download

    grouped_files = OrderedDict()
    for repo_file in sorted_files or []:
        group = _backup_folder_group_for_repo_file(repo_file)
        grouped_files.setdefault(group, []).append(repo_file)

    registered_groups = []
    for group_name, group_list in grouped_files.items():
        task_id, cancel_event, base_completed, cumulative_total = _register_or_reuse_backup_folder_task(
            "backup_download",
            group_name,
            repo_name,
            add_files=len(group_list),
        )
        registered_groups.append((group_name, group_list, task_id, cancel_event, base_completed, cumulative_total))

    restored_files = 0
    restart_required = False
    max_workers = min(16, max(4, os.cpu_count() or 4))

    for group_name, group_list, task_id, cancel_event, base_completed, cumulative_total in registered_groups:
        if cancel_event.is_set():
            _update_backup_task(task_id, {
                "status": "cancelled",
                "phase": "cancelled",
                "finished_at": time.time(),
            })
            continue

        _update_backup_task(task_id, {
            "status": "downloading",
            "phase": "downloading",
            "started_at": time.time(),
        })
        group_total = len(group_list)
        group_completed = 0
        group_lock = threading.Lock()
        group_errors = []

        print(f"[restore] Downloading {group_total} file(s) for '{group_name}' from backup '{repo_name}'...")

        def _download_worker(repo_file, _ev=cancel_event, _tid=task_id, _base=base_completed, _cum_tot=cumulative_total):
            nonlocal group_completed, restored_files, restart_required
            if _ev.is_set() or _is_external_task_cancelled(_tid):
                _ev.set()
                return
            try:
                cached_file = hf_hub_download(
                    repo_id=repo_name,
                    filename=repo_file,
                    token=token
                )
                if _ev.is_set() or _is_external_task_cancelled(_tid):
                    _ev.set()
                    return
                _copy_repo_file_to_target(cached_file, repo_file, target_dir, token)
                with group_lock:
                    group_completed += 1
                    restored_files += 1
                    cur = group_completed
                    if repo_file.startswith("ComfyUI/custom_nodes/"):
                        restart_required = True
                _update_backup_task(_tid, {
                    "completed_files": _base + cur,
                    "total_files": _cum_tot,
                })
                print(f"[restore] [{group_name}] [{cur}/{group_total}] {repo_file}")
            except Exception as e:
                if _ev.is_set():
                    return
                with group_lock:
                    group_errors.append(str(e))
                print(f"[restore][error] Failed to restore {repo_file}: {e}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            list(executor.map(_download_worker, group_list))

        if cancel_event.is_set():
            _update_backup_task(task_id, {
                "status": "cancelled",
                "phase": "cancelled",
                "finished_at": time.time(),
            })
        elif group_errors and (base_completed + group_completed) == 0:
            _update_backup_task(task_id, {
                "status": "failed",
                "phase": "failed",
                "error": group_errors[0],
                "finished_at": time.time(),
            })
        else:
            _update_backup_task(task_id, {
                "status": "completed",
                "phase": "completed",
                "completed_files": base_completed + group_completed,
                "finished_at": time.time(),
            })

    return restored_files, restart_required


def restore_selected_from_huggingface(repo_name_or_link: str, selections: list, target_dir=None) -> dict:
    from huggingface_hub import hf_hub_download

    token, _ = get_token_and_size_limit()
    if not token:
        raise ValueError("Hugging Face token not found. Please set it in the settings.")

    repo_name = _parse_repo_name(repo_name_or_link)
    if target_dir is None:
        target_dir = get_comfy_root()

    api = HfApi(token=token)
    repo_files = api.list_repo_files(repo_id=repo_name, token=token)
    comfy_files = sorted([path for path in repo_files if path.startswith("ComfyUI/")])
    comfy_set = set(comfy_files)

    files_to_restore = set()
    snapshot_entries = set()
    restore_all_custom_nodes = False

    for item in selections or []:
        kind = (item or {}).get("kind")
        if kind == "path":
            files_to_restore.update(_expand_repo_files_by_path(
                comfy_files,
                item.get("path", ""),
                item.get("entry_type")
            ))
        elif kind == "paths":
            for path in item.get("paths", []) or []:
                files_to_restore.update(_expand_repo_files_by_path(
                    comfy_files,
                    path,
                    item.get("entry_type")
                ))
        elif kind == "snapshot_custom_node":
            node_type = str(item.get("node_type", "")).strip()
            key = str(item.get("key", "")).strip()
            if node_type and key:
                snapshot_entries.add((node_type, key))
        elif kind == "custom_nodes_all":
            restore_all_custom_nodes = True
            files_to_restore.update(_expand_repo_files_by_path(
                comfy_files,
                "ComfyUI/custom_nodes",
                "folder"
            ))

    restored_custom_nodes = 0
    restart_required = False

    if (restore_all_custom_nodes or snapshot_entries) and CUSTOM_NODES_SNAPSHOT_PATH in comfy_set:
        snap_task_id, snap_cancel_event = _register_backup_task(
            "backup_download",
            "custom_nodes",
            repo_name,
            total_files=1,
        )
        if snap_cancel_event.is_set():
            _update_backup_task(snap_task_id, {
                "status": "cancelled",
                "phase": "cancelled",
                "finished_at": time.time(),
            })
        else:
            _update_backup_task(snap_task_id, {
                "status": "downloading",
                "phase": "downloading",
                "started_at": time.time(),
            })
            try:
                snapshot_file = hf_hub_download(
                    repo_id=repo_name,
                    filename=CUSTOM_NODES_SNAPSHOT_PATH,
                    token=token
                )
                snapshot_data = _safe_yaml_load(snapshot_file)
                if not snap_cancel_event.is_set():
                    if restore_all_custom_nodes:
                        _restore_custom_nodes_from_snapshot(snapshot_file)
                        restored_custom_nodes = len(_extract_snapshot_entries(snapshot_data))
                        restart_required = restart_required or restored_custom_nodes > 0
                    elif snapshot_entries:
                        filtered = _filter_snapshot_entries(snapshot_data, snapshot_entries)
                        if _snapshot_has_entries(filtered):
                            temp_dir = tempfile.mkdtemp(prefix="hf_restore_custom_nodes_")
                            try:
                                filtered_file = os.path.join(temp_dir, "custom_nodes_snapshot.yaml")
                                with open(filtered_file, "w", encoding="utf-8") as handle:
                                    yaml.safe_dump(filtered, handle, sort_keys=False, allow_unicode=True, default_flow_style=False)
                                _restore_custom_nodes_from_snapshot(filtered_file)
                                restored_custom_nodes = len(_extract_snapshot_entries(filtered))
                                restart_required = restart_required or restored_custom_nodes > 0
                            finally:
                                shutil.rmtree(temp_dir, ignore_errors=True)
                if snap_cancel_event.is_set():
                    _update_backup_task(snap_task_id, {
                        "status": "cancelled",
                        "phase": "cancelled",
                        "finished_at": time.time(),
                    })
                else:
                    _update_backup_task(snap_task_id, {
                        "status": "completed",
                        "phase": "completed",
                        "completed_files": 1,
                        "finished_at": time.time(),
                    })
            except Exception as e:
                _update_backup_task(snap_task_id, {
                    "status": "failed",
                    "phase": "failed",
                    "error": str(e),
                    "finished_at": time.time(),
                })
                raise

    files_to_restore.discard(CUSTOM_NODES_SNAPSHOT_PATH)
    sorted_files = sorted(files_to_restore)
    total_files = len(sorted_files)
    restored_files = 0

    if total_files > 0:
        restored_files, group_restart = _restore_backup_file_groups(repo_name, token, sorted_files, target_dir)
        restart_required = restart_required or group_restart

    return {
        "restored_files": restored_files,
        "restored_custom_nodes": restored_custom_nodes,
        "restart_required": bool(restart_required),
        "target_dir": target_dir
    }


def _delete_repo_files(api: HfApi, repo_name: str, token: str, files: list) -> int:
    files = sorted(set(files))
    if not files:
        return 0

    try:
        from huggingface_hub import CommitOperationDelete
        operations = [CommitOperationDelete(path_in_repo=path) for path in files]
        api.create_commit(
            repo_id=repo_name,
            operations=operations,
            commit_message=f"Delete {len(files)} backup item(s)",
            token=token
        )
        return len(files)
    except Exception as e:
        print(f"[WARNING] Batch delete unavailable, falling back to per-file delete: {e}")

    deleted = 0
    for path in files:
        api.delete_file(
            path_in_repo=path,
            repo_id=repo_name,
            token=token,
            commit_message=f"Delete {path}"
        )
        deleted += 1
    return deleted


def delete_selected_from_huggingface(repo_name_or_link: str, selections: list) -> dict:
    from huggingface_hub import hf_hub_download

    token, _ = get_token_and_size_limit()
    if not token:
        raise ValueError("Hugging Face token not found. Please set it in the settings.")

    repo_name = _parse_repo_name(repo_name_or_link)
    api = HfApi(token=token)
    repo_files = api.list_repo_files(repo_id=repo_name, token=token)
    comfy_files = sorted([path for path in repo_files if path.startswith("ComfyUI/")])
    comfy_set = set(comfy_files)

    files_to_delete = set()
    snapshot_entries_to_remove = set()
    delete_all_custom_nodes = False

    for item in selections or []:
        kind = (item or {}).get("kind")
        if kind == "path":
            files_to_delete.update(_expand_repo_files_by_path(
                comfy_files,
                item.get("path", ""),
                item.get("entry_type")
            ))
        elif kind == "paths":
            for path in item.get("paths", []) or []:
                files_to_delete.update(_expand_repo_files_by_path(
                    comfy_files,
                    path,
                    item.get("entry_type")
                ))
        elif kind == "snapshot_custom_node":
            node_type = str(item.get("node_type", "")).strip()
            key = str(item.get("key", "")).strip()
            if node_type and key:
                snapshot_entries_to_remove.add((node_type, key))
        elif kind == "custom_nodes_all":
            delete_all_custom_nodes = True
            files_to_delete.update(_expand_repo_files_by_path(
                comfy_files,
                "ComfyUI/custom_nodes",
                "folder"
            ))
            if CUSTOM_NODES_SNAPSHOT_PATH in comfy_set:
                files_to_delete.add(CUSTOM_NODES_SNAPSHOT_PATH)

    removed_snapshot_nodes = 0
    snapshot_updated = False
    if snapshot_entries_to_remove and not delete_all_custom_nodes and CUSTOM_NODES_SNAPSHOT_PATH in comfy_set:
        snapshot_file = hf_hub_download(
            repo_id=repo_name,
            filename=CUSTOM_NODES_SNAPSHOT_PATH,
            token=token
        )
        snapshot_data = _safe_yaml_load(snapshot_file)
        existing_entries = {
            (entry["node_type"], entry["key"])
            for entry in _extract_snapshot_entries(snapshot_data)
        }
        removed_snapshot_nodes = len(existing_entries.intersection(snapshot_entries_to_remove))
        updated_snapshot = _remove_snapshot_entries(snapshot_data, snapshot_entries_to_remove)
        if _snapshot_has_entries(updated_snapshot):
            temp_dir = tempfile.mkdtemp(prefix="hf_update_snapshot_")
            try:
                updated_file = os.path.join(temp_dir, "custom_nodes_snapshot.yaml")
                with open(updated_file, "w", encoding="utf-8") as handle:
                    yaml.safe_dump(updated_snapshot, handle, sort_keys=False, allow_unicode=True, default_flow_style=False)
                api.upload_file(
                    path_or_fileobj=updated_file,
                    path_in_repo=CUSTOM_NODES_SNAPSHOT_PATH,
                    repo_id=repo_name,
                    token=token
                )
                snapshot_updated = True
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)
        else:
            files_to_delete.add(CUSTOM_NODES_SNAPSHOT_PATH)

    existing_files_to_delete = [path for path in files_to_delete if path in comfy_set]
    deleted_files = _delete_repo_files(api, repo_name, token, existing_files_to_delete)

    return {
        "deleted_files": deleted_files,
        "removed_snapshot_nodes": removed_snapshot_nodes,
        "snapshot_updated": snapshot_updated
    }


def backup_selected_to_huggingface(repo_name_or_link: str, selections: list, size_limit_gb=None) -> dict:
    paths = []
    include_all_custom_nodes = False

    for item in selections or []:
        kind = (item or {}).get("kind")
        if kind == "path":
            path = _normalize_local_path(item.get("path", ""))
            if path.startswith("ComfyUI/"):
                path = path.split("ComfyUI/", 1)[1]
            if path:
                paths.append(path)
        elif kind == "paths":
            for path in item.get("paths", []) or []:
                clean = _normalize_local_path(path)
                if clean.startswith("ComfyUI/"):
                    clean = clean.split("ComfyUI/", 1)[1]
                if clean:
                    paths.append(clean)
        elif kind == "local_custom_nodes_all":
            include_all_custom_nodes = True

    if include_all_custom_nodes:
        paths.append("custom_nodes")

    collapsed = _collapse_paths(paths)
    existing = []
    for path in collapsed:
        if _path_has_uploadable_content(path):
            existing.append(path)

    if not existing:
        raise ValueError("No valid local selections to backup.")

    backup_to_huggingface(
        repo_name_or_link=repo_name_or_link,
        folders=existing,
        size_limit_gb=size_limit_gb
    )

    return {
        "uploaded_paths": existing,
        "uploaded_count": len(existing)
    }
