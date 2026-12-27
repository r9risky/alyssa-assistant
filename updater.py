"""Download/install releases: bounded extraction, rollback, SHA-256 from
GitHub's release API (asset digest or checksum asset). HTTPS match only —
not a maintainer signature.
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import html
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from urllib.parse import unquote, urlsplit

import requests

RELEASE_OWNER = "r9risky"
RELEASE_REPOSITORY = "alyssa-assistant"
LATEST_RELEASE_URL = (
    f"https://api.github.com/repos/{RELEASE_OWNER}/{RELEASE_REPOSITORY}/releases/latest"
)
CURRENT_VERSION = "v1.15.10"
TRANSACTION_DIR = ".alyssa-update-transaction"
COMMITTED_TRANSACTION_DIR = ".alyssa-update-committed"
RESTART_HELPER = "apply_update.bat"
HELPER_APPLIED_MARKER = "applied"
HELPER_FAILED_MARKER = "helper-failed"
MAX_HELPER_ATTEMPTS = 2
MAX_CHECKSUM_BYTES = 1024 * 1024
# Zip-bomb guards with room to grow: v1.9.0 unpacked to 560 MB and broke the old 500 MB cap.
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024
MAX_EXTRACTED_BYTES = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_FILES = 10_000
PRESERVED_FILES = {
    "briefing_state.json",
    "color_themes.json",
    "credentials.json",
    "fondness.json",
    "husk_token.json",
    "memory.json",
    "overlay_config.json",
    "phone_remote.json",
    "plugin_approvals.json",
    "reminders.json",
    "routines.json",
    "settings.json",
    "token.json",
}
PRESERVED_DIRS = {".git", ".venv", "__pycache__", "build", "dist", "file_backups", "models"}
try:
    import credential_store as _credential_store

    SECRET_CONFIG_FIELDS = frozenset(_credential_store.SECRET_ENV_VARS.keys())
except Exception:
    SECRET_CONFIG_FIELDS = frozenset(
        {
            "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
            "CUSTOM_API_KEY", "ELEVENLABS_API_KEY", "GROQ_API_KEY",
            "SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "YOUTUBE_API_KEY",
            "DISCORD_BOT_TOKEN",
        }
    )


MANIFEST_FILE = ".alyssa-manifest.json"
_LEGACY_V1_0_8_PATHS = frozenset(
    {
        ".gitignore",
        "README.md",
        "actions.py",
        "assets/nottalk.png",
        "assets/talkopen.png",
        "brain.py",
        "install_startup.bat",
        "main.py",
        "memory.py",
        "nameutil.py",
        "overlay.py",
        "plugin_loader.py",
        "plugins/calculator_converter.py",
        "plugins/calendar_gmail.py",
        "plugins/caveman_mode.py",
        "plugins/location.py",
        "plugins/news_digest.py",
        "plugins/ponytail_mode.py",
        "plugins/process_manager.py",
        "plugins/reminders.py",
        "plugins/security_camera.py",
        "plugins/system_watch.py",
        "plugins/timers.py",
        "plugins/weather.py",
        "plugins/web_search.py",
        "plugins/web_summarizer.py",
        "pytest.ini",
        "recorder.py",
        "requirements-gpu.txt",
        "requirements.txt",
        "start_alyssa.bat",
        "tests/__init__.py",
        "tests/test_brain_message_conversion.py",
        "tests/test_memory.py",
        "tests/test_nameutil.py",
        "tests/test_runtime_fixes.py",
        "tests/test_safety_fixes.py",
        "tests/test_settings_gui.py",
        "tests/test_tool_argument_sanitization.py",
        "tests/test_updater.py",
        "tests/test_web_summarizer_bs4_available.py",
        "transcribe.py",
        "uninstall_startup.bat",
        "updater.py",
        "voice.py",
    }
)
_LEGACY_V1_1_0_PATHS = (
    _LEGACY_V1_0_8_PATHS
    - {
        "actions.py",
        "brain.py",
        "install_startup.bat",
        "overlay.py",
        "start_alyssa.bat",
        "tests/__init__.py",
        "uninstall_startup.bat",
    }
    | {
        "LATENCY_AUDIT.md",
        "actions/__init__.py",
        "actions/apps_and_files.py",
        "actions/clipboard_and_screen.py",
        "actions/confirmation.py",
        "actions/input_sim.py",
        "actions/media.py",
        "actions/music.py",
        "actions/system.py",
        "actions/windows.py",
        "brain/__init__.py",
        "brain/common.py",
        "brain/dialogue.py",
        "brain/providers/__init__.py",
        "brain/providers/anthropic.py",
        "brain/providers/gemini.py",
        "brain/providers/ollama.py",
        "brain/providers/openai.py",
        "brain/text_utils.py",
        "brain/vision.py",
        "overlay/__init__.py",
        "overlay/app_shell.py",
        "overlay/credential_checks.py",
        "overlay/rendering.py",
        "overlay/settings_dialog.py",
        "overlay/theming.py",
        "overlay/widgets.py",
        "requirements-dev.txt",
        "scripts/install_startup.bat",
        "scripts/start_alyssa.bat",
        "scripts/uninstall_startup.bat",
        "telemetry.py",
        "tests/test_latency_pipeline.py",
    }
)
_LEGACY_V1_1_1_PATHS = (
    _LEGACY_V1_1_0_PATHS
    - {"LATENCY_AUDIT.md"}
    | {
        "actions/bridges.py",
        "actions/desktop.py",
        "brain/tool_catalog.py",
        "brain/tool_registry.py",
        "credential_store.py",
        "tests/test_architecture_boundaries.py",
    }
)
_LEGACY_V1_1_4_PATHS = _LEGACY_V1_1_1_PATHS | {
    "alyssaai.zip",
    "overlay/companion/__init__.py",
    "overlay/companion/interaction_mixin.py",
    "overlay/companion/rendering_mixin.py",
    "overlay/companion/settings_mixin.py",
    "overlay/companion/talk_state_mixin.py",
    "overlay/companion/window_mixin.py",
    "overlay/settings_tabs/__init__.py",
    "overlay/settings_tabs/assistant_tab.py",
    "overlay/settings_tabs/audio_tab.py",
    "overlay/settings_tabs/companion_tab.py",
    "overlay/settings_tabs/engine_tab.py",
    "overlay/settings_tabs/plugins_tab.py",
    "overlay/settings_tabs/updates_tab.py",
    "scripts/diagnose_startup.ps1",
    "startup_logging.py",
    "tests/test_startup_contract.py",
    "voice_playback.py",
    "voice_synthesis.py",
}
_LEGACY_V1_1_10_PATHS = (
    _LEGACY_V1_1_4_PATHS
    - {"alyssaai.zip"}
    | {
        "tests/test_llm_routing.py",
        "tests/test_system_watch.py",
        "tests/test_tool_chaining.py",
        "tests/test_tool_filtering.py",
    }
)
LEGACY_MANAGED_PATHS = {
    "v1.0.8": _LEGACY_V1_0_8_PATHS,
    "v1.1.0": _LEGACY_V1_1_0_PATHS,
    "v1.1.1": _LEGACY_V1_1_1_PATHS,
    "v1.1.2": _LEGACY_V1_1_1_PATHS,
    "v1.1.4": _LEGACY_V1_1_4_PATHS,
    "v1.1.10": _LEGACY_V1_1_10_PATHS,
}


def _render_release_notes_inline(text: str) -> str:
    """Render supported inline markdown after escaping the source text."""
    rendered = html.escape(text, quote=True)
    replacements: list[tuple[str, str]] = []

    def protect(replacement: str) -> str:
        token = f"\x00{len(replacements)}\x00"
        replacements.append((token, replacement))
        return token

    rendered = re.sub(
        r"`([^`\n]+)`",
        lambda match: protect(f"<code>{match.group(1)}</code>"),
        rendered,
    )
    def _render_link(match: re.Match) -> str:
        label = match.group(1)
        href = match.group(2).strip()
        if re.match(r"^https?://", href, re.IGNORECASE):
            return protect(f'<a href="{href}">{label}</a>')
        return protect(label)

    rendered = re.sub(
        r"\[([^\]\n]+)\]\(([^)\n]+)\)",
        _render_link,
        rendered,
    )
    rendered = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", rendered)
    rendered = re.sub(r"__(.+?)__", r"<b>\1</b>", rendered)
    rendered = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<i>\1</i>", rendered)
    rendered = re.sub(
        r"(?<![\w_])_([^_\n]+?)_(?![\w_])", r"<i>\1</i>", rendered
    )

    for token, replacement in reversed(replacements):
        rendered = rendered.replace(token, replacement)
    return rendered


def render_release_notes_html(markdown_text: str) -> str:
    """Convert common release-note markdown into Qt-compatible rich text HTML."""
    blocks: list[str] = []
    paragraph: list[str] = []
    list_kind: str | None = None
    list_items: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            blocks.append(
                f"<p>{_render_release_notes_inline(' '.join(paragraph))}</p>"
            )
            paragraph.clear()

    def flush_list() -> None:
        nonlocal list_kind
        if list_kind is not None:
            items = "".join(
                f"<li>{_render_release_notes_inline(item)}</li>"
                for item in list_items
            )
            blocks.append(f"<{list_kind}>{items}</{list_kind}>")
            list_items.clear()
            list_kind = None

    for line in markdown_text.splitlines():
        if not line.strip():
            flush_paragraph()
            flush_list()
            continue

        header = re.match(r"^\s{0,3}(#{1,4})\s+(.+?)\s*$", line)
        if header:
            flush_paragraph()
            flush_list()
            level = len(header.group(1))
            blocks.append(
                f"<h{level}>{_render_release_notes_inline(header.group(2))}</h{level}>"
            )
            continue

        unordered = re.match(r"^\s*[-*]\s+(.+?)\s*$", line)
        ordered = re.match(r"^\s*\d+\.\s+(.+?)\s*$", line)
        match = unordered or ordered
        if match:
            flush_paragraph()
            kind = "ul" if unordered else "ol"
            if list_kind != kind:
                flush_list()
                list_kind = kind
            list_items.append(match.group(1))
            continue

        flush_list()
        paragraph.append(line.strip())

    flush_paragraph()
    flush_list()
    return "\n".join(blocks)


def _require_https_url(value: str, label: str) -> str:
    try:
        parsed = urlsplit(value)
    except ValueError as error:
        raise RuntimeError(f"The {label} URL is invalid.") from error
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise RuntimeError(f"The {label} URL must use HTTPS.")
    return value


def _validate_release_asset_url(
    value: str,
    label: str,
    *,
    tag: str,
    asset_name: str,
    allow_redirect_host: bool = False,
) -> str:
    value = _require_https_url(value, label)
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    expected_path = (
        f"/{RELEASE_OWNER}/{RELEASE_REPOSITORY}/releases/download/{tag}/{asset_name}"
    )
    if parsed.username or parsed.password or parsed.fragment:
        raise RuntimeError(f"The {label} URL is not a valid GitHub release asset URL.")
    if host == "github.com" and unquote(parsed.path) == expected_path:
        return value
    if allow_redirect_host and host == "release-assets.githubusercontent.com":
        if parsed.path and parsed.path != "/":
            return value
    raise RuntimeError(f"The {label} URL is not an expected GitHub release asset URL.")


def _validate_download_response(
    response, requested_url: str, label: str, *, tag: str, asset_name: str
) -> None:
    final_url = getattr(response, "url", requested_url)
    if not isinstance(final_url, str) or not final_url:
        final_url = requested_url
    _validate_release_asset_url(
        final_url,
        f"final {label}",
        tag=tag,
        asset_name=asset_name,
        allow_redirect_host=True,
    )


def _checksum_asset_name(name: str) -> bool:
    lowered = name.lower()
    return (
        "checksum" in lowered
        or "sha256sum" in lowered
        or lowered.endswith((".sha256", ".sha256.txt"))
    )


def _release_asset_metadata(release: dict[str, object], tag: str) -> dict[str, object]:
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise RuntimeError("The GitHub release has no downloadable assets.")
    archives = [
        asset
        for asset in assets
        if isinstance(asset, dict)
        and isinstance(asset.get("name"), str)
        and str(asset["name"]).lower().endswith(".zip")
        and not _checksum_asset_name(str(asset["name"]))
    ]
    preferred = [
        asset
        for asset in archives
        if RELEASE_REPOSITORY in str(asset["name"]).lower()
    ]
    if len(preferred) == 1:
        archives = preferred
    elif len(archives) > 1:
        win_preferred = [
            asset
            for asset in archives
            if "windows" in str(asset["name"]).lower()
        ]
        if len(win_preferred) == 1:
            archives = win_preferred

    if len(archives) != 1:
        raise RuntimeError("The GitHub release must contain exactly one Alyssa ZIP asset.")

    archive = archives[0]
    archive_name = str(archive["name"])
    download_url = _validate_release_asset_url(
        str(archive.get("browser_download_url") or ""),
        "release download",
        tag=tag,
        asset_name=archive_name,
    )
    digest = archive.get("digest")
    sha256 = None
    checksum_url = None
    checksum_name = None
    if digest is not None:
        match = re.fullmatch(r"sha256:([0-9a-fA-F]{64})", str(digest).strip())
        if not match:
            raise RuntimeError("The GitHub release asset has an invalid SHA-256 digest.")
        sha256 = match.group(1).lower()
    else:
        checksum_assets = [
            asset
            for asset in assets
            if isinstance(asset, dict)
            and isinstance(asset.get("name"), str)
            and _checksum_asset_name(str(asset["name"]))
        ]
        if not checksum_assets:
            raise RuntimeError(
                "The GitHub release has no SHA-256 digest or checksum asset; "
                "refusing to install an unverified archive."
            )
        checksum_asset = sorted(
            checksum_assets, key=lambda asset: str(asset["name"]).lower()
        )[0]
        checksum_name = str(checksum_asset["name"])
        checksum_url = _validate_release_asset_url(
            str(checksum_asset.get("browser_download_url") or ""),
            "checksum download",
            tag=tag,
            asset_name=checksum_name,
        )
    return {
        "download_url": download_url,
        "archive_name": archive_name,
        "sha256": sha256,
        "checksum_url": checksum_url,
        "checksum_name": checksum_name,
    }


def _parse_checksum_file(contents: str, archive_name: str) -> str:
    for line in contents.splitlines():
        standard = re.fullmatch(
            r"\s*([0-9a-fA-F]{64})\s+[*]?(.+?)\s*", line
        )
        bsd = re.fullmatch(
            r"\s*SHA256\s*\((.+?)\)\s*=\s*([0-9a-fA-F]{64})\s*",
            line,
            re.IGNORECASE,
        )
        if standard:
            digest, name = standard.group(1), standard.group(2)
        elif bsd:
            name, digest = bsd.group(1), bsd.group(2)
        else:
            continue
        if PurePosixPath(name.replace("\\", "/")).name == archive_name:
            return digest.lower()
    raise RuntimeError(
        f"The published checksum file has no SHA-256 entry for {archive_name}."
    )


def _fetch_published_checksum(
    url: str, *, tag: str, checksum_name: str, archive_name: str, headers: dict[str, str]
) -> str:
    response = None
    try:
        response = requests.get(url, headers=headers, stream=True, timeout=(10, 30))
        response.raise_for_status()
        _validate_download_response(
            response, url, "checksum download", tag=tag, asset_name=checksum_name
        )
        downloaded = 0
        chunks = []
        for chunk in response.iter_content(64 * 1024):
            if not chunk:
                continue
            downloaded += len(chunk)
            if downloaded > MAX_CHECKSUM_BYTES:
                raise RuntimeError("The release checksum file is unexpectedly large.")
            chunks.append(chunk)
    except requests.RequestException as error:
        raise RuntimeError(f"Couldn't download the release checksum: {error}") from error
    finally:
        if response is not None:
            response.close()
    try:
        contents = b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as error:
        raise RuntimeError("The release checksum file is not valid UTF-8.") from error
    return _parse_checksum_file(contents, archive_name)

def _manifest_paths(install_root: Path) -> set[str]:
    try:
        manifest = json.loads((install_root / MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return set()
    if not isinstance(manifest, dict):
        return set()

    paths = set()
    for name in manifest:
        if not isinstance(name, str) or "\\" in name:
            continue
        path = PurePosixPath(name)
        if path.is_absolute() or not path.parts or ".." in path.parts:
            continue
        paths.add(path.as_posix())
    return paths


def _previously_managed_paths(install_root: Path) -> set[str]:
    manifest = install_root / MANIFEST_FILE
    if manifest.is_file():
        return _manifest_paths(install_root)
    if not (install_root / ".git").is_dir():
        if not (install_root / ".alyssa-version").is_file() and not all(
            (install_root / name).is_file() for name in ("main.py", "updater.py")
        ):
            return set()
        return set(LEGACY_MANAGED_PATHS.get(current_version(install_root), ()))
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=install_root,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return set()

    paths = set()
    for raw_name in result.stdout.split(b"\0"):
        name = raw_name.decode("utf-8", errors="replace")
        path = PurePosixPath(name)
        if name and "\\" not in name and not path.is_absolute() and ".." not in path.parts:
            paths.add(path.as_posix())
    return paths


def _is_managed(
    relative: Path, destination: Path, previously_managed: set[str] = frozenset()
) -> bool:
    parts_lower = tuple(part.lower() for part in relative.parts)
    relative_lower = relative.as_posix().lower()
    return not (
        parts_lower[0] in PRESERVED_DIRS
        or relative_lower in PRESERVED_FILES
        or relative_lower == "config.py"
        or (
            parts_lower[0] == "plugins"
            and destination.exists()
            and relative_lower not in previously_managed
        )
    )


def _managed_paths(source_root: Path, install_root: Path) -> set[str]:
    previously_managed = {
        relative.lower() for relative in _previously_managed_paths(install_root)
    }
    return {
        source.relative_to(source_root).as_posix()
        for source in source_root.rglob("*")
        if source.is_file()
        and _is_managed(
            source.relative_to(source_root),
            install_root / source.relative_to(source_root),
            previously_managed,
        )
    }


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_manifest(
    source_root: Path, install_root: Path, managed: set[str] | None = None
) -> None:
    managed = managed if managed is not None else _managed_paths(source_root, install_root)
    manifest = {
        relative: _file_hash(install_root / relative)
        for relative in sorted(managed)
        if (install_root / relative).is_file()
    }
    path = install_root / MANIFEST_FILE
    temporary = path.with_name(path.name + ".update-tmp")
    try:
        temporary.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _version_key(value: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", value.strip(), re.IGNORECASE)
    return tuple(map(int, match.groups())) if match else None


def _assignment_values(source: str) -> dict[str, str]:
    """Return source text for simple top-level assignment values."""
    tree = ast.parse(source)
    values = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target
        else:
            continue
        if isinstance(target, ast.Name) and node.value is not None:
            values[target.id] = ast.get_source_segment(source, node.value)
    return values


def merge_config_settings(new_source: str, old_source: str) -> str:
    """Keep installed config values while retaining the new file structure."""
    old_values = {
        name: value for name, value in _assignment_values(old_source).items()
        if name not in SECRET_CONFIG_FIELDS
    }
    tree = ast.parse(new_source)
    resolvable_names = set(dir(builtins))

    def add_assignment_names(target: ast.expr) -> None:
        resolvable_names.update(
            child.id
            for child in ast.walk(target)
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
        )

    def add_resolvable_names(node: ast.stmt) -> None:
        if isinstance(node, ast.Import):
            resolvable_names.update(
                alias.asname or alias.name.split(".", 1)[0] for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom):
            resolvable_names.update(
                alias.asname or alias.name for alias in node.names if alias.name != "*"
            )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            resolvable_names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                add_assignment_names(target)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            add_assignment_names(node.target)

    lines = new_source.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))

    replacements = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target
        else:
            add_resolvable_names(node)
            continue
        if not isinstance(target, ast.Name) or target.id not in old_values or node.value is None:
            add_resolvable_names(node)
            continue
        old_value = old_values[target.id]
        try:
            # Wrap in parentheses: get_source_segment() returns the value's
            # source text without any enclosing parens from the original
            # assignment, so a multi-line value (e.g. implicit string
            # concatenation across lines) can look like invalid indentation
            # when re-parsed on its own. Parentheses restore that context
            # without changing what the expression evaluates to.
            old_value_tree = ast.parse(f"({old_value})", mode="eval")
        except SyntaxError:
            print(
                f"config: kept new default for {target.id} - old value could "
                "not be re-parsed on its own"
            )
            add_resolvable_names(node)
            continue
        referenced_names = {
            child.id
            for child in ast.walk(old_value_tree)
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
        }
        missing_names = sorted(referenced_names - resolvable_names)
        if missing_names:
            names = ", ".join(repr(name) for name in missing_names)
            verb = "is" if len(missing_names) == 1 else "are"
            print(
                f"config: kept new default for {target.id} - old value referenced "
                f"{names}, which {verb} not yet imported or defined"
            )
            add_resolvable_names(node)
            continue
        start = offsets[node.value.lineno - 1] + node.value.col_offset
        end = offsets[node.value.end_lineno - 1] + node.value.end_col_offset
        replacements.append((start, end, old_value))

        # Names become available only after their top-level statement runs.
        add_resolvable_names(node)

    merged = new_source
    for start, end, value in reversed(replacements):
        merged = merged[:start] + value + merged[end:]
    try:
        compile(merged, "config.py", "exec")
    except SyntaxError:
        print("config: merged settings were invalid; kept new config unchanged")
        return new_source
    return merged


def _safe_extract(archive_path: Path, destination: Path) -> Path:
    """Extract a GitHub source ZIP with traversal and resource limits."""
    roots = set()
    destination_root = destination.resolve()
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ARCHIVE_FILES:
            raise RuntimeError("The release archive contains too many files.")
        if sum(info.file_size for info in entries) > MAX_EXTRACTED_BYTES:
            raise RuntimeError("The release archive expanded size is unexpectedly large.")

        extracted_files = set()
        total_written = 0
        for info in entries:
            path = PurePosixPath(info.filename)
            if (
                path.is_absolute()
                or ".." in path.parts
                or not path.parts
                or "\\" in info.filename
                or any(":" in part for part in path.parts)
            ):
                raise RuntimeError("The release archive contains an unsafe path.")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise RuntimeError("The release archive contains an unsupported link.")
            if info.flag_bits & 0x1:
                raise RuntimeError("The release archive contains an encrypted file.")

            roots.add(path.parts[0])
            if info.is_dir():
                continue
            normalized = path.as_posix().casefold()
            if normalized in extracted_files:
                raise RuntimeError("The release archive contains duplicate paths.")
            extracted_files.add(normalized)

            target = destination.joinpath(*path.parts)
            if not target.resolve().is_relative_to(destination_root):
                raise RuntimeError("The release archive contains an unsafe path.")
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as output:
                while True:
                    chunk = source.read(64 * 1024)
                    if not chunk:
                        break
                    total_written += len(chunk)
                    if total_written > MAX_EXTRACTED_BYTES:
                        raise RuntimeError("The release archive expanded size is unexpectedly large.")
                    output.write(chunk)

    if len(roots) == 1:
        candidate = destination / next(iter(roots))
        if candidate.is_dir() and (
            (candidate / "config.py").is_file()
            or (candidate / "Alyssa.exe").is_file()
            or (candidate / "Alyssa").is_file()
            or (candidate / "main.py").is_file()
        ):
            root = candidate
        else:
            root = destination
    else:
        root = destination

    has_exe = (root / "Alyssa.exe").is_file() or (root / "Alyssa").is_file()
    has_source = (root / "main.py").is_file() and (
        (root / "overlay.py").is_file() or (root / "overlay" / "__init__.py").is_file()
    )
    if not (root / "config.py").is_file() or not (has_exe or has_source):
        raise RuntimeError("The release archive is missing required Alyssa files.")
    return root

def _atomic_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".update-tmp")
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _write_transaction_state(transaction_root: Path, state: dict[str, object]) -> None:
    path = transaction_root / "state.json"
    temporary = transaction_root / "state.json.update-tmp"
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _load_transaction_state(transaction_root: Path) -> dict[str, object]:
    try:
        state = json.loads((transaction_root / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as error:
        raise RuntimeError("The interrupted update journal is unreadable.") from error
    if not isinstance(state, dict) or not isinstance(state.get("changes"), list):
        raise RuntimeError("The interrupted update journal is invalid.")
    return state


def _journal_destination(install_root: Path, relative_name: object) -> tuple[Path, Path]:
    if (
        not isinstance(relative_name, str)
        or "\\" in relative_name
        or any(":" in part for part in PurePosixPath(relative_name).parts)
    ):
        raise RuntimeError("The interrupted update journal contains an unsafe path.")
    relative = PurePosixPath(relative_name)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise RuntimeError("The interrupted update journal contains an unsafe path.")
    native_relative = Path(*relative.parts)
    destination = install_root / native_relative
    if not destination.resolve().is_relative_to(install_root):
        raise RuntimeError("The interrupted update journal contains an unsafe path.")
    return native_relative, destination


def _same_contents(first: Path, second: Path) -> bool:
    return (
        first.is_file()
        and second.is_file()
        and first.stat().st_size == second.stat().st_size
        and _file_hash(first) == _file_hash(second)
    )


def _remove_committed_leftovers(install_root: Path) -> None:
    for leftover in install_root.glob(COMMITTED_TRANSACTION_DIR + "*"):
        shutil.rmtree(leftover, ignore_errors=True)


def _finish_transaction(install_root: Path, transaction_root: Path) -> None:
    """Drop a settled journal. Best effort: a leftover is settled again next time."""
    # Rename first so a half-deleted journal can never block or replay an update.
    graveyard = install_root / f"{COMMITTED_TRANSACTION_DIR}-{os.getpid()}-{time.time_ns()}"
    try:
        os.replace(transaction_root, graveyard)
    except OSError:
        graveyard = transaction_root
    shutil.rmtree(graveyard, ignore_errors=True)
    try:
        (install_root / RESTART_HELPER).unlink(missing_ok=True)
    except OSError:
        pass


def _rollback_transaction(
    install_root: Path, transaction_root: Path, *, finish: bool = True
) -> None:
    state = _load_transaction_state(transaction_root)
    backup_root = transaction_root / "backup"
    for change in reversed(state["changes"]):
        if not isinstance(change, dict):
            raise RuntimeError("The interrupted update journal is invalid.")
        relative, destination = _journal_destination(install_root, change.get("path"))
        if change.get("existed") is True:
            backup = backup_root / relative
            if not backup.is_file():
                raise RuntimeError("The interrupted update backup is incomplete.")
            # Untouched files (often the locked, running exe) need no copy, so they
            # can't make the rollback fail.
            if not _same_contents(backup, destination):
                _atomic_copy(backup, destination)
        else:
            destination.unlink(missing_ok=True)
            parent = destination.parent
            while parent != install_root:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
    if finish:
        _finish_transaction(install_root, transaction_root)


def _recover_incomplete_update(install_root: Path, *, discard_pending: bool = False) -> bool:
    """Settle a leftover update journal so it can never block the next update.

    A journal waiting for the restart helper is kept unless discard_pending, in
    which case it is rolled back. Returns True when something was cleaned up.
    """
    install_root = install_root.resolve()
    _remove_committed_leftovers(install_root)
    transaction_root = install_root / TRANSACTION_DIR
    if not transaction_root.exists():
        return False
    if (transaction_root / HELPER_APPLIED_MARKER).exists():
        _finish_transaction(install_root, transaction_root)
        return True
    if not (transaction_root / "state.json").is_file():
        # Interrupted while staging: nothing in the install was touched yet.
        _finish_transaction(install_root, transaction_root)
        return True
    helper_failed = (transaction_root / HELPER_FAILED_MARKER).exists()
    try:
        state = _load_transaction_state(transaction_root)
        if state.get("phase") == "committed":
            _finish_transaction(install_root, transaction_root)
            return True
        if state.get("phase") == "pending_restart" and not (discard_pending or helper_failed):
            return False
        _rollback_transaction(install_root, transaction_root)
    except Exception as error:
        raise RuntimeError(
            f"An unfinished Alyssa update couldn't be undone ({error}). Close Alyssa and "
            "reinstall it with the latest Alyssa-Setup.exe from GitHub."
        ) from error
    if helper_failed:
        print("updater: the last update couldn't be applied after restart, so it was undone.")
    return True


def _prepare_update_transaction(
    source_root: Path, install_root: Path, managed: set[str], version: str
) -> Path:
    previous = _previously_managed_paths(install_root)
    previous_lower = {relative.lower() for relative in previous}
    managed_lower = {relative.lower() for relative in managed}
    obsolete = {
        name
        for name in previous
        if name.lower() not in managed_lower
        and _is_managed(
            Path(*PurePosixPath(name).parts),
            install_root / Path(*PurePosixPath(name).parts),
            previous_lower,
        )
    }
    transaction_root = install_root / TRANSACTION_DIR
    try:
        transaction_root.mkdir()
    except FileExistsError as error:
        raise RuntimeError(
            f"Old update files are still in {transaction_root}. Close Alyssa, delete "
            "that folder, and try the update again."
        ) from error
    staged_root = transaction_root / "new"
    backup_root = transaction_root / "backup"
    staged_root.mkdir()
    backup_root.mkdir()
    changes = []
    recorded = set()

    def record(relative_name: str, *, delete: bool = False) -> None:
        if relative_name in recorded:
            return
        recorded.add(relative_name)
        relative, destination = _journal_destination(install_root, relative_name)
        if destination.exists() and not destination.is_file():
            raise RuntimeError(f"Cannot update {relative_name}: destination is not a file.")
        existed = destination.is_file()
        if existed:
            backup = backup_root / relative
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(destination, backup)
        changes.append({"path": relative_name, "existed": existed, "delete": delete})

    try:
        for source in sorted(source_root.rglob("*")):
            if not source.is_file():
                continue
            relative = source.relative_to(source_root)
            relative_name = relative.as_posix()
            if relative_name in {MANIFEST_FILE, ".alyssa-version"}:
                continue
            if relative_name not in managed and relative_name.lower() != "config.py":
                continue
            destination = install_root / relative
            staged = staged_root / relative
            staged.parent.mkdir(parents=True, exist_ok=True)
            if relative_name.lower() == "config.py" and destination.is_file():
                merged = merge_config_settings(
                    source.read_text(encoding="utf-8"),
                    destination.read_text(encoding="utf-8"),
                )
                staged.write_text(merged, encoding="utf-8")
            else:
                shutil.copy2(source, staged)
            record(relative_name)

        for name in sorted(obsolete):
            _, destination = _journal_destination(install_root, name)
            if destination.is_file():
                record(name, delete=True)

        manifest = {
            relative: _file_hash(staged_root / Path(*PurePosixPath(relative).parts))
            for relative in sorted(managed)
            if (staged_root / Path(*PurePosixPath(relative).parts)).is_file()
        }
        (staged_root / MANIFEST_FILE).write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        (staged_root / ".alyssa-version").write_text(version + "\n", encoding="utf-8")
        record(MANIFEST_FILE)
        record(".alyssa-version")
        state = {"phase": "prepared", "version": version, "changes": changes}
        _write_transaction_state(transaction_root, state)
    except BaseException:
        if not (transaction_root / "state.json").is_file():
            shutil.rmtree(transaction_root, ignore_errors=True)
        raise
    return transaction_root


_BAT_UNSAFE_CHARS = set('"&|<>^!\r\n')


def _bat_path(relative_name: str) -> str:
    # %-escaped so cmd doesn't expand it; reject batch metacharacters from the release journal.
    if not isinstance(relative_name, str) or any(ch in _BAT_UNSAFE_CHARS for ch in relative_name):
        raise RuntimeError("The update journal contains an unsafe path.")
    return "%INSTALL_ROOT%\\" + relative_name.replace("/", "\\").replace("%", "%%")


def _safe_bat_version(version: object) -> str:
    text = str(version or "").strip()
    if any(ch in _BAT_UNSAFE_CHARS or ch == "%" for ch in text):
        raise RuntimeError("The update version string is invalid.")
    return text


def _write_restart_helper(install_root: Path, state: dict[str, object]) -> Path:
    """Batch file that applies the staged update once Alyssa has exited.

    It retries locked files, undoes everything if a copy still fails, and leaves
    a marker either way so the next launch knows what happened.
    """
    safe_version = _safe_bat_version(state.get("version", ""))
    deletes, created = [], []
    for change in state["changes"]:
        if not isinstance(change, dict):
            raise RuntimeError("The update journal is invalid.")
        _journal_destination(install_root, change.get("path"))
        line = f"del /f /q \"{_bat_path(change['path'])}\" >nul 2>&1\r\n"
        if change.get("delete") is True:
            deletes.append(line)
        elif change.get("existed") is not True:
            created.append(line)
    robocopy = "/E /R:30 /W:1 /NP /NFL /NDL /NJH /LOG+:\"%HELPER_LOG%\" >nul"
    content = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "setlocal\r\n"
        "set \"PID=%~1\"\r\n"
        "set \"INSTALL_ROOT=%~2\"\r\n"
        "set \"TARGET_EXE=%~3\"\r\n"
        f"set \"TXN=%INSTALL_ROOT%\\{TRANSACTION_DIR}\"\r\n"
        "if not exist \"%INSTALL_ROOT%\\logs\" mkdir \"%INSTALL_ROOT%\\logs\" >nul 2>&1\r\n"
        "set \"HELPER_LOG=%INSTALL_ROOT%\\logs\\update.log\"\r\n"
        f"echo [%DATE% %TIME%] Applying Alyssa {safe_version}>>\"%HELPER_LOG%\"\r\n"
        "set /a WAITED=0\r\n"
        # Flat loop: cmd can't goto a label inside ( ). ping sleeps where timeout
        # can't (no console in a detached process). Force-close it after ~60 s.
        ":wait_loop\r\n"
        "if \"%PID%\"==\"\" goto apply\r\n"
        "tasklist /fi \"PID eq %PID%\" 2>nul | find \"%PID%\" >nul\r\n"
        "if errorlevel 1 goto apply\r\n"
        "if %WAITED% GEQ 60 goto kill\r\n"
        "set /a WAITED+=1\r\n"
        "ping -n 2 127.0.0.1 >nul\r\n"
        "goto wait_loop\r\n"
        ":kill\r\n"
        "taskkill /f /pid %PID% >nul 2>&1\r\n"
        ":apply\r\n"
        f"robocopy \"%TXN%\\new\" \"%INSTALL_ROOT%\" {robocopy}\r\n"
        "if errorlevel 8 goto failed\r\n"
        + "".join(deletes)
        + f"echo applied>\"%TXN%\\{HELPER_APPLIED_MARKER}\"\r\n"
        "echo [%DATE% %TIME%] Update applied.>>\"%HELPER_LOG%\"\r\n"
        "rd /s /q \"%TXN%\" >nul 2>&1\r\n"
        "goto launch\r\n"
        ":failed\r\n"
        "echo [%DATE% %TIME%] Update failed; restoring the previous version.>>\"%HELPER_LOG%\"\r\n"
        f"robocopy \"%TXN%\\backup\" \"%INSTALL_ROOT%\" {robocopy}\r\n"
        + "".join(created)
        + f"echo failed>\"%TXN%\\{HELPER_FAILED_MARKER}\"\r\n"
        ":launch\r\n"
        "if not \"%TARGET_EXE%\"==\"\" if exist \"%TARGET_EXE%\" (\r\n"
        "    start \"\" \"%TARGET_EXE%\"\r\n"
        "    goto done\r\n"
        ")\r\n"
        "if exist \"%INSTALL_ROOT%\\Alyssa.exe\" (\r\n"
        "    start \"\" \"%INSTALL_ROOT%\\Alyssa.exe\"\r\n"
        ") else if exist \"%INSTALL_ROOT%\\scripts\\start_alyssa.bat\" (\r\n"
        "    start \"\" \"%INSTALL_ROOT%\\scripts\\start_alyssa.bat\"\r\n"
        ")\r\n"
        ":done\r\n"
        "(goto) 2>nul & del \"%~f0\"\r\n"
    )
    bat_path = install_root / RESTART_HELPER
    bat_path.write_text(content, encoding="utf-8")
    return bat_path


_DETACHED = 0x08000000 | 0x00000008  # CREATE_NO_WINDOW | DETACHED_PROCESS


def _detached_env() -> dict[str, str]:
    # A frozen Alyssa started from here must not inherit PyInstaller's runtime
    # state from this process, or the new one can fail to start.
    return {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def relaunch_after_exit(command: list[str], working_dir: str | os.PathLike[str]) -> None:
    """Windows: start command once this process has exited (force-closed after
    15 s if it hangs on the way out), so two Alyssas never overlap."""
    pid = os.getpid()
    script = (
        f"Wait-Process -Id {pid} -Timeout 15 -ErrorAction SilentlyContinue; "
        f"Stop-Process -Id {pid} -Force -ErrorAction SilentlyContinue; "
        f"Start-Process -FilePath {_ps_quote(command[0])} "
        f"-WorkingDirectory {_ps_quote(str(working_dir))}"
    )
    if len(command) > 1:
        # Start-Process doesn't quote arguments itself.
        script += " -ArgumentList " + ",".join(_ps_quote(f'"{arg}"') for arg in command[1:])
    subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script],
        creationflags=_DETACHED,
        close_fds=True,
        env=_detached_env(),
    )


def launch_pending_update(
    install_root: str | os.PathLike[str], relaunch_target: str = ""
) -> bool:
    """Windows: hand a downloaded update to the restart helper.

    Call on Restart and at startup (so quitting instead of restarting still
    finishes the update). True means the helper is waiting: exit right away.
    """
    if sys.platform != "win32":
        return False
    install_root = Path(install_root).resolve()
    transaction_root = install_root / TRANSACTION_DIR
    try:
        _recover_incomplete_update(install_root)
        if not (transaction_root / "state.json").is_file():
            return False
        state = _load_transaction_state(transaction_root)
        if state.get("phase") != "pending_restart":
            return False
        attempts = state.get("helper_attempts")
        attempts = attempts if isinstance(attempts, int) else 0
        if attempts >= MAX_HELPER_ATTEMPTS:
            # The helper never got to run (blocked or killed): stop looping and undo it.
            print("updater: the downloaded update never finished applying, so it was undone.")
            _recover_incomplete_update(install_root, discard_pending=True)
            return False
        state["helper_attempts"] = attempts + 1
        _write_transaction_state(transaction_root, state)
        bat_path = _write_restart_helper(install_root, state)
        subprocess.Popen(
            ["cmd.exe", "/c", str(bat_path), str(os.getpid()), str(install_root), relaunch_target],
            creationflags=_DETACHED,
            close_fds=True,
            env=_detached_env(),
        )
    except Exception as error:
        print(f"updater: couldn't finish the downloaded update: {error}")
        return False
    print(f"updater: applying {state.get('version')} after Alyssa closes; she will reopen.")
    return True


def _is_locked_file_error(error: Exception) -> bool:
    """True if error is a Windows sharing violation or running process file lock."""
    if sys.platform == "win32":
        winerror = getattr(error, "winerror", None)
        if winerror in (32, 5):  # ERROR_SHARING_VIOLATION, ERROR_ACCESS_DENIED
            return True
        if isinstance(error, PermissionError):
            return True
    return False


def _apply_after_exit() -> bool:
    # The running exe and its DLLs are locked, and swapping the rest under a live
    # process mixes versions, so the packaged Windows app always updates on restart.
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def _commit_update_transaction(install_root: Path, transaction_root: Path) -> bool:
    """Apply a prepared journal. False means it waits for the restart helper."""
    state = _load_transaction_state(transaction_root)
    if _apply_after_exit():
        state["phase"] = "pending_restart"
        _write_transaction_state(transaction_root, state)
        return False
    state["phase"] = "committing"
    _write_transaction_state(transaction_root, state)
    staged_root = transaction_root / "new"
    try:
        for change in state["changes"]:
            if not isinstance(change, dict):
                raise RuntimeError("The update journal is invalid.")
            relative, destination = _journal_destination(install_root, change.get("path"))
            if change.get("delete") is True:
                destination.unlink(missing_ok=True)
                continue
            staged = staged_root / relative
            if not staged.is_file():
                raise RuntimeError("The staged update is incomplete.")
            _atomic_copy(staged, destination)
    except Exception as error:
        if _is_locked_file_error(error):
            # Undo what was swapped and let the helper apply everything after exit,
            # so Alyssa never runs on a half-old, half-new install.
            _rollback_transaction(install_root, transaction_root, finish=False)
            state["phase"] = "pending_restart"
            _write_transaction_state(transaction_root, state)
            return False
        _rollback_transaction(install_root, transaction_root)
        raise
    state["phase"] = "committed"
    _write_transaction_state(transaction_root, state)
    _finish_transaction(install_root, transaction_root)
    return True


def _apply_release(
    source_root: Path,
    install_root: Path,
    managed: set[str] | None = None,
    version: str | None = None,
) -> None:
    """Stage and commit files, manifest, and version through a rollback journal."""
    install_root = install_root.resolve()
    _recover_incomplete_update(install_root, discard_pending=True)
    version = version if version is not None else current_version(install_root)
    managed = managed if managed is not None else _managed_paths(source_root, install_root)
    transaction_root = _prepare_update_transaction(
        source_root, install_root, managed, version
    )
    _commit_update_transaction(install_root, transaction_root)


def current_version(install_root: str | os.PathLike[str]) -> str:
    install_root = Path(install_root).resolve()
    _recover_incomplete_update(install_root)
    marker = install_root / ".alyssa-version"
    return marker.read_text(encoding="utf-8").strip() if marker.is_file() else CURRENT_VERSION


def check_latest(install_root: str | os.PathLike[str]) -> dict[str, object]:
    """Return GitHub's latest release metadata and whether it is newer."""
    installed = current_version(install_root)
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Alyssa-Updater"}
    response = None
    try:
        response = requests.get(LATEST_RELEASE_URL, headers=headers, timeout=20)
        response.raise_for_status()
        release = response.json()
        tag = str(release["tag_name"]).strip()
    except (requests.RequestException, KeyError, TypeError, ValueError) as error:
        raise RuntimeError(f"Couldn't check GitHub for updates: {error}") from error
    finally:
        if response is not None:
            response.close()

    latest_key, installed_key = _version_key(tag), _version_key(installed)
    if latest_key is None or installed_key is None:
        raise RuntimeError(f"Couldn't compare release versions: installed {installed}, latest {tag}.")
    update_available = installed_key < latest_key
    asset_metadata = {
        "download_url": "",
        "archive_name": "",
        "sha256": None,
        "checksum_url": None,
        "checksum_name": None,
    }
    if update_available:
        asset_metadata = _release_asset_metadata(release, tag)
    return {
        "current_version": installed,
        "latest_version": tag,
        "update_available": update_available,
        "notes": str(release.get("body") or "No release notes were provided.").strip(),
        **asset_metadata,
    }


def install_release(
    install_root: str | os.PathLike[str], release: dict[str, object]
) -> str:
    """Download, verify SHA-256, and journal-install a release from check_latest."""
    install_root = Path(install_root).resolve()
    try:
        tag = str(release["latest_version"]).strip()
        archive_name = str(release["archive_name"]).strip()
        download_url = _validate_release_asset_url(
            str(release["download_url"]),
            "release download",
            tag=tag,
            asset_name=archive_name,
        )
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError("The release metadata is incomplete.") from error
    if _version_key(tag) is None:
        raise RuntimeError(f"The release version is invalid: {tag}.")
    if not archive_name or PurePosixPath(archive_name).name != archive_name:
        raise RuntimeError("The release archive name is invalid.")
    _recover_incomplete_update(install_root)
    transaction_root = install_root / TRANSACTION_DIR
    if (transaction_root / "state.json").is_file():
        if _load_transaction_state(transaction_root).get("version") == tag:
            return tag  # Already downloaded; it finishes when Alyssa restarts.
        _recover_incomplete_update(install_root, discard_pending=True)

    expected_sha256 = release.get("sha256")
    if expected_sha256 is not None:
        expected_sha256 = str(expected_sha256).strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise RuntimeError("The release metadata has an invalid SHA-256 digest.")
    headers = {"Accept": "application/octet-stream", "User-Agent": "Alyssa-Updater"}
    if expected_sha256 is None:
        checksum_name = str(release.get("checksum_name") or "").strip()
        checksum_url = _validate_release_asset_url(
            str(release.get("checksum_url") or ""),
            "checksum download",
            tag=tag,
            asset_name=checksum_name,
        )
        expected_sha256 = _fetch_published_checksum(
            checksum_url,
            tag=tag,
            checksum_name=checksum_name,
            archive_name=archive_name,
            headers=headers,
        )

    with tempfile.TemporaryDirectory(prefix="alyssa-update-") as temporary_name:
        temporary = Path(temporary_name)
        archive_path = temporary / archive_name
        response = None
        try:
            response = requests.get(
                download_url, headers=headers, stream=True, timeout=(10, 60)
            )
            response.raise_for_status()
            _validate_download_response(
                response,
                download_url,
                "release download",
                tag=tag,
                asset_name=archive_name,
            )
            content_length = response.headers.get("Content-Length")
            if isinstance(content_length, str) and content_length.isdigit():
                if int(content_length) > MAX_DOWNLOAD_BYTES:
                    raise RuntimeError("The release download is unexpectedly large.")

            downloaded = 0
            with archive_path.open("wb") as output:
                for chunk in response.iter_content(1024 * 1024):
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > MAX_DOWNLOAD_BYTES:
                        raise RuntimeError("The release download is unexpectedly large.")
                    output.write(chunk)
        except requests.RequestException as error:
            raise RuntimeError(f"Couldn't download the latest release: {error}") from error
        finally:
            if response is not None:
                response.close()

        actual_sha256 = _file_hash(archive_path)
        if actual_sha256 != expected_sha256:
            raise RuntimeError(
                "The release archive checksum did not match GitHub's published SHA-256; "
                "the update was not installed."
            )
        source_root = _safe_extract(archive_path, temporary / "source")
        managed = _managed_paths(source_root, install_root)
        _apply_release(source_root, install_root, managed, version=tag)
    return tag


def install_latest(install_root: str | os.PathLike[str]) -> tuple[bool, str]:
    """Compatibility helper: check for and install GitHub's latest release."""
    release = check_latest(install_root)
    if not release["update_available"]:
        return False, release["latest_version"]
    return True, install_release(install_root, release)


_EXTRA_SECRETS = ("GOOGLE_CALENDAR_GMAIL_OAUTH_TOKEN",)


def _whisper_cache_dirs() -> list[Path]:
    """Speech models faster-whisper downloaded for her (other apps' models stay)."""
    try:
        from huggingface_hub.constants import HF_HUB_CACHE
        hub = Path(HF_HUB_CACHE)
    except Exception:
        hub = Path.home() / ".cache" / "huggingface" / "hub"
    return sorted(hub.glob("models--Systran--faster-whisper-*")) if hub.is_dir() else []


def _uninstall_script(pid: int, install_root: Path) -> str:
    root = str(install_root).replace("%", "%%")
    uninstaller = next(iter(sorted(install_root.glob("unins*.exe"))), None)
    startup = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup/Alyssa.lnk"
    lines = [
        "@echo off",
        "chcp 65001 >nul",
        "set waited=0",
        # ping sleeps; timeout fails at once in a windowless script and spun the loop.
        ":wait",
        f'tasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul || goto closed',
        "if %waited% geq 15 goto closed",
        "set /a waited+=1",
        "ping -n 2 127.0.0.1 >nul",
        "goto wait",
        ":closed",
        # Anything of hers still running (a hung exit, a helper) would keep files locked.
        "taskkill /f /t /im Alyssa.exe >nul 2>&1",
    ]
    if uninstaller is not None:
        name = str(uninstaller).replace("%", "%%")
        lines += [
            # The normal uninstall window, so it also clears shortcuts and the
            # Apps list entry. It hands off to a temp copy and returns at once,
            # so wait until it has deleted itself before removing leftovers.
            f'start "" "{name}"',
            "set waited=0",
            ":uninstalling",
            f'if not exist "{name}" goto remove_rest',
            # Still there after 10 minutes: the uninstall was cancelled, keep everything.
            "if %waited% geq 600 goto done",
            "set /a waited+=1",
            "ping -n 2 127.0.0.1 >nul",
            "goto uninstalling",
        ]
    lines += [
        ":remove_rest",
        f'del /f /q "{startup}" 2>nul',
        "set tries=0",
        ":remove",
        f'rmdir /s /q "{root}" 2>nul',
        f'if not exist "{root}" goto done',
        "if %tries% geq 30 goto done",
        "set /a tries+=1",
        "ping -n 2 127.0.0.1 >nul",
        "goto remove",
        ":done",
        'del "%~f0"',
    ]
    return "\r\n".join(lines) + "\r\n"


def _check_install_root(root: Path) -> None:
    # Never point rmdir at a drive, home folder or anything that isn't her install.
    if (
        root == Path(root.anchor)
        or root == Path.home()
        or not (root / "Alyssa.exe").is_file()
        or not (root / "config.py").is_file()
    ):
        raise RuntimeError(f"{root} doesn't look like Alyssa's install folder; nothing was removed.")


def uninstall_cleanup() -> None:
    """Remove what lives outside her folder: saved API keys and speech models.

    Run by Alyssa-Setup's uninstaller (Alyssa.exe --uninstall-cleanup) and by
    the in-app Uninstall button."""
    import credential_store

    for name in (*credential_store.SECRET_ENV_VARS, *_EXTRA_SECRETS):
        try:
            credential_store.clear_secret(name)
        except Exception as error:
            print(f"uninstall: couldn't clear {name}: {error}")
    for directory in _whisper_cache_dirs():
        shutil.rmtree(directory, ignore_errors=True)


def uninstall(install_root: str | os.PathLike[str]) -> None:
    """Remove Alyssa completely: saved API keys, downloaded speech models and her
    whole install folder, memories and settings included. Opens the uninstaller
    when she was installed with Alyssa-Setup. A script waits for this process to
    exit first, so call os._exit() right after."""
    root = Path(install_root).resolve()
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        raise RuntimeError(
            "Uninstall works for the installed Windows app. "
            "For a source checkout, delete its folder yourself."
        )
    _check_install_root(root)
    has_uninstaller = next(iter(sorted(root.glob("unins*.exe"))), None) is not None
    if not has_uninstaller:
        # Portable install: no unins000.exe prompt to cancel, so clear external state now.
        # Installer-based installs run `Alyssa.exe --uninstall-cleanup` from [UninstallRun]
        # only after the user confirms the uninstall dialog.
        uninstall_cleanup()

    fd, script = tempfile.mkstemp(prefix="alyssa-uninstall-", suffix=".bat")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(_uninstall_script(os.getpid(), root))
    subprocess.Popen(
        ["cmd.exe", "/c", script],
        cwd=tempfile.gettempdir(),  # cmd can't delete the folder it's sitting in
        creationflags=_DETACHED,
        close_fds=True,
        env=_detached_env(),
    )
