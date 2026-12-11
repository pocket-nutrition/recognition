"""`GET /notices`: what this server's operator wants its users to know, and a card about the server.

The content is configuration, never code: a directory (`notices_dir`) holding one `notices.<lang>.yaml`
per language, each with an optional `server` card and a list of `notices`. The files are read and checked
once at startup (a bad file stops the service), and each language's answer is serialised once, with its
ETag. The route is the same for everyone: no authentication, no vault call, no rate limit, and nothing in
it depends on who asks or on how captures are routed.
"""

import datetime
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import yaml
from fastapi import APIRouter, Header, Request, Response
from pydantic import BaseModel

from app.config import Settings

log = logging.getLogger(__name__)

router = APIRouter()

FALLBACK_LANGUAGE = "en"
NOTICES_FILE = re.compile(r"^notices\.([a-z]{2,3})\.ya?ml$")
SERVER_TEXT_FIELDS = ("name", "operator", "description")
SERVER_FIELDS = (*SERVER_TEXT_FIELDS, "privacy_url")
NOTICE_FIELDS = ("id", "date", "title", "body", "url")
# Plain text only: no control characters but line breaks, nothing that looks like markup.
CONTROL_CHARS = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")
MARKUP = re.compile(r"<\s*[A-Za-z/!?]")


class NoticesError(ValueError):
    """A notices file that must not be served: the service refuses to start."""


# Documentation of the answer (OpenAPI). The payload itself is built from the checked files.
class ServerCard(BaseModel):
    name: str | None = None
    operator: str | None = None
    description: str | None = None
    privacy_url: str | None = None
    version: str | None = None


class Notice(BaseModel):
    id: int
    date: str
    title: str
    body: str
    url: str | None = None


class NoticesOut(BaseModel):
    server: ServerCard | None = None
    notices: list[Notice]


@dataclass(frozen=True)
class Payload:
    body: bytes
    etag: str


class Notices:
    """Every language's serialised answer, and how to pick one from `Accept-Language`."""

    def __init__(self, payloads: dict[str, Payload], empty: Payload):
        self._payloads = payloads
        self._empty = empty

    @property
    def languages(self) -> frozenset[str]:
        return frozenset(self._payloads)

    def pick(self, accept_language: str | None) -> tuple[str | None, Payload]:
        """The best language the caller accepts, else English, else whatever exists."""
        if not self._payloads:
            return None, self._empty
        for language in _accepted_languages(accept_language):
            if language in self._payloads:
                return language, self._payloads[language]
        if FALLBACK_LANGUAGE in self._payloads:
            return FALLBACK_LANGUAGE, self._payloads[FALLBACK_LANGUAGE]
        first = min(self._payloads)
        return first, self._payloads[first]


def _accepted_languages(header: str | None) -> list[str]:
    """Primary language subtags of `Accept-Language`, by decreasing quality (q=0 left out)."""
    ranked: list[tuple[float, int, str]] = []
    for index, part in enumerate((header or "").split(",")):
        tag, _, params = part.strip().partition(";")
        quality = 1.0
        match = re.search(r"q\s*=\s*([0-9.]+)", params)
        if match:
            try:
                quality = float(match.group(1))
            except ValueError:
                quality = 0.0
        primary = tag.strip().split("-")[0].lower()
        if primary and primary != "*" and quality > 0:
            ranked.append((-quality, index, primary))
    return [language for _, _, language in sorted(ranked)]


def _plain_text(value: Any, where: str, max_chars: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise NoticesError(f"{where} must be non-empty text")
    text = value.strip()
    if len(text) > max_chars:
        raise NoticesError(f"{where} is {len(text)} characters, at most {max_chars}")
    if CONTROL_CHARS.search(text) or MARKUP.search(text):
        raise NoticesError(f"{where} must be plain text (no markup, no control characters)")
    return text


def _https_url(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise NoticesError(f"{where} must be an https URL")
    url = value.strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or re.search(r"\s", url):
        raise NoticesError(f"{where} must be an https URL")
    return url


def _date(value: Any, where: str) -> str:
    # YAML reads an unquoted 2026-12-11 as a date; a quoted one stays a string. A timestamp is refused.
    if isinstance(value, datetime.datetime):
        raise NoticesError(f"{where} must be a date (YYYY-MM-DD), not a timestamp")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return datetime.date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise NoticesError(f"{where} must be a date (YYYY-MM-DD)")


def _only(mapping: Any, allowed: tuple[str, ...], where: str) -> dict:
    if not isinstance(mapping, dict):
        raise NoticesError(f"{where} must be a mapping")
    unknown = set(mapping) - set(allowed)
    if unknown:
        raise NoticesError(f"{where} has unknown fields: {', '.join(sorted(map(str, unknown)))}")
    return mapping


def _server(raw: Any, where: str, settings: Settings) -> dict:
    card = _only(raw, SERVER_FIELDS, where)
    out: dict[str, str] = {}
    limits = {"name": settings.notice_title_max_chars, "operator": settings.notice_title_max_chars,
              "description": settings.notice_body_max_chars}
    for name in SERVER_TEXT_FIELDS:
        if card.get(name) is not None:
            out[name] = _plain_text(card[name], f"{where}.{name}", limits[name])
    if card.get("privacy_url") is not None:
        out["privacy_url"] = _https_url(card["privacy_url"], f"{where}.privacy_url")
    return out


def _notice(raw: Any, where: str, settings: Settings) -> dict:
    notice = _only(raw, NOTICE_FIELDS, where)
    ident = notice.get("id")
    if not isinstance(ident, int) or isinstance(ident, bool) or ident < 1:
        raise NoticesError(f"{where}.id must be a positive integer")
    out = {
        "id": ident,
        "date": _date(notice.get("date"), f"{where}.date"),
        "title": _plain_text(notice.get("title"), f"{where}.title", settings.notice_title_max_chars),
        "body": _plain_text(notice.get("body"), f"{where}.body", settings.notice_body_max_chars),
    }
    if notice.get("url") is not None:
        out["url"] = _https_url(notice["url"], f"{where}.url")
    return out


def parse_notices_file(text: str, name: str, settings: Settings) -> dict:
    """One language's answer, from its YAML file. Raises `NoticesError` on anything not servable."""
    try:
        raw = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as exc:  # ValueError: e.g. an impossible date such as 2026-13-01
        raise NoticesError(f"{name}: not valid YAML ({exc})") from exc
    document = _only(raw if raw is not None else {}, ("server", "notices"), name)
    server = _server(document["server"], f"{name}: server", settings) if document.get("server") is not None else {}
    raw_notices = document.get("notices")
    raw_notices = [] if raw_notices is None else raw_notices
    if not isinstance(raw_notices, list):
        raise NoticesError(f"{name}: notices must be a list")
    notices = [_notice(item, f"{name}: notices[{i}]", settings) for i, item in enumerate(raw_notices)]
    ids = [n["id"] for n in notices]
    if len(ids) != len(set(ids)):
        raise NoticesError(f"{name}: notice ids must be unique")
    return {"server": server, "notices": sorted(notices, key=lambda n: n["id"])}


def _payload(server: dict, notices: list[dict], version: str | None) -> Payload:
    card = {**server, **({"version": version} if version else {})}
    document = {**({"server": card} if card else {}), "notices": notices}
    body = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode()
    return Payload(body=body, etag=f'"{hashlib.sha256(body).hexdigest()[:32]}"')


def load_notices(settings: Settings) -> Notices:
    """Read and check every `notices.<lang>.yaml` of `notices_dir`. Unset or missing directory: no messages."""
    payloads: dict[str, Payload] = {}
    directory = Path(settings.notices_dir) if settings.notices_dir else None
    if directory is not None and not directory.is_dir():
        log.warning("notices_dir %s is not a directory: serving no notices", directory)
        directory = None
    if directory is not None:
        for path in sorted(directory.iterdir()):
            match = NOTICES_FILE.match(path.name)
            if not match or not path.is_file():
                continue
            language = match.group(1)
            if language in payloads:
                raise NoticesError(f"{path.name}: a second file for language {language!r}")
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise NoticesError(f"{path.name}: cannot be read ({exc})") from exc
            parsed = parse_notices_file(text, path.name, settings)
            payloads[language] = _payload(parsed["server"], parsed["notices"], settings.version)
    return Notices(payloads, _payload({}, [], settings.version))


def _matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    candidates = [c.strip().removeprefix("W/") for c in if_none_match.split(",")]
    return "*" in candidates or etag in candidates


@router.get(
    "/notices",
    response_model=None,
    responses={200: {"model": NoticesOut}, 304: {"description": "unchanged since the ETag sent in If-None-Match"}},
)
def get_notices(
    request: Request,
    accept_language: Annotated[str | None, Header()] = None,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    """Messages from this server's operator, and a card about the server, in the caller's language.

    No authentication: the same answer for everyone. `server` (every field optional) is left out when
    nothing is configured; `notices` are sorted by `id`, ascending. The language follows `Accept-Language`
    (else English, else whatever exists). Cached: `ETag` and `If-None-Match` (304), `Cache-Control`.
    """
    notices: Notices = request.app.state.notices
    settings: Settings = request.app.state.settings
    language, payload = notices.pick(accept_language)
    headers = {
        "ETag": payload.etag,
        "Cache-Control": f"public, max-age={settings.notices_max_age_s}",
        "Vary": "Accept-Language",
    }
    if language:
        headers["Content-Language"] = language
    if _matches(if_none_match, payload.etag):
        return Response(status_code=304, headers=headers)
    return Response(content=payload.body, media_type="application/json", headers=headers)
