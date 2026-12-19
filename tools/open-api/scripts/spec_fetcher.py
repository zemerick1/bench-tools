#!/usr/bin/env python3
"""Fetch OpenAPI specs from Aruba's ReadMe-hosted developer hub.

Each ReadMe project publishes one or more uploaded OpenAPI definitions.
This script writes **each definition as its own file** under
``tools/open-api/source/`` and records provenance in ``source/index.json``.

It does not merge MRT + Config and does not resolve ``$ref``s. Those are
the old CentralMind behaviors; the docs pipeline splits per-definition
source files instead.

Usage::

    python spec_fetcher.py
    python spec_fetcher.py --central-only
    python spec_fetcher.py --source-dir /tmp/oas-source
"""

from __future__ import annotations

import html as _html
import json
import logging
import re
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx

from oasutil import slugify

logger = logging.getLogger(__name__)

HUB = "https://developer.arubanetworks.com"

# "slug" is the ReadMe project path. "api" / "variant" decide the
# source/ directory layout (variant is only used when one API has
# multiple ReadMe projects, i.e. Central MRT vs Config).
PROJECTS: list[dict[str, Any]] = [
    {
        "slug": "new-central",
        "api": "aruba-central",
        "variant": "mrt",
        "label": "Central MRT",
        "central": True,
    },
    {
        "slug": "new-central-config",
        "api": "aruba-central",
        "variant": "config",
        "label": "Central Config",
        "central": True,
    },
    {"slug": "uxi", "api": "uxi", "variant": None, "label": "UXI", "central": False},
    {"slug": "cppm", "api": "clearpass", "variant": None, "label": "ClearPass", "central": False},
    {"slug": "aoscx", "api": "aos-cx", "variant": None, "label": "AOS-CX", "central": False},
]

# Direct OpenAPI URLs (not on the HPE ReadMe hub). Same source/ layout as hub files.
REMOTE_SPECS: list[dict[str, Any]] = [
    {
        "api": "mist",
        "label": "Mist",
        "url": "https://raw.githubusercontent.com/mistsys/mist_openapi/refs/heads/master/mist.openapi.json",
        "filename": "mist.json",
        "central": False,
    },
]

_SSR_PROPS_RE = re.compile(r'<script id="ssr-props"[^>]*>(.*?)</script>', re.DOTALL)
_MD_JSON_FENCE_RE = re.compile(r"```json[^\n]*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_CATEGORY_RE = re.compile(r"/categories/reference/([^/?#]+)")
_README_REGISTRY = "https://dash.readme.com/api/v1/api-registry"

_UA = "Mozilla/5.0 (compatible; bench-tools-oas-sync/1.0)"
_TIMEOUT = 60
_RETRIES = 3
_RATE_RETRIES = 6
_RETRY_BACKOFF = 3
_RETRY_AFTER_CAP = 60
_MD_WORKERS = 4

_ssl_verify: ssl.SSLContext | bool = True

TOOL_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE_DIR = TOOL_ROOT / "source"
LOCAL_SOURCE_DIR = TOOL_ROOT / "local"


def _is_cert_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        text = str(cur)
        if "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _disable_ssl_verify(reason: BaseException) -> None:
    """Stop checking certificates after a proxy intercept rejects the chain.

    GitHub-hosted runners verify normally. A local Zscaler re-sign fails
    Python's trust store even when the bytes are the public spec, so the
    rest of that run proceeds without certificate checks.
    """
    global _ssl_verify  # noqa: PLW0603
    if _ssl_verify is False:
        return
    logger.warning("SSL verification failed (%s); continuing without certificate checks", reason)
    _ssl_verify = False


def _configure_ssl_verify(*, no_verify: bool = False) -> None:
    """Prefer the system CA store so corporate TLS proxies work locally."""
    global _ssl_verify  # noqa: PLW0603

    if no_verify:
        logger.warning("SSL verification DISABLED (--no-ssl-verify)")
        _ssl_verify = False
        return

    try:
        ctx = ssl.create_default_context()
        if ctx.get_ca_certs():
            logger.debug("Using system SSL cert store (%d CA certs)", len(ctx.get_ca_certs()))
            _ssl_verify = ctx
            return
    except Exception:
        pass

    logger.debug("Using certifi CA bundle (system cert store unavailable)")
    _ssl_verify = True


def _status_code(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _retry_delay(attempt: int, exc: Exception) -> int:
    """Seconds to wait. Numeric Retry-After wins; otherwise exponential backoff."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    raw = ""
    if headers is not None:
        raw = str(headers.get("Retry-After") or "").strip()
    if raw.isdigit():
        return min(int(raw), _RETRY_AFTER_CAP)
    return min(_RETRY_BACKOFF * (2 ** (attempt - 1)), _RETRY_AFTER_CAP)


def _http_get(url: str) -> bytes:
    global _ssl_verify  # noqa: PLW0603
    last_exc: Exception | None = None
    attempt = 1
    limit = _RETRIES
    while attempt <= limit:
        try:
            resp = httpx.get(
                url,
                headers={"User-Agent": _UA},
                timeout=_TIMEOUT,
                follow_redirects=True,
                verify=_ssl_verify,
            )
            status = resp.status_code
            if status == 404:
                resp.raise_for_status()
            if status == 429 or status >= 500:
                limit = _RATE_RETRIES
                resp.raise_for_status()
            resp.raise_for_status()
            return resp.content
        except (httpx.HTTPError, TimeoutError) as exc:
            last_exc = exc
            status = _status_code(exc)
            if status == 404:
                raise RuntimeError(f"GET failed (404): {url}") from exc
            if _ssl_verify is not False and _is_cert_error(exc):
                _disable_ssl_verify(exc)
                continue
            if status == 429 or (status is not None and status >= 500):
                limit = _RATE_RETRIES
            if attempt < limit:
                if status == 429 or (status is not None and status >= 500):
                    wait = _retry_delay(attempt, exc)
                else:
                    wait = _RETRY_BACKOFF * attempt
                logger.warning("  attempt %d failed (%s), retrying in %ds…", attempt, exc, wait)
                time.sleep(wait)
            attempt += 1
    raise RuntimeError(f"GET failed after {limit} attempts: {url} ({last_exc})")


def _looks_like_oas(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and bool(obj.get("openapi") or obj.get("swagger"))
        and isinstance(obj.get("paths"), dict)
        and len(obj["paths"]) > 0
    )


def _parse_ssr_props(slug: str) -> dict[str, Any]:
    logger.info("  fetching %s/%s/reference …", HUB, slug)
    page = _http_get(f"{HUB}/{slug}/reference").decode("utf-8", "replace")
    match = _SSR_PROPS_RE.search(page)
    if not match:
        raise RuntimeError(f"no ssr-props on {HUB}/{slug}/reference (portal structure changed?)")
    try:
        return json.loads(_html.unescape(match.group(1).strip()))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{slug}: ssr-props JSON did not parse ({exc})") from exc


def _registry_list(node: Any) -> list[Any]:
    if not isinstance(node, dict):
        return []
    regs = node.get("apiRegistries")
    if isinstance(regs, list) and regs:
        return regs
    return []


def registry_entries(props: dict[str, Any]) -> list[Any]:
    """Filename/uuid rows for the version the reference page rendered.

    Older hubs stored these on ``context.project.stable``. That object is now
    only ``{"version": "<id>"}``. The rows live on the rendered version, which
    is also ``context.project.child.stable``.
    """
    context = props.get("context") if isinstance(props.get("context"), dict) else {}
    project = context.get("project") if isinstance(context.get("project"), dict) else {}
    child = project.get("child") if isinstance(project.get("child"), dict) else {}
    candidates = (
        props.get("version"),
        context.get("version"),
        child.get("stable") if isinstance(child, dict) else None,
        project.get("stable"),
    )
    for node in candidates:
        regs = _registry_list(node)
        if regs:
            return regs
    return []


def specs_from_ssr_props(props: dict[str, Any]) -> list[dict[str, str]]:
    """Current OpenAPI uploads as ``[{filename, uuid}]``.

    ``apiDefinitions`` is the set ReadMe is serving. ``apiRegistries`` is only
    the uuid map, and on Central it also keeps every historical upload. Joining
    the two keeps the current files and leaves the old revisions out.
    """
    api_defs = props.get("apiDefinitions") or []
    uuid_by_file: dict[str, str] = {}
    for reg in registry_entries(props):
        if not isinstance(reg, dict):
            continue
        filename, uuid = reg.get("filename"), reg.get("uuid")
        if filename and uuid:
            uuid_by_file[filename] = str(uuid)

    specs: list[dict[str, str]] = []
    seen: set[str] = set()
    skipped: list[str] = []
    for definition in api_defs:
        if not isinstance(definition, dict):
            continue
        # ReadMe labels OAS 3 uploads "openapi" and OAS 2 uploads "swagger".
        # ClearPass 6.14 is the latter. Other upload types are not specs.
        if definition.get("type") not in (None, "openapi", "swagger"):
            continue
        filename = definition.get("filename")
        if not filename or filename in seen:
            continue
        uuid = uuid_by_file.get(filename) or definition.get("uuid")
        if not uuid:
            skipped.append(str(filename))
            continue
        seen.add(filename)
        specs.append({"filename": filename, "uuid": str(uuid)})
    if skipped:
        logger.warning(
            "  %d OpenAPI definition(s) had no registry uuid and were skipped: %s",
            len(skipped),
            ", ".join(skipped),
        )
    return specs


def discover_specs(slug: str) -> list[dict[str, str]]:
    """Discover the current branch's OpenAPI specs as ``[{filename, uuid}]``."""
    props = _parse_ssr_props(slug)
    specs = specs_from_ssr_props(props)
    if not specs:
        types = sorted(
            {
                str(item.get("type"))
                for item in (props.get("apiDefinitions") or [])
                if isinstance(item, dict) and item.get("type")
            }
        )
        raise RuntimeError(
            f"{slug}: no OpenAPI definitions with a registry uuid "
            f"(apiDefinitions={len(props.get('apiDefinitions') or [])}, "
            f"registries={len(registry_entries(props))}, types={types or ['none']})"
        )
    return specs


def fetch_spec(uuid: str) -> dict[str, Any] | None:
    raw = _http_get(f"{_README_REGISTRY}/{uuid}")
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return obj if _looks_like_oas(obj) else None


def category_title_from_uri(uri: str) -> str:
    """Title encoded after ``/categories/reference/`` in a sidebar category URI."""
    if not isinstance(uri, str):
        return ""
    match = _CATEGORY_RE.search(uri)
    if not match:
        return ""
    return unquote(match.group(1))


def sidebar_endpoints(props: dict[str, Any]) -> list[dict[str, str]]:
    """Endpoint pages from ``ssr-props`` sidebar, in document order.

    Each item is ``{"slug", "category"}`` where category is the URL-decoded
    reference category title (the uploaded-definition grouping).
    """
    found: list[dict[str, str]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        if node.get("type") == "endpoint":
            page_slug = node.get("slug")
            if page_slug:
                found.append(
                    {
                        "slug": str(page_slug),
                        "category": category_title_from_uri(str(node.get("category") or "")),
                    }
                )
        pages = node.get("pages")
        if isinstance(pages, list):
            walk(pages)

    walk(props.get("sidebar"))
    return found


def openapi_definitions(props: dict[str, Any]) -> list[dict[str, str]]:
    """Current openapi/swagger uploads as ``[{filename, uuid}]``.

    ``uuid`` is the registry id when ReadMe still publishes one, else ``""``.
    Definitions are not dropped for a missing uuid: the hub no longer serves
    the registry download, and the id is only provenance.
    """
    uuid_by_file: dict[str, str] = {}
    for reg in registry_entries(props):
        if not isinstance(reg, dict):
            continue
        filename, uuid = reg.get("filename"), reg.get("uuid")
        if filename and uuid:
            uuid_by_file[str(filename)] = str(uuid)

    specs: list[dict[str, str]] = []
    seen: set[str] = set()
    for definition in props.get("apiDefinitions") or []:
        if not isinstance(definition, dict):
            continue
        if definition.get("type") not in ("openapi", "swagger"):
            continue
        filename = definition.get("filename")
        if not filename or filename in seen:
            continue
        seen.add(filename)
        uuid = uuid_by_file.get(filename) or definition.get("uuid") or ""
        specs.append({"filename": str(filename), "uuid": str(uuid) if uuid else ""})
    return specs


def definition_for_category(category: str, filenames: list[str]) -> str | None:
    """Map a sidebar category title to one uploaded definition filename.

    A project with a single OpenAPI definition uses that file. Otherwise
    ``slugify(category)`` must equal a filename stem, or match exactly one
    stem that starts with ``slugify(category) + "-"`` (numeric suffix).
    """
    names = [name for name in filenames if name]
    if len(names) == 1:
        return names[0]
    target = slugify(category)
    exact = [name for name in names if Path(name).stem == target]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None
    prefix = target + "-"
    prefixed = [name for name in names if Path(name).stem.startswith(prefix)]
    if len(prefixed) == 1:
        return prefixed[0]
    return None


def oas_from_markdown(text: str) -> dict[str, Any] | None:
    """First fenced ```json block that is an OpenAPI document, or None."""
    for match in _MD_JSON_FENCE_RE.finditer(text or ""):
        try:
            obj = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if _looks_like_oas(obj):
            return obj
    return None


def _keep_first(bucket: dict[str, Any], key: str, value: Any, label: str) -> None:
    if key not in bucket:
        bucket[key] = value
        return
    if bucket[key] != value:
        logger.warning("  keeping first %s; a later fragment disagreed", label)


def merge_oas_fragments(fragments: list[dict[str, Any]]) -> dict[str, Any]:
    """Union one-operation OpenAPI documents into one definition.

    Paths are merged per method, components per section, tags by name.
    The first fragment wins ``openapi`` / ``swagger``, ``info``, ``servers``,
    and top-level ``security``. A later disagreement on the same path method
    or component keeps the first value and logs a warning.
    """
    merged: dict[str, Any] = {}
    paths: dict[str, Any] = {}
    components: dict[str, Any] = {}
    tags: list[Any] = []
    tag_names: set[str] = set()

    for frag in fragments:
        if not isinstance(frag, dict):
            continue
        for key in ("openapi", "swagger", "info", "servers", "security"):
            value = frag.get(key)
            if key not in merged and value not in (None, "", [], {}):
                merged[key] = value
        for path, item in (frag.get("paths") or {}).items():
            if not isinstance(item, dict):
                continue
            dest = paths.setdefault(path, {})
            for method, operation in item.items():
                _keep_first(dest, method, operation, f"{method.upper()} {path}")
        for section, items in (frag.get("components") or {}).items():
            if not isinstance(items, dict):
                _keep_first(components, section, items, f"components.{section}")
                continue
            bucket = components.get(section)
            if bucket is None:
                components[section] = {}
                bucket = components[section]
            if not isinstance(bucket, dict):
                continue
            for name, value in items.items():
                _keep_first(bucket, name, value, f"components.{section}.{name}")
        for tag in frag.get("tags") or []:
            if isinstance(tag, dict):
                name = tag.get("name")
                if name and name not in tag_names:
                    tag_names.add(name)
                    tags.append(tag)
            elif isinstance(tag, str) and tag not in tag_names:
                tag_names.add(tag)
                tags.append({"name": tag})

    if tags:
        merged["tags"] = tags
    merged["paths"] = paths
    if components:
        merged["components"] = components
    return merged


def _pages_by_definition(slug: str, props: dict[str, Any]) -> tuple[list[dict[str, str]], dict[str, list[str]]]:
    definitions = openapi_definitions(props)
    if not definitions:
        types = sorted(
            {
                str(item.get("type"))
                for item in (props.get("apiDefinitions") or [])
                if isinstance(item, dict) and item.get("type")
            }
        )
        raise RuntimeError(
            f"{slug}: no openapi/swagger definitions "
            f"(apiDefinitions={len(props.get('apiDefinitions') or [])}, types={types or ['none']})"
        )
    filenames = [item["filename"] for item in definitions]
    grouped: dict[str, list[str]] = {}
    for endpoint in sidebar_endpoints(props):
        filename = definition_for_category(endpoint["category"], filenames)
        if not filename:
            raise RuntimeError(
                f"{slug}: category {endpoint['category']!r} "
                f"(page {endpoint['slug']}) did not match an OpenAPI definition"
            )
        pages = grouped.setdefault(filename, [])
        pages.append(endpoint["slug"])
    for filename, pages in grouped.items():
        if not pages:
            raise RuntimeError(f"{slug}: {filename} matched a category but has no endpoint pages")
    return definitions, grouped


def _fetch_markdown_specs(slug: str, page_slugs: list[str]) -> list[dict[str, Any]]:
    def load(page_slug: str) -> dict[str, Any]:
        url = f"{HUB}/{slug}/reference/{page_slug}.md"
        text = _http_get(url).decode("utf-8", "replace")
        spec = oas_from_markdown(text)
        if spec is None:
            raise RuntimeError(f"{slug}: {page_slug}.md did not contain an OpenAPI document")
        return spec

    workers = min(_MD_WORKERS, len(page_slugs))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(load, page_slugs))


def fetch_all_specs_for_project(slug: str) -> list[dict[str, Any]]:
    """Rebuild each uploaded definition from public reference ``.md`` pages.

    Returns ``[{filename, uuid, spec}, ...]``. The ReadMe api-registry
    download returns 404 for these projects, so each endpoint page's fenced
    OpenAPI document is merged back into the definition it belongs to.
    """
    props = _parse_ssr_props(slug)
    definitions, grouped = _pages_by_definition(slug, props)
    logger.info(
        "  discovered %d definition(s), %d with reference pages, for '%s'",
        len(definitions),
        len(grouped),
        slug,
    )

    specs: list[dict[str, Any]] = []
    for entry in definitions:
        filename = entry["filename"]
        pages = grouped.get(filename) or []
        if not pages:
            logger.warning(
                "  skipping %s: no sidebar reference pages, so it cannot be rebuilt from markdown",
                filename,
            )
            continue
        logger.info("  rebuilding %s from %d reference page(s)", filename, len(pages))
        fragments = _fetch_markdown_specs(slug, pages)
        spec = merge_oas_fragments(fragments)
        if not _looks_like_oas(spec):
            raise RuntimeError(f"{slug}: merged {filename} is not an OpenAPI document")
        path_count = len(spec.get("paths") or {})
        title = (spec.get("info") or {}).get("title", "?")
        logger.info("    ✓ %s — %d paths", title, path_count)
        specs.append({"filename": filename, "uuid": entry.get("uuid") or "", "spec": spec})
    return specs


def _definition_slug(filename: str, spec: dict[str, Any], used: set[str]) -> str:
    stem = Path(filename).stem if filename else ""
    candidate = slugify(stem) if stem else ""
    if not candidate:
        title = (spec.get("info") or {}).get("title") or "untitled"
        candidate = slugify(title)
    if candidate not in used:
        return candidate
    suffix = 2
    while f"{candidate}-{suffix}" in used:
        suffix += 1
    return f"{candidate}-{suffix}"


def _relpath_for(project: dict[str, Any], file_slug: str) -> str:
    api = project["api"]
    variant = project.get("variant")
    if variant:
        return f"{api}/{variant}/{file_slug}.json"
    return f"{api}/{file_slug}.json"


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def fetch_project(project: dict[str, Any], source_dir: Path) -> list[dict[str, Any]]:
    """Fetch one ReadMe project. Returns index entries (may be empty on failure)."""
    slug = project["slug"]
    logger.info("── %s (%s) ──", project["label"], slug)
    try:
        fetched = fetch_all_specs_for_project(slug)
    except Exception as exc:
        logger.error("  ✗ %s: %s", slug, exc)
        return []

    if not fetched:
        logger.warning("  ✗ %s: no valid specs", slug)
        return []

    entries: list[dict[str, Any]] = []
    used_slugs: set[str] = set()
    for item in fetched:
        spec = item["spec"]
        file_slug = _definition_slug(item["filename"], spec, used_slugs)
        used_slugs.add(file_slug)
        relpath = _relpath_for(project, file_slug)
        dest = source_dir / relpath
        _write_json(dest, spec)

        info = spec.get("info") or {}
        size = dest.stat().st_size
        logger.info(
            "  ✓ Wrote %s — %d paths (%.2f MB)",
            relpath,
            len(spec.get("paths") or {}),
            size / (1024 * 1024),
        )
        entries.append(
            {
                "path": relpath,
                "api": project["api"],
                "variant": project.get("variant"),
                "source_stem": file_slug,
                "slug": slug,
                "label": project["label"],
                "filename": item["filename"],
                "uuid": item["uuid"],
                "title": info.get("title") or project["label"],
                "version": info.get("version") or "",
                "paths": len(spec.get("paths") or {}),
                "bytes": size,
            }
        )
    return entries


def fetch_remote_spec(remote: dict[str, Any], source_dir: Path) -> list[dict[str, Any]]:
    """Download one OpenAPI document from a raw URL into source/."""
    label = remote["label"]
    url = remote["url"]
    logger.info("── %s (url) ──", label)
    try:
        raw = _http_get(url)
        spec = json.loads(raw)
    except Exception as exc:
        logger.error("  ✗ %s: %s", label, exc)
        return []
    if not _looks_like_oas(spec):
        logger.error("  ✗ %s: URL did not return a valid OpenAPI document", label)
        return []

    file_slug = Path(remote["filename"]).stem
    relpath = _relpath_for(remote, file_slug)
    dest = source_dir / relpath
    _write_json(dest, spec)
    info = spec.get("info") or {}
    size = dest.stat().st_size
    logger.info(
        "  ✓ Wrote %s — %d paths (%.2f MB)",
        relpath,
        len(spec.get("paths") or {}),
        size / (1024 * 1024),
    )
    return [
        {
            "path": relpath,
            "api": remote["api"],
            "variant": remote.get("variant"),
            "source_stem": file_slug,
            "slug": "",
            "label": label,
            "filename": remote["filename"],
            "uuid": "",
            "title": info.get("title") or label,
            "version": info.get("version") or "",
            "paths": len(spec.get("paths") or {}),
            "bytes": size,
            "url": url,
        }
    ]


def seed_local_sources(source_dir: Path, local_dir: Path | None = None) -> int:
    """Copy committed ``local/`` specs into gitignored ``source/``.

    Hub fetches never see SDC / Axis. CI has no leftover ``source/``,
    so those platforms only survive a scheduled run if they live here.
    """
    root = local_dir or LOCAL_SOURCE_DIR
    if not root.is_dir():
        return 0
    copied = 0
    for path in sorted(root.rglob("*.json")):
        rel = path.relative_to(root)
        dest = source_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(path.read_bytes())
        copied += 1
        logger.info("  seeded local/%s", rel.as_posix())
    return copied


def local_source_entry(source_dir: Path, rel: str) -> dict[str, Any]:
    """Index metadata for a spec dropped into source/ by hand."""
    path = source_dir / rel
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        spec = {}
    info = spec.get("info") if isinstance(spec, dict) else {}
    if not isinstance(info, dict):
        info = {}
    parts = Path(rel).parts
    return {
        "path": rel,
        "api": parts[0],
        "variant": parts[1] if len(parts) == 3 else None,
        "source_stem": path.stem,
        "slug": "",
        "label": info.get("title") or parts[0],
        "filename": path.name,
        "uuid": "",
        "title": info.get("title") or path.stem,
        "version": info.get("version") or "",
        "paths": len(spec.get("paths") or {}) if isinstance(spec, dict) else 0,
        "bytes": path.stat().st_size if path.exists() else 0,
        "local": True,
    }


def merge_local_source_files(source_dir: Path, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep hand-dropped specs (axis/sdc, …) when rewriting index.json."""
    known = {entry.get("path") for entry in files}
    for path in sorted(source_dir.rglob("*.json")):
        if path.name == "index.json" or path.name.endswith(".meta.json"):
            continue
        rel = path.relative_to(source_dir).as_posix()
        if rel in known:
            continue
        files.append(local_source_entry(source_dir, rel))
    files.sort(key=lambda entry: entry.get("path") or "")
    return files


def fetch_all_specs(
    source_dir: Path,
    *,
    central_only: bool = False,
    apis: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch configured specs into *source_dir* and write ``index.json``."""
    wanted_apis = set(apis or [])
    files: list[dict[str, Any]] = []
    failures: list[str] = []

    seed_local_sources(source_dir)

    for project in PROJECTS:
        if central_only and not project["central"]:
            continue
        if wanted_apis and project["api"] not in wanted_apis:
            continue
        entries = fetch_project(project, source_dir)
        if not entries:
            failures.append(project["slug"])
        files.extend(entries)

    for remote in REMOTE_SPECS:
        if central_only:
            continue
        if wanted_apis and remote["api"] not in wanted_apis:
            continue
        entries = fetch_remote_spec(remote, source_dir)
        if not entries:
            failures.append(remote["api"])
        files.extend(entries)

    files = merge_local_source_files(source_dir, files)
    index = {
        "fetchedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "files": files,
        "failures": failures,
    }
    _write_json(source_dir / "index.json", index)

    if not files:
        raise RuntimeError("No OpenAPI specs fetched — refusing to write an empty source tree")
    if failures:
        raise RuntimeError(
            "Fetch failed for: " + ", ".join(failures) + " — refusing a partial source tree"
        )

    return index


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Fetch OpenAPI specs from Aruba's developer hub (one file per definition).",
    )
    parser.add_argument(
        "--central-only",
        action="store_true",
        help="Only fetch Central (MRT + Config) specs.",
    )
    parser.add_argument(
        "--api",
        action="append",
        dest="apis",
        help="Limit to this api id (repeatable): aruba-central, clearpass, aos-cx, uxi, mist.",
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=None,
        help=f"Output directory (default: {DEFAULT_SOURCE_DIR}).",
    )
    parser.add_argument(
        "--no-ssl-verify",
        "--no-verify-ssl",
        action="store_true",
        dest="no_ssl_verify",
        help="Disable SSL certificate verification (corporate proxy workaround).",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging.")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    _configure_ssl_verify(no_verify=args.no_ssl_verify)
    source_dir = args.source_dir or DEFAULT_SOURCE_DIR
    logger.info("Source output directory: %s", source_dir)

    try:
        index = fetch_all_specs(
            source_dir,
            central_only=args.central_only,
            apis=args.apis,
        )
    except Exception as exc:
        logger.error("Fatal: %s", exc, exc_info=True)
        return 1

    print("\n" + "═" * 60)
    print("  Spec Fetch Summary")
    print("═" * 60)
    for entry in index["files"]:
        mb = entry["bytes"] / (1024 * 1024)
        print(f"  {entry['path']:50s}  {mb:6.2f} MB  {entry['paths']:5d} paths")
    if index["failures"]:
        print(f"\n  Failed projects: {', '.join(index['failures'])}")
    print("═" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
