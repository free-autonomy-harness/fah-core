#!/usr/bin/env python3
"""Диагностика App-ключа, установки и доступа к репозиториям.

Секрет никогда не выводится — только SHA-256 от публичной части ключа.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    MAX_JSON_BYTES,
    CrossHostRedirectHandler,
    canonical_repo,
    redact_text,
)

# Предел тела ответа GitHub API: выровнено с scripts.common.MAX_JSON_BYTES
# (read_json) и scripts/diary_archive.MAX_RESPONSE_BYTES (4 МиБ).
MAX_RESPONSE_BYTES = MAX_JSON_BYTES
DEFAULT_REPO = canonical_repo("core")
API_BASE = "https://api.github.com"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# Тот же opener, что у общего клиента: 302 на чужой хост не уносит Bearer.
_HTTP_OPENER = urllib.request.build_opener(CrossHostRedirectHandler())


class CheckAppError(RuntimeError):
    """Сетевая ошибка диагностики, которую можно показать без traceback."""


def log(message: str) -> None:
    print(f"[app-check] {message}", flush=True)


def normalize_repo(raw: str | None) -> str:
    """Validate and normalize GITHUB_REPOSITORY (owner/repo)."""
    repo = (raw or "").strip().strip("/")
    if not repo:
        return DEFAULT_REPO
    if not _REPO_RE.match(repo):
        raise ValueError(f"invalid GITHUB_REPOSITORY: {repo!r}")
    owner, name = repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError(f"invalid GITHUB_REPOSITORY: {repo!r}")
    return f"{owner}/{name}"


def _parse_json_body(raw: bytes) -> dict:
    if not raw:
        return {}
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        # ValueError: битый JSON или int > 4300 цифр; RecursionError: глубокая
        # вложенность. Ответ API внешний — отдаём raw, не падаем.
        return {"raw": text[:200]}
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def api_get(path: str, token: str) -> tuple[int, dict]:
    url = API_BASE + path
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "free-autonomy-harness-app-check",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with _HTTP_OPENER.open(req, timeout=30) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise CheckAppError(
                    f"GitHub API response for {url} exceeds "
                    f"{MAX_RESPONSE_BYTES} bytes"
                )
            return resp.status, _parse_json_body(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            # Тело ошибки вспомогательное: сверх лимита не разбираем.
            return exc.code, {}
        return exc.code, _parse_json_body(raw)
    except urllib.error.URLError as exc:
        reason = redact_text(str(exc.reason))
        raise CheckAppError(f"GitHub API network error for {url}: {reason}") from exc


def main() -> int:
    key = os.environ.get("APP_PRIVATE_KEY", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    if not key:
        print("error: APP_PRIVATE_KEY is empty", file=sys.stderr)
        return 1
    if not token:
        print("error: GH_TOKEN is empty", file=sys.stderr)
        return 1
    try:
        repo = normalize_repo(os.environ.get("GITHUB_REPOSITORY"))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix="harness-app-check-") as tmp:
        path = Path(tmp) / "key.pem"
        path.write_text(key + "\n", encoding="utf-8")
        path.chmod(0o600)
        check = subprocess.run(
            ["openssl", "pkey", "-in", str(path), "-noout", "-check"],
            text=True,
            capture_output=True,
        )
        log(f"openssl check: rc={check.returncode} {(check.stdout + check.stderr).strip()[:200]}")
        if check.returncode != 0:
            return 1
        pub = subprocess.run(
            ["openssl", "pkey", "-in", str(path), "-pubout", "-outform", "DER"],
            capture_output=True,
        )
        if pub.returncode != 0:
            log(f"openssl pubkey failed: rc={pub.returncode}")
            return 1
        fingerprint = base64.b64encode(hashlib.sha256(pub.stdout).digest()).decode("ascii")
        log(f"key fingerprint (sha256 of public key): {fingerprint}")

    try:
        status, data = api_get("/installation/repositories?per_page=100", token)
    except CheckAppError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    repos = [r.get("full_name") for r in (data.get("repositories") or [])]
    log(f"GET /installation/repositories -> {status}: {repos}")

    try:
        status, data = api_get(f"/repos/{repo}/actions/variables/HARNESS_PAUSED", token)
    except CheckAppError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if status == 403:
        log("GET variable HARNESS_PAUSED -> 403: у App нет права Variables, либо не подтверждена установка")
    elif status == 404:
        log("GET variable HARNESS_PAUSED -> 404: доступ есть, переменной просто ещё нет (норма)")
    else:
        log(f"GET variable HARNESS_PAUSED -> {status}: value={data.get('value')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
