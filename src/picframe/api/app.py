"""
FastAPI Application Setup.

This module initializes the FastAPI application, configures CORS,
and sets up the necessary dependencies for the web control plane.
"""

import asyncio
import json
import logging
import mimetypes
import re
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, Literal, cast

from fastapi import (
    Body,
    FastAPI,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from picframe.api.models import (
    APIErrorResponse,
    AppConfig,
    BasicAuthConfigRequest,
    BasicAuthConfigResponse,
    DisplayPowerRequest,
    EmptyConfigResponse,
    FilesystemBrowseResponse,
    FilesystemEntryDTO,
    FilesystemValidateRequest,
    FilesystemValidateResponse,
    HardwareInputsConfig,
    HardwareInputsUpdateResponse,
    HealthResponse,
    LocaleOptionsResponse,
    LogEventMessage,
    LogSnapshotMessage,
    MediaChangedWebSocketMessage,
    MediaFilterOptionsResponse,
    MediaLocationOptionDTO,
    MediaLocationOptionsResponse,
    MediaResponseDTO,
    MediaSelectionCountRequest,
    MediaSelectionCountResponse,
    CatalogBatchPreviewRequest,
    CatalogBatchRequest,
    CatalogRotateRequest,
    CatalogSettingsRequest,
    CatalogUpdateRequest,
    NightKeepOnRequest,
    NightSchedulerSettingsRequest,
    OptimizerConfig,
    OverlayAppearanceRequest,
    SchedulerDropboxRequest,
    OptimizerConfigRequest,
    OptimizerRunRequest,
    OptimizerStatusResponse,
    OverlayDockLayoutUpdateResponse,
    OverlayPluginConfigResponse,
    OverlayPluginConfigUpdateResponse,
    OverlayPluginLayoutUpdateResponse,
    OverlayPluginResponse,
    StateWebSocketMessage,
    StatusMessageResponse,
    StatusResponse,
    SystemErrorWebSocketMessage,
    SystemServiceStatusResponse,
    WebSocketCommandMessage,
)
from picframe.core.events.dto import (
    Command,
    CommandEvent,
    CurrentMediaChangedEvent,
    OverlayConfigChangedEvent,
    OverlayVisibilityChangedEvent,
    StateEvent,
)
from picframe.core.events.interfaces import IEventPublisher, IEventSubscriber
from picframe.core.models.overlay import (
    PluginDescriptor,
    effective_plugin_layout,
    plugin_config_defaults,
    validate_dock_layout,
    validate_plugin_config,
    validate_plugin_layout,
)
from picframe.core.models.playlist import PlaylistCriteria
from picframe.core.ports import IOverlayController, ISystemManager
from picframe.core.repositories.interfaces import IConfigRepository, IMediaRepository
from picframe.core.services.basic_auth import AUTH_COOKIE_NAME, BasicAuthStore
from picframe.core.services.locale_utils import language_from_locale
from picframe.core.services.logging_service import LogEvent, LogEventBuffer
from picframe.core.services.resource_paths import PICFRAME_DATA_TOKEN, ResourcePaths

logger = logging.getLogger(__name__)

STARTUP_ONLY_LEGACY_HTTP_KEYS = {"use_http", "path", "port"}
MEDIA_DTO_EXIF_KEYS = [
    "make",
    "model",
    "lens",
    "f_number",
    "exposure_time",
    "iso",
    "focal_length",
    "exif_datetime",
    "caption",
    "tags",
    "location",
    "title",
    "rating",
    "width",
    "height",
    "orientation",
    "duration",
    "codec",
    "pixel_format",
    "framerate",
    "bitrate",
    "displayed_count",
    "last_displayed",
]
DEFAULT_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif"}
DEFAULT_VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv", ".hevc"}
DEFAULT_MEDIA_EXTENSIONS = DEFAULT_IMAGE_EXTENSIONS | DEFAULT_VIDEO_EXTENSIONS
RANGE_CHUNK_SIZE = 1024 * 1024

FILESYSTEM_KIND_VALUES = {"any", "file", "directory"}
OPENAPI_DESCRIPTION = """
REST API for the Picframe web control plane.

The live playback channel is the `/ws/state` WebSocket. It accepts command
messages such as `{"command": "NEXT"}` and `{"command": "SET_BRIGHTNESS",
"value": 0.8}`, and emits `MediaChangedEvent`, `StateEvent`, and
`SystemErrorEvent` payloads. The protected `/ws/logs` channel emits live
`LogSnapshot` and `LogEvent` payloads for the Logs UI. Their schemas are
included in the OpenAPI components as documentation-only WebSocket models.
"""
OPENAPI_TAGS = [
    {"name": "System", "description": "Health, host power, and maintenance actions."},
    {"name": "Auth", "description": "Basic Auth access protection configuration."},
    {"name": "Filesystem", "description": "Safe path browsing and validation for settings."},
    {"name": "Configuration", "description": "Runtime Picframe configuration endpoints."},
    {"name": "Media", "description": "Media selection helpers and media file serving."},
    {"name": "Hardware Inputs", "description": "GPIO button and PIR sensor configuration."},
    {
        "name": "Overlay",
        "description": "WebKitGTK touch overlay plugin discovery and per-plugin config.",
    },
    {
        "name": "Optimizer",
        "description": "In-place photo library optimization (resize originals, save space).",
    },
    {
        "name": "Catalog",
        "description": "Catalogo de Memorias: media curation, approval and visibility.",
    },
    {
        "name": "Night",
        "description": "Night standby scheduler (HDMI off/on window + one-night exception).",
    },
    {
        "name": "Sync",
        "description": "Dropbox sync status, on-demand trigger and divergence detection.",
    },
    {
        "name": "Scheduler",
        "description": "Web-managed Dropbox sync schedule (real crontab).",
    },
]
BAD_REQUEST_RESPONSE: dict[int | str, dict[str, Any]] = {
    400: {"model": APIErrorResponse, "description": "Invalid request for the endpoint."},
}
FORBIDDEN_RESPONSE: dict[int | str, dict[str, Any]] = {
    403: {"model": APIErrorResponse, "description": "Path or media access is not allowed."},
}
NOT_FOUND_RESPONSE: dict[int | str, dict[str, Any]] = {
    404: {"model": APIErrorResponse, "description": "Requested path or media was not found."},
}
VALIDATION_RESPONSE: dict[int | str, dict[str, Any]] = {
    422: {"model": APIErrorResponse, "description": "Request validation failed."},
}
SERVER_ERROR_RESPONSE: dict[int | str, dict[str, Any]] = {
    500: {"model": APIErrorResponse, "description": "Unexpected server-side processing error."},
}
WEBSOCKET_DOCUMENTATION_MODELS = (
    WebSocketCommandMessage,
    MediaChangedWebSocketMessage,
    StateWebSocketMessage,
    SystemErrorWebSocketMessage,
    LogEventMessage,
    LogSnapshotMessage,
)
AUTH_PROTECTED_API_PREFIXES = (
    "/api/config",
    "/api/filesystem",
    "/api/hardware-inputs",
    "/api/maintenance",
    "/api/optimizer",
    "/api/catalog",
    "/api/night",
    "/api/sync",
    "/api/scheduler",
    "/api/auth/config",
)
# Per-plugin overlay config/layout routes (`/api/overlay/plugins/<id>/config` and
# `/api/overlay/plugins/<id>/layout`) carry plugin secrets (e.g. the weather
# api_key) and write access, so they stay Settings-protected. The plugin *list*
# (`/api/overlay/plugins`, no trailing slash) is intentionally PUBLIC under the
# `settings` scope so Remote/Appearance can render the dock/catalog without auth
# (#756). The prefix tuple above cannot express "sub-paths only" (the list path
# is a literal prefix of the per-plugin paths), so this is handled explicitly in
# `_requires_basic_auth` below.
AUTH_PROTECTED_OVERLAY_PLUGIN_PREFIX = "/api/overlay/plugins/"
AUTH_PROTECTED_EXACT_PATHS = {
    "/api/system/reboot",
    "/api/system/restart-service",
    "/api/system/service-status",
    "/api/system/shutdown",
    # The dock-layout write carries placement prefs + write access and is only
    # relevant in Settings, so it stays Settings-protected (#758). The public
    # overlay plugin *list* (`/api/overlay/plugins`) remains open.
    "/api/overlay/dock-layout",
}
PUBLIC_WORKFLOW_KEYS = {
    "model": {
        "shuffle",
        "shuffle_mode",
        "recency_half_life_days",
        "sample_limit",
        "subdirectory",
        "date_from",
        "date_to",
        "location_filter",
        "tags_filter",
        "time_delay",
        "fade_time",
        "portrait_pairs",
    },
    "viewer": {
        "show_clock",
        "show_text_enabled",
        "text_overlay_format",
        "show_text_on_video",
    },
    "overlay": {
        "enabled",
        "idle_hide_seconds",
        "enabled_input_types",
        "enabled_plugins",
        "visible_plugins",
        "key_bindings",
    },
}


class _NoopEventPublisher(IEventPublisher):
    """No-op publisher for scoped, side-effect-free :class:`ConfigService`
    instances built inside request handlers (read-only config access, #752)."""

    def publish(self, event: Any) -> None:
        pass


class _NoopEventSubscriber(IEventSubscriber):
    """No-op subscriber paired with :class:`_NoopEventPublisher`."""

    def subscribe(self, event_type: type, callback: Any) -> None:
        pass

    def unsubscribe(self, event_type: type, callback: Any) -> None:
        pass


def _scoped_config_service(config_repository: Any) -> Any:
    """Build a throwaway :class:`ConfigService` over ``config_repository`` with
    no-op pub/sub, for read-only nested-config access inside request handlers.
    The long-running :class:`ConfigService` (with real pub/sub) remains the
    single source of truth for live updates; these scoped instances only read.
    """
    from picframe.core.services.config_service import ConfigService

    return ConfigService(config_repository, _NoopEventSubscriber(), _NoopEventPublisher())


def _requires_basic_auth(path: str, method: str, scope: str) -> bool:
    if method.upper() == "OPTIONS":
        return False
    if scope == "none":
        return False
    if scope == "site":
        return True
    if path in AUTH_PROTECTED_EXACT_PATHS:
        return True
    if path == "/settings" or path.startswith("/settings/"):
        return True
    if path == "/logs" or path.startswith("/logs/"):
        return True
    if path.startswith(AUTH_PROTECTED_OVERLAY_PLUGIN_PREFIX):
        return True
    return any(
        path == prefix or path.startswith(f"{prefix}/") for prefix in AUTH_PROTECTED_API_PREFIXES
    )


def _basic_auth_challenge() -> Response:
    return Response(
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="Picframe Settings"'},
    )


def _filter_public_workflow_config(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    filtered: dict[str, dict[str, Any]] = {}
    for section, values in payload.items():
        if section not in PUBLIC_WORKFLOW_KEYS:
            raise HTTPException(
                status_code=403,
                detail=f"Config section '{section}' is not available from public workflow controls",
            )
        if not isinstance(values, dict):
            raise HTTPException(
                status_code=400,
                detail=f"Config section '{section}' must be an object",
            )
        allowed = PUBLIC_WORKFLOW_KEYS[section]
        rejected = sorted(set(values) - allowed)
        if rejected:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Config keys are not available from public workflow controls: "
                    f"{', '.join(rejected)}"
                ),
            )
        filtered[section] = {key: values[key] for key in values if key in allowed}
    return filtered


def _workflow_config_from_app_config(config: AppConfig) -> dict[str, dict[str, Any]]:
    model_dump = config.model.model_dump()
    viewer_dump = config.viewer.model_dump()
    overlay_dump = config.overlay.model_dump()
    return {
        "model": {key: model_dump[key] for key in PUBLIC_WORKFLOW_KEYS["model"]},
        "viewer": {key: viewer_dump[key] for key in PUBLIC_WORKFLOW_KEYS["viewer"]},
        "overlay": {key: overlay_dump[key] for key in PUBLIC_WORKFLOW_KEYS["overlay"]},
    }


def _normalize_media_type(value: Any) -> Literal["image", "video"]:
    raw_value = getattr(value, "value", value)
    return "video" if str(raw_value or "").lower() == "video" else "image"


def _configured_media_extensions(config_repository: IConfigRepository | None) -> set[str]:
    if config_repository is None:
        return set(DEFAULT_MEDIA_EXTENSIONS)
    image_extensions = _normalize_extensions(
        config_repository.get_app_config(
            "model.image_extensions",
            sorted(DEFAULT_IMAGE_EXTENSIONS),
        )
    )
    video_extensions = _normalize_extensions(
        config_repository.get_app_config(
            "model.video_extensions",
            sorted(DEFAULT_VIDEO_EXTENSIONS),
        )
    )
    return image_extensions | video_extensions | DEFAULT_MEDIA_EXTENSIONS


def _configured_video_extensions(config_repository: IConfigRepository | None) -> set[str]:
    if config_repository is None:
        return set(DEFAULT_VIDEO_EXTENSIONS)
    return (
        _normalize_extensions(
            config_repository.get_app_config(
                "model.video_extensions",
                sorted(DEFAULT_VIDEO_EXTENSIONS),
            )
        )
        | DEFAULT_VIDEO_EXTENSIONS
    )


def _configured_media_directories(config_repository: IConfigRepository | None) -> list[Path]:
    if config_repository is None:
        return []

    directories = [
        Path(config_repository.get_app_config("model.pic_dir", "~/Pictures")).expanduser().resolve()
    ]
    for directory in config_repository.get_all_directories():
        path_value = directory.get("path")
        if path_value:
            directories.append(Path(path_value).expanduser().resolve())
    return directories


def _placeholder_media_paths(resource_paths: ResourcePaths) -> list[Path]:
    return [
        (resource_paths.data_dir / "no_pictures.jpg").resolve(),
        ResourcePaths.packaged_no_files_img().resolve(),
    ]


def _path_is_allowed_media(
    file_path: Path,
    config_repository: IConfigRepository | None,
    resource_paths: ResourcePaths,
) -> bool:
    for allowed_dir in _configured_media_directories(config_repository):
        try:
            file_path.relative_to(allowed_dir)
            return True
        except ValueError:
            pass
    return file_path in _placeholder_media_paths(resource_paths)


def _resolve_allowed_media_path(
    path: str,
    config_repository: IConfigRepository | None,
    resource_paths: ResourcePaths,
) -> Path:
    file_path = Path(path).expanduser().resolve()
    if not _path_is_allowed_media(file_path, config_repository, resource_paths):
        raise HTTPException(status_code=403, detail="Access denied")
    return file_path


def _media_fallback_path(resource_paths: ResourcePaths) -> Path | None:
    for fallback_path in _placeholder_media_paths(resource_paths):
        if fallback_path.exists() and fallback_path.is_file():
            return fallback_path
    return None


def _resolve_served_media_path(
    path: str,
    config_repository: IConfigRepository | None,
    resource_paths: ResourcePaths,
) -> Path:
    file_path = _resolve_allowed_media_path(path, config_repository, resource_paths)
    if (
        file_path.exists()
        and file_path.is_file()
        and file_path.suffix.lower() in _configured_media_extensions(config_repository)
    ):
        return file_path

    fallback_path = _media_fallback_path(resource_paths)
    if fallback_path is not None:
        return fallback_path
    raise HTTPException(status_code=404, detail="Media not found")


def _media_type_for_path(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _range_not_satisfiable(file_size: int) -> HTTPException:
    return HTTPException(
        status_code=416,
        detail="Range not satisfiable",
        headers={
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes */{file_size}",
        },
    )


def _parse_single_range(range_header: str, file_size: int) -> tuple[int, int]:
    if file_size <= 0:
        raise _range_not_satisfiable(file_size)

    unit, separator, range_spec = range_header.partition("=")
    if separator != "=" or unit.strip().lower() != "bytes" or "," in range_spec:
        raise _range_not_satisfiable(file_size)

    start_text, dash, end_text = range_spec.strip().partition("-")
    if dash != "-":
        raise _range_not_satisfiable(file_size)

    try:
        if not start_text:
            suffix_length = int(end_text)
            if suffix_length <= 0:
                raise ValueError
            start = max(file_size - suffix_length, 0)
            end = file_size - 1
        else:
            start = int(start_text)
            end = int(end_text) if end_text else file_size - 1
            if start < 0 or end < start:
                raise ValueError
            end = min(end, file_size - 1)
    except ValueError as exc:
        raise _range_not_satisfiable(file_size) from exc

    if start >= file_size:
        raise _range_not_satisfiable(file_size)
    return start, end


def _file_range_iterator(file_path: Path, start: int, end: int) -> Iterator[bytes]:
    with file_path.open("rb") as file:
        file.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            chunk = file.read(min(RANGE_CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _media_record_for_path(
    file_path: Path,
    media_repository: IMediaRepository | None,
) -> dict[str, Any] | None:
    if media_repository is None:
        return None
    try:
        return media_repository.get_media_by_path(str(file_path))
    except Exception as exc:
        logger.error("Error fetching media record for %s: %s", file_path, exc)
        return None


def _media_record_for_candidate_paths(
    paths: Iterable[str],
    media_repository: IMediaRepository | None,
) -> dict[str, Any] | None:
    if media_repository is None:
        return None

    seen: set[str] = set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        try:
            record = media_repository.get_media_by_path(path)
        except Exception as exc:
            logger.error("Error fetching media record for %s: %s", path, exc)
            continue
        if record is not None:
            return record
    return None


def _path_for_video_cache_key(
    requested_path: str,
    resolved_path: Path,
    media_record: dict[str, Any] | None,
) -> Path:
    candidates = []
    record_path = (media_record or {}).get("filepath")
    if record_path:
        candidates.append(Path(str(record_path)).expanduser())
    candidates.append(Path(requested_path).expanduser())

    for candidate in candidates:
        try:
            if candidate.resolve() == resolved_path:
                return candidate
        except OSError:
            continue
    return resolved_path


def _config_int(
    config_repository: IConfigRepository | None,
    key: str,
    default: int = 0,
) -> int:
    if config_repository is None:
        return default
    value = config_repository.get_app_config(key, default)
    try:
        return int(value) if value else default
    except (TypeError, ValueError):
        return default


def _cache_dir_from_processing_service(image_processing_service: Any | None) -> str | None:
    if image_processing_service is None:
        return None
    cache_dir = getattr(image_processing_service, "_cache_dir", None)
    return str(cache_dir) if cache_dir is not None else None


def _valid_managed_video_poster_candidate(first_path: Path) -> bool:
    if not first_path.is_file() or not str(first_path).endswith(".1.frame"):
        return False
    metadata_path = Path(f"{first_path}.meta.json")
    if not metadata_path.is_file():
        return False
    try:
        with metadata_path.open(encoding="utf-8") as metadata_file:
            metadata = json.load(metadata_file)
    except (OSError, json.JSONDecodeError):
        return False
    return bool(metadata.get("processing_signature"))


def _find_managed_video_poster_candidate(video_path: Path, cache_dir: str | None) -> Path | None:
    if not cache_dir:
        return None

    cache_path = Path(cache_dir).expanduser()
    if not cache_path.is_dir():
        return None

    safe_stem = video_path.stem[:48] or "video"
    try:
        candidates = sorted(
            cache_path.glob(f"{safe_stem}-*.1.frame"),
            key=lambda candidate: candidate.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None

    for candidate in candidates:
        if _valid_managed_video_poster_candidate(candidate):
            return candidate
    return None


def _video_frame_cache_kwargs(
    video_path: Path,
    media_record: dict[str, Any] | None,
    config_repository: IConfigRepository | None,
    image_processing_service: Any | None,
) -> dict[str, Any]:
    width = _config_int(config_repository, "viewer.display_w") or int(
        (media_record or {}).get("width") or 0
    )
    height = _config_int(config_repository, "viewer.display_h") or int(
        (media_record or {}).get("height") or 0
    )
    kwargs: dict[str, Any] = {
        "video_path": str(video_path),
        "display_width": width,
        "display_height": height,
        "fit_display": False,
        "cache_dir": _cache_dir_from_processing_service(image_processing_service),
        "background": None,
        "matting_config": None,
        "edge_config": None,
    }
    if config_repository is None:
        return kwargs

    kwargs["fit_display"] = config_repository.get_app_config_bool(
        "viewer.video_fit_display",
        False,
    )
    kwargs["background"] = config_repository.get_app_config("viewer.background", None)
    kwargs["edge_config"] = {
        "blur_edges": config_repository.get_app_config_bool("viewer.blur_edges", False),
        "blur_amount": config_repository.get_app_config("viewer.blur_amount", 12),
        "blur_zoom": config_repository.get_app_config("viewer.blur_zoom", 1.0),
        "edge_alpha": config_repository.get_app_config("viewer.edge_alpha", 0.5),
    }
    kwargs["matting_config"] = {
        "mat_images": config_repository.get_app_config("viewer.mat_images", 0.01),
        "mat_type": config_repository.get_app_config("viewer.mat_type", None),
        "outer_mat_color": config_repository.get_app_config("viewer.outer_mat_color", None),
        "inner_mat_color": config_repository.get_app_config("viewer.inner_mat_color", None),
        "outer_mat_border": config_repository.get_app_config("viewer.outer_mat_border", 75),
        "inner_mat_border": config_repository.get_app_config("viewer.inner_mat_border", 40),
        "outer_mat_use_texture": config_repository.get_app_config(
            "viewer.outer_mat_use_texture",
            True,
        ),
        "inner_mat_use_texture": config_repository.get_app_config(
            "viewer.inner_mat_use_texture",
            False,
        ),
        "mat_resource_folder": config_repository.get_app_config(
            "viewer.mat_resource_folder",
            f"{PICFRAME_DATA_TOKEN}/mat",
        ),
    }
    return kwargs


async def _send_websocket_text(websocket: WebSocket, message: str) -> bool:
    """Send a WebSocket message, treating already-closed clients as disconnected."""
    try:
        await websocket.send_text(message)
        return True
    except WebSocketDisconnect:
        return False
    except RuntimeError as exc:
        logger.debug("WebSocket send skipped after close: %s", exc)
        return False


async def _run_websocket_tasks(*coroutines: Any) -> None:
    """Run paired WebSocket send/receive loops until either side disconnects."""
    tasks = [asyncio.create_task(coroutine) for coroutine in coroutines]
    try:
        done, pending = await asyncio.wait(
            set(tasks),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            task.result()
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()


def _path_picker_root() -> Path:
    return Path.home().expanduser().resolve()


def _display_path(path: Path, resource_paths: ResourcePaths | None = None) -> str:
    if resource_paths is not None:
        resolved = path.expanduser().resolve(strict=False)
        try:
            resolved.relative_to(resource_paths.data_dir)
            return resource_paths.tokenized(resolved)
        except ValueError:
            pass

    root = _path_picker_root()
    try:
        relative = path.resolve(strict=False).relative_to(root)
    except ValueError:
        return str(path)
    if str(relative) == ".":
        return "~"
    return f"~/{relative.as_posix()}"


def _resolve_home_path(
    path_value: str | None,
    resource_paths: ResourcePaths | None = None,
) -> Path:
    root = _path_picker_root()
    raw_path = (path_value or "").strip()
    if not raw_path or raw_path == "~":
        candidate = root
    elif resource_paths is not None and (
        raw_path == PICFRAME_DATA_TOKEN or raw_path.startswith(f"{PICFRAME_DATA_TOKEN}/")
    ):
        candidate = Path(resource_paths.resolve(raw_path))
    elif raw_path.startswith("~/"):
        candidate = root / raw_path[2:]
    else:
        raw_candidate = Path(raw_path).expanduser()
        candidate = raw_candidate if raw_candidate.is_absolute() else root / raw_candidate

    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise HTTPException(
            status_code=403,
            detail="Path must stay within the Picframe user's home directory",
        ) from exc
    return resolved


def _filesystem_shortcuts(resource_paths: ResourcePaths | None = None) -> list[FilesystemEntryDTO]:
    shortcuts = []
    raw_shortcuts = ["~", "~/Pictures", "~/DeletedPictures"]
    if resource_paths is not None:
        raw_shortcuts.append(_display_path(resource_paths.base_dir, resource_paths))
    else:
        raw_shortcuts.append("~/.picframe")

    for shortcut in dict.fromkeys(raw_shortcuts):
        try:
            path = _resolve_home_path(shortcut, resource_paths)
        except HTTPException:
            continue
        shortcuts.append(
            FilesystemEntryDTO(
                name=shortcut,
                path=shortcut,
                is_dir=path.is_dir(),
                is_file=path.is_file(),
                extension=path.suffix.lower(),
            )
        )
    return shortcuts


def _normalize_extensions(extensions: str | list[str] | None) -> set[str]:
    if extensions is None:
        return set()
    if isinstance(extensions, str):
        raw_values = [item.strip() for item in extensions.split(",")]
    else:
        raw_values = [str(item).strip() for item in extensions]
    return {
        value.lower() if value.startswith(".") else f".{value.lower()}"
        for value in raw_values
        if value
    }


def _filesystem_entry(
    path: Path,
    resource_paths: ResourcePaths | None = None,
) -> FilesystemEntryDTO:
    return FilesystemEntryDTO(
        name=path.name or _display_path(path, resource_paths),
        path=_display_path(path, resource_paths),
        is_dir=path.is_dir(),
        is_file=path.is_file(),
        extension=path.suffix.lower(),
    )


def _validate_path_request(
    payload: FilesystemValidateRequest,
    resource_paths: ResourcePaths | None = None,
) -> FilesystemValidateResponse:
    kind = payload.kind if payload.kind in FILESYSTEM_KIND_VALUES else "any"
    extensions = _normalize_extensions(payload.extensions)
    path = _resolve_home_path(payload.path, resource_paths)
    exists = path.exists()
    warnings: list[str] = []

    response = FilesystemValidateResponse(
        valid=True,
        path=_display_path(path, resource_paths),
        exists=exists,
        is_dir=path.is_dir(),
        is_file=path.is_file(),
    )

    if not exists:
        if not payload.allow_missing:
            response.valid = False
            response.error = "Path does not exist"
        else:
            warnings.append("Path does not exist yet")
        response.warnings = warnings
        return response

    if kind == "directory" and not path.is_dir():
        response.valid = False
        response.error = "Path must be a directory"
    elif kind == "file" and not path.is_file():
        response.valid = False
        response.error = "Path must be a file"
    elif kind == "file" and extensions and path.suffix.lower() not in extensions:
        response.valid = False
        response.error = f"File extension must be one of: {', '.join(sorted(extensions))}"

    response.warnings = warnings
    return response


def system_error_websocket_message(event: Any) -> str:
    """Serialize a SystemErrorEvent-compatible object for websocket clients."""
    return json.dumps(
        {
            "type": "SystemErrorEvent",
            "message": getattr(event, "message", "Unknown Error"),
            "component": getattr(event, "component", "Unknown"),
            "sticky": bool(getattr(event, "sticky", False)),
            "code": getattr(event, "code", None),
        }
    )


def overlay_config_websocket_message(event: Any) -> str | None:
    """Serialize an OverlayConfigChangedEvent to the public overlay subset for
    unauthenticated Remote/Appearance browsers (#765).

    The full merged overlay section carried by the event includes settings-scope
    keys (``plugin_config`` with plugin api_keys, ``plugin_layout``, ``backend``)
    that must never reach the browser. Only the keys in
    ``PUBLIC_WORKFLOW_KEYS["overlay"]`` — the same surface as ``GET
    /workflow-config`` — are forwarded, so the touch-overlay dock's
    ``visible_plugins``/``enabled_plugins`` toggles live-sync without a reload
    and without leaking secrets.

    Returns ``None`` when there is no public key to forward (e.g. an event that
    only touched settings-scope keys); the caller should then send nothing.
    """
    overlay = getattr(event, "overlay_config", None) or {}
    public_overlay = {
        key: overlay[key] for key in PUBLIC_WORKFLOW_KEYS["overlay"] if key in overlay
    }
    if not public_overlay:
        return None
    return json.dumps({"type": "OverlayConfigChangedEvent", "overlay": public_overlay})


def overlay_visibility_websocket_message(event: Any) -> str:
    """Serialize an OverlayVisibilityChangedEvent for unauthenticated Remote
    browsers (#766).

    Carries the transient on-screen (runtime) plugin set — which expanded
    panels are actually shown (not auto-hidden). Auto-hide is a client-side
    CSS fade that never persists to ``config.db3``, so this is a separate
    runtime channel from ``OverlayConfigChangedEvent``'s persisted
    ``visible_plugins``. The Remote tab mirrors this set so its tile
    highlights stay in sync with the dock icon during auto-hide/wake fades.

    Unlike :func:`overlay_config_websocket_message` there are no
    settings-scope secrets to strip — the payload is just the ordered plugin
    id list — so this always returns a message (an empty list when nothing is
    on screen, e.g. every panel auto-hidden).
    """
    on_screen = getattr(event, "on_screen_plugins", None)
    if isinstance(on_screen, (list, tuple)):
        plugins = [str(p) for p in on_screen]
    else:
        plugins = []
    return json.dumps({"type": "OverlayVisibilityChangedEvent", "on_screen_plugins": plugins})


def _coerce_media_item_dict(media_item: Any) -> dict[str, Any]:
    """Convert a current-media event payload into a plain mapping."""
    if hasattr(media_item, "to_dict") and callable(media_item.to_dict):
        return cast(dict[str, Any], media_item.to_dict())
    if hasattr(media_item, "__dict__"):
        return cast(dict[str, Any], media_item.__dict__)
    if isinstance(media_item, dict):
        return cast(dict[str, Any], media_item)
    return {"raw": str(media_item)}


def _media_item_to_dto(
    item_dict: dict[str, Any],
    media_repository: IMediaRepository | None,
    location_language: str | None = None,
) -> MediaResponseDTO:
    """Build a frontend media DTO without depending on a concrete cache database."""
    file_path = item_dict.get("file_path") or item_dict.get("filepath")
    if not file_path:
        file_path = "no_pictures.jpg"

    location = None
    if "latitude" in item_dict and "longitude" in item_dict:
        if item_dict["latitude"] is not None and item_dict["longitude"] is not None:
            location = {"lat": item_dict["latitude"], "lon": item_dict["longitude"]}

    exif_data: dict[str, Any] = {}
    if "exif" in item_dict and isinstance(item_dict["exif"], dict):
        exif_data = dict(item_dict["exif"])
    else:
        for key in MEDIA_DTO_EXIF_KEYS:
            if key in item_dict and item_dict[key] is not None:
                if key == "location" and isinstance(item_dict[key], dict):
                    continue
                exif_data[key] = item_dict[key]

    if "location" in item_dict and isinstance(item_dict["location"], str):
        exif_data["location_name"] = item_dict["location"]
    elif "location" in exif_data and isinstance(exif_data["location"], str):
        exif_data["location_name"] = exif_data["location"]

    if "location_name" not in exif_data and location is not None and media_repository:
        try:
            location_name = media_repository.get_location(
                location["lat"],
                location["lon"],
                language=location_language,
            )
            if location_name:
                exif_data["location_name"] = location_name
        except Exception as e:
            logger.error(f"Error fetching location from media repository: {e}")

    return MediaResponseDTO(
        file_path=str(file_path),
        media_type=_normalize_media_type(item_dict.get("media_type")),
        exif=exif_data,
        location=location,
        id=item_dict.get("id"),
        role=item_dict.get("role"),
        index=item_dict.get("index"),
    )


def media_event_to_response_dto(
    media_item: Any,
    media_repository: IMediaRepository | None = None,
    location_language: str | None = None,
) -> MediaResponseDTO:
    """Serialize current-media event payloads for WebSocket clients."""
    media_dict = _coerce_media_item_dict(media_item)

    layout = str(media_dict.get("layout", "single"))
    primary_index = int(media_dict.get("primary_index", 0) or 0)
    item_dicts = media_dict.get("items")
    if not isinstance(item_dicts, list) or not item_dicts:
        item_dicts = [media_dict]

    item_dtos = [
        _media_item_to_dto(
            cast(dict[str, Any], item),
            media_repository,
            location_language=location_language,
        )
        for item in item_dicts
        if isinstance(item, dict)
    ]
    if not item_dtos:
        item_dtos = [
            _media_item_to_dto(
                media_dict,
                media_repository,
                location_language=location_language,
            )
        ]
        primary_index = 0
    if primary_index < 0 or primary_index >= len(item_dtos):
        primary_index = 0

    primary_dto = item_dtos[primary_index]
    return MediaResponseDTO(
        file_path=primary_dto.file_path,
        media_type=primary_dto.media_type,
        exif=primary_dto.exif,
        location=primary_dto.location,
        id=primary_dto.id,
        role=primary_dto.role,
        index=primary_dto.index,
        layout=layout,
        primary_index=primary_index,
        items=item_dtos,
    )


def _location_language_from_config(
    config_repository: IConfigRepository | None,
) -> str:
    if config_repository is None:
        return "en"
    return language_from_locale(config_repository.get_app_config("model.locale", "en_US.utf8"))


def _normalize_legacy_yaml_config(yaml_data: dict[str, Any]) -> dict[str, Any]:
    """Normalize supported legacy YAML keys before AppConfig validation."""
    viewer = yaml_data.get("viewer")
    if isinstance(viewer, dict):
        if "show_text" in viewer:
            legacy_show_text = viewer.pop("show_text")
            text_overlay_format = "" if legacy_show_text is None else str(legacy_show_text).strip()
            if "text_overlay_format" not in viewer:
                viewer["text_overlay_format"] = text_overlay_format
            if "show_text_enabled" not in viewer:
                viewer["show_text_enabled"] = bool(text_overlay_format)

        if "display_w" in viewer and viewer["display_w"] is not None:
            viewer["display_w"] = str(viewer["display_w"])
        if "display_h" in viewer and viewer["display_h"] is not None:
            viewer["display_h"] = str(viewer["display_h"])
        if "display_power" in viewer:
            viewer["display_power"] = str(viewer["display_power"])

        # Legacy configs predate clock_extra_source. When the clock is enabled,
        # preserve the legacy behavior of reading extra text from /dev/shm/clock.txt.
        if "clock_extra_source" not in viewer:
            show_clock = viewer.get("show_clock")
            if isinstance(show_clock, bool) and show_clock:
                viewer["clock_extra_source"] = "clock_txt"
            elif isinstance(show_clock, str) and show_clock.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
                "t",
                "y",
            }:
                viewer["clock_extra_source"] = "clock_txt"

    http = yaml_data.get("http")
    if isinstance(http, dict):
        if "password" in http and http["password"] is None:
            http["password"] = ""

        # These legacy HTTP keys are startup-only in next-gen Picframe.
        for key in STARTUP_ONLY_LEGACY_HTTP_KEYS:
            http.pop(key, None)

    return yaml_data


def _install_openapi_documentation(app: FastAPI) -> None:
    """Attach Picframe-specific OpenAPI extensions for WebSocket payloads."""

    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema

        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
            tags=OPENAPI_TAGS,
        )
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        for model in WEBSOCKET_DOCUMENTATION_MODELS:
            model_schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
            for name, definition in model_schema.pop("$defs", {}).items():
                components.setdefault(name, definition)
            components[model.__name__] = model_schema

        schema["x-websocket-contracts"] = {
            "/ws/state": {
                "description": (
                    "Bidirectional state synchronization channel for playback events "
                    "and remote-control commands."
                ),
                "incoming": [
                    {"$ref": "#/components/schemas/WebSocketCommandMessage"},
                ],
                "outgoing": [
                    {"$ref": "#/components/schemas/MediaChangedWebSocketMessage"},
                    {"$ref": "#/components/schemas/StateWebSocketMessage"},
                    {"$ref": "#/components/schemas/SystemErrorWebSocketMessage"},
                ],
            },
            "/ws/logs": {
                "description": "Basic Auth protected live logging channel for the Logs UI.",
                "incoming": [],
                "outgoing": [
                    {"$ref": "#/components/schemas/LogSnapshotMessage"},
                    {"$ref": "#/components/schemas/LogEventMessage"},
                ],
            },
        }
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]


def create_app(
    cors_allowed_origins: list[str],
    event_publisher: IEventPublisher | None = None,
    event_subscriber: IEventSubscriber | None = None,
    config_repository: IConfigRepository | None = None,
    media_repository: IMediaRepository | None = None,
    image_processing_service: Any | None = None,
    html_dir: str = "~/.picframe/html",
    resource_paths: ResourcePaths | None = None,
    log_event_buffer: LogEventBuffer | None = None,
    auth_store: BasicAuthStore | None = None,
    system_manager: ISystemManager | None = None,
    overlay_controller: IOverlayController | None = None,
    photo_optimizer_service: Any | None = None,
    catalog_service: Any | None = None,
    night_scheduler_service: Any | None = None,
) -> FastAPI:
    """
    Create and configure the FastAPI application instance.

    Args:
        event_publisher: Optional event publisher for sending commands.
        event_subscriber: Optional event subscriber for receiving state updates.
        cors_allowed_origins: Optional list of allowed origins for CORS. Defaults to ["*"].

    Returns:
        FastAPI: The configured application instance.
    """
    logger.info("Initializing FastAPI application...")
    resource_paths = resource_paths or ResourcePaths.from_base_dir(
        _path_picker_root() / ".picframe"
    )
    auth_store = auth_store or BasicAuthStore(resource_paths)
    log_event_buffer = log_event_buffer or LogEventBuffer()

    app = FastAPI(
        title="Picframe Web Control Plane",
        description=OPENAPI_DESCRIPTION,
        version="2.0.0",
        openapi_tags=OPENAPI_TAGS,
    )
    _install_openapi_documentation(app)
    app.state.auth_store = auth_store
    app.state.log_event_buffer = log_event_buffer

    # Configure CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def settings_basic_auth_middleware(
        request: Request,
        call_next: Any,
    ) -> Response:
        auth_settings = auth_store.load()
        if _requires_basic_auth(request.url.path, request.method, auth_settings.scope):
            if not auth_store.verify_request_credentials(
                request.headers.get("authorization"),
                request.cookies.get(AUTH_COOKIE_NAME),
            ):
                return _basic_auth_challenge()
            response: Response = await call_next(request)
            response.set_cookie(
                AUTH_COOKIE_NAME,
                auth_store.session_token(),
                httponly=True,
                samesite="lax",
                secure=request.url.scheme == "https",
            )
            return response
        unauth_response: Response = await call_next(request)
        if auth_settings.scope == "none":
            unauth_response.delete_cookie(AUTH_COOKIE_NAME)
        return unauth_response

    @app.get(
        "/health",
        response_model=HealthResponse,
        tags=["System"],
        summary="Check API health",
        description="Return a minimal liveness response for the web control plane.",
    )
    async def health_check() -> dict[str, str]:
        """Basic health check endpoint."""
        return {"status": "ok"}

    @app.get(
        "/api/auth/config",
        response_model=BasicAuthConfigResponse,
        response_model_exclude_none=True,
        tags=["Auth"],
        summary="Get Basic Auth settings",
        description=(
            "Return Basic Auth status. When protection is enabled, the protected "
            "Settings UI also receives the stored plaintext password for editing."
        ),
    )
    async def api_get_auth_config() -> dict[str, Any]:
        return auth_store.public_config(include_password=True)

    @app.put(
        "/api/auth/config",
        response_model=BasicAuthConfigResponse,
        response_model_exclude_none=True,
        tags=["Auth"],
        summary="Update Basic Auth settings",
        description=(
            "Persist Basic Auth settings in the Picframe data directory. "
            "An empty password keeps the existing password if one has already been set."
        ),
        responses={**BAD_REQUEST_RESPONSE},
    )
    async def api_put_auth_config(payload: BasicAuthConfigRequest) -> dict[str, Any]:
        try:
            auth_store.update(
                scope=payload.scope,
                enabled=payload.enabled,
                username=payload.username,
                password=payload.password,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return auth_store.public_config(include_password=True)

    @app.websocket("/ws/logs")
    async def websocket_logs(websocket: WebSocket) -> None:
        """WebSocket endpoint for live log streaming."""
        if not auth_store.verify_request_credentials(
            websocket.headers.get("authorization"),
            websocket.cookies.get(AUTH_COOKIE_NAME),
        ):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        send_queue: asyncio.Queue[str] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def event_to_message(event: LogEvent) -> str:
            payload = event.to_dict()
            payload["type"] = "LogEvent"
            return json.dumps(payload)

        def handle_log_event(event: LogEvent) -> None:
            loop.call_soon_threadsafe(send_queue.put_nowait, event_to_message(event))

        snapshot_events = []
        for event in log_event_buffer.snapshot():
            payload = event.to_dict()
            payload["type"] = "LogEvent"
            snapshot_events.append(payload)
        if not await _send_websocket_text(
            websocket, json.dumps({"type": "LogSnapshot", "events": snapshot_events})
        ):
            return
        log_event_buffer.subscribe(handle_log_event)

        async def receive_messages() -> None:
            try:
                while True:
                    await websocket.receive_text()
            except WebSocketDisconnect:
                pass

        async def send_messages() -> None:
            try:
                while True:
                    if not await _send_websocket_text(websocket, await send_queue.get()):
                        return
            except WebSocketDisconnect:
                pass

        try:
            await _run_websocket_tasks(receive_messages(), send_messages())
        finally:
            log_event_buffer.unsubscribe(handle_log_event)

    @app.websocket("/ws/state")
    async def websocket_state(websocket: WebSocket) -> None:
        """WebSocket endpoint for state synchronization."""
        if auth_store.load().scope == "site" and not auth_store.verify_request_credentials(
            websocket.headers.get("authorization"),
            websocket.cookies.get(AUTH_COOKIE_NAME),
        ):
            await websocket.close(code=1008)
            return
        await websocket.accept()

        # Queue for sending messages to the websocket from the event bus
        send_queue: asyncio.Queue[str] = asyncio.Queue()

        # Capture the event loop here, in the main thread
        loop = asyncio.get_running_loop()

        def handle_media_changed(event: CurrentMediaChangedEvent) -> None:
            dto = media_event_to_response_dto(
                event.media_item,
                media_repository,
                location_language=_location_language_from_config(config_repository),
            )
            msg = json.dumps({"type": "MediaChangedEvent", "media": dto.model_dump()})
            # Use call_soon_threadsafe because this callback runs in the event bus thread
            loop.call_soon_threadsafe(send_queue.put_nowait, msg)

        # Initialize rate limiter for outbound state events
        # Default to 10 events per second, burst of 20
        rate_limit = 10.0
        capacity = 20
        if config_repository:
            rate_limit = float(
                config_repository.get_app_config("http.websocket_broadcast_rate_limit", 10.0)
            )
            capacity = int(
                config_repository.get_app_config("http.websocket_broadcast_capacity", 20)
            )

        from picframe.core.utils.rate_limit import TokenBucket

        state_rate_limiter = TokenBucket(capacity=capacity, refill_rate=rate_limit)

        def handle_state_changed(event: StateEvent) -> None:
            # Only rate limit state events, not media changes or critical events
            if state_rate_limiter.consume(1):
                msg = json.dumps(
                    {
                        "type": "StateEvent",
                        "state": event.state.name,
                        "payload": event.payload,
                    }
                )
                loop.call_soon_threadsafe(send_queue.put_nowait, msg)
            else:
                logger.debug("WebSocket state broadcast rate limited")

        def handle_system_error(event: Any) -> None:
            # We use Any here to avoid circular imports if SystemErrorEvent is not available
            # but we expect it to be a SystemErrorEvent
            msg = system_error_websocket_message(event)
            loop.call_soon_threadsafe(send_queue.put_nowait, msg)

        def handle_overlay_config_changed(event: OverlayConfigChangedEvent) -> None:
            # Push only the public overlay subset (matches GET /workflow-config) so
            # unauthenticated Remote/Appearance browsers stay live-synced with the
            # touch-overlay dock (visible_plugins/enabled_plugins toggles) without
            # leaking settings-scope keys (plugin_config, plugin_layout, backend)
            # such as plugin api_keys (#765). Without this push the browser config
            # store stays a REST snapshot until a page reload.
            msg = overlay_config_websocket_message(event)
            if msg is None:
                return
            # Use call_soon_threadsafe because this callback runs in the event bus thread
            loop.call_soon_threadsafe(send_queue.put_nowait, msg)

        def handle_overlay_visibility_changed(event: Any) -> None:
            # Push the transient on-screen (runtime) plugin set so Remote tab
            # tile highlights mirror the dock icon during auto-hide/wake fades
            # (#766). Auto-hide never persists to config.db3, so this runtime
            # channel is distinct from the persisted visible_plugins config push.
            msg = overlay_visibility_websocket_message(event)
            loop.call_soon_threadsafe(send_queue.put_nowait, msg)

        if event_subscriber:
            event_subscriber.subscribe(CurrentMediaChangedEvent, handle_media_changed)
            event_subscriber.subscribe(StateEvent, handle_state_changed)
            event_subscriber.subscribe(OverlayConfigChangedEvent, handle_overlay_config_changed)
            event_subscriber.subscribe(
                OverlayVisibilityChangedEvent, handle_overlay_visibility_changed
            )

            # Try to subscribe to SystemErrorEvent if it exists
            try:
                from picframe.core.events.dto import SystemErrorEvent

                event_subscriber.subscribe(SystemErrorEvent, handle_system_error)
            except ImportError:
                pass

            # Request the current state and media immediately upon connection
            if event_publisher:
                event_publisher.publish(CommandEvent(command=Command.REQUEST_STATE))

        # Initialize debouncer for inbound commands
        debounce_ms = 200
        if config_repository:
            debounce_ms = int(config_repository.get_app_config("http.command_debounce_ms", 200))

        from picframe.core.utils.debounce import Debouncer

        command_debouncer = Debouncer(delay_ms=debounce_ms)

        async def receive_messages() -> None:
            try:
                while True:
                    data = await websocket.receive_text()
                    logger.debug(f"Received websocket message: {data}")
                    try:
                        payload = json.loads(data)
                        command_str = payload.get("command")
                        if command_str and event_publisher:
                            # Apply debouncing to high-frequency commands
                            if command_str in ("NEXT", "PREV", "SET_BRIGHTNESS"):
                                if not command_debouncer.should_execute(command_str):
                                    logger.debug(f"Debounced command: {command_str}")
                                    continue

                            if command_str == "NEXT":
                                event_publisher.publish(CommandEvent(command=Command.NEXT))
                            elif command_str == "PREV":
                                event_publisher.publish(CommandEvent(command=Command.PREV))
                            elif command_str == "PAUSE":
                                event_publisher.publish(CommandEvent(command=Command.PAUSE))
                            elif command_str == "PLAY":
                                event_publisher.publish(CommandEvent(command=Command.PLAY))
                            elif command_str == "SET_BRIGHTNESS":
                                value = payload.get("value")
                                if value is not None:
                                    event_publisher.publish(
                                        CommandEvent(
                                            command=Command.SET_BRIGHTNESS, payload=float(value)
                                        )
                                    )
                            elif command_str == "DISPLAY_ON":
                                event_publisher.publish(CommandEvent(command=Command.DISPLAY_ON))
                            elif command_str == "DISPLAY_OFF":
                                event_publisher.publish(CommandEvent(command=Command.DISPLAY_OFF))
                            elif command_str == "DELETE":
                                delete_payload = {
                                    k: v for k, v in payload.items() if k != "command"
                                }
                                event_publisher.publish(
                                    CommandEvent(
                                        command=Command.DELETE,
                                        payload=delete_payload or None,
                                    )
                                )
                            elif command_str == "PURGE_FILES":
                                event_publisher.publish(CommandEvent(command=Command.PURGE_FILES))
                            elif command_str == "STOP":
                                event_publisher.publish(CommandEvent(command=Command.STOP))
                            elif command_str == "RESTART_PLAYLIST":
                                event_publisher.publish(
                                    CommandEvent(command=Command.RESTART_PLAYLIST)
                                )
                            elif command_str == "RELOAD":
                                event_publisher.publish(CommandEvent(command=Command.RELOAD))
                            elif command_str == "REBOOT_HOST":
                                event_publisher.publish(CommandEvent(command=Command.REBOOT_HOST))
                            elif command_str == "SHUTDOWN_HOST":
                                event_publisher.publish(CommandEvent(command=Command.SHUTDOWN_HOST))
                            elif command_str == "REQUEST_STATE":
                                event_publisher.publish(CommandEvent(command=Command.REQUEST_STATE))
                            elif command_str == "SET_CONFIG":
                                # The frontend sends the payload directly in the root object,
                                # not nested under "payload"
                                # e.g. {"command": "SET_CONFIG", "viewer": {"show_clock": true}}
                                config_payload = payload.get("payload")
                                if config_payload is None:
                                    # Extract everything except the command key
                                    config_payload = {
                                        k: v for k, v in payload.items() if k != "command"
                                    }

                                if config_payload:
                                    if auth_store.load().scope == "settings":
                                        try:
                                            config_payload = _filter_public_workflow_config(
                                                config_payload
                                            )
                                        except HTTPException as exc:
                                            sent = await _send_websocket_text(
                                                websocket,
                                                json.dumps(
                                                    {
                                                        "type": "StateEvent",
                                                        "state": "ERROR",
                                                        "payload": {
                                                            "reason": "unauthorized_config",
                                                            "message": exc.detail,
                                                        },
                                                    }
                                                ),
                                            )
                                            if not sent:
                                                return
                                            continue
                                    event_publisher.publish(
                                        CommandEvent(
                                            command=Command.SET_CONFIG, payload=config_payload
                                        )
                                    )
                    except json.JSONDecodeError:
                        logger.error("Invalid JSON received on websocket")
            except WebSocketDisconnect:
                pass

        async def send_messages() -> None:
            try:
                while True:
                    msg = await send_queue.get()
                    if not await _send_websocket_text(websocket, msg):
                        return
            except WebSocketDisconnect:
                pass

        try:
            await _run_websocket_tasks(receive_messages(), send_messages())
        except WebSocketDisconnect:
            logger.info("WebSocket client disconnected")
        except Exception as e:
            logger.error(f"WebSocket error: {e}")
        finally:
            if event_subscriber:
                event_subscriber.unsubscribe(CurrentMediaChangedEvent, handle_media_changed)
                event_subscriber.unsubscribe(StateEvent, handle_state_changed)
                event_subscriber.unsubscribe(
                    OverlayConfigChangedEvent, handle_overlay_config_changed
                )
                event_subscriber.unsubscribe(
                    OverlayVisibilityChangedEvent, handle_overlay_visibility_changed
                )
                try:
                    from picframe.core.events.dto import SystemErrorEvent

                    event_subscriber.unsubscribe(SystemErrorEvent, handle_system_error)
                except ImportError:
                    pass

    @app.post(
        "/api/system/reboot",
        response_model=StatusResponse,
        tags=["System"],
        summary="Reboot the host",
        description="Queue a host reboot command on the Picframe event bus.",
    )
    async def api_reboot() -> dict[str, str]:
        """Trigger a full host-level OS reboot."""
        if event_publisher:
            event_publisher.publish(CommandEvent(command=Command.REBOOT_HOST))
        return {"status": "rebooting"}

    @app.post(
        "/api/system/shutdown",
        response_model=StatusResponse,
        tags=["System"],
        summary="Shut down the host",
        description="Queue a host shutdown command on the Picframe event bus.",
    )
    async def api_shutdown() -> dict[str, str]:
        """Trigger a full host-level OS shutdown."""
        if event_publisher:
            event_publisher.publish(CommandEvent(command=Command.SHUTDOWN_HOST))
        return {"status": "shutting down"}

    @app.post(
        "/api/display",
        response_model=StatusResponse,
        tags=["System"],
        summary="Turn the HDMI display on or off",
        description=(
            "Queue DISPLAY_ON or DISPLAY_OFF on the event bus: the same commands the Remote "
            "screen sends over the WebSocket, so it has the same (public) access level. "
            "Used by Home Assistant to blank the screen during a power outage."
        ),
        responses={503: {"model": APIErrorResponse, "description": "Event bus unavailable."}},
    )
    async def api_display(request: DisplayPowerRequest) -> dict[str, str]:
        """Turn the physical display on or off through the DisplayPowerManager."""
        if event_publisher is None:
            raise HTTPException(status_code=503, detail="Event bus unavailable")
        command = Command.DISPLAY_ON if request.on else Command.DISPLAY_OFF
        event_publisher.publish(CommandEvent(command=command))
        return {"status": "display_on" if request.on else "display_off"}

    @app.get(
        "/api/system/service-status",
        response_model=SystemServiceStatusResponse,
        tags=["System"],
        summary="Inspect Picframe service status",
        description="Return whether the managed picframe.service is active and restartable.",
    )
    async def api_service_status() -> dict[str, Any]:
        """Return active/inactive/unavailable for the managed Picframe service."""
        if system_manager is None:
            return {
                "status": "unavailable",
                "active": False,
                "restart_available": False,
                "message": "Picframe service manager is not available.",
            }
        status = system_manager.picframe_service_status()
        status = status if status in {"active", "inactive", "unavailable"} else "unavailable"
        return {
            "status": status,
            "active": status == "active",
            "restart_available": status == "active",
            "message": (
                None if status == "active" else "Restart requires an active picframe.service."
            ),
        }

    @app.post(
        "/api/system/restart-service",
        response_model=StatusMessageResponse,
        response_model_exclude_none=True,
        tags=["System"],
        summary="Restart Picframe service",
        description=(
            "Restart picframe.service when Picframe is running as an active systemd service."
        ),
    )
    async def api_restart_service() -> dict[str, str]:
        """Restart the managed Picframe service when available."""
        if system_manager is None or system_manager.picframe_service_status() != "active":
            return {
                "status": "manual_required",
                "message": "Picframe is not running as an active picframe.service.",
            }
        if system_manager.restart_picframe_service():
            return {"status": "restarting"}
        return {
            "status": "manual_required",
            "message": "Could not restart picframe.service automatically.",
        }

    @app.post(
        "/api/maintenance/purge-db",
        response_model=StatusResponse,
        tags=["System"],
        summary="Purge missing media rows",
        description="Queue a maintenance command that purges database entries for missing files.",
    )
    async def api_purge_db() -> dict[str, str]:
        """Trigger a database purge of missing files."""
        if event_publisher:
            event_publisher.publish(CommandEvent(command=Command.PURGE_FILES))
        return {"status": "purging database"}

    @app.post(
        "/api/maintenance/clear-cache",
        response_model=StatusMessageResponse,
        response_model_exclude_none=True,
        tags=["System"],
        summary="Clear generated media cache",
        description=(
            "Delete generated image and video-frame cache artifacts. Original media files "
            "and media database rows are not removed."
        ),
    )
    async def api_clear_cache() -> dict[str, str]:
        """Clear generated image and video-frame cache artifacts."""
        if not image_processing_service:
            return {
                "status": "error",
                "message": "Image cache service not available",
            }
        image_processing_service.clear_cache()
        return {"status": "cache cleared"}

    @app.get(
        "/api/optimizer/status",
        response_model=OptimizerStatusResponse,
        tags=["Optimizer"],
        summary="Photo optimizer status",
        description=(
            "Return the current/last in-place photo optimization run and the effective "
            "optimizer configuration."
        ),
    )
    async def api_optimizer_status() -> dict[str, Any]:
        if photo_optimizer_service is None:
            return OptimizerStatusResponse().model_dump()
        return photo_optimizer_service.get_status()

    @app.put(
        "/api/optimizer/config",
        response_model=OptimizerConfig,
        tags=["Optimizer"],
        summary="Update photo optimizer settings",
        description="Persist max resolution, JPEG quality and the automatic-optimization toggle.",
        responses={**BAD_REQUEST_RESPONSE},
    )
    async def api_optimizer_set_config(payload: OptimizerConfigRequest) -> dict[str, Any]:
        if photo_optimizer_service is None:
            raise HTTPException(status_code=503, detail="Photo optimizer service unavailable")
        return photo_optimizer_service.set_config(
            enabled=payload.enabled,
            max_width=payload.max_width,
            max_height=payload.max_height,
            quality=payload.quality,
            preserve_aspect=payload.preserve_aspect,
        )

    @app.post(
        "/api/optimizer/run",
        response_model=StatusMessageResponse,
        response_model_exclude_none=True,
        tags=["Optimizer"],
        summary="Run the photo optimizer",
        description=(
            "Start a background optimization run. `scan` reports without changing files, "
            "`apply` rewrites originals in place, `verify` re-reads every file to confirm "
            "integrity. Returns `busy` when a run is already in progress."
        ),
    )
    async def api_optimizer_run(payload: OptimizerRunRequest) -> dict[str, str]:
        if photo_optimizer_service is None:
            return {"status": "error", "message": "Photo optimizer service unavailable"}
        started = photo_optimizer_service.start_run(payload.mode)
        if not started:
            return {"status": "busy", "message": "An optimization run is already in progress."}
        return {"status": "started", "message": f"Optimization run started (mode={payload.mode})."}

    # -- Catalogo de Memorias ---------------------------------------------

    def _require_catalog() -> Any:
        if catalog_service is None:
            raise HTTPException(status_code=503, detail="Catalog service unavailable")
        return catalog_service

    @app.get("/api/catalog/stats", tags=["Catalog"], summary="Catalog dashboard counters")
    async def api_catalog_stats() -> dict[str, Any]:
        return _require_catalog().stats()

    @app.get("/api/catalog/settings", tags=["Catalog"], summary="Catalog settings")
    async def api_catalog_get_settings() -> dict[str, Any]:
        return _require_catalog().get_settings()

    @app.put("/api/catalog/settings", tags=["Catalog"], summary="Update catalog settings")
    async def api_catalog_set_settings(payload: CatalogSettingsRequest) -> dict[str, Any]:
        return _require_catalog().set_settings(
            geocode_enabled=payload.geocode_enabled,
            show_unapproved_on_hdmi=payload.show_unapproved_on_hdmi,
        )

    @app.get("/api/catalog", tags=["Catalog"], summary="List catalog entries (paginated)")
    async def api_catalog_list(
        filters: list[str] | None = Query(default=None),
        search: str | None = Query(default=None),
        year: int | None = Query(default=None),
        sort: str = Query(default="date_desc"),
        page: int = Query(default=1, ge=1),
        per_page: int = Query(default=25, ge=1, le=100),
    ) -> dict[str, Any]:
        svc = _require_catalog()
        result = svc.list(
            filters=filters,
            search=search,
            year=year,
            sort=sort,
            limit=per_page,
            offset=(page - 1) * per_page,
        )
        result["page"] = page
        result["per_page"] = per_page
        return result

    @app.get("/api/catalog/item", tags=["Catalog"], summary="Single catalog entry")
    async def api_catalog_item(rel_path: str = Query(...)) -> dict[str, Any]:
        row = _require_catalog().get(rel_path)
        if row is None:
            raise HTTPException(status_code=404, detail="Catalog entry not found")
        return row

    @app.get("/api/catalog/history", tags=["Catalog"], summary="Per-media change history")
    async def api_catalog_history(rel_path: str = Query(...)) -> dict[str, Any]:
        return {"rel_path": rel_path, "events": _require_catalog().get_history(rel_path)}

    @app.put("/api/catalog/item", tags=["Catalog"], summary="Update one catalog entry")
    async def api_catalog_update(
        payload: CatalogUpdateRequest, rel_path: str = Query(...)
    ) -> dict[str, Any]:
        svc = _require_catalog()
        fields: dict[str, Any] = {}
        if payload.approved_description is not None:
            fields["approved_description"] = payload.approved_description
            fields["status"] = payload.status or "approved"
        if payload.status is not None:
            fields["status"] = payload.status
        if payload.visible is not None:
            fields["visible"] = 1 if payload.visible else 0
        if payload.date_override is not None:
            try:
                if svc.set_date(rel_path, payload.date_override) is None:
                    raise HTTPException(status_code=404, detail="Catalog entry not found")
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            _refresh_renderer_overlay()
            if not fields:
                return svc.get(rel_path)
        if not svc.update(rel_path, fields):
            raise HTTPException(status_code=404, detail="Catalog entry not found")
        if "approved_description" in fields or "status" in fields:
            _refresh_renderer_overlay()
        return svc.get(rel_path)

    @app.post("/api/catalog/rotate", tags=["Catalog"], summary="Rotate one catalog entry")
    async def api_catalog_rotate(
        payload: CatalogRotateRequest, rel_path: str = Query(...)
    ) -> dict[str, Any]:
        """Apply a non-destructive manual rotation (does not modify the original
        file). ``action``: right | left | flip | auto. Preserves approval,
        description, GPS, EXIF and visibility; records a history event.
        ``rel_path`` may also be an absolute path inside the library (used by
        the Remote, which only knows the player's path)."""
        svc = _require_catalog()
        result = svc.rotate(rel_path, payload.action)
        if result is None:
            raise HTTPException(status_code=404, detail="Catalog entry not found")
        return svc.get(result["rel_path"]) or result

    def _resolve_batch_targets(payload: Any) -> list[str]:
        svc = _require_catalog()
        if payload.select_all:
            return svc.select_all(payload.filters, payload.search, payload.year)
        return payload.rel_paths or []

    @app.post("/api/catalog/batch/preview", tags=["Catalog"], summary="Preview a batch action")
    async def api_catalog_batch_preview(payload: CatalogBatchPreviewRequest) -> dict[str, Any]:
        svc = _require_catalog()
        targets = _resolve_batch_targets(payload)
        return svc.batch_preview(targets, payload.overwrite_approved)

    @app.post("/api/catalog/batch", tags=["Catalog"], summary="Apply a batch action")
    async def api_catalog_batch(payload: CatalogBatchRequest) -> dict[str, Any]:
        svc = _require_catalog()
        targets = _resolve_batch_targets(payload)
        return svc.batch(
            targets,
            payload.action,
            description=payload.description,
            overwrite_approved=payload.overwrite_approved,
        )

    @app.post("/api/catalog/scan", tags=["Catalog"], summary="Rescan the library")
    async def api_catalog_scan() -> dict[str, str]:
        svc = _require_catalog()
        started = svc.start_scan_async()
        return {"status": "started" if started else "busy"}

    @app.get("/api/catalog/scan/status", tags=["Catalog"], summary="Scan status")
    async def api_catalog_scan_status() -> dict[str, Any]:
        return _require_catalog().status()

    @app.get("/api/catalog/thumbnail", tags=["Catalog"], summary="Cached catalog thumbnail")
    async def api_catalog_thumbnail(rel_path: str = Query(...)) -> Response:
        import hashlib
        import os

        from PIL import Image, ImageOps

        svc = _require_catalog()
        src = svc.thumbnail_abspath(rel_path)
        if not os.path.isfile(src):
            raise HTTPException(status_code=404, detail="Media not found")
        cache_dir = os.path.join(str(resource_paths.data_dir), "catalog-thumbs")
        os.makedirs(cache_dir, exist_ok=True)
        try:
            mtime = os.path.getmtime(src)
        except OSError:
            mtime = 0
        try:
            rotation = int((svc.get(rel_path) or {}).get("manual_rotation") or 0) % 360
        except (TypeError, ValueError):
            rotation = 0
        _ROT_T = {
            90: Image.Transpose.ROTATE_270,
            180: Image.Transpose.ROTATE_180,
            270: Image.Transpose.ROTATE_90,
        }
        # Rotation is part of the cache key so changing it invalidates the thumb.
        key = hashlib.sha1(f"{rel_path}:{mtime}:r{rotation}".encode()).hexdigest()
        dest = os.path.join(cache_dir, f"{key}.jpg")
        ext = os.path.splitext(src)[1].lower()
        is_video = ext in (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".3gp")
        # Cache key includes mtime, so a replaced video/photo invalidates the old
        # thumbnail automatically (old key file simply stops being requested).
        if not os.path.isfile(dest):
            if is_video:
                # Extract one representative frame with ffmpeg (seek ~1s, scale to
                # 320 wide preserving aspect). Never loads the whole video.
                try:
                    proc = subprocess.run(
                        ["ffmpeg", "-y", "-ss", "1", "-i", src, "-frames:v", "1",
                         "-vf", "scale=320:-1", "-q:v", "4", dest],
                        capture_output=True, text=True, timeout=30,
                    )
                    if proc.returncode != 0 or not os.path.isfile(dest):
                        # Fallback: try frame 0 (very short clips).
                        subprocess.run(
                            ["ffmpeg", "-y", "-i", src, "-frames:v", "1",
                             "-vf", "scale=320:-1", "-q:v", "4", dest],
                            capture_output=True, text=True, timeout=30,
                        )
                    if not os.path.isfile(dest):
                        raise HTTPException(status_code=415, detail="No video frame")
                    if rotation in _ROT_T:
                        with Image.open(dest) as vim:
                            vim.transpose(_ROT_T[rotation]).save(
                                dest, format="JPEG", quality=82
                            )
                except FileNotFoundError as exc:
                    raise HTTPException(status_code=503, detail="ffmpeg unavailable") from exc
                except subprocess.TimeoutExpired as exc:
                    raise HTTPException(status_code=504, detail="thumbnail timeout") from exc
            else:
                try:
                    with Image.open(src) as im:
                        im = ImageOps.exif_transpose(im)
                        if rotation in _ROT_T:
                            im = im.transpose(_ROT_T[rotation])
                        im.thumbnail((320, 320), Image.Resampling.LANCZOS)
                        out = im if im.mode in ("RGB", "L") else im.convert("RGB")
                        out.save(dest, format="JPEG", quality=82)
                except Exception as exc:  # pragma: no cover - non-image or unreadable
                    raise HTTPException(status_code=415, detail=f"No thumbnail: {exc}") from exc
        return FileResponse(dest, media_type="image/jpeg", headers={
            "Cache-Control": "public, max-age=3600",
        })

    # -- Night standby scheduler ------------------------------------------

    def _require_night() -> Any:
        if night_scheduler_service is None:
            raise HTTPException(status_code=503, detail="Night scheduler unavailable")
        return night_scheduler_service

    @app.get("/api/night/settings", tags=["Night"], summary="Night scheduler status/settings")
    async def api_night_settings() -> dict[str, Any]:
        return _require_night().get_settings()

    @app.put("/api/night/settings", tags=["Night"], summary="Update night scheduler")
    async def api_night_set_settings(payload: NightSchedulerSettingsRequest) -> dict[str, Any]:
        return _require_night().set_settings(
            enabled=payload.enabled, off_time=payload.off_time, on_time=payload.on_time
        )

    @app.post("/api/night/keep-on-tonight", tags=["Night"], summary="One-night keep-on exception")
    async def api_night_keep_on(payload: NightKeepOnRequest) -> dict[str, Any]:
        return _require_night().keep_on_tonight(payload.enable)

    # -- Dropbox sync (host bridge via ./control; no shell/socket exposed) --

    _SYNC_METRICS = "/control/sync-metrics.json"
    _SYNC_REQUEST = "/control/sync-request"
    _SYNC_DIVERGENCES = "/control/sync-divergences.json"

    def _read_json_file(path: str, default: Any) -> Any:
        import json as _json
        import os as _os

        try:
            if _os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    return _json.load(fh)
        except Exception:  # pragma: no cover - corrupt/partial file
            pass
        return default

    @app.get("/api/sync/status", tags=["Sync"], summary="Dropbox sync status + metrics")
    async def api_sync_status() -> dict[str, Any]:
        import os as _os

        data = _read_json_file(_SYNC_METRICS, {"running": False, "result": "unknown"})
        data["trigger_pending"] = _os.path.exists(_SYNC_REQUEST)
        return data

    @app.post("/api/sync/now", tags=["Sync"], summary="Trigger a Dropbox sync now")
    async def api_sync_now() -> dict[str, str]:
        import os as _os

        metrics = _read_json_file(_SYNC_METRICS, {})
        if metrics.get("running"):
            return {"status": "busy"}
        if not _os.path.isdir("/control"):
            raise HTTPException(status_code=503, detail="Sync control bridge not mounted")
        try:
            # The host systemd path-unit watches this file and runs sync.sh.
            with open(_SYNC_REQUEST, "w", encoding="utf-8") as fh:
                fh.write("manual")
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not trigger sync: {exc}") from exc
        return {"status": "started"}

    @app.get("/api/sync/divergences", tags=["Sync"], summary="Dropbox divergences")
    async def api_sync_divergences() -> dict[str, Any]:
        data = _read_json_file(_SYNC_DIVERGENCES, {"items": [], "generated_at": None})
        data["last_result"] = _read_json_file("/control/resolve-result.json", None)
        return data

    @app.post("/api/sync/divergence/resolve", tags=["Sync"], summary="Update local copy")
    async def api_sync_resolve(payload: dict[str, Any] = Body(...)) -> dict[str, str]:
        import os as _os

        path = str(payload.get("path") or "").strip()
        if not path:
            raise HTTPException(status_code=400, detail="path required")
        if not _os.path.isdir("/control"):
            raise HTTPException(status_code=503, detail="Control bridge not mounted")
        try:
            with open("/control/resolve-current.json", "w", encoding="utf-8") as fh:
                json.dump({"path": path}, fh)
            with open("/control/resolve-request", "w", encoding="utf-8") as fh:
                fh.write("resolve")
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not trigger resolve: {exc}") from exc
        return {"status": "started", "path": path}

    # -- Dropbox sync SCHEDULE (web-managed crontab via control bridge) -----

    _CRON_PRESETS = {
        "5m": "*/5 * * * *", "10m": "*/10 * * * *", "15m": "*/15 * * * *",
        "30m": "*/30 * * * *", "1h": "0 * * * *", "2h": "0 */2 * * *",
        "6h": "0 */6 * * *", "12h": "0 */12 * * *", "24h": "0 0 * * *",
    }
    _CRON_FIELD = re.compile(r"^(\*|\d+|\*/\d+|\d+(,\d+)*|\d+-\d+)$")

    def _validate_frequency(freq: str) -> str | None:
        if freq in _CRON_PRESETS:
            return _CRON_PRESETS[freq]
        if freq in _CRON_PRESETS.values():
            return freq
        parts = freq.strip().split()
        if len(parts) == 5 and all(_CRON_FIELD.match(p) for p in parts):
            return freq.strip()
        return None

    @app.get("/api/scheduler/dropbox", tags=["Scheduler"], summary="Dropbox sync schedule")
    async def api_scheduler_dropbox_get() -> dict[str, Any]:
        state = _read_json_file("/control/cron-state.json", {})
        metrics = _read_json_file(_SYNC_METRICS, {})
        state["presets"] = _CRON_PRESETS
        state["last_sync"] = metrics
        return state

    @app.put("/api/scheduler/dropbox", tags=["Scheduler"], summary="Set Dropbox sync schedule")
    async def api_scheduler_dropbox_set(payload: SchedulerDropboxRequest) -> dict[str, Any]:
        import os as _os

        if not _os.path.isdir("/control"):
            raise HTTPException(status_code=503, detail="Control bridge not mounted")
        current = _read_json_file("/control/cron-config.json", {"enabled": True, "cron": "*/10 * * * *"})
        enabled = current.get("enabled", True) if payload.enabled is None else bool(payload.enabled)
        cron = current.get("cron", "*/10 * * * *")
        if payload.frequency is not None:
            validated = _validate_frequency(payload.frequency)
            if validated is None:
                raise HTTPException(status_code=400, detail="Invalid sync frequency")
            cron = validated
        try:
            with open("/control/cron-config.json", "w", encoding="utf-8") as fh:
                json.dump({"enabled": enabled, "cron": cron}, fh)
            with open("/control/cron-request", "w", encoding="utf-8") as fh:
                fh.write("apply")
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not update schedule: {exc}") from exc
        return {"status": "applied", "enabled": enabled, "cron": cron}

    # -- System monitor + diagnostics (Missao 05 item 8) -------------------

    @app.get("/api/system/monitor", tags=["System"], summary="Real host+container metrics")
    async def api_system_monitor() -> dict[str, Any]:
        from picframe.core.services import system_monitor

        data = system_monitor.collect()
        # Enrich with Frame Picture state (no Docker socket needed).
        night = None
        if night_scheduler_service is not None:
            try:
                night = night_scheduler_service.get_settings()
            except Exception:
                night = None
        data["night"] = night
        data["hdmi_on"] = night.get("hdmi_on") if night else None
        data["sync"] = _read_json_file(_SYNC_METRICS, {})
        data["schedule"] = _read_json_file("/control/cron-state.json", {})
        return data

    @app.get("/api/system/diagnostics", tags=["System"], summary="Diagnostics / versions")
    async def api_system_diagnostics() -> dict[str, Any]:
        import shutil
        import subprocess as _sp

        def _ver(cmd: list[str]) -> str | None:
            try:
                r = _sp.run(cmd, capture_output=True, text=True, timeout=5)
                return (r.stdout or r.stderr).splitlines()[0] if (r.stdout or r.stderr) else None
            except Exception:
                return None

        osrel = _read_json_file  # reuse not applicable; read /etc/os-release manually
        os_name = None
        try:
            with open("/etc/os-release", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("PRETTY_NAME="):
                        os_name = line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
        picframe_ver = None
        try:
            import picframe

            picframe_ver = getattr(picframe, "__version__", None)
        except Exception:
            pass
        catalog_ok = catalog_service is not None
        try:
            if catalog_service is not None:
                catalog_service.stats()
        except Exception:
            catalog_ok = False
        return {
            "picframe_version": picframe_ver,
            "os": os_name,
            "python": _ver(["python3", "--version"]),
            "ffprobe": _ver(["ffprobe", "-version"]) if shutil.which("ffprobe") else "Indisponível",
            "ffmpeg": _ver(["ffmpeg", "-version"]) if shutil.which("ffmpeg") else "Indisponível",
            "gstreamer": _ver(["gst-launch-1.0", "--version"]),
            "wlr_randr": "ok" if shutil.which("wlr-randr") else "Indisponível",
            "exiftool": _ver(["exiftool", "-ver"]) if shutil.which("exiftool") else "Indisponível",
            "catalog_db": "ok" if catalog_ok else "Indisponível",
            "night_scheduler": "ok" if night_scheduler_service is not None else "Indisponível",
        }

    # -- HDMI overlay appearance (per element) — Missao 06 item 1 ----------

    def _refresh_renderer_overlay() -> None:
        """Rebuild the renderer config and publish it so the HDMI updates live."""
        if event_publisher is None or resource_paths is None or config_repository is None:
            return
        try:
            from picframe.core.events.dto import RendererConfigUpdatedEvent
            from picframe.core.services.renderer_config import build_renderer_config

            cfg = build_renderer_config(config_repository, resource_paths)
            event_publisher.publish(RendererConfigUpdatedEvent(config=cfg))
        except Exception as exc:  # pragma: no cover
            logger.warning("Could not refresh the HDMI overlay: %s", exc)

    def _overlay_appearance_state() -> dict[str, Any]:
        if config_repository is None:
            return {}
        from picframe.core.services.hud_config import load_hud

        fmt = str(config_repository.get_app_config("viewer.text_overlay_format", "description date"))
        return {
            "hud": load_hud(config_repository),
            "clock_enabled": config_repository.get_app_config_bool("viewer.show_clock", True),
            "clock_color": config_repository.get_app_config("viewer.clock_color", "#f8fafc"),
            "clock_size": int(config_repository.get_app_config("viewer.clock_text_sz", 120)),
            "clock_opacity": float(config_repository.get_app_config("viewer.clock_opacity", 1.0)),
            "description_enabled": "description" in fmt,
            "date_enabled": "date" in fmt,
            "text_color": config_repository.get_app_config("viewer.text_color", "#f8fafc"),
            "text_size": int(config_repository.get_app_config("viewer.show_text_sz", 40)),
            "text_opacity": float(config_repository.get_app_config("viewer.text_opacity", 1.0)),
            "text_bg_color": config_repository.get_app_config("viewer.text_bg_color", "#000000"),
            "text_bg_opacity": float(config_repository.get_app_config("viewer.text_bg_opacity", 0.35)),
            "video_scaling": str(config_repository.get_app_config("viewer.video_scaling", "margin")),
            "video_margin_pct": float(
                config_repository.get_app_config("viewer.video_margin_pct", 6.0)
            ),
        }

    @app.get("/api/overlay/appearance", tags=["Overlay"], summary="HDMI overlay appearance")
    async def api_overlay_appearance_get() -> dict[str, Any]:
        return _overlay_appearance_state()

    @app.put("/api/overlay/appearance", tags=["Overlay"], summary="Set HDMI overlay appearance")
    async def api_overlay_appearance_set(payload: OverlayAppearanceRequest) -> dict[str, Any]:
        if config_repository is None:
            raise HTTPException(status_code=503, detail="Config repository unavailable")
        p = payload
        if p.clock_enabled is not None:
            config_repository.set_app_config("viewer.show_clock", bool(p.clock_enabled))
        if p.clock_color is not None:
            config_repository.set_app_config("viewer.clock_color", p.clock_color)
        if p.clock_size is not None:
            config_repository.set_app_config("viewer.clock_text_sz", int(p.clock_size))
        if p.clock_opacity is not None:
            config_repository.set_app_config("viewer.clock_opacity", float(p.clock_opacity))
        if p.text_color is not None:
            config_repository.set_app_config("viewer.text_color", p.text_color)
        if p.text_size is not None:
            config_repository.set_app_config("viewer.show_text_sz", int(p.text_size))
        if p.text_opacity is not None:
            config_repository.set_app_config("viewer.text_opacity", float(p.text_opacity))
        if p.text_bg_color is not None:
            config_repository.set_app_config("viewer.text_bg_color", p.text_bg_color)
        if p.text_bg_opacity is not None:
            config_repository.set_app_config("viewer.text_bg_opacity", float(p.text_bg_opacity))
        if p.video_scaling is not None:
            val = str(p.video_scaling).strip().lower()
            if val in ("fit", "fill", "margin"):
                config_repository.set_app_config("viewer.video_scaling", val)
        if p.video_margin_pct is not None:
            margin = max(0.0, min(45.0, float(p.video_margin_pct)))
            config_repository.set_app_config("viewer.video_margin_pct", margin)
        # Description/date show-hide is expressed via text_overlay_format membership.
        if p.description_enabled is not None or p.date_enabled is not None:
            cur = str(config_repository.get_app_config("viewer.text_overlay_format", "description date"))
            desc_on = ("description" in cur) if p.description_enabled is None else p.description_enabled
            date_on = ("date" in cur) if p.date_enabled is None else p.date_enabled
            parts = (["description"] if desc_on else []) + (["date"] if date_on else [])
            config_repository.set_app_config("viewer.text_overlay_format", " ".join(parts))
            config_repository.set_app_config("viewer.show_text_enabled", bool(parts))
        if p.hud is not None:
            from picframe.core.services.hud_config import save_hud

            hud = save_hud(config_repository, p.hud)
            weather = hud.get("weather") or {}
            if hud["elements"]["weather"]["enabled"]:
                from picframe.core.services.weather_service import WeatherService

                WeatherService.instance().set_location(weather.get("lat"), weather.get("lon"))
        # Apply live: rebuild the renderer config and publish it to the renderer.
        _refresh_renderer_overlay()
        return _overlay_appearance_state()

    @app.get("/api/weather/search", tags=["Overlay"], summary="Search a place for the weather")
    async def api_weather_search(q: str = Query(..., min_length=2, max_length=80)) -> dict[str, Any]:
        from picframe.core.services.weather_service import WeatherService

        try:
            results = await asyncio.to_thread(WeatherService.search_places, q)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Busca indisponível: {exc}") from exc
        return {"results": results}

    @app.get("/api/weather/icon/{kind}.png", tags=["Overlay"], summary="Colour weather icon")
    async def api_weather_icon(kind: str, size: int = Query(64, ge=16, le=256)) -> Response:
        from picframe.core.renderers.components.weather_icons import KINDS, icon_png

        if kind not in KINDS:
            raise HTTPException(status_code=404, detail="Unknown icon")
        png = await asyncio.to_thread(icon_png, kind, size)
        return Response(png, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/api/weather/current", tags=["Overlay"], summary="Weather reading used by the HDMI")
    async def api_weather_current(refresh: bool = False) -> dict[str, Any]:
        from picframe.core.services.hud_config import load_hud
        from picframe.core.services.weather_service import WeatherService

        if config_repository is None:
            raise HTTPException(status_code=503, detail="Config repository unavailable")
        weather = load_hud(config_repository).get("weather") or {}
        svc = WeatherService.instance()
        svc.set_location(weather.get("lat"), weather.get("lon"))
        data = svc.current()
        if (data is None or refresh) and weather.get("lat") is not None:
            data = await asyncio.to_thread(svc.refresh_now)
        status = svc.status()
        return {"place": weather.get("place", ""), "data": data, "error": status.get("error")}

    @app.get(
        "/api/system/locales",
        response_model=LocaleOptionsResponse,
        tags=["System"],
        summary="List installed locales",
        description="Return locales installed on the host for Settings locale selection.",
    )
    async def api_system_locales() -> dict[str, list[str]]:
        """Return installed host locales discovered with `locale -a`."""
        try:
            result = subprocess.run(
                ["locale", "-a"],
                check=True,
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            locales = sorted(
                {line.strip() for line in result.stdout.splitlines() if line.strip()},
                key=str.casefold,
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            logger.warning("Unable to list installed locales: %s", exc)
            locales = ["C", "C.utf8", "POSIX"]
        return {"locales": locales}

    @app.get(
        "/api/filesystem/browse",
        response_model=FilesystemBrowseResponse,
        tags=["Filesystem"],
        summary="Browse filesystem paths",
        description=(
            "List safe filesystem entries under the Picframe user's home directory for "
            "settings path pickers."
        ),
        responses={
            **BAD_REQUEST_RESPONSE,
            **FORBIDDEN_RESPONSE,
            **NOT_FOUND_RESPONSE,
            **VALIDATION_RESPONSE,
        },
    )
    async def api_filesystem_browse(
        path: str = Query("~", description="Path to browse. Supports `~` and `${PICFRAME_DATA}`."),
        kind: str = Query("any", description="Entry filter: `any`, `file`, or `directory`."),
        extensions: str = Query(
            "",
            description="Comma-separated extension filter for file entries.",
        ),
    ) -> dict[str, Any]:
        """Browse host filesystem paths safely under the Picframe user's home."""
        if kind not in FILESYSTEM_KIND_VALUES:
            raise HTTPException(status_code=422, detail="Unsupported filesystem browse kind")

        directory = _resolve_home_path(path, resource_paths)
        if not directory.exists():
            raise HTTPException(status_code=404, detail="Path does not exist")
        if not directory.is_dir():
            raise HTTPException(status_code=400, detail="Path must be a directory")

        extension_set = _normalize_extensions(extensions)
        entries: list[FilesystemEntryDTO] = []
        try:
            for child in directory.iterdir():
                try:
                    resolved_child = child.resolve(strict=False)
                    resolved_child.relative_to(_path_picker_root())
                except (OSError, ValueError):
                    continue

                is_dir = child.is_dir()
                is_file = child.is_file()
                if kind == "directory" and not is_dir:
                    continue
                if kind == "file" and not is_dir:
                    if not is_file:
                        continue
                    if extension_set and child.suffix.lower() not in extension_set:
                        continue
                entries.append(_filesystem_entry(child, resource_paths))
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"Unable to read path: {exc}") from exc

        entries.sort(key=lambda item: (not item.is_dir, item.name.lower()))
        root = _path_picker_root()
        parent = None if directory == root else _display_path(directory.parent, resource_paths)
        return FilesystemBrowseResponse(
            root=_display_path(root, resource_paths),
            path=_display_path(directory, resource_paths),
            parent=parent,
            entries=entries,
            shortcuts=_filesystem_shortcuts(resource_paths),
        ).model_dump()

    @app.post(
        "/api/filesystem/validate",
        response_model=FilesystemValidateResponse,
        tags=["Filesystem"],
        summary="Validate a filesystem path",
        description=(
            "Validate a settings path under the Picframe user's home directory and report "
            "existence, file type, warnings, and validation errors."
        ),
        responses={**FORBIDDEN_RESPONSE, **VALIDATION_RESPONSE},
    )
    async def api_filesystem_validate(
        payload: FilesystemValidateRequest,
    ) -> dict[str, Any]:
        """Validate a Settings path under the Picframe user's home directory."""
        return _validate_path_request(payload, resource_paths).model_dump()

    @app.get(
        "/api/config",
        response_model=EmptyConfigResponse | AppConfig,
        tags=["Configuration"],
        summary="Get current configuration",
        description=(
            "Return Picframe's nested runtime configuration. A bare `{}` response means "
            "the application was created without a configuration repository."
        ),
    )
    async def api_get_config() -> dict[str, Any]:
        """Get the full application configuration."""
        if not config_repository:
            return {}

        # Use ConfigService to handle the unflattening logic
        # We create a temporary instance here since the API layer doesn't have
        # direct access to the long-running ConfigService instance.
        # In a more complex setup, this would be injected.
        class DummyPublisher(IEventPublisher):
            def publish(self, event: Any) -> None:
                pass

        class DummySubscriber(IEventSubscriber):
            def subscribe(self, event_type: type, callback: Any) -> None:
                pass

            def unsubscribe(self, event_type: type, callback: Any) -> None:
                pass

        from picframe.core.services.config_service import ConfigService

        temp_service = ConfigService(config_repository, DummySubscriber(), DummyPublisher())
        nested_config = temp_service.get_nested_config()

        # Pass through Pydantic model to populate default values
        from picframe.api.models import AppConfig

        app_config = AppConfig(**nested_config)
        return app_config.model_dump()

    @app.get(
        "/api/workflow-config",
        tags=["Configuration"],
        summary="Get public Remote workflow configuration",
        description=(
            "Return only the playback and appearance workflow settings needed by Remote and "
            "Appearance. "
            "This endpoint stays public in Settings-only auth mode and is protected in "
            "complete-site auth mode."
        ),
    )
    async def api_get_workflow_config() -> dict[str, Any]:
        """Get public workflow config used by Remote and Appearance."""
        if not config_repository:
            return _workflow_config_from_app_config(AppConfig())

        class DummyPublisher(IEventPublisher):
            def publish(self, event: Any) -> None:
                pass

        class DummySubscriber(IEventSubscriber):
            def subscribe(self, event_type: type, callback: Any) -> None:
                pass

            def unsubscribe(self, event_type: type, callback: Any) -> None:
                pass

        from picframe.core.services.config_service import ConfigService

        temp_service = ConfigService(config_repository, DummySubscriber(), DummyPublisher())
        nested_config = temp_service.get_nested_config()
        app_config = AppConfig(**nested_config)
        return _workflow_config_from_app_config(app_config)

    @app.put(
        "/api/workflow-config",
        response_model=StatusMessageResponse,
        response_model_exclude_none=True,
        tags=["Configuration"],
        summary="Update public Remote workflow configuration",
        description=(
            "Persist only the allowlisted workflow settings used by Remote and Appearance. "
            "Full configuration writes remain protected in Settings-only auth mode."
        ),
        responses={**BAD_REQUEST_RESPONSE, **FORBIDDEN_RESPONSE},
    )
    async def api_put_workflow_config(
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, str]:
        """Update public Remote/Appearance workflow config."""
        if not config_repository:
            return {"status": "error", "message": "Config repository not available"}
        config_dict = _filter_public_workflow_config(payload)

        class DummyPublisher(IEventPublisher):
            def publish(self, event: Any) -> None:
                pass

        class DummySubscriber(IEventSubscriber):
            def subscribe(self, event_type: type, callback: Any) -> None:
                pass

            def unsubscribe(self, event_type: type, callback: Any) -> None:
                pass

        from picframe.core.services.config_service import ConfigService

        temp_service = ConfigService(config_repository, DummySubscriber(), DummyPublisher())
        temp_service.update_nested_config(config_dict)

        if event_publisher:
            event_publisher.publish(CommandEvent(command=Command.SET_CONFIG, payload=config_dict))
        return {"status": "success"}

    @app.get(
        "/api/media/filter-options",
        response_model=MediaFilterOptionsResponse,
        tags=["Media"],
        summary="Get media filter options",
        description=(
            "Return distinct subdirectories, locations, tags, and sort columns for the "
            "Remote media selection controls."
        ),
    )
    async def api_media_filter_options() -> dict[str, Any]:
        """Return distinct values for Remote media selection controls."""
        if not media_repository:
            return {
                "subdirectories": [],
                "locations": [],
                "tags": [],
                "sort_columns": [],
            }
        pic_dir = None
        if config_repository:
            pic_dir = str(config_repository.get_app_config("model.pic_dir", "~/Pictures"))
        return media_repository.get_filter_options(pic_dir)

    @app.get(
        "/api/media/location-options",
        response_model=MediaLocationOptionsResponse,
        tags=["Media"],
        summary="Search media locations",
        description=(
            "Return a capped list of distinct location values and counts for the "
            "Remote location picker."
        ),
    )
    async def api_media_location_options(
        q: str = Query("", description="Case-insensitive location search text."),
        limit: int = Query(
            25,
            ge=1,
            le=100,
            description="Maximum number of locations to return.",
        ),
    ) -> dict[str, Any]:
        """Return searchable media location options without loading every location."""
        if not media_repository:
            return {"locations": []}
        raw_locations = media_repository.search_location_options(
            q,
            limit,
            location_language=_location_language_from_config(config_repository),
        )
        locations = [
            MediaLocationOptionDTO(**loc) if isinstance(loc, dict) else loc for loc in raw_locations
        ]
        return MediaLocationOptionsResponse(locations=locations).model_dump()

    @app.post(
        "/api/media/selection-count",
        response_model=MediaSelectionCountResponse,
        tags=["Media"],
        summary="Count selected media",
        description=(
            "Return selected and folder-scope media counts for the supplied Remote "
            "media selection filters."
        ),
        responses={**VALIDATION_RESPONSE},
    )
    async def api_media_selection_count(
        payload: MediaSelectionCountRequest | None = Body(
            default=None,
            description="Optional media selection filters. Empty body uses default filters.",
        ),
    ) -> dict[str, Any]:
        """Return selected and folder-scope media counts for Remote filters."""
        payload = payload or MediaSelectionCountRequest()
        if not media_repository:
            scope_label = payload.subdirectory.strip().strip("/")
            return MediaSelectionCountResponse(
                scope="subdirectory" if scope_label else "pic_dir",
                scope_label=scope_label,
            ).model_dump()

        pic_dir = "~/Pictures"
        if config_repository:
            pic_dir = str(config_repository.get_app_config("model.pic_dir", pic_dir))
        criteria = PlaylistCriteria(
            pic_dir=pic_dir,
            subdirectory=payload.subdirectory,
            date_from=payload.date_from,
            date_to=payload.date_to,
            location_filter=payload.location_filter,
            tags_filter=payload.tags_filter,
            location_language=_location_language_from_config(config_repository),
            shuffle=False,
            recent_n=0,
        )
        counts = media_repository.count_media(criteria)
        return MediaSelectionCountResponse(**counts).model_dump()

    @app.get(
        "/api/hardware-inputs",
        response_model=HardwareInputsConfig,
        tags=["Hardware Inputs"],
        summary="Get hardware input configuration",
        description="Return validated GPIO button and PIR sensor input configuration.",
    )
    async def api_get_hardware_inputs() -> dict[str, Any]:
        """Get validated hardware input configuration."""
        if not config_repository:
            return HardwareInputsConfig().model_dump()

        class DummyPublisher(IEventPublisher):
            def publish(self, event: Any) -> None:
                pass

        class DummySubscriber(IEventSubscriber):
            def subscribe(self, event_type: type, callback: Any) -> None:
                pass

            def unsubscribe(self, event_type: type, callback: Any) -> None:
                pass

        from picframe.core.services.config_service import ConfigService

        temp_service = ConfigService(config_repository, DummySubscriber(), DummyPublisher())
        nested_config = temp_service.get_nested_config()
        return HardwareInputsConfig(**nested_config.get("hardware_inputs", {})).model_dump()

    @app.put(
        "/api/hardware-inputs",
        response_model=HardwareInputsUpdateResponse,
        response_model_exclude_none=True,
        tags=["Hardware Inputs"],
        summary="Update hardware input configuration",
        description=(
            "Validate, persist, and broadcast GPIO button and PIR sensor input configuration."
        ),
        responses={**VALIDATION_RESPONSE},
    )
    async def api_put_hardware_inputs(payload: HardwareInputsConfig) -> dict[str, Any]:
        """Update validated hardware input configuration."""
        if not config_repository:
            return {"status": "error", "message": "Config repository not available"}

        class DummyPublisher(IEventPublisher):
            def publish(self, event: Any) -> None:
                pass

        class DummySubscriber(IEventSubscriber):
            def subscribe(self, event_type: type, callback: Any) -> None:
                pass

            def unsubscribe(self, event_type: type, callback: Any) -> None:
                pass

        from picframe.core.services.config_service import ConfigService

        temp_service = ConfigService(config_repository, DummySubscriber(), DummyPublisher())

        config_dict = payload.model_dump()
        temp_service.update_nested_config({"hardware_inputs": config_dict})

        if event_publisher:
            event_publisher.publish(
                CommandEvent(command=Command.SET_CONFIG, payload={"hardware_inputs": config_dict})
            )

        return {
            "status": "success",
            "hardware_inputs": config_dict,
        }

    def _overlay_descriptor_map() -> dict[str, PluginDescriptor]:
        """Return discovered plugin descriptors keyed by id (empty if no controller)."""
        if overlay_controller is None:
            return {}
        return {descriptor.id: descriptor for descriptor in overlay_controller.list_plugins()}

    def _merged_plugin_config(descriptor: PluginDescriptor) -> dict[str, Any]:
        """Effective config = manifest defaults <- persisted db overrides."""
        if not config_repository:
            return plugin_config_defaults(descriptor.config_schema)

        class DummyPublisher(IEventPublisher):
            def publish(self, event: Any) -> None:
                pass

        class DummySubscriber(IEventSubscriber):
            def subscribe(self, event_type: type, callback: Any) -> None:
                pass

            def unsubscribe(self, event_type: type, callback: Any) -> None:
                pass

        from picframe.core.services.config_service import ConfigService

        temp_service = ConfigService(config_repository, DummySubscriber(), DummyPublisher())
        nested = temp_service.get_nested_config()
        plugin_config_section = nested.get("overlay", {}).get("plugin_config", {})
        db_values = plugin_config_section.get(descriptor.id, {})
        if not isinstance(db_values, dict):
            db_values = {}
        merged = plugin_config_defaults(descriptor.config_schema)
        merged.update(db_values)
        return merged

    def _effective_plugin_layout(descriptor: PluginDescriptor) -> dict[str, Any]:
        """Effective per-plugin layout = manifest defaults <- persisted db overrides (#752)."""
        if not config_repository:
            return effective_plugin_layout(descriptor, None)

        temp_service = _scoped_config_service(config_repository)
        nested = temp_service.get_nested_config()
        plugin_layout_section = nested.get("overlay", {}).get("plugin_layout", {})
        db_layout = plugin_layout_section.get(descriptor.id, {})
        if not isinstance(db_layout, dict):
            db_layout = {}
        return effective_plugin_layout(descriptor, db_layout)

    @app.get(
        "/api/overlay/plugins",
        response_model=list[OverlayPluginResponse],
        response_model_exclude_none=True,
        tags=["Overlay"],
        summary="List discovered overlay plugins",
        description=(
            "Return discovered overlay plugin descriptors (from the overlay controller, "
            "which scans the configured plugin directory) with their config schema and "
            "effective layout. Effective config *values* are intentionally omitted here "
            "(they may carry secrets such as the weather api_key); fetch them from the "
            "Settings-protected `GET /api/overlay/plugins/{plugin_id}/config` when editing. "
            "Returns an empty list when no overlay controller is available."
        ),
    )
    async def api_get_overlay_plugins() -> list[dict[str, Any]]:
        """List discovered overlay plugins (metadata + schema + layout; no config values)."""
        descriptors = _overlay_descriptor_map()
        return [
            {
                "id": descriptor.id,
                "name": descriptor.name,
                "description": descriptor.description,
                "icon": descriptor.icon,
                "trigger": descriptor.trigger,
                "position": descriptor.position,
                "has_config": bool(descriptor.config_schema),
                "size": descriptor.size,
                "config_schema": descriptor.config_schema,
                "layout": _effective_plugin_layout(descriptor),
            }
            for descriptor in sorted(descriptors.values(), key=lambda d: d.id)
        ]

    @app.get(
        "/api/overlay/plugins/{plugin_id}/config",
        response_model=OverlayPluginConfigResponse,
        tags=["Overlay"],
        summary="Get a plugin's effective config",
        description=(
            "Return a single plugin's effective config (manifest defaults merged with "
            "persisted user values from `overlay.plugin_config.<id>.*`)."
        ),
        responses={**NOT_FOUND_RESPONSE},
    )
    async def api_get_overlay_plugin_config(plugin_id: str) -> dict[str, Any]:
        """Get a plugin's effective config."""
        descriptors = _overlay_descriptor_map()
        descriptor = descriptors.get(plugin_id)
        if descriptor is None:
            raise HTTPException(status_code=404, detail=f"Overlay plugin '{plugin_id}' not found")
        return {"plugin_id": plugin_id, "config": _merged_plugin_config(descriptor)}

    @app.put(
        "/api/overlay/plugins/{plugin_id}/config",
        response_model=OverlayPluginConfigUpdateResponse,
        response_model_exclude_none=True,
        tags=["Overlay"],
        summary="Update a plugin's config",
        description=(
            "Validate a plugin's config against its manifest `config_schema`, persist it "
            "under `overlay.plugin_config.<id>.*`, and broadcast an "
            "`OverlayConfigChangedEvent` so the overlay applies it live."
        ),
        responses={**NOT_FOUND_RESPONSE, **VALIDATION_RESPONSE, **BAD_REQUEST_RESPONSE},
    )
    async def api_put_overlay_plugin_config(
        plugin_id: str,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Validate and persist a single plugin's config."""
        descriptors = _overlay_descriptor_map()
        descriptor = descriptors.get(plugin_id)
        if descriptor is None:
            raise HTTPException(status_code=404, detail=f"Overlay plugin '{plugin_id}' not found")
        if not config_repository:
            return {"status": "error", "message": "Config repository not available"}

        try:
            validated_config = validate_plugin_config(descriptor.config_schema, payload)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        class DummyPublisher(IEventPublisher):
            def publish(self, event: Any) -> None:
                pass

        class DummySubscriber(IEventSubscriber):
            def subscribe(self, event_type: type, callback: Any) -> None:
                pass

            def unsubscribe(self, event_type: type, callback: Any) -> None:
                pass

        from picframe.core.services.config_service import ConfigService

        temp_service = ConfigService(config_repository, DummySubscriber(), DummyPublisher())
        temp_service.update_plugin_config(plugin_id, validated_config)

        if event_publisher:
            event_publisher.publish(
                CommandEvent(
                    command=Command.SET_CONFIG,
                    payload={"overlay": {"plugin_config": {plugin_id: validated_config}}},
                )
            )

        return {"status": "success", "plugin_id": plugin_id, "config": validated_config}

    @app.put(
        "/api/overlay/plugins/{plugin_id}/layout",
        response_model=OverlayPluginLayoutUpdateResponse,
        response_model_exclude_none=True,
        tags=["Overlay"],
        summary="Update a plugin's panel layout",
        description=(
            "Validate a plugin's per-plugin layout (position/scale/width/height/"
            "display_mode/idle_hide_seconds/z_order) against the fixed overlay "
            "schema, persist it under `overlay.plugin_layout.<id>.*`, and "
            "broadcast an `OverlayConfigChangedEvent` so the overlay applies it "
            "live (#752)."
        ),
        responses={**NOT_FOUND_RESPONSE, **VALIDATION_RESPONSE, **BAD_REQUEST_RESPONSE},
    )
    async def api_put_overlay_plugin_layout(
        plugin_id: str,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Validate and persist a single plugin's panel layout."""
        descriptors = _overlay_descriptor_map()
        descriptor = descriptors.get(plugin_id)
        if descriptor is None:
            raise HTTPException(status_code=404, detail=f"Overlay plugin '{plugin_id}' not found")
        if not config_repository:
            return {"status": "error", "message": "Config repository not available"}

        try:
            validated_layout = validate_plugin_layout(payload)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        temp_service = _scoped_config_service(config_repository)
        temp_service.update_plugin_layout(plugin_id, validated_layout)

        if event_publisher:
            # ``None`` (inherit/default) keys are dropped so the long-running
            # ConfigService re-persist via ``update_nested_config`` matches the
            # scoped write (which skips ``None``).
            publishable = {k: v for k, v in validated_layout.items() if v is not None}
            event_publisher.publish(
                CommandEvent(
                    command=Command.SET_CONFIG,
                    payload={"overlay": {"plugin_layout": {plugin_id: publishable}}},
                )
            )

        # Return the effective layout (manifest defaults <- persisted overrides),
        # mirroring how the config endpoint returns merged config.
        effective = effective_plugin_layout(descriptor, validated_layout)
        return {"status": "success", "plugin_id": plugin_id, "layout": effective}

    @app.put(
        "/api/overlay/dock-layout",
        response_model=OverlayDockLayoutUpdateResponse,
        response_model_exclude_none=True,
        tags=["Overlay"],
        summary="Update the dock placement",
        description=(
            "Validate the dock (plugin-icon row) placement "
            "(position/margin/idle_hide_seconds) against the fixed overlay schema, "
            "persist it under `overlay.dock_layout.*`, and broadcast an "
            "`OverlayConfigChangedEvent` so the overlay applies it live (#758)."
        ),
        responses={**VALIDATION_RESPONSE, **BAD_REQUEST_RESPONSE},
    )
    async def api_put_overlay_dock_layout(
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Validate and persist the dock placement (issue #758)."""
        if not config_repository:
            return {"status": "error", "message": "Config repository not available"}

        try:
            validated_layout = validate_dock_layout(payload)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        temp_service = _scoped_config_service(config_repository)
        temp_service.update_dock_layout(validated_layout)

        if event_publisher:
            publishable = {k: v for k, v in validated_layout.items() if v is not None}
            event_publisher.publish(
                CommandEvent(
                    command=Command.SET_CONFIG,
                    payload={"overlay": {"dock_layout": publishable}},
                )
            )

        return {"status": "success", "dock_layout": validated_layout}

    @app.post(
        "/api/config/import-yaml",
        response_model=StatusMessageResponse,
        response_model_exclude_none=True,
        tags=["Configuration"],
        summary="Import legacy YAML configuration",
        description=(
            "Parse a legacy `configuration.yaml`, normalize supported legacy keys, validate "
            "it against the API config model, persist valid settings, and broadcast config "
            "changes."
        ),
        responses={**BAD_REQUEST_RESPONSE, **VALIDATION_RESPONSE, **SERVER_ERROR_RESPONSE},
    )
    async def api_import_yaml(
        file: UploadFile = File(..., description="Legacy Picframe configuration YAML file."),
    ) -> dict[str, Any]:
        """Import legacy configuration.yaml file."""
        if not config_repository:
            return {"status": "error", "message": "Config repository not available"}

        try:
            content = await file.read()
            import yaml

            yaml_data = yaml.safe_load(content)

            if not isinstance(yaml_data, dict):
                raise ValueError("Invalid YAML format: expected a dictionary")

            # Use ConfigService to handle the flattening logic
            class DummyPublisher(IEventPublisher):
                def publish(self, event: Any) -> None:
                    pass

            class DummySubscriber(IEventSubscriber):
                def subscribe(self, event_type: type, callback: Any) -> None:
                    pass

                def unsubscribe(self, event_type: type, callback: Any) -> None:
                    pass

            from picframe.core.services.config_service import ConfigService

            temp_service = ConfigService(config_repository, DummySubscriber(), DummyPublisher())

            yaml_data = _normalize_legacy_yaml_config(yaml_data)

            # Validate against AppConfig, ignoring unknown fields
            # Pydantic v2 ignores extra fields by default unless configured otherwise
            from picframe.api.models import AppConfig

            app_config = AppConfig(**yaml_data)

            config_dict = app_config.model_dump(exclude_unset=True)
            temp_service.update_nested_config(config_dict)

            # Publish a SET_CONFIG event to notify other components
            if event_publisher:
                event_publisher.publish(
                    CommandEvent(command=Command.SET_CONFIG, payload=config_dict)
                )

            return {
                "status": "success",
                "message": "Legacy YAML configuration imported successfully",
            }

        except yaml.YAMLError as e:
            raise HTTPException(status_code=400, detail=f"Invalid YAML file: {e}")
        except Exception as e:
            logger.error(f"Error importing YAML: {e}")
            raise HTTPException(status_code=500, detail=f"Error importing configuration: {e}")

    @app.put(
        "/api/config",
        response_model=StatusMessageResponse,
        response_model_exclude_none=True,
        tags=["Configuration"],
        summary="Update current configuration",
        description=(
            "Validate and persist Picframe runtime configuration, then broadcast a "
            "`SET_CONFIG` command so running services can react."
        ),
        responses={**VALIDATION_RESPONSE},
    )
    async def api_put_config(payload: AppConfig = Body(...)) -> dict[str, str]:
        """Update the application configuration."""
        if not config_repository:
            return {"status": "error", "message": "Config repository not available"}

        # Use ConfigService to handle the flattening logic
        class DummyPublisher(IEventPublisher):
            def publish(self, event: Any) -> None:
                pass

        class DummySubscriber(IEventSubscriber):
            def subscribe(self, event_type: type, callback: Any) -> None:
                pass

            def unsubscribe(self, event_type: type, callback: Any) -> None:
                pass

        from picframe.core.services.config_service import ConfigService

        temp_service = ConfigService(config_repository, DummySubscriber(), DummyPublisher())

        # Convert Pydantic model to dict, excluding unset values to avoid overwriting
        # existing config with None values if the frontend didn't send them.
        config_dict = payload.model_dump(exclude_unset=True)
        temp_service.update_nested_config(config_dict)

        # Publish a SET_CONFIG event to notify other components
        if event_publisher:
            event_publisher.publish(CommandEvent(command=Command.SET_CONFIG, payload=config_dict))

        return {"status": "success"}

    @app.get(
        "/media",
        tags=["Media"],
        summary="Serve an allowed media file",
        description=(
            "Serve image and video files only when the requested path belongs to the "
            "configured media directories or Picframe's default placeholder image. "
            "Single HTTP byte ranges are supported for browser video playback."
        ),
        responses={
            200: {
                "description": "Media file stream.",
                "content": {
                    "image/jpeg": {},
                    "image/png": {},
                    "image/gif": {},
                    "video/mp4": {},
                    "video/quicktime": {},
                    "video/x-matroska": {},
                    "video/x-msvideo": {},
                    "video/webm": {},
                    "application/octet-stream": {},
                },
            },
            206: {
                "description": "Partial media file stream for a single byte range.",
                "content": {
                    "image/jpeg": {},
                    "image/png": {},
                    "image/gif": {},
                    "video/mp4": {},
                    "video/quicktime": {},
                    "video/x-matroska": {},
                    "video/x-msvideo": {},
                    "video/webm": {},
                    "application/octet-stream": {},
                },
            },
            **FORBIDDEN_RESPONSE,
            **NOT_FOUND_RESPONSE,
        },
    )
    async def serve_media(
        request: Request,
        path: str = Query(..., description="Absolute media path to stream."),
    ) -> Response:
        """Serve media files from the filesystem, with explicit byte-range support."""
        file_path = _resolve_served_media_path(path, config_repository, resource_paths)
        file_size = file_path.stat().st_size
        media_type = _media_type_for_path(file_path)
        headers = {"Accept-Ranges": "bytes"}

        range_header = request.headers.get("range")
        if not range_header:
            return FileResponse(file_path, media_type=media_type, headers=headers)

        start, end = _parse_single_range(range_header, file_size)
        content_length = end - start + 1
        range_headers = {
            **headers,
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(content_length),
        }
        return StreamingResponse(
            _file_range_iterator(file_path, start, end),
            status_code=206,
            media_type=media_type,
            headers=range_headers,
        )

    @app.get(
        "/media/poster",
        response_class=FileResponse,
        tags=["Media"],
        summary="Serve a cached video poster",
        description=(
            "Serve the cached first transition frame for an allowed video file. "
            "This endpoint never extracts frames during the HTTP request."
        ),
        responses={
            200: {
                "description": "Cached video poster image.",
                "content": {"image/jpeg": {}},
            },
            **BAD_REQUEST_RESPONSE,
            **FORBIDDEN_RESPONSE,
            **NOT_FOUND_RESPONSE,
        },
    )
    async def serve_media_poster(
        path: str = Query(..., description="Absolute video path to use for poster lookup."),
    ) -> FileResponse:
        """Serve an existing cached video first frame as a poster image."""
        requested_video_path = Path(path).expanduser()
        video_path = _resolve_allowed_media_path(path, config_repository, resource_paths)
        if requested_video_path.suffix.lower() not in _configured_video_extensions(
            config_repository
        ):
            raise HTTPException(status_code=400, detail="Poster is only available for videos")

        media_record = _media_record_for_candidate_paths(
            [str(requested_video_path), str(video_path)],
            media_repository,
        )
        if (
            media_record is not None
            and _normalize_media_type(media_record.get("media_type")) != "video"
        ):
            raise HTTPException(status_code=400, detail="Poster is only available for videos")

        from picframe.core.utils.video_frame_extractor import VideoFrameExtractor

        cache_kwargs = _video_frame_cache_kwargs(
            _path_for_video_cache_key(path, video_path, media_record),
            media_record,
            config_repository,
            image_processing_service,
        )
        extractor = VideoFrameExtractor(**cache_kwargs)
        initial_poster = Path(extractor.get_frame_path("first"))
        poster_path: Path | None = initial_poster
        if not extractor.cached_transition_frames_valid() or not initial_poster.is_file():
            poster_path = _find_managed_video_poster_candidate(
                Path(str(cache_kwargs["video_path"])),
                cache_kwargs.get("cache_dir"),
            )
        if poster_path is None or not poster_path.is_file():
            raise HTTPException(status_code=404, detail="Poster not found")
        return FileResponse(
            poster_path,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    # Serve SPA static files
    html_dir_path = Path(html_dir).expanduser()
    if html_dir_path.exists():
        # Mount the assets directory
        assets_dir = html_dir_path / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

        # Catch-all route for SPA
        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str) -> FileResponse:
            requested_file = html_dir_path / full_path
            if full_path and requested_file.is_file() and requested_file.suffix != ".html":
                return FileResponse(requested_file)
            page = requested_file if requested_file.suffix == ".html" and requested_file.is_file() \
                else html_dir_path / "index.html"
            # The HTML entry points name the hashed bundles; never let a browser
            # keep an old one, or it keeps loading the previous panel after an
            # update. The hashed /assets files themselves stay cacheable.
            return FileResponse(page, headers={"Cache-Control": "no-cache"})
    else:
        logger.warning(
            f"Frontend build directory not found at {html_dir_path}. Web UI will not be available."
        )

    return app
