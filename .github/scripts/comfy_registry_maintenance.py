#!/usr/bin/env python3
"""
Automate Comfy Registry post-publish maintenance:
1. Delete previous flagged versions (keeping the current version from pyproject.toml).
2. Poll the current version's review status; if flagged, open (or link) a manual
   review request issue on Comfy-Org/registry-backend.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_BASE = "https://api.comfy.org"
REGISTRY_BACKEND_REPO = "Comfy-Org/registry-backend"
USER_AGENT = "ComfyUI_HuggingFace_Downloader-Registry-Maintenance/1.0"


def _parse_pyproject_regex(raw_text: str) -> dict:
    def _find_key(key: str) -> str:
        match = re.search(rf'^\s*{re.escape(key)}\s*=\s*["\']([^"\']+)["\']', raw_text, re.MULTILINE)
        return match.group(1).strip() if match else ""

    return {
        "project": {
            "name": _find_key("name"),
            "version": _find_key("version"),
            "urls": {"Repository": _find_key("Repository")},
        },
        "tool": {
            "comfy": {
                "PublisherId": _find_key("PublisherId"),
            }
        },
    }


def _load_toml_dict(pyproject_path: Path) -> dict:
    for mod_name in ("tomllib", "tomli"):
        try:
            mod = __import__(mod_name)
            with pyproject_path.open("rb") as f:
                return mod.load(f)
        except ImportError:
            continue
    return _parse_pyproject_regex(pyproject_path.read_text(encoding="utf-8"))


def load_project_meta(pyproject_path: Path) -> dict[str, str]:
    data = _load_toml_dict(pyproject_path)
    project = data.get("project", {}) or {}
    urls = project.get("urls", {}) or {}
    comfy = (data.get("tool", {}) or {}).get("comfy", {}) or {}

    name = str(project.get("name") or "").strip()
    version = str(project.get("version") or "").strip()
    repo_url = str(urls.get("Repository") or "").strip()
    publisher_id = str(comfy.get("PublisherId") or "").strip()
    node_id = name.lower()

    if not node_id or not version or not publisher_id:
        raise RuntimeError(
            f"Incomplete metadata in {pyproject_path}: name={name!r}, version={version!r}, publisher_id={publisher_id!r}"
        )
    return {
        "name": name,
        "node_id": node_id,
        "version": version,
        "repo_url": repo_url,
        "publisher_id": publisher_id,
    }


def _http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict | None = None,
    timeout: int = 20,
) -> tuple[int, dict | list | str]:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    payload_bytes = None
    if body is not None:
        payload_bytes = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=payload_bytes, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw) if raw else {}
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = raw
        return exc.code, parsed
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, str(exc)


def fetch_node_versions(node_id: str) -> list[dict]:
    url = f"{API_BASE}/nodes/{urllib.parse.quote(node_id)}/versions?include_status_reason=true"
    status, data = _http_json("GET", url)
    if status != 200:
        raise RuntimeError(f"Failed to fetch versions ({status}): {data}")
    if isinstance(data, list):
        return [v for v in data if isinstance(v, dict)]
    if isinstance(data, dict):
        items = data.get("versions") or data.get("data") or []
        return [v for v in items if isinstance(v, dict)]
    return []


def delete_node_version(
    publisher_id: str,
    node_id: str,
    version_id: str,
    token: str,
) -> tuple[bool, int, str]:
    url = (
        f"{API_BASE}/publishers/{urllib.parse.quote(publisher_id)}"
        f"/nodes/{urllib.parse.quote(node_id)}"
        f"/versions/{urllib.parse.quote(version_id)}"
    )
    status, resp = _http_json(
        "DELETE",
        url,
        headers={"Authorization": f"Bearer {token}"},
    )
    if status in (200, 202, 204):
        return True, status, "deleted"
    if status == 404:
        return True, status, "already deleted"
    if status in (401, 403):
        return False, status, f"auth rejected ({str(resp)[:200]})"
    return False, status, str(resp)[:200]


def _format_status_reason(raw_reason: object) -> str:
    if not raw_reason:
        return "- (none returned by API)"
    parsed = raw_reason
    if isinstance(raw_reason, str):
        text = raw_reason.strip()
        try:
            parsed = json.loads(text)
        except Exception:
            if len(text) > 1800:
                text = text[:1800] + "\n... (truncated)"
            return f"```\n{text}\n```"
    if isinstance(parsed, list):
        lines = []
        for idx, item in enumerate(parsed, start=1):
            if not isinstance(item, dict):
                lines.append(f"- `{item}`")
                continue
            fpath = str(item.get("file_path") or "?").strip()
            lineno = item.get("line_number")
            loc = f"{fpath}:{lineno}" if lineno is not None else fpath
            itype = str(item.get("issue_type") or "finding").strip()
            snippet = str(item.get("line_snippet") or "").strip().replace("`", "'")
            if len(snippet) > 140:
                snippet = snippet[:137] + "..."
            entry = f"{idx}. `{loc}` — `{itype}`"
            if snippet:
                entry += f": `{snippet}`"
            lines.append(entry)
        return "\n".join(lines) if lines else "- (empty findings list)"
    text = json.dumps(parsed, indent=2)
    if len(text) > 1800:
        text = text[:1800] + "\n... (truncated)"
    return f"```json\n{text}\n```"


def build_unflag_issue_payload(meta: dict[str, str], version_obj: dict) -> tuple[str, str]:
    node_id = meta["node_id"]
    version = meta["version"]
    version_id = str(version_obj.get("id") or "").strip()
    publisher_id = meta["publisher_id"]
    repo_url = meta["repo_url"] or f"https://github.com/jnxmx/{meta['name']}"
    reason_raw = version_obj.get("status_reason") or version_obj.get("statusReason")
    findings_md = _format_status_reason(reason_raw)

    title = f"Manual review request: {node_id} v{version}"
    body = f"""### Manual Review Request for False-Positive Flagged Version

- **Publisher ID:** `{publisher_id}`
- **Node ID:** `{node_id}`
- **Version:** `{version}`
- **Version ID:** `{version_id}`
- **Current Status:** `{version_obj.get("status")}`
- **Repository:** {repo_url}
- **Registry URL:** https://registry.comfy.org/publishers/{publisher_id}/nodes/{node_id}

### Scanner Findings
{findings_md}

### Why These Are False Positives
`{meta["name"]}` is an open-source ComfyUI custom node for downloading missing Hugging Face / Civitai workflow models and backing up/restoring user workflows and models to their own Hugging Face repository.
- **Environment variables (`os.environ`):** Only switches Hugging Face Hub transport/concurrency (`HF_HUB_DISABLE_XET`, `HF_HUB_ENABLE_HF_XET`, `HF_XET_FIXED_DOWNLOAD_CONCURRENCY`) during downloads or reads user-configured optional env overrides (`HF_TOKEN`, `COMFYUI_BACKUP`, `HF_SEARCH_MAX_CALLS`).
- **Network calls (`urllib`):** Only connects to Hugging Face, Civitai, this repository's own metadata URL (`db_version.json` on `raw.githubusercontent.com/jnxmx/ComfyUI_HuggingFace_Downloader`), and user-initiated model download URLs, sending user tokens strictly in HTTP headers.
- **JavaScript triggers:** Standard frontend state store binding (`entry.bind(store)`) and `xhr.send(formData)` for file upload to the user's own local ComfyUI backend endpoint.
- **Path safety:** All local file writes/reads are strictly validated against ComfyUI's allowed model directories (`file_manager.is_path_within_allowed_roots`).

Please manually review and unflag `{node_id}@{version}` (`{version_id}`). Thank you!
"""
    return title, body


def find_existing_unflag_issue(node_id: str, version: str, gh_token: str) -> str | None:
    query = urllib.parse.quote(f'repo:{REGISTRY_BACKEND_REPO} is:issue "{node_id}" "{version}"')
    url = f"https://api.github.com/search/issues?q={query}"
    status, data = _http_json(
        "GET",
        url,
        headers={"Authorization": f"Bearer {gh_token}"},
    )
    if status == 200 and isinstance(data, dict):
        items = data.get("items") or []
        if items:
            return str(items[0].get("html_url") or "")
    return None


def create_unflag_issue(title: str, body: str, gh_token: str) -> tuple[bool, str]:
    url = f"https://api.github.com/repos/{REGISTRY_BACKEND_REPO}/issues"
    status, data = _http_json(
        "POST",
        url,
        headers={"Authorization": f"Bearer {gh_token}"},
        body={"title": title, "body": body},
    )
    if status in (200, 201) and isinstance(data, dict):
        return True, str(data.get("html_url") or "")
    return False, f"GitHub API HTTP {status}: {str(data)[:300]}"


def append_step_summary(lines: list[str]) -> None:
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as exc:
        print(f"[WARN] Could not write GITHUB_STEP_SUMMARY: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Comfy Registry maintenance automation.")
    parser.add_argument("--pyproject", default="pyproject.toml", help="Path to pyproject.toml")
    parser.add_argument(
        "--delete-old-flagged",
        action="store_true",
        help="Delete all previous NodeVersionStatusFlagged versions except current version",
    )
    parser.add_argument(
        "--request-unflag",
        action="store_true",
        help="Poll current version status and create/link manual review issue if flagged",
    )
    parser.add_argument("--poll-attempts", type=int, default=6, help="Number of status poll attempts")
    parser.add_argument("--poll-interval", type=int, default=20, help="Seconds between poll attempts")
    args = parser.parse_args()

    meta = load_project_meta(Path(args.pyproject))
    node_id = meta["node_id"]
    current_version = meta["version"]
    publisher_id = meta["publisher_id"]
    delete_token = (
        str(os.getenv("REGISTRY_FIREBASE_JWT") or "").strip()
        or str(os.getenv("REGISTRY_ACCESS_TOKEN") or "").strip()
    )
    gh_issue_token = str(os.getenv("REGISTRY_ISSUE_TOKEN") or "").strip()

    summary_lines = [f"## Comfy Registry Maintenance (`{node_id}` v`{current_version}`)", ""]

    if args.delete_old_flagged:
        versions = fetch_node_versions(node_id)
        old_flagged = [
            v for v in versions
            if str(v.get("status") or "") == "NodeVersionStatusFlagged"
            and str(v.get("version") or "").strip() != current_version
        ]
        print(f"[INFO] Found {len(old_flagged)} previous flagged version(s) to delete.")
        if not old_flagged:
            summary_lines.append("- No previous flagged versions found.")
        elif not delete_token:
            msg = "Neither REGISTRY_FIREBASE_JWT nor REGISTRY_ACCESS_TOKEN is set; skipped deleting previous flagged versions."
            print(f"[WARN] {msg}")
            summary_lines.append(f"- {msg}")
        else:
            deleted = []
            failed = []
            auth_blocked = False
            for v in old_flagged:
                ver_str = str(v.get("version") or "")
                ver_id = str(v.get("id") or "")
                if not ver_id:
                    failed.append((ver_str, "missing version id"))
                    continue
                ok, code, detail = delete_node_version(publisher_id, node_id, ver_id, delete_token)
                if ok:
                    print(f"[OK] Version {ver_str} ({ver_id}): {detail} (HTTP {code})")
                    deleted.append(ver_str)
                else:
                    print(f"[WARN] Failed to delete {ver_str} ({ver_id}): HTTP {code} {detail}")
                    failed.append((ver_str, f"HTTP {code}: {detail}"))
                    if code == 401:
                        auth_blocked = True
                        break
            summary_lines.append(
                f"- Deleted **{len(deleted)}/{len(old_flagged)}** previous flagged version(s)."
            )
            if auth_blocked:
                summary_lines.append(
                    "- Stopping cleanup: Comfy Registry `DELETE /versions/{id}` (`BearerAuth`) requires a "
                    "Firebase web session JWT from `registry.comfy.org` (publisher PATs like "
                    "`REGISTRY_ACCESS_TOKEN` only have publish permission)."
                )
            elif failed:
                summary_lines.append(
                    "- Failed deletions: " + ", ".join(f"`{ver}` ({err})" for ver, err in failed[:10])
                )

    if args.request_unflag:
        current_obj = None
        for attempt in range(1, max(1, args.poll_attempts) + 1):
            versions = fetch_node_versions(node_id)
            current_obj = next(
                (v for v in versions if str(v.get("version") or "").strip() == current_version),
                None,
            )
            if current_obj is not None:
                status_str = str(current_obj.get("status") or "")
                print(f"[INFO] Poll {attempt}/{args.poll_attempts}: v{current_version} status = {status_str}")
                if "pending" not in status_str.lower():
                    break
            else:
                print(f"[INFO] Poll {attempt}/{args.poll_attempts}: v{current_version} not listed yet.")
            if attempt < args.poll_attempts:
                time.sleep(max(1, args.poll_interval))

        if current_obj is None:
            msg = f"Version `{current_version}` not yet visible on Comfy Registry after polling."
            print(f"[WARN] {msg}")
            summary_lines.append(f"- {msg}")
        else:
            status_str = str(current_obj.get("status") or "")
            summary_lines.append(f"- Current version `v{current_version}` status: `{status_str}`")
            if status_str == "NodeVersionStatusFlagged":
                title, body = build_unflag_issue_payload(meta, current_obj)
                if gh_issue_token:
                    existing_url = find_existing_unflag_issue(node_id, current_version, gh_issue_token)
                    if existing_url:
                        print(f"[INFO] Existing unflag issue already open: {existing_url}")
                        summary_lines.append(f"- Unflag review issue already exists: {existing_url}")
                    else:
                        ok, issue_result = create_unflag_issue(title, body, gh_issue_token)
                        if ok:
                            print(f"[OK] Created unflag issue: {issue_result}")
                            summary_lines.append(f"- Created unflag review issue: {issue_result}")
                        else:
                            print(f"[WARN] Failed to create unflag issue: {issue_result}")
                            summary_lines.append(f"- Failed to auto-create unflag issue: `{issue_result}`")
                else:
                    prefill_url = (
                        f"https://github.com/{REGISTRY_BACKEND_REPO}/issues/new?"
                        + urllib.parse.urlencode({"title": title, "body": body})
                    )
                    print(
                        "[WARN] REGISTRY_ISSUE_TOKEN secret is not configured; cannot auto-open issue on "
                        f"{REGISTRY_BACKEND_REPO}. Manual 1-click URL:\n{prefill_url}"
                    )
                    summary_lines.append(
                        "- `REGISTRY_ISSUE_TOKEN` secret is not set. Add a GitHub PAT with `public_repo` scope "
                        "to auto-file unflag requests, or click to submit manually: "
                        f"[Request unflag for v{current_version}]({prefill_url})"
                    )

    append_step_summary(summary_lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
