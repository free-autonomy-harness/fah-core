#!/usr/bin/env python3
"""Скачать артефакты ``ab-batch-report`` всех прогонов A/B в одну директорию.

Идемпотентно: существующий ``<out>/<run_id>/ab_batch_report.json`` не
перезаписывается. Отсутствие артефакта у отдельного run (например, runner не
дошёл до upload) не мешает остальным отчётам. Дальше:
``python3 scripts/ab_compare.py <out> --format md``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import GitHub, HarnessError  # noqa: E402


def list_workflow_runs(api: GitHub, repo: str, workflow: str, limit: int) -> list[dict[str, Any]]:
    data = api.get(
        f"/repos/{repo}/actions/workflows/{quote(workflow, safe='')}/runs"
        f"?event=workflow_dispatch&per_page={min(100, max(1, limit))}"
    ) or {}
    runs = data.get("workflow_runs") if isinstance(data, dict) else []
    return [run for run in (runs or []) if isinstance(run, dict) and run.get("id")][:limit]


def download_reports(
    api: GitHub,
    repo: str,
    workflow: str,
    out: Path,
    *,
    limit: int = 100,
) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    downloaded: list[int] = []
    existing: list[int] = []
    missing: list[int] = []
    for run in list_workflow_runs(api, repo, workflow, limit):
        run_id = int(run["id"])
        target = out / str(run_id)
        report = target / "ab_batch_report.json"
        if report.exists():
            existing.append(run_id)
            continue
        try:
            api.download_artifact_named(repo, run_id, "ab-batch-report", target)
        except (HarnessError, OSError):
            missing.append(run_id)
            continue
        if report.exists():
            downloaded.append(run_id)
        else:
            missing.append(run_id)
    return {
        "repo": repo,
        "workflow": workflow,
        "out": str(out),
        "downloaded": downloaded,
        "existing": existing,
        "missing_artifact": missing,
        "reports": len(downloaded) + len(existing),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/repo с core / ab-batch")
    parser.add_argument("--workflow", default="ab-batch.yml")
    parser.add_argument("--out", type=Path, default=Path(".harness-state/ab-reports"))
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)
    result = download_reports(GitHub(), args.repo, args.workflow, args.out, limit=args.limit)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
