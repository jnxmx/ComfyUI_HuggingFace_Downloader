import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";
import { forceRefreshModels } from "./comfy_stores.js";
import { mountInNativeStack, setNativeStackPanelVisible } from "./native_stack.js";

app.registerExtension({
    name: "hfDownloaderStatusPanel",
    setup() {
        const WRAPPER_ID = "hf-downloader-panel-wrapper";
        const PANEL_ID = "hf-downloader-panel";
        const STYLE_ID = "hf-downloader-panel-styles";
        const WATCHDOG_INTERVAL_MS = 3000;
        const WS_STALE_THRESHOLD_MS = 4000;
        const FAILED_TTL_MS = 120000;
        const CANCELLED_TTL_MS = 1500;

        const RUNNING_STATUSES = new Set([
            "queued",
            "downloading",
            "uploading",
            "copying",
            "cleaning_cache",
            "finalizing",
            "verifying",
            "pausing",
            "cancelling"
        ]);
        const ACTIVE_NON_TERMINAL_STATUSES = new Set([
            "queued",
            "downloading",
            "uploading",
            "copying",
            "cleaning_cache",
            "finalizing",
            "verifying",
            "pausing",
            "paused",
            "cancelling"
        ]);
        const PAUSABLE_STATUSES = new Set([
            "queued",
            "downloading",
            "copying",
            "cleaning_cache",
            "finalizing",
            "verifying"
        ]);
        const CAN_CANCEL_STATUSES = new Set([
            "queued",
            "downloading",
            "uploading",
            "copying",
            "cleaning_cache",
            "finalizing",
            "verifying",
            "pausing",
            "paused",
            "cancelling"
        ]);
        const SUCCESS_STATUSES = new Set(["downloaded", "completed", "verifying"]);
        const DISK_READY_STATUSES = new Set(["downloaded", "completed"]);

        const dismissedEntryIds = new Set();
        const itemNodes = new Map();
        const processedDownloadIds = new Set();

        let panelWrapper = null;
        let modalOverlay = null;
        let modalShell = null;
        let modalCloseBtn = null;
        let panel = null;
        let filterBarEl = null;
        let listBody = null;
        let headerTitleEl = null;
        let headerControlsEl = null;
        let pauseAllBtn = null;
        let cancelAllBtn = null;
        let expandBtn = null;
        let minimizeBtn = null;
        let footer = null;
        let footerStatsEl = null;
        let footerActionsEl = null;
        let clearFinishedBtn = null;
        let dismissAllBtn = null;
        let lastRenderedDownloads = {};
        let lastRenderedBackupTasks = {};
        let bootstrapDone = false;
        let panelMinimized = false;
        let expandedMode = false;
        let activeFilter = "all";
        let lastVisibleCount = 0;
        let lastHasRunning = false;

        const BUTTON_BASE_CLASS =
            "relative inline-flex items-center justify-center gap-1.5 cursor-pointer whitespace-nowrap appearance-none border border-solid border-border/60 rounded-md text-xs font-medium font-inter transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50";
        const ACTION_ICON_BTN_CLASS =
            "inline-flex size-7 shrink-0 cursor-pointer items-center justify-center rounded-md border-0 bg-transparent p-0 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:pointer-events-none disabled:opacity-40";
        const HEADER_ICON_BTN_CLASS =
            "inline-flex size-7 shrink-0 cursor-pointer items-center justify-center rounded-md border-0 bg-transparent p-0 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:pointer-events-none disabled:opacity-40";
        const WRAPPER_CLASS =
            "pointer-events-none flex w-full justify-end transition-all duration-300 ease-out";
        const PANEL_CLASS =
            "pointer-events-auto flex flex-col overflow-hidden";
        const ITEM_CLASS = "hf-downloader-item";

        const registerGlobalAction = (name, action) => {
            if (typeof window === "undefined") return;
            if (!window.hfDownloader) {
                window.hfDownloader = {};
            }
            window.hfDownloader[name] = action;
        };

        const getPanelState = () => ({
            minimized: panelMinimized,
            collapsed: false,
            expanded: expandedMode,
            hasRunning: lastHasRunning,
            hasEntries: lastVisibleCount > 0
        });

        const publishPanelState = () => {
            if (typeof window === "undefined") return;
            if (!window.hfDownloader) {
                window.hfDownloader = {};
            }
            const state = getPanelState();
            window.hfDownloader.downloadPanelState = state;
            window.dispatchEvent(new CustomEvent("hfDownloader:panelState", { detail: state }));
        };

        const applyPanelVisibility = () => {
            if (!panel || !panelWrapper) return;
            const visible = Boolean(lastVisibleCount && !panelMinimized);
            panelWrapper.classList.toggle("is-expanded", expandedMode);
            panel.classList.toggle("is-expanded", expandedMode);
            if (expandBtn) {
                if (expandedMode) {
                    expandBtn.innerHTML = `<i class="icon-[lucide--minimize-2] size-4"></i>`;
                    expandBtn.title = "Compact view";
                } else {
                    expandBtn.innerHTML = `<span>View all</span>`;
                    expandBtn.title = "View all downloads";
                }
                expandBtn.setAttribute("aria-label", expandBtn.title);
            }
            if (pauseAllBtn && cancelAllBtn && headerControlsEl && footerActionsEl) {
                if (expandedMode) {
                    if (pauseAllBtn.parentElement !== headerControlsEl) {
                        headerControlsEl.insertBefore(pauseAllBtn, expandBtn || null);
                    }
                    if (cancelAllBtn.parentElement !== headerControlsEl) {
                        headerControlsEl.insertBefore(cancelAllBtn, expandBtn || null);
                    }
                } else {
                    if (pauseAllBtn.parentElement !== footerActionsEl) {
                        footerActionsEl.insertBefore(pauseAllBtn, clearFinishedBtn || null);
                    }
                    if (cancelAllBtn.parentElement !== footerActionsEl) {
                        footerActionsEl.insertBefore(cancelAllBtn, clearFinishedBtn || null);
                    }
                }
            }

            if (!visible) {
                panel.style.display = "none";
                panelWrapper.style.display = "none";
                if (modalOverlay) modalOverlay.style.display = "none";
                setNativeStackPanelVisible(WRAPPER_ID, false);
                return;
            }

            panel.style.display = "flex";
            if (expandedMode && modalOverlay && modalShell) {
                if (panel.parentElement !== modalShell) {
                    modalShell.appendChild(panel);
                }
                panelWrapper.style.display = "none";
                setNativeStackPanelVisible(WRAPPER_ID, false);
                if (!modalOverlay.parentElement && document.body) {
                    document.body.appendChild(modalOverlay);
                }
                modalOverlay.style.display = "flex";
            } else {
                if (panel.parentElement !== panelWrapper) {
                    panelWrapper.appendChild(panel);
                }
                if (modalOverlay) modalOverlay.style.display = "none";
                panelWrapper.style.display = "flex";
                setNativeStackPanelVisible(panelWrapper, true, { id: WRAPPER_ID, priority: 20 });
            }
        };

        const setPanelMinimized = (value) => {
            panelMinimized = Boolean(value);
            if (panelMinimized) {
                expandedMode = false;
            }
            applyPanelVisibility();
            publishPanelState();
        };

        const setPanelExpanded = (value) => {
            expandedMode = Boolean(value);
            if (expandedMode) {
                panelMinimized = false;
            }
            applyPanelVisibility();
            publishPanelState();
            renderList(lastRenderedDownloads, lastRenderedBackupTasks);
        };

        registerGlobalAction("restoreDownloadPanel", () => {
            setPanelMinimized(false);
            updatePanelPosition();
        });
        registerGlobalAction("minimizeDownloadPanel", () => {
            setPanelMinimized(true);
        });
        registerGlobalAction("toggleDownloadPanel", () => {
            setPanelMinimized(!panelMinimized);
        });
        registerGlobalAction("setDownloadPanelExpanded", (value) => {
            setPanelExpanded(value);
        });
        registerGlobalAction("getDownloadPanelState", () => getPanelState());
        registerGlobalAction("pollDownloadStatusNow", () => pollStatus());

        const toUiStatus = (status) => {
            const norm = String(status || "").trim().toLowerCase();
            if (norm === "verifying" || norm === "completed") return "downloaded";
            if (norm === "interrupted") return "interrupted";
            return norm || "queued";
        };

        const statusLabel = (status) => {
            switch (status) {
                case "queued":
                    return "Queued";
                case "downloading":
                    return "Downloading";
                case "uploading":
                    return "Uploading";
                case "pausing":
                    return "Pausing";
                case "paused":
                    return "Paused";
                case "copying":
                    return "Copying";
                case "cleaning_cache":
                case "finalizing":
                    return "Finalizing";
                case "downloaded":
                    return "Completed";
                case "failed":
                    return "Failed";
                case "cancelled":
                    return "Cancelled";
                case "cancelling":
                    return "Cancelling";
                case "interrupted":
                    return "Interrupted";
                default:
                    return "Queued";
            }
        };

        const statusColor = (status) => {
            switch (status) {
                case "downloading":
                case "uploading":
                    return "var(--primary-background, var(--primary, #60a5fa))";
                case "copying":
                case "cleaning_cache":
                case "finalizing":
                    return "var(--primary, #93c5fd)";
                case "paused":
                case "pausing":
                    return "var(--warning-color, var(--warning, #d97706))";
                case "downloaded":
                    return "#22c55e";
                case "failed":
                    return "var(--destructive-background, #ef4444)";
                case "cancelled":
                case "cancelling":
                    return "var(--muted-foreground, #9ca3af)";
                case "interrupted":
                    return "var(--warning-color, var(--warning, #d97706))";
                default:
                    return "var(--muted-foreground, #9ca3af)";
            }
        };

        const resolveStatusText = (info) => {
            const phase = String(info?.phase || "").trim();
            if (!phase) {
                return statusLabel(info?.status);
            }

            const phaseLower = phase.toLowerCase();
            const genericPhases = new Set([
                "queued",
                "downloading",
                "uploading",
                "pausing",
                "paused",
                "copying",
                "cleaning_cache",
                "finalizing",
                "downloaded",
                "failed",
                "cancelled",
                "cancelling",
                "verifying",
                "completed"
            ]);
            if (genericPhases.has(phaseLower)) {
                return statusLabel(info?.status);
            }
            return phase;
        };

        const formatBytes = (value) => {
            if (value === null || value === undefined || Number.isNaN(Number(value))) return "--";
            const bytes = Number(value);
            if (bytes < 1024) return `${bytes} B`;
            if (bytes < 1048576) return `${(bytes / 1024).toFixed(0)} KB`;
            if (bytes < 1073741824) return `${(bytes / 1048576).toFixed(1)} MB`;
            return `${(bytes / 1073741824).toFixed(2)} GB`;
        };

        const formatSpeed = (speedBps) => {
            const num = Number(speedBps || 0);
            if (!Number.isFinite(num) || num <= 0) return "";
            if (num < 1048576) return `${(num / 1024).toFixed(0)} KB/s`;
            return `${(num / 1048576).toFixed(1)} MB/s`;
        };

        const formatEta = (seconds) => {
            if (!Number.isFinite(seconds) || seconds <= 0) return "";
            const totalSec = Math.ceil(seconds);
            if (totalSec < 60) return `${totalSec}s`;
            if (totalSec < 3600) {
                return `${Math.floor(totalSec / 60)}m ${totalSec % 60}s`;
            }
            const totalMin = Math.ceil(totalSec / 60);
            return `${Math.floor(totalMin / 60)}h ${totalMin % 60}m`;
        };

        const formatTimeLeft = (seconds) => {
            if (!Number.isFinite(seconds) || seconds <= 0) return "";
            if (seconds < 60) return "< 1 min left";
            const minutes = Math.round(seconds / 60);
            if (minutes < 60) return `${minutes} min left`;
            const hours = Math.floor(minutes / 60);
            const rest = minutes % 60;
            return rest === 0 ? `${hours}h left` : `${hours}h ${rest}m left`;
        };

        const computeEtaSeconds = (info) => {
            if (info?.eta_seconds != null && Number.isFinite(Number(info.eta_seconds)) && Number(info.eta_seconds) > 0) {
                return Number(info.eta_seconds);
            }
            const total = Number(info?.total_bytes || 0);
            const done = Number(info?.downloaded_bytes || 0);
            const speed = Number(info?.speed_bps || 0);
            if (total > done && speed > 0) {
                return (total - done) / speed;
            }
            return null;
        };

        const formatDisplayName = (info) => {
            const isBackup = info?._kind === "backup_upload" || info?._kind === "backup_download";
            const raw = String(info?.display_name || info?.folder || info?.requested_path || info?.filename || info?.id || "unknown").replace(/\/+$/, "");
            if (isBackup) return raw;
            const folder = String(info?.folder || "").replace(/^\/+|\/+$/g, "");
            const filename = String(info?.filename || "").replace(/^\/+/, "");
            if (folder && filename && !raw.includes(" / ")) {
                return `${folder} / ${filename}`;
            }
            const slashIdx = raw.lastIndexOf("/");
            if (slashIdx > 0 && slashIdx < raw.length - 1 && !raw.includes(" / ")) {
                return `${raw.slice(0, slashIdx)} / ${raw.slice(slashIdx + 1)}`;
            }
            return raw;
        };

        const computeProgressMetrics = (info) => {
            let pct = 0;
            let indeterminate = false;
            if (info._kind === "backup_upload") {
                if (info.status === "uploading" || info.status === "cancelling") {
                    indeterminate = true;
                } else if (SUCCESS_STATUSES.has(info.status)) {
                    pct = 100;
                }
            } else if (info._kind === "backup_download") {
                if (info.status === "downloading") {
                    const tot = info.total_files || 0;
                    const done = info.completed_files || 0;
                    if (tot > 0 && done > 0) {
                        pct = Math.min(100, Math.max(4, (done / tot) * 100));
                    } else {
                        indeterminate = true;
                    }
                } else if (SUCCESS_STATUSES.has(info.status)) {
                    pct = 100;
                }
            } else {
                const totalBytes = info.total_bytes || 0;
                const downloadedBytes = info.downloaded_bytes || 0;
                if (SUCCESS_STATUSES.has(info.status)) {
                    pct = 100;
                } else if (info.status === "queued" || info.status === "cancelling") {
                    indeterminate = true;
                } else if (
                    info.status === "downloading" ||
                    info.status === "paused" ||
                    info.status === "pausing" ||
                    info.status === "copying" ||
                    info.status === "finalizing"
                ) {
                    if (totalBytes > 0) {
                        pct = Math.min(100, Math.max(0, (downloadedBytes / totalBytes) * 100));
                    } else {
                        indeterminate = info.status === "downloading";
                    }
                }
            }
            const ringValue = indeterminate ? 25 : Math.round(pct);
            return { pct, indeterminate, ringValue };
        };

        const ensureStyles = () => {
            if (document.getElementById(STYLE_ID)) return;

            const style = document.createElement("style");
            style.id = STYLE_ID;
            style.textContent = `
                #hf-downloader-modal-overlay,
                #${PANEL_ID} {
                    --hf-dl-surface: var(--comfy-menu-bg, var(--modal-panel-background, var(--background, #202024)));
                    --hf-dl-modal-surface: var(--modal-panel-background, var(--comfy-menu-bg, var(--background, #161618)));
                    --hf-dl-card: var(--card, var(--comfy-input-bg, var(--secondary-background, color-mix(in srgb, var(--foreground, #f4f4f5) 4%, var(--comfy-menu-bg, #202024)))));
                    --hf-dl-fg: var(--foreground, var(--base-foreground, var(--input-text, #f4f4f5)));
                    --hf-dl-muted: var(--muted-foreground, var(--descrip-text, #9ca0a8));
                    --hf-dl-border: var(--border-default, var(--interface-stroke, var(--border-color, color-mix(in srgb, var(--foreground, #f4f4f5) 12%, transparent))));
                    --hf-dl-divider: color-mix(in srgb, var(--border-default, var(--foreground, #f4f4f5)) 55%, transparent);
                    --hf-dl-btn-bg: var(--secondary-background, var(--secondary, color-mix(in srgb, var(--foreground, #f4f4f5) 8%, transparent)));
                    --hf-dl-btn-hover: var(--secondary-background-hover, var(--accent, color-mix(in srgb, var(--foreground, #f4f4f5) 15%, transparent)));
                    --hf-dl-row-hover: color-mix(in srgb, var(--foreground, #f4f4f5) 5%, transparent);
                    --hf-dl-progress-fill: color-mix(in srgb, var(--foreground, #f4f4f5) 8%, transparent);
                    --hf-dl-danger: var(--destructive-background, #ef4444);
                    --hf-dl-warning: var(--warning-color, var(--warning, #d97706));
                    --hf-dl-success: #22c55e;
                }

                #hf-downloader-modal-overlay {
                    position: fixed;
                    inset: 0;
                    z-index: 10050;
                    display: none;
                    align-items: center;
                    justify-content: center;
                    padding: 24px;
                    background: rgba(0, 0, 0, 0.58);
                    backdrop-filter: blur(4px);
                    box-sizing: border-box;
                }
                #hf-downloader-modal-shell {
                    position: relative;
                    display: flex;
                    width: min(860px, calc(100vw - 48px));
                    height: min(640px, calc(100vh - 64px));
                    padding-right: 48px;
                    box-sizing: border-box;
                }
                .hf-dlm-close {
                    position: absolute;
                    top: 0;
                    right: 0;
                    z-index: 2;
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    width: 36px;
                    height: 36px;
                    border-radius: 9999px;
                    border: 1px solid var(--hf-dl-border);
                    background: var(--hf-dl-modal-surface);
                    color: var(--hf-dl-fg);
                    cursor: pointer;
                    box-shadow: var(--shadow-interface, 0 6px 20px rgba(0, 0, 0, 0.35));
                    transition: background-color 120ms ease;
                }
                .hf-dlm-close:hover {
                    background: var(--hf-dl-btn-hover);
                }

                #${PANEL_ID} {
                    position: relative;
                    width: min(350px, calc(100vw - 32px));
                    max-width: min(350px, calc(100vw - 32px));
                    min-width: min(300px, calc(100vw - 32px));
                    max-height: min(68vh, 560px);
                    box-sizing: border-box;
                    border-radius: 8px;
                    border: 1px solid var(--hf-dl-border);
                    background: var(--hf-dl-surface);
                    color: var(--hf-dl-fg);
                    box-shadow: var(--shadow-interface, 0 14px 36px rgba(0, 0, 0, 0.35));
                    overflow: hidden;
                    pointer-events: auto;
                    display: flex;
                    flex-direction: column;
                }
                #${PANEL_ID}.is-expanded {
                    width: 100%;
                    max-width: 100%;
                    min-width: 0;
                    height: 100%;
                    max-height: 100%;
                    border-radius: 16px;
                    border: 1px solid var(--hf-dl-border);
                    background: var(--hf-dl-modal-surface);
                    box-shadow: inset 0 1px 0 color-mix(in srgb, var(--hf-dl-fg) 6%, transparent), 0 24px 64px rgba(0, 0, 0, 0.5);
                }

                #${PANEL_ID} .hf-queue-header {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    gap: 8px;
                    padding: 10px 12px 8px 14px;
                    background: transparent;
                    flex-shrink: 0;
                }
                #${PANEL_ID}.is-expanded .hf-queue-header {
                    padding: 20px 24px 0 24px;
                    gap: 12px;
                }
                #${PANEL_ID} .hf-queue-header-title {
                    font-size: 11px;
                    font-weight: 500;
                    letter-spacing: 0.04em;
                    text-transform: uppercase;
                    line-height: 1.2;
                    color: var(--hf-dl-muted);
                    min-width: 0;
                    flex: 1 1 auto;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }
                #${PANEL_ID}.is-expanded .hf-queue-header-title {
                    font-size: 18px;
                    font-weight: 600;
                    letter-spacing: normal;
                    text-transform: none;
                    color: var(--hf-dl-fg);
                }
                #${PANEL_ID} .hf-queue-header-controls {
                    display: inline-flex;
                    align-items: center;
                    gap: 6px;
                    flex-shrink: 0;
                }
                #${PANEL_ID} .hf-downloader-expand {
                    height: auto;
                    width: auto;
                    padding: 2px 4px;
                    font-size: 11.5px;
                    font-weight: 400;
                    color: var(--hf-dl-muted);
                    background: transparent;
                    border: none;
                    border-radius: 6px;
                }
                #${PANEL_ID} .hf-downloader-expand:hover:not(:disabled) {
                    background: transparent;
                    color: var(--hf-dl-fg);
                }
                #${PANEL_ID} .hf-downloader-minimize {
                    color: var(--hf-dl-muted);
                }
                #${PANEL_ID} .hf-downloader-minimize:hover:not(:disabled) {
                    background: var(--hf-dl-btn-hover);
                    color: var(--hf-dl-fg);
                }
                #${PANEL_ID}.is-expanded .hf-downloader-expand,
                #${PANEL_ID}.is-expanded .hf-downloader-minimize {
                    display: none;
                }
                #${PANEL_ID} .hf-queue-action-pill {
                    display: inline-flex;
                    align-items: center;
                    gap: 4px;
                    height: 26px;
                    padding: 0 7px;
                    border-radius: 8px;
                    border: none;
                    font-size: 11px;
                    font-weight: 500;
                    cursor: pointer;
                    white-space: nowrap;
                    background: var(--hf-dl-btn-bg);
                    color: var(--hf-dl-fg);
                    transition: background-color 150ms ease, color 150ms ease, opacity 150ms ease;
                }
                #${PANEL_ID}.is-expanded .hf-queue-action-pill {
                    height: 30px;
                    padding: 0 11px;
                    font-size: 12px;
                    gap: 5px;
                }
                #${PANEL_ID} .hf-queue-action-pill:hover:not(:disabled) {
                    background: var(--hf-dl-btn-hover);
                    color: var(--hf-dl-fg);
                }
                #${PANEL_ID} .hf-queue-action-pill:disabled {
                    opacity: 0.45;
                    cursor: not-allowed;
                }
                #${PANEL_ID} .hf-queue-cancel-all:hover:not(:disabled) {
                    background: color-mix(in srgb, var(--hf-dl-danger) 20%, transparent);
                    color: var(--hf-dl-danger);
                }

                #${PANEL_ID} .hf-dlm-filterbar {
                    display: none;
                    align-self: flex-start;
                    gap: 2px;
                    border-radius: 10px;
                    background: var(--hf-dl-btn-bg);
                    padding: 3px;
                    margin: 12px 24px 0 24px;
                    flex-shrink: 0;
                }
                #${PANEL_ID}.is-expanded .hf-dlm-filterbar.visible {
                    display: inline-flex;
                }
                #${PANEL_ID} .hf-dlm-filter-chip {
                    height: 26px;
                    border-radius: 7px;
                    padding: 0 11px;
                    font-size: 13px;
                    font-weight: 400;
                    line-height: 1;
                    border: 0;
                    background: transparent;
                    color: var(--hf-dl-muted);
                    cursor: pointer;
                    white-space: nowrap;
                    transition: background-color 120ms ease, color 120ms ease;
                }
                #${PANEL_ID} .hf-dlm-filter-chip:hover {
                    color: var(--hf-dl-fg);
                }
                #${PANEL_ID} .hf-dlm-filter-chip.is-active {
                    background: var(--hf-dl-btn-hover);
                    color: var(--hf-dl-fg);
                    font-weight: 500;
                }

                #${PANEL_ID} .hf-downloader-body {
                    display: flex;
                    flex-direction: column;
                    margin: 0 12px 12px 12px;
                    border-radius: 8px;
                    background: var(--hf-dl-card);
                    overflow-y: auto;
                    min-height: 0;
                    flex: 1 1 auto;
                    scrollbar-width: none;
                }
                #${PANEL_ID} .hf-downloader-body::-webkit-scrollbar {
                    display: none;
                }
                #${PANEL_ID}.is-expanded .hf-downloader-body {
                    margin: 16px 24px;
                    border-radius: 14px;
                    background: var(--hf-dl-card);
                    flex: 0 1 auto;
                }
                #${PANEL_ID}.is-expanded .hf-dlm-filterbar.visible + .hf-downloader-body {
                    margin-top: 12px;
                }

                #${PANEL_ID} .hf-downloader-item {
                    position: relative;
                    display: flex;
                    align-items: center;
                    gap: 10px;
                    min-height: 48px;
                    padding: 9px 10px 9px 12px;
                    border-top: 1px solid var(--hf-dl-divider);
                    border-radius: 0;
                    background-color: transparent;
                    transition: background-color 140ms ease;
                    flex-shrink: 0;
                    box-sizing: border-box;
                }
                #${PANEL_ID} .hf-downloader-item:first-child {
                    border-top: none;
                }
                #${PANEL_ID} .hf-downloader-item:hover {
                    background-color: var(--hf-dl-row-hover);
                }
                #${PANEL_ID} .hf-downloader-item.has-detail {
                    align-items: flex-start;
                }
                #${PANEL_ID}.is-expanded .hf-downloader-item {
                    min-height: 72px;
                    padding: 10px 18px;
                    gap: 12px;
                    background-image: none !important;
                }
                #${PANEL_ID}.is-expanded .hf-downloader-item:hover {
                    background-color: var(--hf-dl-row-hover);
                }

                #${PANEL_ID} .hf-item-leading {
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    flex-shrink: 0;
                    width: 14px;
                    height: 14px;
                    margin-top: 2px;
                    align-self: flex-start;
                    color: var(--hf-dl-fg);
                }
                #${PANEL_ID}.is-expanded .hf-item-leading {
                    width: 32px;
                    height: 32px;
                    margin-top: 0;
                    margin-right: 2px;
                    align-self: center;
                }
                #${PANEL_ID} .hf-dl-icon-compact {
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    width: 14px;
                    height: 14px;
                }
                #${PANEL_ID} .hf-dlm-ring-wrap {
                    display: none;
                    align-items: center;
                    justify-content: center;
                    width: 32px;
                    height: 32px;
                }
                #${PANEL_ID}.is-expanded .hf-dl-icon-compact {
                    display: none;
                }
                #${PANEL_ID}.is-expanded .hf-dlm-ring-wrap {
                    display: inline-flex;
                }

                #${PANEL_ID} .hf-dlm-icon-circle {
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    width: 32px;
                    height: 32px;
                    border-radius: 9999px;
                }
                #${PANEL_ID} .hf-dlm-icon-circle.ok {
                    background: color-mix(in srgb, var(--hf-dl-success) 15%, transparent);
                    color: var(--hf-dl-success);
                }
                #${PANEL_ID} .hf-dlm-icon-circle.error {
                    background: color-mix(in srgb, var(--hf-dl-danger) 15%, transparent);
                    color: var(--hf-dl-danger);
                }
                #${PANEL_ID} .hf-dlm-icon-circle.muted {
                    background: color-mix(in srgb, var(--hf-dl-fg) 8%, transparent);
                    color: var(--hf-dl-muted);
                }
                #${PANEL_ID} .hf-dlm-icon-circle.warn {
                    background: color-mix(in srgb, var(--hf-dl-warning) 15%, transparent);
                    color: var(--hf-dl-warning);
                }

                #${PANEL_ID} .hf-dlm-ring {
                    position: relative;
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    width: 32px;
                    height: 32px;
                    border-radius: 9999px;
                    color: var(--hf-dl-fg);
                }
                #${PANEL_ID} .hf-dlm-ring-svg {
                    position: absolute;
                    inset: 0;
                    transform: rotate(-90deg);
                }
                #${PANEL_ID} .hf-dlm-ring-svg.is-spinning {
                    animation: hfRingSpin 900ms linear infinite;
                }
                #${PANEL_ID} .hf-dlm-ring-track {
                    stroke: color-mix(in srgb, var(--hf-dl-fg) 22%, transparent);
                    fill: none;
                    stroke-width: 2;
                }
                #${PANEL_ID} .hf-dlm-ring-arc {
                    stroke: var(--hf-dl-fg);
                    fill: none;
                    stroke-width: 2;
                    stroke-linecap: round;
                    transition: stroke-dashoffset 300ms ease, opacity 150ms ease;
                }
                #${PANEL_ID} .hf-dlm-ring.is-paused .hf-dlm-ring-arc {
                    opacity: 0.55 !important;
                }
                #${PANEL_ID} .hf-dlm-ring-icon {
                    position: relative;
                    z-index: 1;
                }
                @keyframes hfRingSpin {
                    from { transform: rotate(-90deg); }
                    to { transform: rotate(270deg); }
                }
                .hf-spin-icon {
                    animation: hfIconSpin 900ms linear infinite;
                }
                @keyframes hfIconSpin {
                    from { transform: rotate(0deg); }
                    to { transform: rotate(360deg); }
                }

                #${PANEL_ID} .hf-downloader-content {
                    min-width: 0;
                    flex: 1 1 auto;
                    display: flex;
                    flex-direction: column;
                    gap: 2px;
                }
                #${PANEL_ID}.is-expanded .hf-downloader-content {
                    gap: 3px;
                    padding-right: 10px;
                }
                #${PANEL_ID} .hf-downloader-name {
                    font-size: 12.5px;
                    font-weight: 400;
                    line-height: 16px;
                    color: var(--hf-dl-fg);
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }
                #${PANEL_ID}.is-expanded .hf-downloader-name {
                    font-size: 13px;
                    font-weight: 500;
                    line-height: 1.35;
                }
                #${PANEL_ID} .hf-downloader-subtitle {
                    font-size: 11px;
                    line-height: 14px;
                    color: var(--hf-dl-muted);
                    font-variant-numeric: tabular-nums;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }
                #${PANEL_ID} .hf-downloader-row-actions {
                    display: inline-flex;
                    align-items: center;
                    gap: 4px;
                    flex-shrink: 0;
                }
                #${PANEL_ID}.is-expanded .hf-downloader-row-actions {
                    gap: 8px;
                }
                #${PANEL_ID} .hf-row-primary-btn {
                    display: none;
                    align-items: center;
                    justify-content: center;
                    gap: 6px;
                    border: none;
                    cursor: pointer;
                    background: var(--hf-dl-btn-bg);
                    color: var(--hf-dl-fg);
                    font-weight: 500;
                    transition: background-color 120ms ease, opacity 120ms ease;
                }
                #${PANEL_ID} .hf-row-primary-btn:hover:not(:disabled) {
                    background: var(--hf-dl-btn-hover);
                }
                #${PANEL_ID} .hf-row-primary-btn:disabled {
                    opacity: 0.45;
                    cursor: default;
                }
                #${PANEL_ID}:not(.is-expanded) .hf-row-primary-btn {
                    width: 28px;
                    height: 28px;
                    padding: 0;
                    border-radius: 7px;
                }
                #${PANEL_ID} .hf-row-primary-btn.is-retry {
                    border: 1px solid color-mix(in srgb, var(--hf-dl-fg) 10%, transparent);
                }
                #${PANEL_ID}:not(.is-expanded) .hf-row-primary-btn .hf-btn-label {
                    display: none;
                }
                #${PANEL_ID}.is-expanded .hf-row-primary-btn {
                    height: 32px;
                    padding: 0 12px;
                    border-radius: 8px;
                    font-size: 13px;
                }
                #${PANEL_ID} .hf-row-close-btn {
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    width: 28px;
                    height: 28px;
                    padding: 0;
                    border: none;
                    border-radius: 7px;
                    background: transparent;
                    color: var(--hf-dl-muted);
                    opacity: 0.65;
                    cursor: pointer;
                    transition: opacity 120ms ease, background-color 120ms ease, color 120ms ease;
                }
                #${PANEL_ID} .hf-row-close-btn:hover:not(:disabled) {
                    opacity: 1;
                    background: var(--hf-dl-row-hover);
                    color: var(--hf-dl-fg);
                }
                #${PANEL_ID} .hf-row-close-btn:disabled {
                    opacity: 0.35;
                    cursor: default;
                }

                #${PANEL_ID} .hf-downloader-error {
                    margin-top: 3px;
                    font-size: 11px;
                    line-height: 1.3;
                    color: var(--hf-dl-danger);
                    white-space: normal;
                    word-break: break-word;
                    display: none;
                }
                #${PANEL_ID} .hf-downloader-error a {
                    color: var(--primary, #60a5fa);
                    text-decoration: underline;
                    cursor: pointer;
                }
                #${PANEL_ID} .hf-downloader-gated-callout {
                    margin-top: 6px;
                    padding: 7px 9px;
                    border-radius: 8px;
                    background: color-mix(in srgb, var(--hf-dl-warning) 12%, transparent);
                    border: 1px solid color-mix(in srgb, var(--hf-dl-warning) 42%, transparent);
                    color: var(--hf-dl-warning);
                    font-size: 11px;
                    line-height: 1.35;
                    display: none;
                    align-items: flex-start;
                    gap: 7px;
                    word-break: break-word;
                }
                #${PANEL_ID} .hf-downloader-gated-text {
                    min-width: 0;
                    flex: 1 1 auto;
                }
                #${PANEL_ID} .hf-downloader-actions {
                    margin-top: 6px;
                    display: none;
                    flex-wrap: wrap;
                    align-items: center;
                    gap: 6px;
                }
                #${PANEL_ID} .hf-downloader-actions.visible {
                    display: inline-flex;
                }
                #${PANEL_ID} .hf-downloader-agreement-hint {
                    font-size: 11px;
                    color: var(--hf-dl-muted);
                }
                #${PANEL_ID} .hf-downloader-action-btn {
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    gap: 5px;
                    height: 26px;
                    padding: 0 9px;
                    border-radius: 6px;
                    font-size: 11px;
                    font-weight: 500;
                    line-height: 1;
                    text-decoration: none;
                }
                #${PANEL_ID} .hf-downloader-action-btn-amber {
                    background: color-mix(in srgb, var(--hf-dl-warning) 16%, transparent);
                    border: 1px solid color-mix(in srgb, var(--hf-dl-warning) 42%, transparent);
                    color: var(--hf-dl-warning);
                }
                #${PANEL_ID} .hf-downloader-action-btn-amber:hover {
                    background: color-mix(in srgb, var(--hf-dl-warning) 26%, transparent);
                }

                #${PANEL_ID} .hf-downloader-footer {
                    display: none;
                    align-items: center;
                    justify-content: flex-end;
                    flex-wrap: wrap;
                    gap: 6px;
                    padding: 0 12px 12px 12px;
                    background: transparent;
                    flex-shrink: 0;
                    margin-top: auto;
                }
                #${PANEL_ID} .hf-downloader-footer.visible {
                    display: flex;
                }
                #${PANEL_ID}.is-expanded .hf-downloader-footer {
                    display: flex;
                    justify-content: space-between;
                    flex-wrap: nowrap;
                    padding: 12px 24px 16px 24px;
                    border-top: 1px solid var(--hf-dl-divider);
                    margin-top: auto;
                }
                #${PANEL_ID} .hf-dlm-footer-stats {
                    display: none;
                    align-items: center;
                    gap: 6px;
                    font-size: 12px;
                    color: var(--hf-dl-muted);
                    font-variant-numeric: tabular-nums;
                }
                #${PANEL_ID}.is-expanded .hf-dlm-footer-stats {
                    display: inline-flex;
                }
                #${PANEL_ID} .hf-dlm-footer-sep {
                    opacity: 0.4;
                }
                #${PANEL_ID} .hf-dlm-footer-actions {
                    display: inline-flex;
                    align-items: center;
                    justify-content: flex-end;
                    flex-wrap: wrap;
                    gap: 6px;
                }
                #${PANEL_ID} .hf-dlm-footer-actions .hf-queue-action-pill {
                    height: 28px;
                    padding: 0 10px;
                    font-size: 12px;
                    gap: 5px;
                }
                #${PANEL_ID} .hf-downloader-footer-btn {
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    gap: 6px;
                    height: 28px;
                    padding: 0 10px;
                    font-size: 12px;
                    line-height: 1;
                    font-weight: 500;
                    border-radius: 8px;
                    border: none;
                    background: var(--hf-dl-btn-bg);
                    color: var(--hf-dl-fg);
                    cursor: pointer;
                    transition: background-color 120ms ease;
                }
                #${PANEL_ID}.is-expanded .hf-downloader-footer-btn {
                    height: 32px;
                    padding: 0 12px;
                    font-size: 13px;
                }
                #${PANEL_ID} .hf-downloader-footer-btn:hover {
                    background: var(--hf-dl-btn-hover);
                }
                #${PANEL_ID}.hf-downloader-collapsed .hf-dlm-filterbar,
                #${PANEL_ID}.hf-downloader-collapsed .hf-downloader-body,
                #${PANEL_ID}.hf-downloader-collapsed .hf-downloader-footer {
                    display: none !important;
                }
            `;
            document.head.appendChild(style);
        };

        const updatePanelPosition = () => {
            applyPanelVisibility();
        };

        const apiFetch = (url, options) => {
            if (api && typeof api.fetchApi === "function") {
                return api.fetchApi(url, options);
            }
            return fetch(url, options);
        };

        const postJson = async (url, payload) => {
            const resp = await apiFetch(url, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload || {})
            });
            if (!resp.ok) {
                throw new Error(`HTTP ${resp.status}`);
            }
            return resp.json().catch(() => ({}));
        };

        const CONTROL_PENDING_TTL_MS = 2500;
        const pendingControlActions = new Map(); // id -> { kind, statusAtClick, expiresAt }

        const markControlPending = (id, kind, currentStatus) => {
            if (!id) return;
            pendingControlActions.set(id, {
                kind,
                statusAtClick: String(currentStatus || ""),
                expiresAt: Date.now() + CONTROL_PENDING_TTL_MS,
            });
        };

        const isControlPendingFor = (id, kind, currentStatus) => {
            const entry = pendingControlActions.get(id);
            if (!entry) return false;
            if (Date.now() > entry.expiresAt || String(currentStatus || "") !== entry.statusAtClick) {
                pendingControlActions.delete(id);
                return false;
            }
            return entry.kind === kind || entry.kind === "cancel";
        };

        const triggerControlFollowUpPoll = () => {
            void pollStatus();
            setTimeout(() => {
                void pollStatus();
            }, 400);
        };

        const cancelDownload = async (downloadId, currentStatus = "") => {
            if (!downloadId) return;
            markControlPending(downloadId, "cancel", currentStatus);
            try {
                await postJson("/cancel_download", { download_id: downloadId });
                triggerControlFollowUpPoll();
            } catch (err) {
                pendingControlActions.delete(downloadId);
                console.warn("[HF Downloader] Failed to cancel download:", err);
            }
        };

        const pauseDownload = async (downloadId, currentStatus = "") => {
            if (!downloadId) return;
            markControlPending(downloadId, "pause", currentStatus);
            try {
                await postJson("/pause_download", { download_id: downloadId });
                triggerControlFollowUpPoll();
            } catch (err) {
                pendingControlActions.delete(downloadId);
                console.warn("[HF Downloader] Failed to pause download:", err);
            }
        };

        const resumeDownload = async (downloadId, currentStatus = "") => {
            if (!downloadId) return;
            markControlPending(downloadId, "resume", currentStatus);
            try {
                await postJson("/resume_download", { download_id: downloadId });
                triggerControlFollowUpPoll();
            } catch (err) {
                pendingControlActions.delete(downloadId);
                console.warn("[HF Downloader] Failed to resume download:", err);
            }
        };

        const cancelBackupTask = async (taskId, currentStatus = "") => {
            if (!taskId) return;
            markControlPending(taskId, "cancel", currentStatus);
            try {
                await postJson("/cancel_backup_task", { task_id: taskId });
                triggerControlFollowUpPoll();
            } catch (err) {
                pendingControlActions.delete(taskId);
                console.warn("[HF Downloader] Failed to cancel backup task:", err);
            }
        };

        const pauseOrResumeAll = async () => {
            if (!pauseAllBtn) return;
            const mode = pauseAllBtn.dataset.mode || "pause";
            pauseAllBtn.disabled = true;
            try {
                if (mode === "resume") {
                    await postJson("/resume_download", { resume_all: true });
                } else {
                    await postJson("/pause_download", { pause_all: true });
                }
                triggerControlFollowUpPoll();
            } catch (err) {
                console.warn(`[HF Downloader] Failed to ${mode} all downloads:`, err);
            } finally {
                if (pauseAllBtn) pauseAllBtn.disabled = false;
            }
        };

        const cancelAllDownloadsAndBackups = async () => {
            if (cancelAllBtn) cancelAllBtn.disabled = true;
            try {
                await postJson("/cancel_download", { cancel_all: true, include_backups: true });
                triggerControlFollowUpPoll();
            } catch (err) {
                console.warn("[HF Downloader] Failed to cancel all items:", err);
            } finally {
                if (cancelAllBtn) cancelAllBtn.disabled = false;
            }
        };

        const retryDownload = async (payload) => {
            if (!payload || typeof payload !== "object") return null;
            try {
                const data = await postJson("/queue_download", { models: [payload] });
                const queued = Array.isArray(data?.queued) ? data.queued : [];
                return queued[0] || null;
            } catch (err) {
                console.warn("[HF Downloader] Retry request failed:", err);
                return null;
            }
        };

        const resumeInterrupted = async (downloadId) => {
            if (!downloadId) return null;
            try {
                const data = await postJson("/resume_interrupted", { download_id: downloadId });
                const queued = Array.isArray(data?.queued) ? data.queued : [];
                return queued[0] || null;
            } catch (err) {
                console.warn("[HF Downloader] Resume request failed:", err);
                return null;
            }
        };

        const dismissInterrupted = async (downloadId) => {
            if (!downloadId) return false;
            try {
                const resp = await apiFetch("/dismiss_interrupted", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ download_id: downloadId })
                });
                return resp.ok;
            } catch (err) {
                console.warn("[HF Downloader] Dismiss request failed:", err);
                return false;
            }
        };

        const dismissEntriesByStatus = (includeFailed = false) => {
            const combined = [
                ...Object.entries(lastRenderedDownloads || {}).map(([id, info]) => ({ id, ...(info || {}) })),
                ...Object.entries(lastRenderedBackupTasks || {}).map(([id, info]) => ({ id, ...(info || {}) }))
            ];
            for (const info of combined) {
                const status = toUiStatus(info?.status);
                if (ACTIVE_NON_TERMINAL_STATUSES.has(status)) continue;
                if (!includeFailed && status === "failed") continue;
                if (status === "interrupted") {
                    void dismissInterrupted(info.id);
                }
                dismissedEntryIds.add(info.id);
            }
            renderList(lastRenderedDownloads, lastRenderedBackupTasks);
        };

        const ensurePanel = () => {
            if (panel && panelWrapper) return panel;
            ensureStyles();

            panelWrapper = document.createElement("div");
            panelWrapper.id = WRAPPER_ID;
            panelWrapper.setAttribute("data-testid", "hf-downloads-overlay");
            panelWrapper.className = WRAPPER_CLASS;
            panelWrapper.style.display = "none";

            modalOverlay = document.createElement("div");
            modalOverlay.id = "hf-downloader-modal-overlay";
            modalOverlay.style.display = "none";
            modalOverlay.addEventListener("click", (event) => {
                if (event.target === modalOverlay) {
                    setPanelExpanded(false);
                }
            });

            modalShell = document.createElement("div");
            modalShell.id = "hf-downloader-modal-shell";

            modalCloseBtn = document.createElement("button");
            modalCloseBtn.type = "button";
            modalCloseBtn.className = "hf-dlm-close";
            modalCloseBtn.title = "Compact view";
            modalCloseBtn.setAttribute("aria-label", "Compact view");
            modalCloseBtn.innerHTML = `<i class="icon-[lucide--x] size-[18px]"></i>`;
            modalCloseBtn.addEventListener("click", (event) => {
                event.stopPropagation();
                setPanelExpanded(false);
            });
            modalShell.appendChild(modalCloseBtn);
            modalOverlay.appendChild(modalShell);

            panel = document.createElement("div");
            panel.id = PANEL_ID;
            panel.className = PANEL_CLASS;
            panel.style.display = "none";

            const header = document.createElement("div");
            header.className = "hf-queue-header";

            headerTitleEl = document.createElement("div");
            headerTitleEl.className = "hf-queue-header-title";
            headerTitleEl.setAttribute("data-testid", "hf-queue-header-title");
            headerTitleEl.textContent = "Downloads";

            const controls = document.createElement("div");
            controls.className = "hf-queue-header-controls";
            headerControlsEl = controls;

            pauseAllBtn = document.createElement("button");
            pauseAllBtn.type = "button";
            pauseAllBtn.setAttribute("data-testid", "hf-queue-pause-all-btn");
            pauseAllBtn.className = "hf-queue-action-pill hf-queue-pause-all";
            pauseAllBtn.style.display = "none";
            pauseAllBtn.addEventListener("click", (event) => {
                event.stopPropagation();
                void pauseOrResumeAll();
            });

            cancelAllBtn = document.createElement("button");
            cancelAllBtn.type = "button";
            cancelAllBtn.setAttribute("data-testid", "hf-queue-cancel-all-btn");
            cancelAllBtn.className = "hf-queue-action-pill hf-queue-cancel-all";
            cancelAllBtn.title = "Cancel all active downloads & backup tasks";
            cancelAllBtn.innerHTML =
                `<i class="icon-[lucide--x-circle] size-3.5 shrink-0"></i><span>Cancel all</span>`;
            cancelAllBtn.style.display = "none";
            cancelAllBtn.addEventListener("click", (event) => {
                event.stopPropagation();
                void cancelAllDownloadsAndBackups();
            });

            expandBtn = document.createElement("button");
            expandBtn.type = "button";
            expandBtn.setAttribute("data-testid", "hf-downloader-expand-btn");
            expandBtn.className = `${HEADER_ICON_BTN_CLASS} hf-downloader-expand`;
            expandBtn.innerHTML = `<span>View all</span>`;
            expandBtn.title = "View all downloads";
            expandBtn.setAttribute("aria-label", "View all downloads");
            expandBtn.addEventListener("click", (event) => {
                event.stopPropagation();
                setPanelExpanded(!expandedMode);
            });

            minimizeBtn = document.createElement("button");
            minimizeBtn.type = "button";
            minimizeBtn.setAttribute("data-testid", "hf-downloader-minimize-btn");
            minimizeBtn.className = `${HEADER_ICON_BTN_CLASS} hf-downloader-minimize`;
            minimizeBtn.innerHTML = `<i class="icon-[lucide--chevron-up] size-4"></i>`;
            minimizeBtn.title = "Minimize downloads";
            minimizeBtn.setAttribute("aria-label", "Minimize downloads");
            minimizeBtn.addEventListener("click", (event) => {
                event.stopPropagation();
                setPanelMinimized(true);
            });

            controls.appendChild(pauseAllBtn);
            controls.appendChild(cancelAllBtn);
            controls.appendChild(expandBtn);
            controls.appendChild(minimizeBtn);
            header.appendChild(headerTitleEl);
            header.appendChild(controls);

            filterBarEl = document.createElement("div");
            filterBarEl.className = "hf-dlm-filterbar";
            filterBarEl.setAttribute("role", "tablist");
            filterBarEl.setAttribute("aria-label", "Filter downloads");

            listBody = document.createElement("div");
            listBody.className = "hf-downloader-body";

            footer = document.createElement("div");
            footer.className = "hf-downloader-footer";

            footerStatsEl = document.createElement("div");
            footerStatsEl.className = "hf-dlm-footer-stats";

            const footerActions = document.createElement("div");
            footerActions.className = "hf-dlm-footer-actions";
            footerActionsEl = footerActions;

            clearFinishedBtn = document.createElement("button");
            clearFinishedBtn.type = "button";
            clearFinishedBtn.className = "hf-downloader-footer-btn";
            clearFinishedBtn.textContent = "Clear finished";
            clearFinishedBtn.style.display = "none";
            clearFinishedBtn.addEventListener("click", () => {
                dismissEntriesByStatus(false);
            });

            dismissAllBtn = document.createElement("button");
            dismissAllBtn.type = "button";
            dismissAllBtn.className = "hf-downloader-footer-btn";
            dismissAllBtn.textContent = "Dismiss all";
            dismissAllBtn.style.display = "none";
            dismissAllBtn.addEventListener("click", () => {
                dismissEntriesByStatus(true);
            });

            footerActions.appendChild(clearFinishedBtn);
            footerActions.appendChild(dismissAllBtn);
            footer.appendChild(footerStatsEl);
            footer.appendChild(footerActions);

            if (pauseAllBtn && cancelAllBtn && footerActionsEl && !expandedMode) {
                footerActionsEl.insertBefore(pauseAllBtn, clearFinishedBtn);
                footerActionsEl.insertBefore(cancelAllBtn, clearFinishedBtn);
            }

            panel.appendChild(header);
            panel.appendChild(filterBarEl);
            panel.appendChild(listBody);
            panel.appendChild(footer);
            panelWrapper.appendChild(panel);

            window.addEventListener("keydown", (event) => {
                if (event.key === "Escape" && expandedMode) {
                    setPanelExpanded(false);
                }
            });

            updatePanelPosition();
            return panel;
        };

        const isDismissedEntry = (entry) => {
            if (!dismissedEntryIds.has(entry.id)) return false;
            return (
                SUCCESS_STATUSES.has(entry.status) ||
                entry.status === "cancelled" ||
                entry.status === "interrupted" ||
                entry.status === "failed"
            );
        };

        const entryTimestampMs = (entry) => {
            return (
                (entry.finished_at || entry.updated_at || entry.started_at || entry.queued_at || 0) * 1000
            );
        };

        const stateIconForEntry = (entry) => {
            const status = entry.status;
            const kind = entry._kind || "download";

            if (status === "downloaded") {
                return {
                    key: "downloaded",
                    className: "icon-[lucide--check-check] size-4 text-green-400"
                };
            }
            if (status === "failed") {
                return {
                    key: "failed",
                    className: "icon-[lucide--alert-circle] size-4 text-red-400"
                };
            }
            if (status === "cancelled") {
                return {
                    key: "cancelled",
                    className: "icon-[lucide--x-circle] size-4 text-muted-foreground"
                };
            }
            if (status === "interrupted") {
                return {
                    key: "interrupted",
                    className: "icon-[lucide--triangle-alert] size-4 text-warning"
                };
            }
            if (status === "paused" || status === "pausing") {
                return {
                    key: "paused",
                    className: "icon-[lucide--pause] size-4 text-warning"
                };
            }
            if (kind === "backup_upload") {
                return {
                    key: `backup-up-${status}`,
                    className: status === "uploading"
                        ? "icon-[lucide--upload] size-4 text-blue-400"
                        : "icon-[lucide--upload] size-4 text-muted-foreground"
                };
            }
            if (kind === "backup_download") {
                return {
                    key: `backup-dl-${status}`,
                    className: status === "downloading"
                        ? "icon-[lucide--download] size-4 text-blue-400"
                        : "icon-[lucide--download] size-4 text-muted-foreground"
                };
            }
            if (status === "queued") {
                return {
                    key: "queued",
                    className: "icon-[lucide--clock] size-4 text-muted-foreground"
                };
            }
            return {
                key: `spin-${status}`,
                className: "pi pi-spinner-dotted pi-spin inline-flex size-4 items-center justify-center text-sm leading-none text-blue-400"
            };
        };

        const renderErrorWithLinks = (container, text) => {
            container.innerHTML = "";
            if (!text) return;
            const urlRegex = /(https?:\/\/[^\s<]+[^<.,:;"')\]\s])/g;
            const parts = text.split(urlRegex);
            for (const part of parts) {
                if (urlRegex.test(part)) {
                    const link = document.createElement("a");
                    link.href = part;
                    link.textContent = part;
                    link.target = "_blank";
                    link.rel = "noopener noreferrer";
                    container.appendChild(link);
                } else {
                    container.appendChild(document.createTextNode(part));
                }
            }
        };

        const isGatedEntry = (info) => {
            if (!info || typeof info !== "object") return false;
            const kind = info._kind || "download";
            const isBackup = kind === "backup_upload" || kind === "backup_download";
            if (isBackup || toUiStatus(info.status) !== "failed") return false;
            const errorCode = String(info.error_code || "").trim();
            const errorText = String(info.error || "").trim();
            const urlText = String(info.url || "").trim();
            const combined = `${urlText} ${errorText}`;
            if (
                errorCode.startsWith("civitai_") ||
                /civitai\.(com|green|red)|civitai api key|early access on civitai/i.test(combined)
            ) {
                return false;
            }
            const isHfContext =
                Boolean(String(info.repo_id || "").trim()) ||
                /huggingface\.co/i.test(`${info.repo_url || ""} ${urlText} ${errorText}`);
            const hasExplicitHfGatedMarkers =
                /gated|accept (its|the|model) terms|acceptance of its conditions|request access|ask for access|authorized list|agree to the license|license agreement/i.test(
                    errorText
                );
            const hasContextGatedMarkers =
                isHfContext && /\b403\b|restricted|agreement/i.test(errorText);
            return (
                errorCode === "gated_repo" ||
                errorCode === "hf_forbidden" ||
                errorCode === "hf_invalid_token" ||
                hasExplicitHfGatedMarkers ||
                hasContextGatedMarkers
            );
        };

        const createItemNode = () => {
            const item = document.createElement("div");
            item.className = ITEM_CLASS;

            const leading = document.createElement("span");
            leading.className = "hf-item-leading";

            const compactIconWrap = document.createElement("span");
            compactIconWrap.className = "hf-dl-icon-compact";

            const ringWrap = document.createElement("span");
            ringWrap.className = "hf-dlm-ring-wrap";

            const statusCircle = document.createElement("span");
            statusCircle.className = "hf-dlm-icon-circle ok";
            statusCircle.style.display = "none";

            const ringBox = document.createElement("span");
            ringBox.className = "hf-dlm-ring";
            ringBox.setAttribute("role", "progressbar");
            ringBox.setAttribute("aria-valuemin", "0");
            ringBox.setAttribute("aria-valuemax", "100");
            ringBox.style.display = "none";

            const svgNS = "http://www.w3.org/2000/svg";
            const ringSvg = document.createElementNS(svgNS, "svg");
            ringSvg.setAttribute("class", "hf-dlm-ring-svg");
            ringSvg.setAttribute("width", "32");
            ringSvg.setAttribute("height", "32");
            ringSvg.setAttribute("viewBox", "0 0 32 32");
            ringSvg.setAttribute("aria-hidden", "true");

            const ringTrack = document.createElementNS(svgNS, "circle");
            ringTrack.setAttribute("class", "hf-dlm-ring-track");
            ringTrack.setAttribute("cx", "16");
            ringTrack.setAttribute("cy", "16");
            ringTrack.setAttribute("r", "15");

            const ringArc = document.createElementNS(svgNS, "circle");
            ringArc.setAttribute("class", "hf-dlm-ring-arc");
            ringArc.setAttribute("cx", "16");
            ringArc.setAttribute("cy", "16");
            ringArc.setAttribute("r", "15");
            ringArc.setAttribute("pathLength", "100");
            ringArc.setAttribute("stroke-dasharray", "100 100");
            ringArc.setAttribute("stroke-dashoffset", "100");

            ringSvg.appendChild(ringTrack);
            ringSvg.appendChild(ringArc);

            const ringCenterIcon = document.createElement("i");
            ringCenterIcon.className = "hf-dlm-ring-icon icon-[lucide--download] size-3.5";

            ringBox.appendChild(ringSvg);
            ringBox.appendChild(ringCenterIcon);
            ringWrap.appendChild(statusCircle);
            ringWrap.appendChild(ringBox);

            leading.appendChild(compactIconWrap);
            leading.appendChild(ringWrap);

            const content = document.createElement("div");
            content.className = "hf-downloader-content";

            const name = document.createElement("div");
            name.className = "hf-downloader-name";

            const subtitle = document.createElement("div");
            subtitle.className = "hf-downloader-subtitle";

            const error = document.createElement("div");
            error.className = "hf-downloader-error";
            error.style.display = "none";

            const gatedCallout = document.createElement("div");
            gatedCallout.className = "hf-downloader-gated-callout";
            gatedCallout.style.display = "none";
            const gatedLockIcon = document.createElement("i");
            gatedLockIcon.className = "icon-[lucide--lock] size-3.5 shrink-0";
            gatedLockIcon.style.marginTop = "1px";
            gatedLockIcon.setAttribute("aria-hidden", "true");
            const gatedText = document.createElement("span");
            gatedText.className = "hf-downloader-gated-text";
            gatedCallout.appendChild(gatedLockIcon);
            gatedCallout.appendChild(gatedText);

            const actions = document.createElement("div");
            actions.className = "hf-downloader-actions";

            const agreementHint = document.createElement("span");
            agreementHint.className = "hf-downloader-agreement-hint";
            agreementHint.textContent = "Accept model agreement and retry download.";

            const repoLink = document.createElement("a");
            repoLink.className = `${BUTTON_BASE_CLASS} hf-downloader-action-btn hf-downloader-action-btn-amber`;
            const repoLinkIcon = document.createElement("i");
            repoLinkIcon.className = "icon-[lucide--external-link] size-3 shrink-0";
            repoLinkIcon.setAttribute("aria-hidden", "true");
            const repoLinkLabel = document.createElement("span");
            repoLinkLabel.textContent = "Accept license";
            repoLink.appendChild(repoLinkIcon);
            repoLink.appendChild(repoLinkLabel);
            repoLink.target = "_blank";
            repoLink.rel = "noopener noreferrer";
            repoLink.style.display = "none";

            const retryBtn = document.createElement("button");
            retryBtn.type = "button";
            retryBtn.className = `${BUTTON_BASE_CLASS} hf-downloader-action-btn bg-secondary text-foreground hover:bg-accent`;
            retryBtn.textContent = "Retry";
            retryBtn.style.display = "none";

            const dismissBtn = document.createElement("button");
            dismissBtn.type = "button";
            dismissBtn.className = `${BUTTON_BASE_CLASS} hf-downloader-action-btn bg-secondary text-foreground hover:bg-accent`;
            dismissBtn.textContent = "Dismiss";
            dismissBtn.style.display = "none";

            actions.appendChild(agreementHint);
            actions.appendChild(repoLink);
            actions.appendChild(retryBtn);
            actions.appendChild(dismissBtn);

            content.appendChild(name);
            content.appendChild(subtitle);
            content.appendChild(error);
            content.appendChild(gatedCallout);
            content.appendChild(actions);

            const rowActions = document.createElement("div");
            rowActions.className = "hf-downloader-row-actions";

            const pauseResumeBtn = document.createElement("button");
            pauseResumeBtn.type = "button";
            pauseResumeBtn.className = "hf-row-primary-btn";
            pauseResumeBtn.style.display = "none";

            const cancelBtn = document.createElement("button");
            cancelBtn.type = "button";
            cancelBtn.className = "hf-row-close-btn";
            cancelBtn.innerHTML = `<i class="icon-[lucide--x] size-3.5"></i>`;
            cancelBtn.style.display = "none";

            rowActions.appendChild(pauseResumeBtn);
            rowActions.appendChild(cancelBtn);

            item.appendChild(leading);
            item.appendChild(content);
            item.appendChild(rowActions);

            const refs = {
                root: item,
                compactIconWrap,
                statusCircle,
                ringBox,
                ringSvg,
                ringArc,
                ringCenterIcon,
                name,
                subtitle,
                pauseResumeBtn,
                cancelBtn,
                error,
                gatedCallout,
                gatedText,
                actions,
                agreementHint,
                repoLink,
                retryBtn,
                dismissBtn,
                pauseResumeMode: "none",
                compactIconKey: "",
                circleIconKey: "",
                currentDownloadId: "",
                currentIsBackup: false,
                lastStatus: ""
            };

            pauseResumeBtn.addEventListener("click", async (event) => {
                event.preventDefault();
                event.stopPropagation();
                if (!refs.currentDownloadId || refs.currentIsBackup) return;
                if (refs.pauseResumeMode === "pause") {
                    pauseResumeBtn.disabled = true;
                    void pauseDownload(refs.currentDownloadId, refs.lastStatus);
                } else if (refs.pauseResumeMode === "resume") {
                    pauseResumeBtn.disabled = true;
                    void resumeDownload(refs.currentDownloadId, refs.lastStatus);
                } else if (refs.pauseResumeMode === "resume_interrupted") {
                    const retryId = refs.currentDownloadId;
                    pauseResumeBtn.disabled = true;
                    const queued = await resumeInterrupted(retryId);
                    if (queued?.download_id) {
                        dismissedEntryIds.add(retryId);
                        renderList(lastRenderedDownloads, lastRenderedBackupTasks);
                    } else if (pauseResumeBtn.isConnected) {
                        pauseResumeBtn.disabled = false;
                    }
                } else if (refs.pauseResumeMode === "retry") {
                    const payload = refs.lastInfo?.retry_payload;
                    if (!payload || typeof payload !== "object") return;
                    const retryId = refs.currentDownloadId;
                    pauseResumeBtn.disabled = true;
                    const queued = await retryDownload(payload);
                    if (queued?.download_id) {
                        dismissedEntryIds.add(retryId);
                        renderList(lastRenderedDownloads, lastRenderedBackupTasks);
                    } else if (pauseResumeBtn.isConnected) {
                        pauseResumeBtn.disabled = false;
                    }
                }
            });

            cancelBtn.addEventListener("click", (event) => {
                event.preventDefault();
                event.stopPropagation();
                if (!refs.currentDownloadId) return;
                if (CAN_CANCEL_STATUSES.has(refs.lastStatus)) {
                    cancelBtn.disabled = true;
                    if (refs.currentIsBackup) {
                        void cancelBackupTask(refs.currentDownloadId, refs.lastStatus);
                    } else {
                        void cancelDownload(refs.currentDownloadId, refs.lastStatus);
                    }
                } else {
                    if (refs.lastStatus === "interrupted") {
                        void dismissInterrupted(refs.currentDownloadId);
                    }
                    dismissedEntryIds.add(refs.currentDownloadId);
                    renderList(lastRenderedDownloads, lastRenderedBackupTasks);
                }
            });

            return refs;
        };

        const isInvalidTokenEntry = (info) =>
            Boolean(info?.invalid_token) || String(info?.error_code || "").trim() === "hf_invalid_token";

        const buildSubtitleParts = (info) => {
            const stText = resolveStatusText(info);
            const parts = [];
            const gatedLabel = isInvalidTokenEntry(info) ? "Invalid HF token" : "License required";

            if (info._kind === "backup_upload") {
                parts.push("Backup upload");
                parts.push(isGatedEntry(info) ? gatedLabel : stText);
                return parts.join(" · ");
            }

            if (info._kind === "backup_download") {
                parts.push("Backup restore");
                parts.push(isGatedEntry(info) ? gatedLabel : stText);
                if (info.total_files > 0) {
                    parts.push(`${info.completed_files || 0}/${info.total_files} files`);
                }
                return parts.join(" · ");
            }

            if (isGatedEntry(info)) {
                parts.push(gatedLabel);
                return parts.join(" · ");
            }

            const totalBytes = info.total_bytes || 0;
            const downloadedBytes = info.downloaded_bytes || 0;
            const { pct } = computeProgressMetrics(info);
            const roundedPct = Math.round(pct);

            if (info.status === "downloading") {
                if (expandedMode) {
                    parts.push(`${roundedPct}%`);
                    if (totalBytes && downloadedBytes != null) {
                        parts.push(`${formatBytes(downloadedBytes)} / ${formatBytes(totalBytes)}`);
                    } else if (downloadedBytes) {
                        parts.push(formatBytes(downloadedBytes));
                    }
                    const spd = formatSpeed(info.speed_bps);
                    if (spd) parts.push(spd);
                    const eta = computeEtaSeconds(info);
                    if (eta != null) parts.push(`~${formatEta(eta)} left`);
                } else {
                    if (totalBytes > 0) {
                        parts.push(`${roundedPct}%`);
                    } else if (downloadedBytes > 0) {
                        parts.push(formatBytes(downloadedBytes));
                    }
                    const spd = formatSpeed(info.speed_bps);
                    if (spd) parts.push(spd);
                    const eta = computeEtaSeconds(info);
                    if (eta != null) parts.push(formatTimeLeft(eta));
                }
                return parts.join(" · ");
            }

            if (info.status === "paused" || info.status === "pausing") {
                parts.push(expandedMode ? `${stText} · ${roundedPct}%` : stText);
                if (totalBytes && downloadedBytes != null) {
                    parts.push(`${formatBytes(downloadedBytes)} / ${formatBytes(totalBytes)}`);
                } else if (totalBytes) {
                    parts.push(formatBytes(totalBytes));
                }
                return parts.join(" · ");
            }

            if (SUCCESS_STATUSES.has(info.status)) {
                if (expandedMode) {
                    if (totalBytes) return formatBytes(totalBytes);
                    return stText;
                }
                return "Downloaded";
            }

            if (!expandedMode && info.status === "interrupted") {
                return "Download failed: interrupted";
            }

            parts.push(stText);
            if (totalBytes) {
                parts.push(formatBytes(totalBytes));
            }
            return parts.join(" · ");
        };

        const updateItemNode = (refs, info) => {
            refs.lastInfo = info;
            const isBackup = info._kind === "backup_upload" || info._kind === "backup_download";
            refs.root.setAttribute("data-download-id", info.id);
            refs.root.setAttribute("data-entry-kind", info._kind || "download");
            refs.root.setAttribute("data-entry-status", info.status || "queued");

            const displayName = formatDisplayName(info);
            refs.name.textContent = displayName;
            refs.name.title = displayName;
            if (String(info.download_mode || "").toLowerCase() === "folder" && !isBackup) {
                refs.name.style.color = "#f5b14c";
            } else {
                refs.name.style.color = "";
            }

            const isActivelyRunning =
                info.status === "downloading" ||
                info.status === "uploading" ||
                info.status === "copying" ||
                info.status === "cleaning_cache" ||
                info.status === "finalizing" ||
                info.status === "verifying";
            refs.root.classList.toggle("is-active-row", isActivelyRunning);

            const { pct, indeterminate, ringValue } = computeProgressMetrics(info);

            // Compact row horizontal progress fill (DownloadsView.vue style)
            if (!expandedMode && (info.status === "downloading" || info.status === "uploading" || info.status === "queued")) {
                const clampedPct = info.status === "queued" ? 0 : Math.max(0, Math.min(100, pct));
                const nextPct = Math.min(100, clampedPct + 0.91);
                refs.root.style.backgroundImage = `linear-gradient(90deg, var(--hf-dl-progress-fill) 0%, var(--hf-dl-progress-fill) ${clampedPct}%, transparent ${nextPct}%)`;
            } else {
                refs.root.style.backgroundImage = "";
            }

            // Compact leading 14px Lucide icon
            let compactKey = "spin";
            let compactHtml = `<i class="icon-[lucide--loader-circle] size-3.5 hf-spin-icon" style="color: var(--hf-dl-fg)"></i>`;
            if (SUCCESS_STATUSES.has(info.status)) {
                compactKey = "ok";
                compactHtml = `<i class="icon-[lucide--circle-check] size-3.5" style="color: var(--hf-dl-fg)"></i>`;
            } else if (info.status === "failed") {
                compactKey = "error";
                compactHtml = `<i class="icon-[lucide--circle-alert] size-3.5" style="color: var(--hf-dl-danger)"></i>`;
            } else if (info.status === "cancelled") {
                compactKey = "cancelled";
                compactHtml = `<i class="icon-[lucide--ban] size-3.5" style="color: var(--hf-dl-muted)"></i>`;
            } else if (info.status === "paused" || info.status === "pausing") {
                compactKey = "paused";
                compactHtml = `<i class="icon-[lucide--pause-circle] size-3.5" style="color: var(--hf-dl-fg)"></i>`;
            } else if (info.status === "interrupted") {
                compactKey = "interrupted";
                compactHtml = `<i class="icon-[lucide--pause-circle] size-3.5" style="color: var(--hf-dl-warning)"></i>`;
            } else if (info.status === "queued") {
                compactKey = "queued";
                compactHtml = `<i class="icon-[lucide--clock] size-3.5" style="color: var(--hf-dl-muted)"></i>`;
            }
            if (refs.compactIconKey !== compactKey) {
                refs.compactIconKey = compactKey;
                refs.compactIconWrap.innerHTML = compactHtml;
            }

            // Expanded leading 32px circular progress ring or status circle (DownloadsFullView.vue style)
            const isCircleStatus =
                SUCCESS_STATUSES.has(info.status) ||
                info.status === "failed" ||
                info.status === "cancelled" ||
                info.status === "interrupted";
            if (isCircleStatus) {
                refs.ringBox.style.display = "none";
                refs.statusCircle.style.display = "inline-flex";
                let circleKey = "ok";
                let circleClass = "hf-dlm-icon-circle ok";
                let circleHtml = `<i class="icon-[lucide--circle-check] size-4"></i>`;
                if (info.status === "failed") {
                    circleKey = "error";
                    circleClass = "hf-dlm-icon-circle error";
                    circleHtml = `<i class="icon-[lucide--circle-alert] size-4"></i>`;
                } else if (info.status === "cancelled") {
                    circleKey = "muted";
                    circleClass = "hf-dlm-icon-circle muted";
                    circleHtml = `<i class="icon-[lucide--ban] size-4"></i>`;
                } else if (info.status === "interrupted") {
                    circleKey = "warn";
                    circleClass = "hf-dlm-icon-circle warn";
                    circleHtml = `<i class="icon-[lucide--circle-alert] size-4"></i>`;
                }
                if (refs.circleIconKey !== circleKey) {
                    refs.circleIconKey = circleKey;
                    refs.statusCircle.className = circleClass;
                    refs.statusCircle.innerHTML = circleHtml;
                }
            } else {
                const isPausedState = info.status === "paused" || info.status === "pausing";
                refs.statusCircle.style.display = "none";
                refs.ringBox.style.display = "inline-flex";
                refs.ringBox.classList.toggle("is-paused", isPausedState);
                refs.ringSvg.classList.toggle("is-spinning", indeterminate);
                refs.ringArc.style.opacity = ringValue === 0 ? "0" : "1";
                refs.ringArc.setAttribute("stroke-dashoffset", String(100 - ringValue));
                if (!indeterminate) {
                    refs.ringBox.setAttribute("aria-valuenow", String(Math.round(pct)));
                } else {
                    refs.ringBox.removeAttribute("aria-valuenow");
                }
                if (isPausedState) {
                    refs.ringCenterIcon.className = "hf-dlm-ring-icon icon-[lucide--pause] size-3.5";
                } else if (info._kind === "backup_upload") {
                    refs.ringCenterIcon.className = "hf-dlm-ring-icon icon-[lucide--upload] size-3.5";
                } else {
                    refs.ringCenterIcon.className = "hf-dlm-ring-icon icon-[lucide--download] size-3.5";
                }
            }

            const isGated = isGatedEntry(info);
            const retryPayload =
                info.retry_payload && typeof info.retry_payload === "object" ? info.retry_payload : null;
            refs.subtitle.textContent = buildSubtitleParts(info);
            refs.subtitle.style.color = isGated
                ? "var(--hf-dl-warning)"
                : (info.status === "failed" || info.status === "paused" || info.status === "pausing"
                    ? statusColor(info.status)
                    : "");

            refs.currentDownloadId = info.id;
            refs.currentIsBackup = isBackup;
            refs.lastStatus = info.status || "queued";

            // Pause / Resume / Retry button (for model downloads) - only update DOM structure when mode changes so WS ticks never drop clicks
            const nextPauseMode =
                !isBackup && PAUSABLE_STATUSES.has(info.status)
                    ? "pause"
                    : !isBackup && info.status === "paused"
                        ? "resume"
                        : !isBackup && info.status === "interrupted" && retryPayload
                            ? "resume_interrupted"
                            : !isBackup && info.status === "failed" && retryPayload && !isGated
                                ? "retry"
                                : "none";

            refs.pauseResumeBtn.classList.toggle(
                "is-retry",
                nextPauseMode === "resume_interrupted" || nextPauseMode === "retry"
            );

            if (nextPauseMode === "pause") {
                if (refs.pauseResumeMode !== "pause") {
                    refs.pauseResumeMode = "pause";
                    refs.pauseResumeBtn.style.display = "inline-flex";
                    refs.pauseResumeBtn.setAttribute("data-testid", "hf-item-pause-btn");
                    refs.pauseResumeBtn.title = "Pause download";
                    refs.pauseResumeBtn.setAttribute("aria-label", "Pause download");
                    refs.pauseResumeBtn.innerHTML = `<i class="icon-[lucide--pause] size-3.5"></i><span class="hf-btn-label">Pause</span>`;
                }
                refs.pauseResumeBtn.disabled = isControlPendingFor(info.id, "pause", info.status);
            } else if (nextPauseMode === "resume") {
                if (refs.pauseResumeMode !== "resume") {
                    refs.pauseResumeMode = "resume";
                    refs.pauseResumeBtn.style.display = "inline-flex";
                    refs.pauseResumeBtn.setAttribute("data-testid", "hf-item-resume-btn");
                    refs.pauseResumeBtn.title = "Resume download";
                    refs.pauseResumeBtn.setAttribute("aria-label", "Resume download");
                    refs.pauseResumeBtn.innerHTML = `<i class="icon-[lucide--play] size-3.5"></i><span class="hf-btn-label">Resume</span>`;
                }
                refs.pauseResumeBtn.disabled = isControlPendingFor(info.id, "resume", info.status);
            } else if (nextPauseMode === "resume_interrupted") {
                if (refs.pauseResumeMode !== "resume_interrupted") {
                    refs.pauseResumeMode = "resume_interrupted";
                    refs.pauseResumeBtn.style.display = "inline-flex";
                    refs.pauseResumeBtn.setAttribute("data-testid", "hf-item-retry-btn");
                    refs.pauseResumeBtn.title = "Resume download";
                    refs.pauseResumeBtn.setAttribute("aria-label", "Resume download");
                    refs.pauseResumeBtn.innerHTML = `<i class="icon-[lucide--rotate-ccw] size-3.5"></i><span class="hf-btn-label">Resume</span>`;
                    refs.pauseResumeBtn.disabled = false;
                }
            } else if (nextPauseMode === "retry") {
                if (refs.pauseResumeMode !== "retry") {
                    refs.pauseResumeMode = "retry";
                    refs.pauseResumeBtn.style.display = "inline-flex";
                    refs.pauseResumeBtn.setAttribute("data-testid", "hf-item-retry-btn");
                    refs.pauseResumeBtn.title = "Retry download";
                    refs.pauseResumeBtn.setAttribute("aria-label", "Retry download");
                    refs.pauseResumeBtn.innerHTML = `<i class="icon-[lucide--rotate-ccw] size-3.5"></i><span class="hf-btn-label">Retry</span>`;
                    refs.pauseResumeBtn.disabled = false;
                }
            } else if (refs.pauseResumeMode !== "none") {
                refs.pauseResumeMode = "none";
                refs.pauseResumeBtn.style.display = "none";
                refs.pauseResumeBtn.removeAttribute("data-testid");
                refs.pauseResumeBtn.disabled = false;
            }

            // Cancel / Dismiss X button (model downloads + backup uploads/downloads)
            const canCancel = CAN_CANCEL_STATUSES.has(info.status);
            const expectedTestId = canCancel
                ? (isBackup ? "hf-backup-item-cancel-btn" : "hf-item-cancel-btn")
                : "hf-item-dismiss-btn";
            refs.cancelBtn.style.display = "inline-flex";
            refs.cancelBtn.classList.toggle("is-cancel", canCancel);
            if (refs.cancelBtn.getAttribute("data-testid") !== expectedTestId) {
                refs.cancelBtn.setAttribute("data-testid", expectedTestId);
                refs.cancelBtn.title = canCancel
                    ? (isBackup ? "Cancel backup task" : "Cancel download")
                    : "Remove from list";
                refs.cancelBtn.setAttribute("aria-label", refs.cancelBtn.title);
            }
            refs.cancelBtn.disabled = canCancel
                ? (info.status === "cancelling" || isControlPendingFor(info.id, "cancel", info.status))
                : false;

            const errorText = String(info.error || "").trim();
            const isFailed = info.status === "failed";
            let repoUrl = String(info.repo_url || "").trim();
            if (!repoUrl && info.repo_id) {
                repoUrl = `https://huggingface.co/${info.repo_id}`;
            }
            if (!repoUrl) {
                const match = errorText.match(/https:\/\/huggingface\.co\/([A-Za-z0-9._-]+\/[A-Za-z0-9._-]+)/i);
                if (match) {
                    repoUrl = match[0].replace(/[.,;:)]+$/, "");
                }
            }
            let repoId = String(info.repo_id || "").trim();
            if (!repoId && repoUrl) {
                const m = repoUrl.match(/https?:\/\/huggingface\.co\/([A-Za-z0-9._-]+\/[A-Za-z0-9._-]+)/i);
                if (m) repoId = m[1];
            }
            const invalidToken =
                Boolean(info.invalid_token) ||
                String(info.error_code || "") === "hf_invalid_token" ||
                /invalid or expired|invalid user token|invalid credentials/i.test(errorText);
            const needsToken =
                Boolean(info.needs_token) ||
                /add your hugging face token|hf_token/i.test(errorText);

            if (isGated) {
                renderErrorWithLinks(refs.error, "");
                refs.error.title = "";
                refs.error.style.display = "none";
                refs.gatedCallout.style.display = "flex";
                refs.gatedText.textContent = invalidToken
                    ? "Invalid or expired HF token — update it in Settings, then retry."
                    : needsToken
                        ? "Gated model — add your HF token in Settings and accept the license."
                        : "Gated model — accept the license on Hugging Face, then retry.";
                refs.gatedCallout.title = errorText;
            } else if (isFailed && errorText) {
                const displayError = String(info.action_message || "").trim() || errorText;
                refs.gatedCallout.style.display = "none";
                refs.gatedText.textContent = "";
                refs.gatedCallout.title = "";
                renderErrorWithLinks(refs.error, displayError);
                refs.error.title = errorText;
                refs.error.style.display = "block";
            } else {
                refs.gatedCallout.style.display = "none";
                refs.gatedText.textContent = "";
                refs.gatedCallout.title = "";
                renderErrorWithLinks(refs.error, "");
                refs.error.title = "";
                refs.error.style.display = "none";
            }

            const isInterrupted = !isBackup && info.status === "interrupted";
            const isCivitaiRetryable =
                isFailed &&
                String(info.error_code || "").startsWith("civitai_") &&
                Boolean(retryPayload) &&
                nextPauseMode !== "retry";

            refs.root.classList.toggle("has-detail", (isFailed && !!errorText) || isGated);
            refs.actions.classList.toggle("visible", isGated || isCivitaiRetryable);
            refs.agreementHint.textContent = "";
            refs.agreementHint.style.display = "none";

            if (isGated && repoUrl) {
                refs.repoLink.href = repoUrl;
                refs.repoLink.title = repoId
                    ? `Open ${repoId} on Hugging Face`
                    : "Open model page on Hugging Face";
                refs.repoLink.style.display = "inline-flex";
            } else {
                refs.repoLink.removeAttribute("href");
                refs.repoLink.removeAttribute("title");
                refs.repoLink.style.display = "none";
            }

            const canRetryFailed = isGated || isCivitaiRetryable;
            if (isInterrupted) {
                refs.retryBtn.style.display = "inline-flex";
                refs.retryBtn.textContent = "Resume";
                refs.retryBtn.disabled = !retryPayload;
                refs.retryBtn.onclick = async (event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    if (!retryPayload || refs.retryBtn.disabled) return;
                    refs.retryBtn.disabled = true;
                    refs.retryBtn.textContent = "Resuming...";
                    const queued = await resumeInterrupted(info.id);
                    if (queued?.download_id) {
                        dismissedEntryIds.add(info.id);
                    }
                    refs.retryBtn.textContent = queued?.download_id ? "Resumed" : "Resume";
                    if (!queued?.download_id) {
                        refs.retryBtn.disabled = false;
                    }
                };
            } else {
                refs.retryBtn.textContent = "Retry";
                refs.retryBtn.style.display = canRetryFailed ? "inline-flex" : "none";
                refs.retryBtn.disabled = !retryPayload;
                refs.retryBtn.onclick = canRetryFailed
                    ? async (event) => {
                          event.preventDefault();
                          event.stopPropagation();
                          if (!retryPayload || refs.retryBtn.disabled) return;
                          refs.retryBtn.disabled = true;
                          refs.retryBtn.textContent = "Retrying...";
                          const queued = await retryDownload(retryPayload);
                          if (queued?.download_id) {
                              dismissedEntryIds.add(info.id);
                          }
                          refs.retryBtn.textContent = queued?.download_id ? "Queued" : "Retry";
                          if (!queued?.download_id) {
                              refs.retryBtn.disabled = false;
                          }
                      }
                    : null;
            }

            if (isInterrupted) {
                refs.dismissBtn.style.display = "inline-flex";
                refs.dismissBtn.onclick = async (event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    refs.dismissBtn.disabled = true;
                    refs.dismissBtn.textContent = "Dismissing...";
                    const ok = await dismissInterrupted(info.id);
                    if (ok) {
                        dismissedEntryIds.add(info.id);
                        if (refs.root.parentNode) {
                            refs.root.remove();
                        }
                    } else {
                        refs.dismissBtn.disabled = false;
                        refs.dismissBtn.textContent = "Dismiss";
                    }
                };
            } else {
                refs.dismissBtn.style.display = "none";
                refs.dismissBtn.onclick = null;
            }
        };

        const matchesActiveFilter = (entry) => {
            if (activeFilter === "active") {
                return ACTIVE_NON_TERMINAL_STATUSES.has(entry.status);
            }
            if (activeFilter === "completed") {
                return SUCCESS_STATUSES.has(entry.status);
            }
            if (activeFilter === "failed") {
                return entry.status === "failed" || entry.status === "interrupted" || entry.status === "cancelled";
            }
            return true;
        };

        const renderList = (downloads, backupTasks = {}) => {
            lastRenderedDownloads = downloads || {};
            lastRenderedBackupTasks = backupTasks || {};
            const now = Date.now();

            const rawEntries = [
                ...Object.entries(downloads || {}).map(([id, info]) => ({
                    id,
                    _kind: "download",
                    ...(info || {})
                })),
                ...Object.entries(backupTasks || {}).map(([id, info]) => ({
                    id,
                    _kind: info?.kind || "backup_upload",
                    ...(info || {})
                }))
            ];

            for (const entry of rawEntries) {
                entry.status = toUiStatus(entry.status);

                if (entry.status === "failed") {
                    const ts = entryTimestampMs(entry);
                    if (ts && (now - ts) > FAILED_TTL_MS) {
                        entry._expired = true;
                    }
                }

                if (entry.status === "cancelled") {
                    const ts = entryTimestampMs(entry);
                    if (!ts || (now - ts) > CANCELLED_TTL_MS) {
                        dismissedEntryIds.add(entry.id);
                        entry._expired = true;
                    }
                }
            }

            if (!bootstrapDone) {
                const hasActiveOrFailed = rawEntries.some(
                    (entry) => ACTIVE_NON_TERMINAL_STATUSES.has(entry.status) || entry.status === "failed"
                );
                if (!hasActiveOrFailed) {
                    for (const entry of rawEntries) {
                        if (SUCCESS_STATUSES.has(entry.status) || entry.status === "cancelled") {
                            dismissedEntryIds.add(entry.id);
                        }
                    }
                }
                bootstrapDone = true;
            }

            const entries = rawEntries.filter((entry) => !entry._expired && !isDismissedEntry(entry));

            if (!entries.length) {
                if (listBody) listBody.replaceChildren();
                itemNodes.clear();
                panelMinimized = false;
                lastVisibleCount = 0;
                lastHasRunning = false;
                applyPanelVisibility();
                publishPanelState();
                return;
            }

            ensurePanel();
            updatePanelPosition();

            const runningCount = entries.filter((entry) => RUNNING_STATUSES.has(entry.status)).length;
            const pausedCount = entries.filter((entry) => entry.status === "paused").length;
            const pausableCount = entries.filter(
                (entry) => entry._kind === "download" && PAUSABLE_STATUSES.has(entry.status)
            ).length;
            const cancelableCount = entries.filter((entry) => CAN_CANCEL_STATUSES.has(entry.status)).length;
            const downloadingCount = entries.filter(
                (entry) => entry.status === "downloading" || entry.status === "uploading"
            ).length;

            const failedCount = entries.filter((entry) => entry.status === "failed" || entry.status === "interrupted").length;
            const cancelledCount = entries.filter((entry) => entry.status === "cancelled").length;
            const completedCount = entries.filter((entry) => SUCCESS_STATUSES.has(entry.status)).length;
            const activeTabCount = entries.filter((entry) => ACTIVE_NON_TERMINAL_STATUSES.has(entry.status)).length;
            const errorTabCount = failedCount + cancelledCount;

            if (headerTitleEl) {
                headerTitleEl.textContent = "Downloads";
            }

            if (filterBarEl) {
                const presentCategories = [];
                if (activeTabCount > 0) presentCategories.push({ key: "active", label: "Active" });
                if (completedCount > 0) presentCategories.push({ key: "completed", label: "Completed" });
                if (errorTabCount > 0) presentCategories.push({ key: "error", label: "Errored" });

                if (expandedMode && presentCategories.length >= 2) {
                    const chips = [{ key: "all", label: "All" }, ...presentCategories];
                    if (!chips.some((c) => c.key === activeFilter)) {
                        activeFilter = "all";
                    }
                    filterBarEl.replaceChildren();
                    for (const chip of chips) {
                        const btn = document.createElement("button");
                        btn.type = "button";
                        btn.className = `hf-dlm-filter-chip${activeFilter === chip.key ? " is-active" : ""}`;
                        btn.textContent = chip.label;
                        btn.setAttribute("role", "tab");
                        btn.setAttribute("aria-selected", activeFilter === chip.key ? "true" : "false");
                        btn.addEventListener("click", (event) => {
                            event.stopPropagation();
                            if (activeFilter === chip.key) return;
                            activeFilter = chip.key;
                            renderList(lastRenderedDownloads, lastRenderedBackupTasks);
                        });
                        filterBarEl.appendChild(btn);
                    }
                    filterBarEl.classList.add("visible");
                } else {
                    if (activeFilter !== "all" && !expandedMode) {
                        activeFilter = "all";
                    }
                    filterBarEl.classList.remove("visible");
                }
            }

            const showPauseAll = expandedMode || pausableCount >= 2 || pausedCount >= 2;
            const showCancelAll = cancelableCount > 0 && (expandedMode || cancelableCount >= 2);
            if (pauseAllBtn) {
                const nextAllMode = !showPauseAll
                    ? "none"
                    : pausableCount > 0
                        ? "pause"
                        : pausedCount > 0
                            ? "resume"
                            : "none";
                if (nextAllMode === "pause") {
                    if (pauseAllBtn.dataset.mode !== "pause") {
                        pauseAllBtn.style.display = "inline-flex";
                        pauseAllBtn.dataset.mode = "pause";
                        pauseAllBtn.title = "Pause all downloads";
                        pauseAllBtn.innerHTML = `<i class="icon-[lucide--pause] size-3.5 shrink-0"></i><span>Pause all</span>`;
                    }
                } else if (nextAllMode === "resume") {
                    if (pauseAllBtn.dataset.mode !== "resume") {
                        pauseAllBtn.style.display = "inline-flex";
                        pauseAllBtn.dataset.mode = "resume";
                        pauseAllBtn.title = "Resume all paused downloads";
                        pauseAllBtn.innerHTML = `<i class="icon-[lucide--play] size-3.5 shrink-0"></i><span>Resume all</span>`;
                    }
                } else if (pauseAllBtn.dataset.mode !== "none") {
                    pauseAllBtn.dataset.mode = "none";
                    pauseAllBtn.style.display = "none";
                }
            }

            if (cancelAllBtn) {
                cancelAllBtn.style.display = showCancelAll ? "inline-flex" : "none";
            }

            const hasFailed = entries.some((entry) => entry.status === "failed");
            const hasNonActive = entries.some((entry) => !ACTIVE_NON_TERMINAL_STATUSES.has(entry.status));
            const hasClearableFinished = entries.some(
                (entry) => !ACTIVE_NON_TERMINAL_STATUSES.has(entry.status) && entry.status !== "failed"
            );

            const showClearFinished = !hasFailed && hasClearableFinished;
            const showDismissAll = hasNonActive && (hasFailed || !hasClearableFinished);
            const showCompactBulk = !expandedMode && (showPauseAll || showCancelAll);

            if (clearFinishedBtn) {
                clearFinishedBtn.style.display = showClearFinished ? "inline-flex" : "none";
            }
            if (dismissAllBtn) {
                dismissAllBtn.style.display = showDismissAll ? "inline-flex" : "none";
            }
            if (footerStatsEl) {
                const stats = [];
                if (activeTabCount > 0) stats.push(`${activeTabCount} active`);
                if (completedCount > 0) stats.push(`${completedCount} completed`);
                if (failedCount > 0) stats.push(`${failedCount} failed`);
                if (cancelledCount > 0) stats.push(`${cancelledCount} cancelled`);
                footerStatsEl.replaceChildren();
                stats.forEach((stat, idx) => {
                    if (idx > 0) {
                        const sep = document.createElement("span");
                        sep.className = "hf-dlm-footer-sep";
                        sep.textContent = "·";
                        footerStatsEl.appendChild(sep);
                    }
                    const span = document.createElement("span");
                    span.textContent = stat;
                    footerStatsEl.appendChild(span);
                });
            }
            footer?.classList.toggle("visible", expandedMode || showClearFinished || showDismissAll || showCompactBulk);

            const order = {
                failed: 0,
                downloading: 1,
                uploading: 1,
                copying: 2,
                cleaning_cache: 3,
                finalizing: 4,
                pausing: 5,
                paused: 6,
                queued: 7,
                cancelling: 8,
                downloaded: 9,
                cancelled: 10
            };

            const filteredEntries = entries.filter((entry) => {
                if (!expandedMode || activeFilter === "all") return true;
                if (activeFilter === "active") return ACTIVE_NON_TERMINAL_STATUSES.has(entry.status);
                if (activeFilter === "completed") return SUCCESS_STATUSES.has(entry.status);
                if (activeFilter === "error") return entry.status === "failed" || entry.status === "interrupted" || entry.status === "cancelled";
                return true;
            });
            filteredEntries.sort((a, b) => {
                const aOrder = order[a.status] ?? 99;
                const bOrder = order[b.status] ?? 99;
                if (aOrder !== bOrder) return aOrder - bOrder;
                const aTime = a.started_at || a.queued_at || 0;
                const bTime = b.started_at || b.queued_at || 0;
                return aTime - bTime;
            });

            const idsInOrder = filteredEntries.map((entry) => entry.id);
            const idsSet = new Set(idsInOrder);

            for (const [id, refs] of itemNodes.entries()) {
                if (!idsSet.has(id)) {
                    refs.root.remove();
                    itemNodes.delete(id);
                }
            }

            for (const info of filteredEntries) {
                let refs = itemNodes.get(info.id);
                if (!refs) {
                    refs = createItemNode();
                    itemNodes.set(info.id, refs);
                }
                updateItemNode(refs, info);
            }

            const currentOrder = listBody
                ? Array.from(listBody.children).map((child) => child.getAttribute("data-download-id"))
                : [];
            let needsReorder = currentOrder.length !== idsInOrder.length;
            if (!needsReorder) {
                for (let i = 0; i < idsInOrder.length; i += 1) {
                    if (currentOrder[i] !== idsInOrder[i]) {
                        needsReorder = true;
                        break;
                    }
                }
            }

            if (needsReorder && listBody) {
                const fragment = document.createDocumentFragment();
                for (const id of idsInOrder) {
                    const refs = itemNodes.get(id);
                    if (refs) fragment.appendChild(refs.root);
                }
                listBody.replaceChildren(fragment);
            }

            lastVisibleCount = entries.length;
            lastHasRunning = runningCount > 0 || pausedCount > 0;
            applyPanelVisibility();
            publishPanelState();
        };

        let hasCompletedInitialPoll = false;
        let lastWsStatusAt = 0;
        let activeWatchdogTimer = null;

        const stopWatchdog = () => {
            if (activeWatchdogTimer) {
                clearInterval(activeWatchdogTimer);
                activeWatchdogTimer = null;
            }
        };

        const syncWatchdogForActivity = (hasActive) => {
            if (!hasActive) {
                stopWatchdog();
                return;
            }
            if (!activeWatchdogTimer) {
                activeWatchdogTimer = setInterval(() => {
                    if (!lastHasRunning) {
                        stopWatchdog();
                        return;
                    }
                    if (Date.now() - lastWsStatusAt > WS_STALE_THRESHOLD_MS) {
                        void pollStatus();
                    }
                }, WATCHDOG_INTERVAL_MS);
            }
        };

        const applyStatusSnapshot = async (data) => {
            if (!data || typeof data !== "object") return;
            const downloads = data.downloads || {};
            const backupTasks = data.backup_tasks || {};
            if (typeof window !== "undefined") {
                if (!window.hfDownloader) {
                    window.hfDownloader = {};
                }
                window.hfDownloader.downloadsSnapshot = { ...downloads };
                window.hfDownloader.downloadsSnapshotLoaded = true;
            }
            const completedPaths = [];
            for (const [id, info] of Object.entries(downloads)) {
                if (info && DISK_READY_STATUSES.has(toUiStatus(info.status)) && !processedDownloadIds.has(id)) {
                    processedDownloadIds.add(id);
                    if (hasCompletedInitialPoll) {
                        if (info.path) completedPaths.push(info.path);
                        if (info.filename) completedPaths.push(info.filename);
                    }
                }
            }
            hasCompletedInitialPoll = true;

            const currentIds = new Set(Object.keys(downloads));
            for (const id of processedDownloadIds) {
                if (!currentIds.has(id)) {
                    processedDownloadIds.delete(id);
                }
            }

            const openAutoDownloadDlg = document.getElementById("auto-download-dialog");
            if (openAutoDownloadDlg && typeof openAutoDownloadDlg.__hfPruneActiveDownloads === "function") {
                openAutoDownloadDlg.__hfPruneActiveDownloads(downloads);
            }

            if (completedPaths.length > 0) {
                try {
                    if (openAutoDownloadDlg && typeof openAutoDownloadDlg.__hfPruneCompletedModels === "function") {
                        openAutoDownloadDlg.__hfPruneCompletedModels(completedPaths);
                    }
                    await forceRefreshModels();
                } catch (e) {
                    console.warn("[HF Downloader] Failed to refresh models after download:", e);
                }
            }

            renderList(downloads, backupTasks);
            syncWatchdogForActivity(lastHasRunning);
        };

        const pollStatus = async () => {
            try {
                const resp = await apiFetch("/download_status");
                if (resp.status !== 200) return;
                const data = await resp.json();
                await applyStatusSnapshot(data);
            } catch (err) {
                console.warn("[HF Downloader] Failed to fetch download status:", err);
            }
        };

        publishPanelState();
        void pollStatus();

        if (api && typeof api.addEventListener === "function") {
            api.addEventListener("hf_download_status", (event) => {
                lastWsStatusAt = Date.now();
                void applyStatusSnapshot(event?.detail);
            });
        }
    }
});
