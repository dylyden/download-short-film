"""
Toon.Space Provider Adapter for Download Short Film V18+.

Enumerates Toon.Space series/movie detail pages (`/t/<slug>`, `/toon/<slug>`, `/movie/<slug>`, `/movies/<slug>`, `/p/<documentId>`)
and player pages (`/m/<toonDocumentId>/<movieDocumentId>/<index>` and `/v/<toonDocumentId>/<shortDocumentId>/<index>`):
- Resolves series metadata from `https://master.toonspace.io/api/toons` while keeping `Episodes` (`episodesCount`),
  `Anime` (`shortsCount`, `?tab=video`), and `Movies` (`moviesCount`, `?tab=movies`) strictly separated.
- Traverses all pages, offsets, or cursors on `/movies` (or `/shorts`) using server-reported pagination metadata
  (`page`/`pageSize`/`pageCount`/`total`, `start`/`offset`/`limit`, and `nextCursor`/`nextPage`/`next` links),
  adapting automatically when the server enforces a smaller page size (such as 5) and halting safely on empty
  or repeating pages.
- Preserves every valid movie record, deduplicating strictly by stable movie ID (`documentId`, fallback `id`),
  while keeping all discovered records selectable even when upstream redacts `video.url` for unentitled requests.
- Forwards caller `Authorization` / `Cookie` session headers cleanly for both catalogue scans and stream resolution.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

logger = logging.getLogger("toonspace_provider")

# ==============================================================================
# CONSTANTS & CONFIGURATION
# ==============================================================================

API_BASE = "https://master.toonspace.io/api"
ALLOWED_SITE_HOSTS = frozenset({"toon.space", "www.toon.space"})
ALLOWED_API_HOST = "master.toonspace.io"
ALLOWED_CDN_HOST = "toonspace-static.fra1.cdn.digitaloceanspaces.com"
ALLOWED_MEDIA_HOSTS = frozenset({
    "toonspace-static.fra1.cdn.digitaloceanspaces.com",
    "toonspace-static.fra1.digitaloceanspaces.com",
})
ALLOWED_SIGNED_QUERY_KEYS = frozenset({
    "x-amz-algorithm",
    "x-amz-credential",
    "x-amz-date",
    "x-amz-expires",
    "x-amz-signedheaders",
    "x-amz-signature",
    "x-amz-security-token",
    "expires",
    "exp",
    "signature",
    "sig",
    "token",
    "policy",
    "key-pair-id",
})
TOONSPACE_WEB_ORIGIN = "https://toon.space"

USER_AGENT = "ToonSpace-Admin-Reference-Tool/1.0 (local authorized metadata/export utility)"
REQUEST_TIMEOUT = 25
DOWNLOAD_TIMEOUT = 60
MAX_METADATA_BYTES = 8 * 1024 * 1024
EPISODE_PAGE_SIZE = 100
MAX_EPISODE_PAGES = 500
MAX_DOWNLOAD_SELECTION = 50000

_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
_DOC_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_JWT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_EMBEDDED_JWT_RE = re.compile(r"(eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,})")
_TOKEN_COOKIE_KEYS = frozenset({
    "_ts_token",
    "capacitorstorage._ts_token",
    "jwt",
    "token",
    "access_token",
    "auth_token",
    "toonspace_token",
})


# ==============================================================================
# EXCEPTIONS
# ==============================================================================

class ToonSpaceError(Exception):
    """Base exception for Toon.Space provider operations."""


class ProviderError(ToonSpaceError):
    """Reference-compatible provider error."""


class ToonSpaceURLValidationError(ProviderError):
    """Raised when a URL or identifier does not match expected Toon.Space patterns."""


class ToonSpaceAPIError(ProviderError):
    """Raised when Toon.Space metadata API communication fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        response_body: str = "",
        endpoint: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body
        self.endpoint = endpoint


class ToonSpaceDownloadError(ProviderError):
    """Raised when episode media validation or CDN download fails."""

    def __init__(
        self,
        display_message: str,
        *,
        error_code: str = "download_failed",
        http_status: Optional[int] = None,
        http_response: str = "",
        retryable: bool = False,
    ) -> None:
        super().__init__(display_message)
        self.display_message = display_message
        self.error_code = error_code
        self.http_status = http_status
        self.http_response = http_response
        self.retryable = retryable


@dataclass(frozen=True)
class ParsedToonSpaceURL:
    original_url: str
    canonical_url: str
    lookup_value: str
    lookup_kind: str  # "slug" | "documentId"
    route_type: str
    toon_document_id: Optional[str] = None
    url_slug: Optional[str] = None
    episode_document_id: Optional[str] = None
    episode_index: Optional[int] = None
    content_kind: str = "movie"
    explicit_kind: bool = False
    requested_tab: Optional[str] = None


# ==============================================================================
# CORE HELPERS
# ==============================================================================

def clean_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _optional_nonneg_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    text = clean_text(value)
    if not text:
        return None
    try:
        parsed = int(text)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _unquote_token(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        val = val[1:-1].strip()
    return val


def _parse_session_blob(raw_blob: str) -> Tuple[str, str]:
    """Return `(bearer_header_value, sanitized_cookie_header_value)` from a raw session/cookie input."""
    cleaned = _unquote_token(raw_blob)
    if not cleaned or cleaned.lower() == "cf_clearance=":
        return "", ""

    if cleaned.lower().startswith("authorization:"):
        cleaned = _unquote_token(cleaned.split(":", 1)[1])

    if cleaned.startswith("{") and cleaned.endswith("}"):
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, Mapping):
                for json_key in ("jwt", "token", "access_token", "accessToken", "value", "_ts_token"):
                    cand = _unquote_token(clean_text(obj.get(json_key)))
                    if cand:
                        if cand.lower().startswith("bearer "):
                            return cand, ""
                        if _JWT_RE.fullmatch(cand):
                            return f"Bearer {cand}", ""
        except Exception:
            pass

    if cleaned.lower().startswith("bearer "):
        tok = _unquote_token(cleaned[7:])
        return (f"Bearer {tok}" if tok else ""), ""

    if _JWT_RE.fullmatch(cleaned):
        return f"Bearer {cleaned}", ""

    detected_bearer = ""
    kept_cookies: List[str] = []
    for segment in cleaned.split(";"):
        part = segment.strip()
        if not part:
            continue
        if "=" in part:
            c_key, c_val = part.split("=", 1)
            c_key_clean = c_key.strip()
            c_val_clean = _unquote_token(c_val)
            if not c_val_clean and c_key_clean.lower() == "cf_clearance":
                continue
            if c_key_clean.lower() == "authorization":
                if c_val_clean.lower().startswith("bearer "):
                    detected_bearer = detected_bearer or c_val_clean
                elif _JWT_RE.fullmatch(c_val_clean):
                    detected_bearer = detected_bearer or f"Bearer {c_val_clean}"
                continue
            if c_key_clean.lower() in _TOKEN_COOKIE_KEYS:
                if c_val_clean.lower().startswith("bearer "):
                    detected_bearer = detected_bearer or c_val_clean
                elif _JWT_RE.fullmatch(c_val_clean):
                    detected_bearer = detected_bearer or f"Bearer {c_val_clean}"
            elif not detected_bearer:
                m_jwt = _EMBEDDED_JWT_RE.fullmatch(c_val_clean)
                if m_jwt:
                    detected_bearer = f"Bearer {m_jwt.group(1)}"
            if c_key_clean and c_val_clean:
                kept_cookies.append(f"{c_key_clean}={c_val_clean}")
        else:
            bare = _unquote_token(part)
            if bare.lower().startswith("bearer "):
                tok = _unquote_token(bare[7:])
                if tok:
                    detected_bearer = detected_bearer or f"Bearer {tok}"
            elif _JWT_RE.fullmatch(bare):
                detected_bearer = detected_bearer or f"Bearer {bare}"

    if not detected_bearer:
        m_any = _EMBEDDED_JWT_RE.search(cleaned)
        if m_any:
            detected_bearer = f"Bearer {m_any.group(1)}"

    return detected_bearer, "; ".join(kept_cookies)


def _extract_auth_headers(request_headers: Optional[Mapping[str, str]]) -> Dict[str, str]:
    if not request_headers or not isinstance(request_headers, Mapping):
        return {}
    extracted: Dict[str, str] = {}
    auth_raw = ""
    session_override_raw = ""
    cookie_raw = ""
    ua_raw = ""

    for raw_key, raw_val in request_headers.items():
        if not isinstance(raw_key, str) or raw_val is None:
            continue
        key_lower = raw_key.strip().lower()
        val_clean = str(raw_val).strip()
        if not val_clean:
            continue
        if key_lower in ("authorization", "x-toonspace-authorization"):
            auth_raw = val_clean
        elif key_lower in ("x-toonspace-session", "x-toonspace-cookie"):
            session_override_raw = val_clean
        elif key_lower == "cookie":
            cookie_raw = val_clean
        elif key_lower == "x-toonspace-user-agent":
            ua_raw = val_clean

    bearer_out = ""
    cookie_parts: List[str] = []

    if auth_raw:
        b_auth, c_auth = _parse_session_blob(auth_raw)
        if b_auth:
            bearer_out = b_auth
        else:
            unq = _unquote_token(auth_raw)
            if unq.lower().startswith("authorization:"):
                unq = _unquote_token(unq.split(":", 1)[1])
            bearer_out = unq if unq.lower().startswith("bearer ") else f"Bearer {unq}"
        if c_auth:
            cookie_parts.append(c_auth)

    for source_blob in (session_override_raw, cookie_raw):
        if not source_blob:
            continue
        b_cand, c_cand = _parse_session_blob(source_blob)
        if b_cand and not bearer_out:
            bearer_out = b_cand
        if c_cand:
            cookie_parts.append(c_cand)

    if bearer_out:
        extracted["Authorization"] = bearer_out
    if cookie_parts:
        dedup_cookies: List[str] = []
        seen_pairs: set[str] = set()
        for grp in cookie_parts:
            for seg in grp.split(";"):
                s_clean = seg.strip()
                if s_clean and s_clean not in seen_pairs:
                    seen_pairs.add(s_clean)
                    dedup_cookies.append(s_clean)
        if dedup_cookies:
            extracted["Cookie"] = "; ".join(dedup_cookies)
    if ua_raw:
        extracted["User-Agent"] = ua_raw
    return extracted


extract_toonspace_auth_headers = _extract_auth_headers


def _auth_cache_fingerprint(auth_headers: Mapping[str, str]) -> str:
    cred_items = [
        f"{k.lower()}={v}"
        for k, v in sorted(auth_headers.items())
        if k.lower() in ("authorization", "cookie") and v
    ]
    if not cred_items:
        return "public"
    canonical = "|".join(cred_items)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def build_media_download_headers(
    video_url: str,
    request_headers: Optional[Mapping[str, str]] = None,
    *,
    user_agent: Optional[str] = None,
) -> Dict[str, str]:
    """Build headers for the actual MP4/HLS download, preserving session auth without S3 SigV4 conflict."""
    auth_headers = _extract_auth_headers(request_headers)
    effective_ua = (
        clean_text(user_agent)
        or clean_text(auth_headers.get("User-Agent"))
        or clean_text((request_headers or {}).get("User-Agent") if isinstance(request_headers, Mapping) else "")
        or USER_AGENT
    )
    dl_headers: Dict[str, str] = {
        "User-Agent": effective_ua,
        "Accept": "video/mp4,application/vnd.apple.mpegurl,*/*",
        "Origin": TOONSPACE_WEB_ORIGIN,
        "Referer": f"{TOONSPACE_WEB_ORIGIN}/",
    }
    if "Cookie" in auth_headers:
        dl_headers["Cookie"] = auth_headers["Cookie"]

    parsed_qs = {k.lower() for k in parse_qs(urlparse(clean_text(video_url)).query, keep_blank_values=True)}
    has_sigv4_query = bool(parsed_qs & {"x-amz-signature", "x-amz-algorithm", "x-amz-credential", "awsaccesskeyid"})
    if "Authorization" in auth_headers and not has_sigv4_query:
        dl_headers["Authorization"] = auth_headers["Authorization"]
    return dl_headers


def _data_list(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    for key in ("data", "items", "results"):
        if key in payload:
            raw = payload.get(key)
            if isinstance(raw, dict):
                if any(sub_k in raw for sub_k in ("items", "results", "data")) and "documentId" not in raw and "id" not in raw:
                    for sub_key in ("items", "results", "data"):
                        sub_val = raw.get(sub_key)
                        if isinstance(sub_val, list):
                            return [item for item in sub_val if isinstance(item, dict)]
                return [raw]
            if isinstance(raw, list):
                return [item for item in raw if isinstance(item, dict)]
            if raw is None:
                return []
    return []


def image_url(record: Mapping[str, Any], *, prefer_movie_poster: bool = False) -> str:
    field_order = (
        ("imageMovie", "image", "poster", "cover")
        if prefer_movie_poster
        else ("image", "imageMovie", "poster", "cover")
    )
    for field_name in field_order:
        image = record.get(field_name)
        if isinstance(image, Mapping):
            url = clean_text(image.get("url"))
            if url:
                return url
    return ""


def _record_stable_id(item: Mapping[str, Any]) -> str:
    doc_id = clean_text(item.get("documentId") or item.get("document_id"))
    if doc_id:
        return f"doc:{doc_id}"
    raw_id = item.get("id")
    if raw_id is not None and clean_text(raw_id) != "":
        return f"id:{clean_text(raw_id)}"
    idx = clean_text(item.get("index"))
    title = clean_text(item.get("title"))
    released = clean_text(item.get("releasedAt") or item.get("createdAt"))
    return f"anon:{idx}:{title}:{released}"


def is_signed_media_url_expired(raw_url: str, *, now: Optional[datetime] = None) -> Tuple[bool, Optional[str]]:
    parsed = urlparse(clean_text(raw_url))
    if not parsed.query:
        return False, None
    qs = {k.lower(): v[0] for k, v in parse_qs(parsed.query).items() if v}
    ref_now = now or datetime.now(timezone.utc)

    amz_date = qs.get("x-amz-date")
    amz_expires = qs.get("x-amz-expires")
    if amz_date and amz_expires:
        try:
            issued_at = datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            ttl_sec = int(amz_expires)
            exp_dt = datetime.fromtimestamp(issued_at.timestamp() + ttl_sec, tz=timezone.utc)
            if ref_now >= exp_dt:
                return True, exp_dt.isoformat()
        except (ValueError, OSError):
            pass

    for exp_key in ("expires", "exp"):
        raw_exp = qs.get(exp_key)
        if raw_exp and raw_exp.isdigit():
            try:
                exp_dt = datetime.fromtimestamp(int(raw_exp), tz=timezone.utc)
                if ref_now >= exp_dt:
                    return True, exp_dt.isoformat()
            except (ValueError, OSError):
                pass
    return False, None


def classify_http_download_failure(
    status_code: int,
    response_body: str = "",
    *,
    media_url: str = "",
) -> ToonSpaceDownloadError:
    body_snippet = clean_text(response_body)[:500]
    if media_url:
        expired, exp_iso = is_signed_media_url_expired(media_url)
        if expired and status_code in (401, 403):
            suffix = f" ({exp_iso})" if exp_iso else ""
            return ToonSpaceDownloadError(
                f"Signed URL expired{suffix} — retry to request a fresh playback URL.",
                error_code="expired_signed_url",
                http_status=status_code,
                http_response=body_snippet,
                retryable=True,
            )
    if status_code == 401:
        return ToonSpaceDownloadError(
            "CDN returned HTTP 401.",
            error_code="http_401",
            http_status=401,
            http_response=body_snippet,
            retryable=False,
        )
    if status_code == 403:
        return ToonSpaceDownloadError(
            "CDN returned HTTP 403.",
            error_code="http_403",
            http_status=403,
            http_response=body_snippet,
            retryable=False,
        )
    if status_code == 404:
        return ToonSpaceDownloadError(
            "Media file not found (HTTP 404).",
            error_code="media_not_found",
            http_status=404,
            http_response=body_snippet,
            retryable=False,
        )
    return ToonSpaceDownloadError(
        f"CDN returned HTTP {status_code}.",
        error_code=f"http_{status_code}",
        http_status=status_code,
        http_response=body_snippet,
        retryable=status_code >= 500,
    )


def parse_toon_url(raw_url: str) -> Tuple[str, str, str]:
    """Return (lookup_value, lookup_kind, canonical_url)."""
    parsed = ToonSpaceProvider.parse_url(raw_url)
    return parsed.lookup_value, parsed.lookup_kind, parsed.canonical_url


def http_json(
    url: str,
    *,
    timeout: int = REQUEST_TIMEOUT,
    http_get: Optional[Callable[..., Any]] = None,
    extra_headers: Optional[Mapping[str, str]] = None,
    allowed_api_host: str = ALLOWED_API_HOST,
) -> Dict[str, Any]:
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != allowed_api_host.lower():
        raise ToonSpaceAPIError("Blocked a request to an unexpected API host.", endpoint=parsed.path)

    headers: Dict[str, str] = {
        "Accept": "application/json",
        "Origin": TOONSPACE_WEB_ORIGIN,
        "Referer": f"{TOONSPACE_WEB_ORIGIN}/",
        "User-Agent": USER_AGENT,
    }
    if extra_headers:
        headers.update(_extract_auth_headers(extra_headers))

    if http_get is not None:
        try:
            resp = http_get(url, headers=headers, timeout=timeout)
        except Exception as exc:
            raise ToonSpaceAPIError(
                f"Could not reach the Toon.Space API: {exc}.",
                status_code=None,
                response_body=str(exc),
                endpoint=parsed.path,
            ) from exc
        status_code = getattr(resp, "status_code", None)
        raw_bytes = getattr(resp, "content", b"")
        if isinstance(raw_bytes, (bytes, bytearray)) and len(raw_bytes) > MAX_METADATA_BYTES:
            raise ToonSpaceAPIError("The metadata response exceeded the size limit.", endpoint=parsed.path)
        if status_code != 200:
            body_text = ""
            try:
                body_text = resp.text[:500]
            except Exception:
                body_text = ""
            raise ToonSpaceAPIError(
                f"Metadata API returned HTTP {status_code}.",
                status_code=int(status_code) if status_code is not None else None,
                response_body=body_text,
                endpoint=parsed.path,
            )
        try:
            parsed_json = resp.json()
        except Exception as exc:
            raise ToonSpaceAPIError(
                "The API returned invalid JSON.",
                status_code=200,
                endpoint=parsed.path,
            ) from exc
        if not isinstance(parsed_json, dict):
            raise ToonSpaceAPIError("The API returned an unexpected response format.", endpoint=parsed.path)
        return parsed_json

    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=timeout) as response:
            body = response.read(MAX_METADATA_BYTES + 1)
            if len(body) > MAX_METADATA_BYTES:
                raise ToonSpaceAPIError("The metadata response exceeded the size limit.", endpoint=parsed.path)
            if response.status != 200:
                raise ToonSpaceAPIError(
                    f"Metadata API returned HTTP {response.status}.",
                    status_code=int(response.status),
                    endpoint=parsed.path,
                )
    except HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(500).decode("utf-8", errors="replace")
        except Exception:
            err_body = ""
        raise ToonSpaceAPIError(
            f"Metadata API returned HTTP {exc.code}.",
            status_code=int(exc.code),
            response_body=err_body,
            endpoint=parsed.path,
        ) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ToonSpaceAPIError(
            f"Could not reach the Toon.Space API: {exc}.",
            status_code=None,
            response_body=str(exc),
            endpoint=parsed.path,
        ) from exc

    try:
        parsed_json = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ToonSpaceAPIError("The API returned invalid JSON.", status_code=200, endpoint=parsed.path) from exc
    if not isinstance(parsed_json, dict):
        raise ToonSpaceAPIError("The API returned an unexpected response format.", endpoint=parsed.path)
    return parsed_json


def validate_media_url(
    raw_url: Any,
    *,
    allowed_cdn_host: str = ALLOWED_CDN_HOST,
    allow_signed_query: bool = True,
) -> str:
    """Validate returned video URLs against official Toon.Space CDN /v2 or /private/v2 prefixes."""
    url = clean_text(raw_url)
    if not url:
        raise ToonSpaceURLValidationError("Media URL is empty.")
    parsed = urlparse(url)
    host_lower = (parsed.hostname or "").lower()
    permitted_hosts = {allowed_cdn_host.lower()} | ALLOWED_MEDIA_HOSTS
    if parsed.scheme != "https" or host_lower not in permitted_hosts:
        raise ToonSpaceURLValidationError("A media URL did not match the expected Toon.Space CDN pattern.")
    if parsed.fragment:
        raise ToonSpaceURLValidationError("A media URL must not contain a fragment.")
    if not (parsed.path.startswith("/v2/") or parsed.path.startswith("/private/v2/")):
        raise ToonSpaceURLValidationError("A media URL did not match the expected Toon.Space /v2/ path.")
    lower_path = parsed.path.lower()
    if not (lower_path.endswith(".mp4") or lower_path.endswith(".m3u8")):
        raise ToonSpaceURLValidationError("The media item is not an MP4 or HLS video.")
    if ".." in parsed.path.split("/"):
        raise ToonSpaceURLValidationError("A media URL path contained invalid traversal segments.")
    if parsed.query:
        if not allow_signed_query:
            raise ToonSpaceURLValidationError("Unexpected query string on unsigned media URL.")
        qs_keys = {k.lower() for k in parse_qs(parsed.query, keep_blank_values=True)}
        if not qs_keys or not qs_keys.issubset(ALLOWED_SIGNED_QUERY_KEYS):
            raise ToonSpaceURLValidationError("A media URL contained unexpected query parameters.")
    return url


def resolve_toon(
    lookup_value: str,
    lookup_kind: str = "slug",
    *,
    api_base: str = API_BASE,
    timeout: int = REQUEST_TIMEOUT,
    http_get: Optional[Callable[..., Any]] = None,
    request_headers: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    cleaned_lookup = clean_text(lookup_value)
    if not cleaned_lookup:
        raise ToonSpaceURLValidationError("Lookup value cannot be empty.")

    base = api_base.rstrip("/")
    api_host = urlparse(base).hostname or ALLOWED_API_HOST
    filter_field = "urlSlug" if lookup_kind == "slug" else "documentId"
    params = {
        f"filters[{filter_field}][$eq]": cleaned_lookup,
        "pagination[page]": "1",
        "pagination[pageSize]": "1",
        "populate[image][fields][0]": "url",
        "populate[imageMovie][fields][0]": "url",
    }
    url = f"{base}/toons?{urlencode(params)}"
    payload = http_json(
        url,
        timeout=timeout,
        http_get=http_get,
        extra_headers=request_headers,
        allowed_api_host=api_host,
    )
    records = _data_list(payload)
    if not records:
        hidden_params = dict(params)
        hidden_params["hidden"] = "true"
        hidden_url = f"{base}/toons?{urlencode(hidden_params)}"
        payload = http_json(
            hidden_url,
            timeout=timeout,
            http_get=http_get,
            extra_headers=request_headers,
            allowed_api_host=api_host,
        )
        records = _data_list(payload)
    if not records:
        raise ToonSpaceAPIError(
            f"No Toon.Space series was found for {lookup_kind} '{cleaned_lookup}'.",
            status_code=404,
            endpoint="/toons",
        )
    toon = records[0]
    document_id = clean_text(toon.get("documentId"))
    if not document_id:
        raise ToonSpaceAPIError("The series metadata did not include a documentId.", endpoint="/toons")
    return toon


@dataclass(frozen=True)
class _PaginationSnapshot:
    total: Optional[int]
    page_count: Optional[int]
    page_size: Optional[int]
    current_page: Optional[int]
    offset: Optional[int]
    offset_param_style: str
    has_more: Optional[bool]
    has_cursor_semantics: bool
    next_cursor: Optional[str]
    next_page: Optional[int]
    next_url: Optional[str]


def _extract_pagination_snapshot(
    payload: Mapping[str, Any],
    *,
    api_base: str,
) -> _PaginationSnapshot:
    meta = payload.get("meta") if isinstance(payload.get("meta"), Mapping) else {}
    meta_pag = meta.get("pagination") if isinstance(meta.get("pagination"), Mapping) else {}
    top_pag = payload.get("pagination") if isinstance(payload.get("pagination"), Mapping) else {}
    links = payload.get("links") if isinstance(payload.get("links"), Mapping) else {}
    meta_links = meta.get("links") if isinstance(meta.get("links"), Mapping) else {}

    pag_sources: Tuple[Mapping[str, Any], ...] = (meta_pag, top_pag, meta, payload)

    total: Optional[int] = None
    for src in pag_sources:
        for key in ("total", "totalCount", "total_count"):
            val = _optional_nonneg_int(src.get(key))
            if val is not None:
                total = val
                break
        if total is not None:
            break
    if total is None:
        for src in (meta_pag, top_pag, meta):
            val = _optional_nonneg_int(src.get("count"))
            if val is not None:
                total = val
                break
        if total is None and "count" in payload and not any(k in payload for k in ("page", "pageSize")):
            val = _optional_nonneg_int(payload.get("count"))
            if val is not None:
                total = val

    page_count: Optional[int] = None
    for src in pag_sources:
        for key in ("pageCount", "page_count", "totalPages", "total_pages", "pages"):
            val = _optional_nonneg_int(src.get(key))
            if val is not None:
                page_count = val
                break
        if page_count is not None:
            break

    page_size: Optional[int] = None
    for src in pag_sources:
        for key in ("pageSize", "page_size", "perPage", "per_page", "limit"):
            val = _optional_nonneg_int(src.get(key))
            if val is not None and val > 0:
                page_size = val
                break
        if page_size is not None:
            break

    current_page: Optional[int] = None
    for src in (meta_pag, top_pag, meta, payload):
        for key in ("page", "currentPage", "current_page"):
            val = _optional_nonneg_int(src.get(key))
            if val is not None and val > 0:
                current_page = val
                break
        if current_page is not None:
            break

    offset: Optional[int] = None
    offset_param_style = "start"
    for src in (meta_pag, top_pag, meta, payload):
        for key in ("start", "offset"):
            if key in src:
                val = _optional_nonneg_int(src.get(key))
                if val is not None:
                    offset = val
                    offset_param_style = key
                    break
        if offset is not None:
            break

    has_more: Optional[bool] = None
    for src in (meta_pag, top_pag, meta, payload):
        for key in ("hasMore", "has_more", "hasNextPage", "has_next_page", "has_next"):
            raw_hm = src.get(key)
            if isinstance(raw_hm, bool):
                has_more = raw_hm
                break
        if has_more is not None:
            break

    has_cursor_semantics = False
    next_cursor: Optional[str] = None
    cursor_keys = ("nextCursor", "next_cursor", "endCursor", "end_cursor")
    for src in (meta_pag, top_pag, meta, payload):
        for key in cursor_keys:
            if key in src:
                has_cursor_semantics = True
                cand = clean_text(src.get(key))
                if cand and has_more is not False:
                    next_cursor = cand
                    break
        if next_cursor is not None:
            break

    next_page: Optional[int] = None
    for src in (meta_pag, top_pag, meta, payload):
        for key in ("nextPage", "next_page"):
            if key in src:
                val = _optional_nonneg_int(src.get(key))
                if val is not None and val > 0:
                    next_page = val
                    break
        if next_page is not None:
            break

    next_url: Optional[str] = None
    for link_src in (links, meta_links, meta_pag, top_pag, meta, payload):
        if "next" in link_src:
            raw_next = link_src.get("next")
            if raw_next is None or raw_next is False:
                has_cursor_semantics = has_cursor_semantics or ("next" in link_src and link_src is not payload)
                continue
            if isinstance(raw_next, int) and raw_next > 0:
                next_page = next_page or raw_next
                continue
            if isinstance(raw_next, str):
                cand = raw_next.strip()
                if not cand:
                    continue
                if cand.startswith(("https://", "http://", "/")):
                    resolved = urljoin(api_base.rstrip("/") + "/", cand.lstrip("/")) if not cand.startswith(("https://", "http://")) else cand
                    if cand.startswith("/api/"):
                        parsed_base = urlparse(api_base)
                        resolved = f"{parsed_base.scheme}://{parsed_base.netloc}{cand}"
                    elif cand.startswith("/"):
                        resolved = f"{api_base.rstrip('/')}{cand}"
                    next_url = resolved
                    has_cursor_semantics = True
                    break
                if cand.isdigit() and int(cand) > 0:
                    next_page = next_page or int(cand)
                else:
                    next_cursor = next_cursor or cand
                    has_cursor_semantics = True
                    break

    return _PaginationSnapshot(
        total=total,
        page_count=page_count,
        page_size=page_size,
        current_page=current_page,
        offset=offset,
        offset_param_style=offset_param_style,
        has_more=has_more,
        has_cursor_semantics=has_cursor_semantics,
        next_cursor=next_cursor,
        next_page=next_page,
        next_url=next_url,
    )


def normalize_episodes(
    payload: Mapping[str, Any],
    free_count: int,
    *,
    slug: str = "",
    content_kind: str = "movie",
    allowed_cdn_host: str = ALLOWED_CDN_HOST,
    authenticated: bool = False,
) -> List[Dict[str, Any]]:
    raw_items = _data_list(payload)
    if not raw_items:
        return []

    safe_free_count = max(0, int(free_count or 0))
    label_prefix = "Movie" if content_kind == "movie" else ("Short" if content_kind == "short" else "Episode")

    indexed_entries: List[Tuple[Optional[int], int, Dict[str, Any]]] = []
    max_explicit_index = 0
    for order_pos, item in enumerate(raw_items):
        raw_idx = item.get("index")
        parsed_idx: Optional[int] = None
        if raw_idx is not None and not isinstance(raw_idx, bool):
            try:
                candidate_idx = int(raw_idx)
                if candidate_idx >= 1:
                    parsed_idx = candidate_idx
                    max_explicit_index = max(max_explicit_index, candidate_idx)
            except (TypeError, ValueError):
                parsed_idx = None
        indexed_entries.append((parsed_idx, order_pos, item))

    indexed_entries.sort(
        key=lambda entry: (
            0 if entry[0] is not None else 1,
            entry[0] if entry[0] is not None else 0,
            _optional_nonneg_int(entry[2].get("id")) or 0,
            entry[1],
        )
    )

    result: List[Dict[str, Any]] = []
    assigned_indices: set[int] = set()
    next_fallback_index = max_explicit_index + 1

    for parsed_idx, _order_pos, item in indexed_entries:
        if parsed_idx is not None and parsed_idx not in assigned_indices:
            episode_index = parsed_idx
        else:
            while next_fallback_index in assigned_indices or next_fallback_index < 1:
                next_fallback_index += 1
            episode_index = next_fallback_index
            next_fallback_index += 1
        assigned_indices.add(episode_index)

        video = item.get("video") if isinstance(item.get("video"), Mapping) else {}
        pages = item.get("pages") if isinstance(item.get("pages"), list) else []
        raw_video_url = clean_text(video.get("url") or item.get("videoUrl") or item.get("url"))
        video_id = video.get("id")
        video_doc_id = clean_text(video.get("documentId"))
        has_page_urls = bool(
            content_kind == "episode"
            and any(isinstance(p, Mapping) and clean_text(p.get("url")) for p in pages)
        )
        has_video_meta = bool(raw_video_url or video_id is not None or video_doc_id or has_page_urls)

        media_available = False
        entitlement_blocked = False
        media_problem = ""
        validated_url = ""
        if content_kind == "episode":
            media_available = has_page_urls
            if not has_page_urls:
                entitlement_blocked = authenticated
                media_problem = (
                    "Upstream authorization/entitlement required: authenticated /api/episodes returned empty pages"
                    if authenticated
                    else "Episode pages unavailable"
                )
        elif raw_video_url:
            try:
                validated_url = validate_media_url(
                    raw_video_url,
                    allowed_cdn_host=allowed_cdn_host,
                    allow_signed_query=True,
                )
                media_available = True
            except ProviderError as exc:
                media_problem = str(exc)
        else:
            entitlement_blocked = authenticated
            media_problem = (
                f"Upstream authorization/entitlement required: authenticated /{content_kind}s returned video.url=null"
                if authenticated
                else "Media URL unavailable"
            )

        is_free = episode_index <= safe_free_count
        access_tier = "Free" if is_free else "Premium"
        movie_id = item.get("id")
        doc_id = clean_text(item.get("documentId") or item.get("document_id"))
        ep_title = clean_text(item.get("title"), f"{label_prefix} {episode_index}")
        release_date = clean_text(item.get("releasedAt") or item.get("publishedAt"))
        thumb = image_url(item)

        result.append({
            "ep": episode_index,
            "index": episode_index,
            "raw_index": item.get("index"),
            "id": movie_id,
            "movieId": movie_id,
            "document_id": doc_id,
            "documentId": doc_id,
            "vid": doc_id or str(movie_id if movie_id is not None else episode_index),
            "title": ep_title,
            "releaseDate": release_date,
            "released_at": release_date or None,
            "thumbnail": thumb,
            "videoId": video_id,
            "video_id": video_id,
            "videoDocumentId": video_doc_id,
            "video_document_id": video_doc_id,
            "hasVideoMetadata": has_video_meta,
            "has_video_metadata": has_video_meta,
            "mediaAvailable": media_available,
            "media_available": media_available,
            "mediaProblem": media_problem,
            "media_problem": media_problem,
            "entitlementBlocked": entitlement_blocked,
            "entitlement_blocked": entitlement_blocked,
            "is_free": is_free,
            "is_premium": not is_free,
            "access_tier": "free" if is_free else "premium",
            "accessTier": access_tier,
            "videoUrl": validated_url if media_available else "",
            "url": validated_url if media_available else "",
            "downloadable": media_available,
            "selectable": True,
            "content_kind": content_kind,
            "slug": slug,
        })

    result.sort(key=lambda e: (e["index"], _optional_nonneg_int(e["movieId"]) or 0))
    return result


def fetch_episodes(
    toon_document_id: str,
    free_count: int,
    *,
    collection_endpoint: str = "/movies",
    slug: str = "",
    api_base: str = API_BASE,
    page_size: int = EPISODE_PAGE_SIZE,
    max_pages: int = MAX_EPISODE_PAGES,
    timeout: int = REQUEST_TIMEOUT,
    http_get: Optional[Callable[..., Any]] = None,
    request_headers: Optional[Mapping[str, str]] = None,
    allowed_cdn_host: str = ALLOWED_CDN_HOST,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Enumerate all records for a Toon.Space collection across pages, offsets, or cursors."""
    cleaned_toon_id = clean_text(toon_document_id)
    if not cleaned_toon_id or not _DOC_ID_RE.fullmatch(cleaned_toon_id):
        raise ToonSpaceURLValidationError(f"Invalid Toon.Space series documentId: {toon_document_id!r}")

    requested_page_size = max(1, int(page_size or EPISODE_PAGE_SIZE))
    safety_max_pages = max(1, int(max_pages or MAX_EPISODE_PAGES))
    base = api_base.rstrip("/")
    api_host = urlparse(base).hostname or ALLOWED_API_HOST
    endpoint = collection_endpoint if collection_endpoint.startswith("/") else f"/{collection_endpoint}"
    content_kind = "short" if endpoint.rstrip("/").endswith("shorts") else (
        "episode" if endpoint.rstrip("/").endswith("episodes") else "movie"
    )

    auth_headers = _extract_auth_headers(request_headers)
    has_credentials = bool(auth_headers.get("Authorization") or auth_headers.get("Cookie"))
    records: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    visited_targets: set[str] = set()
    duplicate_count = 0

    page = 1
    next_offset: Optional[int] = None
    offset_style = "start"
    active_cursor: Optional[str] = None
    explicit_next_url: Optional[str] = None

    reported_total: Optional[int] = None
    reported_pages: Optional[int] = None
    effective_page_size: int = requested_page_size
    pages_fetched = 0
    stalled = False

    while pages_fetched < safety_max_pages:
        if explicit_next_url:
            url = explicit_next_url
            explicit_next_url = None
        else:
            params: Dict[str, str] = {
                "filters[toon][documentId][$eq]": cleaned_toon_id,
                "populate[image][fields][0]": "url",
                "sort[0]": "index:asc",
            }
            if content_kind in ("movie", "short"):
                params["populate[video][fields][0]"] = "url"
            else:
                params["populate[pages][fields][0]"] = "url"

            if active_cursor is not None:
                params["pagination[pageSize]"] = str(requested_page_size)
                params["pagination[cursor]"] = active_cursor
                params["cursor"] = active_cursor
            elif next_offset is not None:
                if offset_style == "offset":
                    params["offset"] = str(next_offset)
                    params["limit"] = str(effective_page_size)
                    params["pagination[start]"] = str(next_offset)
                    params["pagination[limit]"] = str(effective_page_size)
                else:
                    params["pagination[start]"] = str(next_offset)
                    params["pagination[limit]"] = str(effective_page_size)
            else:
                params["pagination[page]"] = str(page)
                params["pagination[pageSize]"] = str(requested_page_size)

            url = f"{base}{endpoint}?{urlencode(params)}"

        if url in visited_targets:
            logger.warning(
                "[ToonSpace] Stopping pagination on %s for %s: repeated pagination target %s",
                endpoint,
                slug or cleaned_toon_id,
                url,
            )
            stalled = True
            break
        visited_targets.add(url)

        payload = http_json(
            url,
            timeout=timeout,
            http_get=http_get,
            extra_headers=auth_headers,
            allowed_api_host=api_host,
        )
        page_records = _data_list(payload)
        pages_fetched += 1

        snap = _extract_pagination_snapshot(payload, api_base=base)
        if snap.total is not None:
            reported_total = snap.total if reported_total is None else max(reported_total, snap.total)
        if snap.page_count is not None:
            reported_pages = snap.page_count if reported_pages is None else max(reported_pages, snap.page_count)
        if snap.page_size is not None and snap.page_size > 0:
            effective_page_size = snap.page_size
        elif (
            pages_fetched == 1
            and 0 < len(page_records) < requested_page_size
            and (
                (reported_total is not None and len(page_records) < reported_total)
                or (reported_pages is not None and reported_pages > 1)
                or snap.has_more is True
                or snap.next_cursor is not None
                or snap.next_url is not None
                or snap.next_page is not None
            )
        ):
            effective_page_size = len(page_records)

        added_this_page = 0
        duplicates_this_page = 0
        for item in page_records:
            stable_id = _record_stable_id(item)
            if stable_id in seen_ids:
                duplicate_count += 1
                duplicates_this_page += 1
                continue
            seen_ids.add(stable_id)
            records.append(item)
            added_this_page += 1

        logger.info(
            "[ToonSpace] %s batch #%d (series=%s): raw=%d added=%d dup=%d accumulated=%d "
            "reported_total=%s reported_pages=%s effective_page_size=%d next_cursor=%s",
            endpoint,
            pages_fetched,
            slug or cleaned_toon_id,
            len(page_records),
            added_this_page,
            duplicates_this_page,
            len(records),
            reported_total,
            reported_pages,
            effective_page_size,
            bool(snap.next_cursor or snap.next_url),
        )

        if not page_records:
            break

        if pages_fetched > 1 and added_this_page == 0 and not snap.next_url and not snap.next_cursor:
            logger.warning(
                "[ToonSpace] Pagination stalled on %s (series=%s) at batch #%d: 0 new unique records returned.",
                endpoint,
                slug or cleaned_toon_id,
                pages_fetched,
            )
            stalled = True
            break

        if snap.next_url and snap.next_url not in visited_targets:
            explicit_next_url = snap.next_url
            active_cursor = None
            continue

        if snap.next_cursor and f"cursor:{snap.next_cursor}" not in visited_targets:
            visited_targets.add(f"cursor:{snap.next_cursor}")
            active_cursor = snap.next_cursor
            continue

        active_cursor = None

        if snap.has_more is False:
            break

        if snap.has_cursor_semantics and not snap.next_cursor and not snap.next_url and snap.next_page is None:
            if reported_total is None or len(records) >= reported_total:
                break

        current_page_num = snap.current_page if snap.current_page is not None else page

        if reported_pages is not None and reported_pages > 0 and current_page_num >= reported_pages:
            if reported_total is None or len(records) >= reported_total:
                break

        if reported_total is not None and len(records) >= reported_total and snap.has_more is not True:
            break

        if (
            snap.has_more is not True
            and snap.next_page is None
            and reported_pages is None
            and (reported_total is None or len(records) >= reported_total)
            and len(page_records) < effective_page_size
        ):
            break

        if snap.offset is not None and snap.current_page is None and reported_pages is None:
            next_offset = snap.offset + len(page_records)
            offset_style = snap.offset_param_style
        elif snap.next_page is not None and snap.next_page > page:
            next_offset = None
            page = snap.next_page
        else:
            next_offset = None
            page = current_page_num + 1
            if page <= current_page_num:
                page += 1
    else:
        raise ToonSpaceAPIError(
            f"Episode pagination exceeded the safety limit of {safety_max_pages} pages on {endpoint}.",
            endpoint=endpoint,
        )

    normalized = normalize_episodes(
        {"data": records},
        free_count,
        slug=slug,
        content_kind=content_kind,
        allowed_cdn_host=allowed_cdn_host,
        authenticated=has_credentials,
    )

    discovered_count = len(normalized)
    authoritative_total = reported_total if reported_total is not None else discovered_count
    missing_records = max(0, authoritative_total - discovered_count)

    if missing_records > 0:
        logger.warning(
            "[ToonSpace] Catalogue mismatch on %s (series=%s): reported_total=%d discovered=%d missing=%d duplicates=%d stalled=%s",
            endpoint,
            slug or cleaned_toon_id,
            authoritative_total,
            discovered_count,
            missing_records,
            duplicate_count,
            stalled,
        )

    return normalized, {
        "pagesFetched": pages_fetched,
        "requestedPageSize": requested_page_size,
        "effectivePageSize": effective_page_size,
        "reportedPageCount": reported_pages if reported_pages is not None else (1 if discovered_count > 0 else 0),
        "reportedTotal": authoritative_total,
        "rawReportedTotal": reported_total,
        "discoveredCount": discovered_count,
        "duplicateRecords": duplicate_count,
        "missingRecords": missing_records,
        "complete": missing_records == 0 and not stalled,
    }


def fetch_movies(
    toon_document_id: str,
    free_count: int,
    *,
    slug: str = "",
    api_base: str = API_BASE,
    page_size: int = EPISODE_PAGE_SIZE,
    max_pages: int = MAX_EPISODE_PAGES,
    timeout: int = REQUEST_TIMEOUT,
    http_get: Optional[Callable[..., Any]] = None,
    request_headers: Optional[Mapping[str, str]] = None,
    allowed_cdn_host: str = ALLOWED_CDN_HOST,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Dedicated convenience wrapper that strictly queries the `/movies` collection."""
    return fetch_episodes(
        toon_document_id,
        free_count,
        collection_endpoint="/movies",
        slug=slug,
        api_base=api_base,
        page_size=page_size,
        max_pages=max_pages,
        timeout=timeout,
        http_get=http_get,
        request_headers=request_headers,
        allowed_cdn_host=allowed_cdn_host,
    )


def download_media_file(
    video_url: str,
    destination_path: str | Path,
    *,
    proxy: Optional[str] = None,
    timeout: int = DOWNLOAD_TIMEOUT,
    allowed_cdn_host: str = ALLOWED_CDN_HOST,
    request_headers: Optional[Mapping[str, str]] = None,
    progress_callback: Optional[Callable[[int, Optional[int]], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> int:
    """Download a validated Toon.Space CDN MP4 stream atomically using resolved session headers."""
    validated_url = validate_media_url(video_url, allowed_cdn_host=allowed_cdn_host, allow_signed_query=True)
    destination = Path(destination_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = destination.with_name(destination.name + ".part")

    dl_headers = build_media_download_headers(validated_url, request_headers)
    req = Request(validated_url, headers=dl_headers)
    opener = build_opener(ProxyHandler({"http": proxy, "https": proxy})) if proxy else build_opener()

    total_bytes = 0
    try:
        try:
            response_ctx = opener.open(req, timeout=timeout)
        except HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read(500).decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            raise classify_http_download_failure(exc.code, err_body, media_url=validated_url) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise ToonSpaceDownloadError(
                f"Connection failed: {exc}",
                error_code="connection_failed",
                http_response=str(exc),
                retryable=True,
            ) from exc

        with response_ctx as response, open(temp_path, "wb") as out:
            status_code = getattr(response, "status", 200)
            if status_code != 200:
                raise classify_http_download_failure(int(status_code), media_url=validated_url)

            content_type = response.headers.get("Content-Type", "")
            if "video" not in content_type.lower() and "octet-stream" not in content_type.lower():
                raise ToonSpaceDownloadError(
                    f"Unexpected media content type: {content_type or 'unknown'}.",
                    error_code="unexpected_content_type",
                    http_status=status_code,
                    http_response=content_type,
                    retryable=False,
                )

            content_length = response.headers.get("Content-Length")
            expected = int(content_length) if content_length and content_length.isdigit() else None

            while True:
                if should_cancel and should_cancel():
                    raise ToonSpaceDownloadError(
                        "Cancelled",
                        error_code="cancelled",
                        retryable=False,
                    )
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                total_bytes += len(chunk)
                if progress_callback:
                    progress_callback(total_bytes, expected)

        if expected is not None and total_bytes != expected:
            raise ToonSpaceDownloadError(
                f"Incomplete file: received {total_bytes} of {expected} bytes.",
                error_code="incomplete_download",
                retryable=True,
            )
        if total_bytes == 0:
            raise ToonSpaceDownloadError(
                "The server returned an empty file.",
                error_code="empty_file",
                retryable=True,
            )

        os.replace(temp_path, destination)
        return total_bytes
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


# ==============================================================================
# TOONSPACE PROVIDER ADAPTER
# ==============================================================================

class ToonSpaceProvider:
    """Toon.Space provider adapter for series resolution, full Movies/Shorts enumeration, and CDN stream resolution."""

    PROVIDER_NAME = "toonspace"
    USER_AGENT = USER_AGENT

    def __init__(
        self,
        *,
        api_base: str = API_BASE,
        web_origin: str = TOONSPACE_WEB_ORIGIN,
        cdn_host: str = ALLOWED_CDN_HOST,
        http_get: Optional[Callable[..., Any]] = None,
        timeout: int = REQUEST_TIMEOUT,
        page_size: int = EPISODE_PAGE_SIZE,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.web_origin = web_origin.rstrip("/")
        self.cdn_host = cdn_host
        self.timeout = timeout
        self.page_size = max(1, int(page_size or EPISODE_PAGE_SIZE))
        self._http_get = http_get
        self._series_cache: Dict[str, Dict[str, Any]] = {}
        self._slug_to_doc_id: Dict[str, str] = {}
        self._cache_lock = threading.RLock()

    @classmethod
    def from_env(
        cls,
        *,
        http_get: Optional[Callable[..., Any]] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> "ToonSpaceProvider":
        _ = env
        return cls(http_get=http_get)

    @staticmethod
    def is_toonspace_url(url_or_text: str) -> bool:
        if not isinstance(url_or_text, str) or not url_or_text.strip():
            return False
        candidate = url_or_text.strip()
        if "://" not in candidate and candidate.lower().startswith(("toon.space/", "www.toon.space/")):
            candidate = "https://" + candidate
        try:
            parsed = urlparse(candidate)
        except ValueError:
            return False
        return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in ALLOWED_SITE_HOSTS

    @classmethod
    def parse_url(cls, raw_url: str) -> ParsedToonSpaceURL:
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise ToonSpaceURLValidationError("Enter a Toon.Space movie or series URL.")
        cleaned = raw_url.strip()
        if "://" not in cleaned and cleaned.lower().startswith(("toon.space/", "www.toon.space/")):
            cleaned = "https://" + cleaned
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("https", "http") or (parsed.hostname or "").lower() not in ALLOWED_SITE_HOSTS:
            raise ToonSpaceURLValidationError("Only https://toon.space/ URLs are supported.")

        parts = [p for p in parsed.path.split("/") if p]
        query_map = parse_qs(parsed.query or "", keep_blank_values=True)
        raw_tab = ""
        for key, values in query_map.items():
            if key.lower() == "tab" and values:
                raw_tab = clean_text(values[-1]).lower()
                break

        if len(parts) == 2 and parts[0].lower() in {"t", "toon", "movie", "movies"}:
            route_prefix = parts[0].lower()
            slug = parts[1].strip()
            if not _SLUG_RE.fullmatch(slug):
                raise ToonSpaceURLValidationError("The URL contains an invalid content slug.")

            explicit_kind = False
            requested_tab: Optional[str] = None
            inferred_kind = "movie"

            if route_prefix in {"movie", "movies"}:
                inferred_kind = "movie"
                explicit_kind = True
                requested_tab = "movies"

            if raw_tab in {"movies", "movie"}:
                inferred_kind = "movie"
                explicit_kind = True
                requested_tab = "movies"
            elif raw_tab in {"video", "videos", "shorts", "short", "anime"}:
                inferred_kind = "short"
                explicit_kind = True
                requested_tab = "video" if raw_tab == "video" else "shorts"
            elif raw_tab in {"episodes", "episode", "comic", "comics"}:
                inferred_kind = "episode"
                explicit_kind = True
                requested_tab = "episodes"

            tab_suffix = f"?tab={requested_tab}" if requested_tab else ""
            return ParsedToonSpaceURL(
                original_url=raw_url,
                canonical_url=f"https://toon.space/{parts[0]}/{slug}{tab_suffix}",
                lookup_value=slug,
                lookup_kind="slug",
                route_type="series_slug",
                url_slug=slug,
                content_kind=inferred_kind,
                explicit_kind=explicit_kind,
                requested_tab=requested_tab,
            )

        if len(parts) == 2 and parts[0].lower() == "p":
            toon_document_id = parts[1].strip()
            if not _DOC_ID_RE.fullmatch(toon_document_id):
                raise ToonSpaceURLValidationError("The preview URL contains an invalid series document ID.")
            explicit_kind = False
            requested_tab = None
            inferred_kind = "movie"
            if raw_tab in {"movies", "movie"}:
                inferred_kind = "movie"
                explicit_kind = True
                requested_tab = "movies"
            elif raw_tab in {"video", "videos", "shorts", "short", "anime"}:
                inferred_kind = "short"
                explicit_kind = True
                requested_tab = "video" if raw_tab == "video" else "shorts"
            elif raw_tab in {"episodes", "episode", "comic", "comics"}:
                inferred_kind = "episode"
                explicit_kind = True
                requested_tab = "episodes"
            tab_suffix = f"?tab={requested_tab}" if requested_tab else ""
            return ParsedToonSpaceURL(
                original_url=raw_url,
                canonical_url=f"https://toon.space/p/{toon_document_id}{tab_suffix}",
                lookup_value=toon_document_id,
                lookup_kind="documentId",
                route_type="preview_id",
                toon_document_id=toon_document_id,
                content_kind=inferred_kind,
                explicit_kind=explicit_kind,
                requested_tab=requested_tab,
            )

        if len(parts) >= 3 and parts[0].lower() in {"m", "v", "r"}:
            prefix = parts[0].lower()
            toon_document_id = parts[1].strip()
            movie_document_id = parts[2].strip()
            if not _DOC_ID_RE.fullmatch(toon_document_id):
                raise ToonSpaceURLValidationError("The episode URL contains an invalid series document ID.")
            if not _DOC_ID_RE.fullmatch(movie_document_id):
                raise ToonSpaceURLValidationError("The episode URL contains an invalid movie document ID.")
            episode_index: Optional[int] = None
            if len(parts) >= 4:
                ep_str = parts[3].strip()
                if not ep_str.isdigit() or int(ep_str) < 1:
                    raise ToonSpaceURLValidationError("The episode URL contains an invalid episode index.")
                episode_index = int(ep_str)
            idx_suffix = f"/{episode_index}" if episode_index is not None else ""
            content_kind = "short" if prefix == "v" else ("episode" if prefix == "r" else "movie")
            req_tab = "shorts" if prefix == "v" else ("episodes" if prefix == "r" else "movies")
            return ParsedToonSpaceURL(
                original_url=raw_url,
                canonical_url=f"https://toon.space/{prefix}/{toon_document_id}/{movie_document_id}{idx_suffix}",
                lookup_value=toon_document_id,
                lookup_kind="documentId",
                route_type=content_kind,
                toon_document_id=toon_document_id,
                episode_document_id=movie_document_id,
                episode_index=episode_index,
                content_kind=content_kind,
                explicit_kind=True,
                requested_tab=req_tab,
            )

        raise ToonSpaceURLValidationError(
            "Expected a Toon.Space URL such as /t/culture-shock?tab=movies or /m/<seriesDocumentId>/<episodeDocumentId>/<index>."
        )

    def scan_content(
        self,
        url_or_identifier: str,
        *,
        request_headers: Optional[Mapping[str, str]] = None,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        cleaned_input = clean_text(url_or_identifier)
        if not cleaned_input:
            raise ToonSpaceURLValidationError("Enter a Toon.Space movie or series URL.")

        auth_headers = _extract_auth_headers(request_headers)
        auth_fp = _auth_cache_fingerprint(auth_headers)

        requested_kind = "movie"
        explicit_kind = False
        requested_tab: Optional[str] = None

        if cleaned_input.endswith(":short"):
            cleaned_input = cleaned_input[:-6]
            requested_kind = "short"
            explicit_kind = True
            requested_tab = "shorts"
        elif cleaned_input.endswith(":movie"):
            cleaned_input = cleaned_input[:-6]
            requested_kind = "movie"
            explicit_kind = True
            requested_tab = "movies"
        elif cleaned_input.endswith(":episode"):
            cleaned_input = cleaned_input[:-8]
            requested_kind = "episode"
            explicit_kind = True
            requested_tab = "episodes"

        selected_episode_doc_id: Optional[str] = None
        selected_episode_index: Optional[int] = None
        canonical_url: Optional[str] = None

        if self.is_toonspace_url(cleaned_input):
            parsed = self.parse_url(cleaned_input)
            lookup_value = parsed.lookup_value
            lookup_kind = parsed.lookup_kind
            canonical_url = parsed.canonical_url
            selected_episode_doc_id = parsed.episode_document_id
            selected_episode_index = parsed.episode_index
            if not explicit_kind:
                requested_kind = parsed.content_kind
                explicit_kind = parsed.explicit_kind
                requested_tab = parsed.requested_tab
        elif "-" not in cleaned_input and "_" not in cleaned_input and len(cleaned_input) >= 16 and _DOC_ID_RE.fullmatch(cleaned_input):
            lookup_value = cleaned_input
            lookup_kind = "documentId"
        elif _SLUG_RE.fullmatch(cleaned_input):
            with self._cache_lock:
                mapped_doc = self._slug_to_doc_id.get(cleaned_input)
            if mapped_doc:
                lookup_value = mapped_doc
                lookup_kind = "documentId"
            else:
                lookup_value = cleaned_input
                lookup_kind = "slug"
        else:
            raise ToonSpaceURLValidationError("Expected a Toon.Space URL such as /t/culture-shock?tab=movies.")

        probe_suffix = f":{requested_kind}:explicit={int(explicit_kind)}:{auth_fp}"
        input_cache_key = f"in:{lookup_kind}:{lookup_value}{probe_suffix}"
        if not force_refresh and selected_episode_index is None:
            with self._cache_lock:
                cached = self._series_cache.get(input_cache_key)
                if cached is not None:
                    return dict(cached)

        try:
            toon = resolve_toon(
                lookup_value,
                lookup_kind,
                api_base=self.api_base,
                timeout=self.timeout,
                http_get=self._http_get,
                request_headers=auth_headers,
            )
        except ToonSpaceAPIError:
            if lookup_kind == "slug" and _DOC_ID_RE.fullmatch(lookup_value):
                toon = resolve_toon(
                    lookup_value,
                    "documentId",
                    api_base=self.api_base,
                    timeout=self.timeout,
                    http_get=self._http_get,
                    request_headers=auth_headers,
                )
            else:
                raise

        slug = clean_text(toon.get("urlSlug"), lookup_value)
        toon_id = clean_text(toon.get("documentId"))

        comic_episodes_total = _optional_nonneg_int(toon.get("episodesCount")) or 0
        shorts_total = _optional_nonneg_int(toon.get("shortsCount")) or 0
        movies_total = _optional_nonneg_int(toon.get("moviesCount")) or 0

        if explicit_kind:
            active_kind = requested_kind
        else:
            if requested_kind == "short" or (movies_total == 0 and shorts_total > 0):
                active_kind = "short"
            else:
                active_kind = "movie"

        if active_kind == "episode":
            free_field = "freeEpisodesCount"
            collection_ep = "/episodes"
            toon_collection_total = comic_episodes_total
            series_id = f"{toon_id}:episode"
        elif active_kind == "short":
            free_field = "freeShortsCount"
            collection_ep = "/shorts"
            toon_collection_total = shorts_total
            series_id = f"{toon_id}:short"
        else:
            free_field = "freeMoviesCount"
            collection_ep = "/movies"
            toon_collection_total = movies_total
            series_id = f"{toon_id}:movie" if explicit_kind else toon_id

        free_count = _optional_nonneg_int(toon.get(free_field)) or 0

        logger.info(
            "[ToonSpace] Resolved series '%s' (doc=%s): episodesCount=%d shortsCount=%d moviesCount=%d -> querying %s (explicit=%s)",
            slug,
            toon_id,
            comic_episodes_total,
            shorts_total,
            movies_total,
            collection_ep,
            explicit_kind,
        )

        episodes, pagination_info = fetch_episodes(
            toon_id,
            free_count,
            collection_endpoint=collection_ep,
            slug=slug,
            api_base=self.api_base,
            page_size=self.page_size,
            timeout=self.timeout,
            http_get=self._http_get,
            request_headers=auth_headers,
            allowed_cdn_host=self.cdn_host,
        )

        raw_reported_total = pagination_info.get("rawReportedTotal")
        if raw_reported_total is not None:
            catalogue_total = int(raw_reported_total)
        elif toon_collection_total > 0 or not episodes:
            catalogue_total = toon_collection_total
        else:
            catalogue_total = len(episodes)

        discovered_count = len(episodes)
        duplicate_count = int(pagination_info.get("duplicateRecords", 0) or 0)
        missing_count = max(0, catalogue_total - discovered_count)

        pagination_info = dict(pagination_info)
        pagination_info["toonCatalogueCount"] = toon_collection_total
        pagination_info["catalogueTotal"] = catalogue_total
        pagination_info["reportedTotal"] = catalogue_total
        pagination_info["discoveredCount"] = discovered_count
        pagination_info["missingRecords"] = missing_count
        pagination_info["complete"] = pagination_info.get("complete", True) and missing_count == 0

        if toon_collection_total != catalogue_total:
            logger.warning(
                "[ToonSpace] Series header count vs %s pagination total mismatch for '%s': toon=%d api_total=%d discovered=%d",
                collection_ep,
                slug,
                toon_collection_total,
                catalogue_total,
                discovered_count,
            )

        cover = image_url(toon, prefer_movie_poster=(active_kind == "movie"))
        if not cover:
            for ep in episodes:
                if ep.get("thumbnail"):
                    cover = ep["thumbnail"]
                    break

        if active_kind == "episode":
            tab_query = "?tab=episodes"
        elif active_kind == "short":
            tab_query = f"?tab={requested_tab}" if requested_tab in ("video", "shorts") else "?tab=shorts"
        elif explicit_kind or movies_total > 0:
            tab_query = "?tab=movies"
        else:
            tab_query = ""

        series_url = canonical_url or f"{self.web_origin}/t/{slug}{tab_query}"
        has_credentials = bool(auth_headers.get("Authorization") or auth_headers.get("Cookie"))
        free_count_actual = sum(1 for ep in episodes if ep["accessTier"] == "Free")
        premium_count_actual = sum(1 for ep in episodes if ep["accessTier"] == "Premium")
        ready_count = sum(1 for ep in episodes if ep["mediaAvailable"])
        entitlement_missing = (discovered_count - ready_count) if has_credentials else 0

        if ready_count < discovered_count:
            logger.info(
                "[ToonSpace] '%s' (%s): %d/%d discovered records have direct stream metadata in current auth scope (%s); "
                "%d record(s) have upstream media=null%s.",
                slug,
                collection_ep,
                ready_count,
                discovered_count,
                "authenticated" if has_credentials else "public",
                discovered_count - ready_count,
                " (upstream entitlement/unlock required)" if has_credentials else "",
            )

        content: Dict[str, Any] = {
            "subdomain": self.PROVIDER_NAME,
            "provider": self.PROVIDER_NAME,
            "source": "Toon.Space",
            "id": series_id,
            "toon_id": int(toon.get("id") or 0),
            "toonId": toon.get("id"),
            "document_id": toon_id,
            "documentId": toon_id,
            "content_kind": active_kind,
            "tab": requested_tab or ("shorts" if active_kind == "short" else ("episodes" if active_kind == "episode" else "movies")),
            "collection_endpoint": collection_ep,
            "authenticated": has_credentials,
            "slug": slug,
            "title": clean_text(toon.get("title"), slug.replace("-", " ").title()),
            "description": clean_text(toon.get("description")),
            "cover": cover,
            "cover_url": cover,
            "thumbnail": cover,
            "comic_episodes_count": comic_episodes_total,
            "anime_count": shorts_total,
            "shorts_count": shorts_total,
            "movies_count": movies_total,
            "catalogue_total": catalogue_total,
            "discovered_count": discovered_count,
            "missing_count": missing_count,
            "duplicate_count": duplicate_count,
            "free_episodes_count": free_count,
            "freeEpisodesCount": free_count,
            "free_count": free_count_actual,
            "premium_count": premium_count_actual,
            "ready_count": ready_count,
            "downloadable_count": ready_count,
            "upstream_entitlement_missing_count": entitlement_missing,
            "episodes_count": discovered_count,
            "episodeCount": discovered_count,
            "pagination": pagination_info,
            "selected_episode_document_id": selected_episode_doc_id,
            "selected_episode_index": selected_episode_index,
            "final_url": series_url,
            "url": series_url,
            "episodes": episodes,
        }

        with self._cache_lock:
            self._slug_to_doc_id[slug] = toon_id
            if selected_episode_index is None:
                self._series_cache[f"{series_id}:{auth_fp}"] = content
                self._series_cache[input_cache_key] = content
                slug_cache_key = f"in:slug:{slug}{probe_suffix}"
                doc_cache_key = f"in:documentId:{toon_id}{probe_suffix}"
                self._series_cache[slug_cache_key] = content
                self._series_cache[doc_cache_key] = content

        return dict(content)

    def search_series(
        self,
        query: str,
        limit: int = 20,
        *,
        request_headers: Optional[Mapping[str, str]] = None,
    ) -> List[Dict[str, Any]]:
        cleaned = clean_text(query)
        if not cleaned:
            return []

        capped_limit = max(1, min(int(limit), 50))
        api_host = urlparse(self.api_base).hostname or ALLOWED_API_HOST
        base_params = {
            "filters[title][$containsi]": cleaned,
            "populate[image][fields][0]": "url",
            "populate[imageMovie][fields][0]": "url",
            "pagination[page]": "1",
            "pagination[pageSize]": str(capped_limit),
        }

        merged_rows: List[Dict[str, Any]] = []
        seen_docs: set[str] = set()

        for include_hidden in (False, True):
            params = dict(base_params)
            if include_hidden:
                params["hidden"] = "true"
            url = f"{self.api_base}/toons?{urlencode(params)}"
            try:
                payload = http_json(
                    url,
                    timeout=self.timeout,
                    http_get=self._http_get,
                    extra_headers=request_headers,
                    allowed_api_host=api_host,
                )
            except ToonSpaceAPIError as exc:
                if include_hidden and merged_rows:
                    logger.warning("[ToonSpace] Hidden catalogue search failed for %r: %s", cleaned, exc)
                    break
                raise
            for row in _data_list(payload):
                doc_id = clean_text(row.get("documentId"))
                if not doc_id or doc_id in seen_docs:
                    continue
                seen_docs.add(doc_id)
                merged_rows.append(row)
                if len(merged_rows) >= capped_limit:
                    break
            if len(merged_rows) >= capped_limit:
                break

        results: List[Dict[str, Any]] = []
        for row in merged_rows:
            doc_id = clean_text(row.get("documentId"))
            slug = clean_text(row.get("urlSlug"), doc_id)
            movies_eps = _optional_nonneg_int(row.get("moviesCount")) or 0
            shorts_eps = _optional_nonneg_int(row.get("shortsCount")) or 0
            comic_eps = _optional_nonneg_int(row.get("episodesCount")) or 0

            use_shorts = movies_eps == 0 and shorts_eps > 0
            total_eps = shorts_eps if use_shorts else movies_eps
            free_eps = (_optional_nonneg_int(row.get("freeShortsCount" if use_shorts else "freeMoviesCount")) or 0)
            series_id = f"{doc_id}:short" if use_shorts else doc_id
            tab_suffix = "?tab=video" if use_shorts else ("?tab=movies" if movies_eps > 0 else "")
            cover = image_url(row, prefer_movie_poster=not use_shorts)

            with self._cache_lock:
                self._slug_to_doc_id[slug] = doc_id

            results.append({
                "subdomain": self.PROVIDER_NAME,
                "provider": self.PROVIDER_NAME,
                "id": series_id,
                "toon_id": int(row.get("id") or 0),
                "slug": slug,
                "title": clean_text(row.get("title"), slug),
                "url": f"{self.web_origin}/t/{slug}{tab_suffix}",
                "cover_url": cover,
                "episodes_count": total_eps,
                "movies_count": movies_eps,
                "anime_count": shorts_eps,
                "comic_episodes_count": comic_eps,
                "free_episodes_count": free_eps,
                "premium_episodes_count": max(0, total_eps - free_eps),
            })
        return results

    def _query_single_episode(
        self,
        *,
        toon_document_id: str,
        episode_index: int,
        collection_endpoint: str,
        auth_headers: Mapping[str, str],
    ) -> Optional[Dict[str, Any]]:
        api_host = urlparse(self.api_base).hostname or ALLOWED_API_HOST
        params = {
            "filters[toon][documentId][$eq]": toon_document_id,
            "filters[index][$eq]": str(int(episode_index)),
            "populate[image][fields][0]": "url",
            "populate[video][fields][0]": "url",
            "pagination[page]": "1",
            "pagination[pageSize]": "1",
        }
        url = f"{self.api_base}{collection_endpoint}?{urlencode(params)}"
        payload = http_json(
            url,
            timeout=self.timeout,
            http_get=self._http_get,
            extra_headers=auth_headers,
            allowed_api_host=api_host,
        )
        rows = _data_list(payload)
        for row in rows:
            if _optional_nonneg_int(row.get("index")) == int(episode_index):
                return row
        return rows[0] if len(rows) == 1 and row.get("index") is None else None

    def resolve_download_stream(
        self,
        *,
        toon_id_or_slug: str,
        episode_index: int,
        request_headers: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        """Resolve a validated Toon.Space CDN stream URL for `episode_index`."""
        auth_headers = _extract_auth_headers(request_headers)
        ep_num = int(episode_index)
        content = self.scan_content(toon_id_or_slug, request_headers=auth_headers)
        episodes_by_index = {int(ep["index"]): ep for ep in content.get("episodes", [])}
        ep = episodes_by_index.get(ep_num)

        if ep is None:
            content = self.scan_content(toon_id_or_slug, request_headers=auth_headers, force_refresh=True)
            episodes_by_index = {int(item["index"]): item for item in content.get("episodes", [])}
            ep = episodes_by_index.get(ep_num)

        if ep is None:
            raise ToonSpaceDownloadError(
                f"Episode {ep_num} was not found in this Toon.Space series.",
                error_code="media_not_found",
                http_status=404,
                retryable=False,
            )

        has_credentials = bool(auth_headers.get("Authorization") or auth_headers.get("Cookie"))
        raw_video_url = clean_text(ep.get("videoUrl") or ep.get("url"))
        expired = False
        if raw_video_url:
            expired, _ = is_signed_media_url_expired(raw_video_url)

        if (not raw_video_url or expired) and (has_credentials or expired):
            collection_ep = content.get("collection_endpoint") or (
                "/shorts" if content.get("content_kind") == "short" else "/movies"
            )
            fresh_item = self._query_single_episode(
                toon_document_id=content["documentId"],
                episode_index=ep_num,
                collection_endpoint=collection_ep,
                auth_headers=auth_headers,
            )
            if fresh_item:
                fresh_norm = normalize_episodes(
                    {"data": [fresh_item]},
                    int(content.get("free_episodes_count") or 0),
                    slug=content.get("slug", ""),
                    content_kind=content.get("content_kind", "movie"),
                    allowed_cdn_host=self.cdn_host,
                    authenticated=has_credentials,
                )
                if fresh_norm:
                    ep = fresh_norm[0]
                    raw_video_url = clean_text(ep.get("videoUrl") or ep.get("url"))

        if not ep.get("mediaAvailable") or not raw_video_url:
            problem = clean_text(ep.get("mediaProblem"), "Media URL unavailable")
            err_code = "upstream_entitlement_required" if has_credentials else "missing_media_url"
            raise ToonSpaceDownloadError(
                problem,
                error_code=err_code,
                http_status=403 if has_credentials else None,
                retryable=False,
            )

        expired_after, exp_iso = is_signed_media_url_expired(raw_video_url)
        if expired_after:
            suffix = f" ({exp_iso})" if exp_iso else ""
            raise ToonSpaceDownloadError(
                f"Signed URL expired{suffix} — retry to request a fresh playback URL.",
                error_code="expired_signed_url",
                http_status=403,
                retryable=True,
            )

        try:
            validated_url = validate_media_url(
                raw_video_url,
                allowed_cdn_host=self.cdn_host,
                allow_signed_query=True,
            )
        except ProviderError as exc:
            raise ToonSpaceDownloadError(
                str(exc),
                error_code="invalid_media_url",
                http_status=None,
                retryable=False,
            ) from exc

        dl_headers = build_media_download_headers(validated_url, auth_headers)
        return {
            "stream_url": validated_url,
            "is_hls": urlparse(validated_url).path.lower().endswith(".m3u8"),
            "access_mode": ep.get("accessTier", "Free").lower(),
            "authenticated": has_credentials,
            "toon_document_id": content["documentId"],
            "episode_index": ep_num,
            "movie_document_id": ep.get("documentId", ""),
            "title": ep.get("title", f"Episode {ep_num}"),
            "download_headers": dl_headers,
        }

    def download_episode(
        self,
        *,
        video_url: str,
        destination_path: str | Path,
        proxy: Optional[str] = None,
        request_headers: Optional[Mapping[str, str]] = None,
        progress_callback: Optional[Callable[[int, Optional[int]], None]] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
    ) -> int:
        return download_media_file(
            video_url,
            destination_path,
            proxy=proxy,
            timeout=DOWNLOAD_TIMEOUT,
            allowed_cdn_host=self.cdn_host,
            request_headers=request_headers,
            progress_callback=progress_callback,
            should_cancel=should_cancel,
        )
