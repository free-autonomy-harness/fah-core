#!/usr/bin/env python3
"""Диагностика App-ключа, установки и доступа к репозиториям.

Секрет никогда не выводится — только SHA-256 от публичной части ключа.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path


def log(message: str) -> None:
    print(f"[app-check] {message}", flush=True)


def api_get(path: str, token: str) -> tuple[int, dict]:
    req = urllib.request.Request(
        "https://api.github.com" + path,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "free-autonomy-harness-app-check",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8", "replace") or b"{}")


def main() -> int:
    key = os.environ.get("APP_PRIVATE_KEY", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    if not key:
        print("error: APP_PRIVATE_KEY is empty", file=sys.stderr)
        return 1
    if not token:
        print("error: GH_TOKEN is empty", file=sys.stderr)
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
        fingerprint = subprocess.run(
            "openssl rsa -in %s -pubout -outform DER 2>/dev/null | openssl dgst -sha256 -binary | openssl base64 -A"
            % str(path),
            shell=True,
            text=True,
            capture_output=True,
        ).stdout.strip()
        log(f"key fingerprint (sha256 of public key): {fingerprint}")

    status, data = api_get("/installation/repositories?per_page=100", token)
    repos = [r.get("full_name") for r in (data.get("repositories") or [])]
    log(f"GET /installation/repositories -> {status}: {repos}")

    status, data = api_get("/repos/free-autonomy-harness/fah-core/actions/variables/HARNESS_PAUSED", token)
    if status == 403:
        log("GET variable HARNESS_PAUSED -> 403: у App нет права Variables, либо не подтверждена установка")
    elif status == 404:
        log("GET variable HARNESS_PAUSED -> 404: доступ есть, переменной просто ещё нет (норма)")
    else:
        log(f"GET variable HARNESS_PAUSED -> {status}: value={data.get('value')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
