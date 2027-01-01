#!/usr/bin/env python3
"""publish/pr: PR, commit status harness/verify, ожидание CI."""
from __future__ import annotations

import base64
import re
import sys
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    GitHub,
    GitHubError,
    HarnessError,
    env,
    git_env,
    redact,
    redact_secret_values,
    redact_secrets,
    run,
)
from scripts.premerge_gate import (  # noqa: E402
    DEFAULT_NATIVE_CI_APP_IDS,
    DEFAULT_NATIVE_STATUS_CREATORS,
    DEFAULT_STATUS_CREATOR,
    EXTERNAL_CONTEXT as _GATE_EXTERNAL_CONTEXT,
    HARNESS_APP_ENV,
    HARNESS_CONTEXT as _GATE_HARNESS_CONTEXT,
    META_REVIEW_CHECK_NAME,
    NATIVE_CI_APP_IDS_ENV,
    NATIVE_STATUS_CREATORS_ENV,
    STATUS_CREATOR_ENV,
    _app_id_set,
    _creator_set,
    _trusted_check_run,
    _trusted_status,
    fetch_commit_statuses,
    is_native_test_name,
)

CONTEXT = _GATE_HARNESS_CONTEXT
EXTERNAL_CONTEXT = _GATE_EXTERNAL_CONTEXT
REVIEW_CHECK_NAME = META_REVIEW_CHECK_NAME
FAIL_CONCLUSIONS = {"failure", "cancelled", "timed_out", "action_required", "stale"}
# Allowlist, а не denylist: неизвестное/новое conclusion не должно молча
# считаться успехом. skipped принимается только осознанно (allow_skipped).
NATIVE_OK_CONCLUSIONS = frozenset({"success", "neutral"})
# Свои commit-status/check-run отличаем по creator/app, а не по строке
# context/name: имя может выставить кто угодно.
HARNESS_BOT_LOGINS = frozenset(
    {"free-autonomy-harness-bot[bot]", "free-autonomy-harness-bot"}
)
HARNESS_APP_IDENTITIES = frozenset(
    {"free-autonomy-harness-bot", "free autonomy harness bot"}
)
TRANSIENT_HTTP = frozenset({429, 500, 502, 503, 504})


def parse_timestamp(value: Any) -> datetime | None:
    """ISO-8601 от GitHub (``Z`` или offset) -> aware datetime в UTC.

    Пусто/мусор -> None: статус без валидного created_at не может доказать
    свежесть и трактуется вызывающим как stale.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def status_id(status: dict[str, Any]) -> int:
    raw = status.get("id")
    if isinstance(raw, bool):
        return -1
    try:
        return int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        # OverflowError: float('inf')/1e400 из внешнего JSON не int.
        return -1


def status_sort_key(status: dict[str, Any]) -> tuple[float, int]:
    """Порядок статусов: created_at, затем id (больший = новее)."""
    created = parse_timestamp(status.get("created_at"))
    return (created.timestamp() if created else float("-inf"), status_id(status))


def status_marker(status: Any) -> str | None:
    """Метка pending-статуса: ``created_at`` (``#id`` при наличии).

    Локальные часы не доказывают свежесть: маркер обязан происходить из
    самого статуса. id сохраняется, потому что created_at у GitHub имеет
    секундную точность и pending/success могут попасть в одну секунду.
    """
    if not isinstance(status, dict):
        return None
    created = str(status.get("created_at") or "").strip()
    if not created:
        return None
    raw_id = status.get("id")
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return f"{created}#{raw_id}"
    return created


def parse_marker(value: Any) -> tuple[datetime | None, int | None]:
    """``external_since`` -> (UTC created_at, id). Пусто/мусор -> (None, None)."""
    text = str(value or "").strip()
    if not text:
        return None, None
    created_text, sep, raw_id = text.partition("#")
    created = parse_timestamp(created_text)
    marker_id: int | None = None
    if sep and raw_id.strip():
        try:
            marker_id = int(raw_id)
        except ValueError:
            marker_id = None
    return created, marker_id


def _older_than_marker(
    item: dict[str, Any], created: datetime | None, marker: datetime | None, marker_id: int | None
) -> bool:
    """Статус не новее маркера: created_at строго больше, при равенстве — id."""
    if marker is None or created is None:
        return True
    if created < marker:
        return True
    if created > marker:
        return False
    return marker_id is None or status_id(item) <= marker_id


def latest_by_context(statuses: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Последний статус каждого context: max(created_at, id), не first-match.

    Один context может встречаться многократно (retry/несколько App): выбор
    «самого нового» не должен зависеть от порядка страниц API.
    """
    latest: dict[str, dict[str, Any]] = {}
    for item in statuses:
        if not isinstance(item, dict):
            continue
        name = str(item.get("context") or item.get("name") or "").strip()
        if not name:
            continue
        current = latest.get(name)
        if current is None or status_sort_key(item) > status_sort_key(current):
            latest[name] = item
    return latest


def check_run_sort_key(check: dict[str, Any]) -> tuple[float, int]:
    """Порядок check-runs: completed_at/started_at, затем id (больший = новее)."""
    created = parse_timestamp(check.get("completed_at") or check.get("started_at"))
    return (created.timestamp() if created else float("-inf"), status_id(check))


def latest_check_run(
    checks: list[dict[str, Any]], name: str
) -> dict[str, Any] | None:
    """Последний check-run имени ``name``: max(completed_at/started_at, id).

    Retry ревью оставляет несколько check-runs с одним именем: старый failure
    не должен блокировать, если более новый прогон успешен.
    """
    latest: dict[str, Any] | None = None
    for check in checks:
        if not isinstance(check, dict):
            continue
        if str(check.get("name") or "").strip() != name:
            continue
        if latest is None or check_run_sort_key(check) > check_run_sort_key(latest):
            latest = check
    return latest


def creator_login(status: dict[str, Any]) -> str:
    node = status.get("creator")
    if isinstance(node, dict) and node.get("login"):
        return str(node["login"]).strip().lower()
    return ""


def is_harness_status(status: dict[str, Any]) -> bool:
    return creator_login(status) in HARNESS_BOT_LOGINS


def check_run_app_identity(check: dict[str, Any]) -> str:
    app = check.get("app")
    if not isinstance(app, dict):
        return ""
    for key in ("slug", "name"):
        value = str(app.get(key) or "").strip().lower()
        if value:
            return value
    return ""


def is_harness_check_run(check: dict[str, Any]) -> bool:
    """Наш channel check-run (harness/verify, external/verify) от нашего App.

    Исключаются только каналы, а не все check-runs App целиком: ``meta-review``
    публикует тот же App, и его failure обязан блокировать merge (см.
    :func:`latest_check_run` в ``wait_for_checks``). App ревьюера
    (free-autonomy-harness-verify и т.п.) тоже не «наш»: это независимый гейт.
    """
    name = str(check.get("name") or "").strip()
    return (
        name in (CONTEXT, EXTERNAL_CONTEXT)
        and check_run_app_identity(check) in HARNESS_APP_IDENTITIES
    )


def is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, GitHubError):
        return exc.status in TRANSIENT_HTTP
    return isinstance(exc, HarnessError)


class MergeConflictError(HarnessError):
    """PR не удалось привести к mergeable: конфликт base/head.

    Publish оставляет такой PR открытым: закрытие потеряло бы ветку и
    диагностику, а оператор ещё может разрешить конфликт вручную.
    """

    def __init__(self, message: str, *, head: str = "") -> None:
        super().__init__(message)
        self.head = head


class HeadSyncError(HarnessError):
    """Transient exact-SHA mismatch; the PR must stay open for a later retry."""

    def __init__(
        self,
        message: str,
        *,
        classification: str,
        head: str = "",
        api_head: str = "",
        remote_tip: str = "",
    ) -> None:
        super().__init__(message)
        self.classification = classification
        self.head = head
        self.api_head = api_head
        self.remote_tip = remote_tip


# The publish error handler historically referred to this transient family by
# this name.  Keep one concrete exception type so every caller catches both.
TransientHeadError = HeadSyncError


def classify_head(
    pushed_sha: str,
    api_head: str,
    remote_tip: str,
    *,
    relation: str = "diverged",
) -> str:
    """Classify three observed SHAs without doing I/O.

    Git ancestry cannot be inferred from hexadecimal SHAs.  ``relation`` is
    the remote compare result for ``pushed_sha...remote_tip``: ``ahead`` means
    a fast-forward advance and ``behind`` means a rewind.  Unknown or ambiguous
    ancestry deliberately fails closed as ``diverged``.
    """
    pushed = str(pushed_sha or "").strip()
    api = str(api_head or "").strip()
    remote = str(remote_tip or "").strip()
    if pushed and pushed == api == remote:
        return "exact"
    if pushed and remote == pushed and api != pushed:
        return "stale_api"
    return {
        "ahead": "ff_advance",
        "behind": "rewind",
        "diverged": "diverged",
    }.get(str(relation or "").strip().lower(), "diverged")


def _redact_git_output(text: Any, token: str = "") -> str:
    """Redact secrets before git stderr/exception text reaches HeadSyncError.

    Git may echo the remote URL, headers or environment.  Redact explicit
    credentials (token and its `x-access-token` basic-encoding fed by
    ``git_env``), secret-shaped env values and known token patterns *before*
    any slicing so a token on a slice boundary cannot leak a raw prefix.
    """
    out = str(text or "")
    secrets: list[str] = []
    if token:
        secrets.append(token)
        try:
            encoded = base64.b64encode(
                f"x-access-token:{token}".encode()
            ).decode()
        except Exception:  # noqa: BLE001 — redaction best-effort, patterns remain
            encoded = ""
        if encoded:
            secrets.append(encoded)
    if secrets:
        out = redact(out, secrets)
    return redact_secret_values(redact_secrets(out))


def git_ls_remote(api: GitHub, repo: str, branch: str) -> str:
    """Read a branch tip directly from remote git, bypassing the PR cache."""
    token = getattr(api, "token", "")
    if not isinstance(token, str):
        token = ""
    server = env("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    ref = f"refs/heads/{branch}"
    try:
        proc = run(
            ["git", "ls-remote", f"{server}/{repo}.git", ref],
            env=git_env(token),
            check=False,
            timeout=60,
        )
    except Exception as exc:  # noqa: BLE001 — no remote proof means fail closed
        raise HeadSyncError(
            f"cannot ls-remote {repo} {ref}: "
            f"{_redact_git_output(str(exc), token)}",
            classification="remote_error",
        ) from exc
    if proc.returncode != 0:
        raise HeadSyncError(
            f"cannot ls-remote {repo} {ref}: "
            f"{_redact_git_output(proc.stderr, token)[-1000:]}",
            classification="remote_error",
        )
    rows = [line.split() for line in proc.stdout.splitlines() if line.strip()]
    matches = [parts[0] for parts in rows if len(parts) == 2 and parts[1] == ref]
    if len(matches) != 1 or not re.fullmatch(r"[0-9a-fA-F]{40}", matches[0]):
        raise HeadSyncError(
            f"remote branch {repo}:{branch} is missing or ambiguous",
            classification="remote_error",
        )
    return matches[0].lower()


def _validated_pr(
    pr: Any,
    *,
    repo: str,
    number: int,
    branch: str,
    classification: str = "api_error",
) -> dict[str, Any]:
    if not isinstance(pr, Mapping):
        raise HeadSyncError(
            f"PR {repo}#{number}: GitHub returned a malformed PR payload",
            classification=classification,
        )
    result = dict(pr)
    state = str(result.get("state") or "open").strip().lower()
    if state != "open":
        raise HeadSyncError(
            f"PR {repo}#{number} is {state}; refusing head sync",
            classification="pr_closed",
        )
    head_node = result.get("head")
    if not isinstance(head_node, Mapping):
        head_node = {}
    actual_ref = str(head_node.get("ref") or "").strip()
    owner = repo.split("/", 1)[0]
    if (
        actual_ref
        and branch
        and "state" in result  # real GitHub payloads always carry state
        and actual_ref not in (branch, f"{owner}:{branch}")
    ):
        raise HeadSyncError(
            f"PR {repo}#{number} head ref changed: expected {branch}, got {actual_ref}",
            classification="branch_mismatch",
        )
    if not pull_head_sha(result):
        raise HeadSyncError(
            f"PR {repo}#{number}: GitHub returned no head SHA",
            classification=classification,
        )
    return result


def _get_validated_pr(
    api: GitHub,
    repo: str,
    number: int,
    branch: str,
) -> dict[str, Any]:
    try:
        current = api.get_pull(repo, number)
    except Exception as exc:  # noqa: BLE001 — API failure is transient, not task failure
        raise HeadSyncError(
            f"cannot read PR {repo}#{number} for head sync: {exc}",
            classification="api_error",
        ) from exc
    return _validated_pr(current, repo=repo, number=number, branch=branch)


def _remote_relation(api: GitHub, repo: str, pushed_sha: str, remote_tip: str) -> str:
    try:
        compared = api.get(f"/repos/{repo}/compare/{pushed_sha}...{remote_tip}") or {}
    except Exception as exc:  # noqa: BLE001 — ambiguous ancestry fails closed
        raise HeadSyncError(
            f"cannot compare pushed head {pushed_sha[:12]} with remote tip "
            f"{remote_tip[:12]}: {exc}",
            classification="api_error",
            api_head=pushed_sha,
            remote_tip=remote_tip,
        ) from exc
    if not isinstance(compared, Mapping):
        raise HeadSyncError(
            f"cannot compare pushed head {pushed_sha[:12]} with remote tip "
            f"{remote_tip[:12]}: malformed compare payload",
            classification="api_error",
            api_head=pushed_sha,
            remote_tip=remote_tip,
        )
    relation = str(compared.get("status") or "").strip().lower()
    if relation not in {"ahead", "behind", "diverged", "identical"}:
        raise HeadSyncError(
            f"ambiguous ancestry for {pushed_sha[:12]}...{remote_tip[:12]}: {relation or 'missing'}",
            classification="diverged",
            head=remote_tip,
            remote_tip=remote_tip,
        )
    return relation


def _parse_pr_number(pr: Any, repo: str, *, head: str = "") -> int:
    """Extract a non-bool integer PR number from an API payload or fail closed."""
    if not isinstance(pr, Mapping):
        raise HeadSyncError(
            f"PR {repo}: PR payload has no usable number for head sync: expected mapping",
            classification="api_error",
            head=head,
        )
    raw = pr.get("number")
    if isinstance(raw, bool):
        raise HeadSyncError(
            f"PR {repo}: PR payload has no usable number for head sync: bool",
            classification="api_error",
            head=head,
        )
    try:
        return int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError) as exc:
        # OverflowError: float('inf')/1e400; ValueError: huge digit string (>4300 digits).
        raise HeadSyncError(
            f"PR {repo}: PR payload has no usable number for head sync: {exc}",
            classification="api_error",
            head=head,
        ) from exc


def resolve_authoritative_head(
    api: GitHub,
    repo: str,
    pr: dict[str, Any],
    *,
    pushed_sha: str,
    branch: str,
    base: str = "",
    timeout: float = 90,
    poll: float = 3,
    ls_remote: Callable[[GitHub, str, str], str] | None = None,
) -> tuple[str, dict[str, Any], str]:
    """Return a stable PR head that exactly matches the remote branch tip.

    Both PR API and direct ``git ls-remote`` observations must agree for two
    consecutive polls.  A stale PR cache is bounded-polled; a fast-forward is
    returned only after the PR API catches up to that new tip.  Rewind,
    divergence, a closed/redirected PR, transport errors and timeout raise
    :class:`HeadSyncError` and never trigger a write to the branch.
    """
    del base  # Base updates are orchestrated separately; head sync never rebases.
    number = _parse_pr_number(pr, repo, head=pushed_sha)
    pushed = str(pushed_sha or "").strip()
    if not pushed:
        raise HeadSyncError(
            f"PR {repo}#{number}: pushed head is empty",
            classification="diverged",
        )
    reader = ls_remote or git_ls_remote
    deadline = time.monotonic() + max(0.0, float(timeout))
    previous: tuple[str, str, str] | None = None
    first_classification = ""
    last_classification = "stale_api"
    last_api = ""
    last_remote = ""
    while True:
        current = _get_validated_pr(api, repo, number, branch)
        api_head = pull_head_sha(current)
        try:
            remote_tip = str(reader(api, repo, branch) or "").strip()
        except HeadSyncError:
            raise
        except Exception as exc:  # noqa: BLE001 — injected readers fail closed too
            raise HeadSyncError(
                f"cannot read remote tip for {repo}:{branch}: {exc}",
                classification="remote_error",
                api_head=api_head,
            ) from exc
        if not remote_tip:
            raise HeadSyncError(
                f"remote branch {repo}:{branch} returned an empty tip",
                classification="remote_error",
                api_head=api_head,
            )
        relation = "diverged"
        if remote_tip != pushed:
            relation = _remote_relation(api, repo, pushed, remote_tip)
        classification = classify_head(
            pushed, api_head, remote_tip, relation=relation
        )
        if not first_classification:
            first_classification = classification
        if remote_tip != pushed:
            result_classification = "ff_advance"
        elif first_classification == "exact":
            result_classification = "exact"
        else:
            result_classification = "stale_api"
        print(
            f"[pr] PR #{number} head sync: api={api_head[:12]} "
            f"tip={remote_tip[:12]} class={classification}",
            file=sys.stderr,
        )
        last_classification = classification
        last_api, last_remote = api_head, remote_tip
        if classification in {"rewind", "diverged"}:
            raise HeadSyncError(
                f"PR {repo}#{number} head {classification}: pushed={pushed} "
                f"api={api_head} remote={remote_tip}; no force/rebase attempted",
                classification=classification,
                head=remote_tip,
                api_head=api_head,
                remote_tip=remote_tip,
            )
        stable_key = (api_head, remote_tip, classification)
        if (
            classification in {"exact", "ff_advance"}
            and api_head == remote_tip
            and previous == stable_key
        ):
            return remote_tip, current, result_classification
        previous = stable_key
        if time.monotonic() >= deadline:
            raise HeadSyncError(
                f"PR {repo}#{number} head sync timeout ({last_classification}): "
                f"pushed={pushed} api={last_api} remote={last_remote}",
                classification=last_classification,
                head=last_remote,
                api_head=last_api,
                remote_tip=last_remote,
            )
        time.sleep(max(0.0, float(poll)))


def assert_pr_head(
    api: GitHub,
    repo: str,
    number: int,
    sha: str,
    *,
    branch: str = "",
) -> dict[str, Any]:
    """Fresh one-GET pre-dispatch guard; never substitutes an expected SHA."""
    expected_branch = branch
    if not expected_branch:
        try:
            current = api.get_pull(repo, number)
        except Exception as exc:  # noqa: BLE001
            raise HeadSyncError(
                f"cannot read PR {repo}#{number} before dispatch: {exc}",
                classification="api_error",
                head=sha,
            ) from exc
        head_node = current.get("head") if isinstance(current, Mapping) else None
        expected_branch = str(head_node.get("ref") or "") if isinstance(head_node, Mapping) else ""
    else:
        current = None
    if current is None:
        try:
            current = api.get_pull(repo, number)
        except Exception as exc:  # noqa: BLE001
            raise HeadSyncError(
                f"cannot read PR {repo}#{number} before dispatch: {exc}",
                classification="api_error",
                head=sha,
            ) from exc
    fresh = _validated_pr(
        current,
        repo=repo,
        number=number,
        branch=expected_branch,
    )
    actual = pull_head_sha(fresh)
    if actual != sha:
        raise HeadSyncError(
            f"PR {repo}#{number} pre-dispatch head mismatch: payload={sha} api={actual}",
            classification="stale_api",
            head=sha,
            api_head=actual,
        )
    return fresh


def attempts_count(meta: dict[str, Any]) -> int:
    """Число реальных попыток маршрутов (preflight не считается)."""
    attempts = meta.get("attempts")
    if not isinstance(attempts, list):
        # meta.json внешний: скаляр в attempts иначе даёт TypeError на итерации.
        return 0
    return sum(
        1
        for item in attempts
        if isinstance(item, dict) and item.get("kind") != "preflight"
    )


def pr_body(
    *,
    issue_repo: str,
    issue: int,
    target: str,
    route: str | None,
    model: Any,
    attempts: int,
    base_sha: str,
    head: str = "",
    partial: bool = False,
) -> str:
    """Единый body PR: полный cross-repo link на issue + метаданные итерации.

    `Closes <absolute URL>` работает cross-repo (issue живёт в core,
    PR — в target). При reused PR тот же body перезаписывается на каждой
    итерации: route/model/attempts/base/head меняются от прогона к прогону.
    """
    server = env("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    issue_url = f"{server}/{issue_repo}/issues/{issue}"
    lines = [
        f"Closes {issue_url}",
        "",
        f"- Issue: {issue_url}",
        f"- Target: `{target}`",
        f"- Route: `{route or 'unknown'}`",
        f"- Model: `{model or 'unknown'}`",
        f"- Attempts: {attempts}",
        f"- Base SHA: `{base_sha}`",
    ]
    if head:
        lines.append(f"- Head SHA: `{head}`")
    if partial:
        lines += [
            "- Result: ⚠️ **partial** — маршруты не завершили задачу, правки сохранены не полностью",
        ]
        lines += [
            "",
            "> [!WARNING]",
            "> Это частичный результат: работа упала/оборвалась, но сделанное сохранено.",
            "> PR **не мержится автоматически** — следующая итерация продолжит с этой ветки.",
        ]
    lines += ["", "Generated by harness. Guard and verify passed before PR creation."]
    return "\n".join(lines)


def refresh_pr_body(api: GitHub, repo: str, pr: dict[str, Any], body: str) -> bool:
    """Обновить body reused PR. Ошибка не роняет pipeline: метаданные важны,
    но не ценой падения publish — она уйдёт в лог."""
    try:
        api.update_pull(repo, int(pr["number"]), body=body)
        return True
    except HarnessError as exc:
        print(f"[pr] cannot update body of PR #{pr.get('number')}: {exc}", file=sys.stderr)
        return False


def create_pr(
    api: GitHub,
    repo: str,
    *,
    title: str,
    head: str,
    base: str,
    body: str,
) -> dict[str, Any]:
    return api.create_pull(repo, title, head, base, body)


def find_open_pr(api: GitHub, repo: str, *, head: str, base: str) -> dict[str, Any] | None:
    """Найти уже открытый PR для того же head/base (повтор publish без нового issue).

    PR из fork'а не переиспользуем: head.ref там совпадает по имени ветки, но
    ветка живёт в чужом репозитории. Сверяем head.repo.full_name с целевым
    repo (owner/repo), а не только owner.
    """
    wanted = repo.strip().lower()
    owner = repo.split("/", 1)[0]
    for pr in api.list_pulls(repo, state="open", base=base):
        if not isinstance(pr, Mapping):
            continue
        head_node = pr.get("head")
        if not isinstance(head_node, Mapping):
            head_node = {}
        # head.ref у cross-repo PR бывает "owner:branch" — сравниваем ветку.
        raw_ref = str(head_node.get("ref") or "")
        head_ref = raw_ref.split(":", 1)[-1]
        if "repo" in head_node:
            # Fork PR не переиспользуем: сверяем полное имя head-репозитория.
            # Явный null (удалённая ветка) не совпадёт ни с чем.
            head_repo_node = head_node.get("repo")
            head_repo = (
                str(head_repo_node.get("full_name") or "").strip().lower()
                if isinstance(head_repo_node, dict)
                else ""
            )
            if head_repo != wanted:
                continue
        elif head_ref != head and raw_ref not in (head, f"{owner}:{head}"):
            # Старый payload без head.repo: не доказан fork, но и не доказан
            # свой репозиторий — принимаем только точное совпадение ветки.
            continue
        if head_ref != head:
            continue
        base_node = pr.get("base")
        if isinstance(base_node, Mapping) and base_node.get("ref") == base:
            return pr
    return None


def pull_head_sha(pr: dict[str, Any], default: str = "") -> str:
    head = pr.get("head") if isinstance(pr, Mapping) else None
    if not isinstance(head, Mapping):
        return default
    return str(head.get("sha") or default)


def _mergeable_state(pr: dict[str, Any]) -> str:
    return str(pr.get("mergeable_state") or "").strip().lower()


def _fresh_pr(pr: dict[str, Any], current: Any) -> dict[str, Any]:
    """Свежие поля get_pull поверх исходного PR.

    get_pull может вернуть не-словарь (тестовый Mock, пустой ответ) —
    тогда отдаём исходный PR, не теряя его поля (html_url, number, ...).
    """
    if isinstance(current, dict):
        return {**pr, **current}
    return pr


def _verified_polled_head(
    api: GitHub,
    repo: str,
    current: dict[str, Any],
    *,
    head: str,
    branch: str,
    timeout: float,
    poll: float,
    ls_remote: Callable[[GitHub, str, str], str] | None,
) -> tuple[str, dict[str, Any]]:
    """Return a mergeable-poll head only after the remote tip agrees with it.

    ``current`` is a *later* ``GET /pulls`` read than the one the caller was
    synchronized to.  It may show the pre-push SHA again (PR cache) or a
    concurrent push, so returning it blindly would re-open the exact-SHA race
    (spec EXACT_SHA_RACE §2/§3.4).  An unchanged head is returned as-is; any
    other head goes through the same fail-closed/transient taxonomy as every
    other sync path (:func:`resolve_authoritative_head`).
    """
    api_head = pull_head_sha(current)
    if not api_head or api_head == head:
        return head, current
    print(
        f"[pr] PR #{current.get('number', '?')} mergeable poll: "
        f"api={api_head[:12]} != head={head[:12]}; verifying remote tip",
        file=sys.stderr,
    )
    resolved, fresh, _ = resolve_authoritative_head(
        api,
        repo,
        current,
        pushed_sha=head,
        branch=branch,
        timeout=timeout,
        poll=poll,
        ls_remote=ls_remote,
    )
    return resolved, fresh


def _is_transient_github_error(exc: GitHubError) -> bool:
    if exc.status in TRANSIENT_HTTP or exc.status >= 500:
        return True
    if exc.status == 403:
        body = str(exc.body or "").lower()
        return any(
            marker in body
            for marker in ("secondary rate limit", "rate limit", "abuse")
        )
    return False


def _poll_pull(
    api: GitHub,
    repo: str,
    number: int,
    *,
    deadline: float,
    poll: float,
    op: str,
    head: str,
    initial: dict[str, Any],
    should_stop: Callable[[dict[str, Any]], bool],
) -> dict[str, Any]:
    """Poll ``api.get_pull`` until ``should_stop`` or ``deadline``.

    Transient API/network/timeout errors are retried with bounded backoff
    inside ``deadline``.  Fatal HTTP errors (401/403/404) fail immediately
    with :class:`HarnessError`; never let a raw :class:`GitHubError` escape.
    """
    current = initial
    base_poll = max(0.0, float(poll))
    backoff = base_poll
    last_transient: Exception | None = None
    while not should_stop(current) and time.monotonic() < deadline:
        delay = (
            min(backoff, max(0.0, deadline - time.monotonic()))
            if backoff > 0
            else 0.0
        )
        time.sleep(delay)
        try:
            polled = api.get_pull(repo, number) or {}
        except GitHubError as exc:
            if not _is_transient_github_error(exc):
                raise HarnessError(
                    f"PR {repo}#{number}: {op} failed (HTTP {exc.status}): "
                    f"{str(exc.body or '')[:300]}"
                ) from exc
            last_transient = exc
            if backoff > 0:
                backoff = min(backoff * 2, 30.0)
            continue
        except (TimeoutError, OSError, HarnessError) as exc:
            last_transient = exc
            if backoff > 0:
                backoff = min(backoff * 2, 30.0)
            continue
        if not isinstance(polled, Mapping):
            raise HeadSyncError(
                f"PR {repo}#{number}: GitHub returned a malformed PR payload while {op}",
                classification="api_error",
                head=head,
            )
        last_transient = None
        backoff = base_poll
        current = polled
    if last_transient is not None:
        raise HeadSyncError(
            f"PR {repo}#{number}: {op} failed after transient GitHub errors: "
            f"{last_transient}",
            classification="api_error",
            head=head,
        ) from last_transient
    return current


def guard_non_empty_pr(
    api: GitHub,
    repo: str,
    pr: Mapping[str, Any],
    *,
    base_branch: str = "",
) -> str:
    """Reject reusing an open PR whose head SHA equals the base branch tip.

    An empty PR (``pr.head.sha == tip(base)``) cannot be safely pushed,
    reused, or merged blindly (EXACT_SHA_RACE_SPEC §1.3).
    """
    if not isinstance(pr, Mapping):
        return ""
    number = pr.get("number", "?")
    head_node = pr.get("head")
    raw_head_sha = head_node.get("sha") if isinstance(head_node, Mapping) else None
    pr_head = raw_head_sha.strip().lower() if isinstance(raw_head_sha, str) else ""
    if not pr_head:
        return ""
    base_node = pr.get("base")
    if not isinstance(base_node, Mapping):
        base_node = {}
    raw_base_ref = base_node.get("ref")
    resolved_base_branch = base_branch or (
        raw_base_ref.strip() if isinstance(raw_base_ref, str) else ""
    )
    base_tips: list[str] = []
    raw_base_sha = base_node.get("sha")
    pr_base_sha = raw_base_sha.strip().lower() if isinstance(raw_base_sha, str) else ""
    if re.fullmatch(r"[0-9a-f]{40}", pr_base_sha):
        base_tips.append(pr_base_sha)
    if resolved_base_branch and hasattr(api, "branch_sha"):
        try:
            live_tip = api.branch_sha(repo, resolved_base_branch)
        except (GitHubError, HarnessError) as exc:
            print(
                f"[pr] PR #{number}: cannot read tip({resolved_base_branch}) "
                f"for empty-PR guard: {exc}",
                file=sys.stderr,
            )
        else:
            if isinstance(live_tip, str):
                live_sha = live_tip.strip().lower()
                if re.fullmatch(r"[0-9a-f]{40}", live_sha):
                    base_tips.append(live_sha)
    if pr_head in base_tips:
        print(
            f"[pr] PR #{number}: empty-PR guard triggered "
            f"(head={pr_head[:12]} == tip({resolved_base_branch or 'base'}))",
            file=sys.stderr,
        )
        raise HeadSyncError(
            f"PR {repo}#{number}: empty PR guard triggered — "
            f"PR head {pr_head[:12]} equals base tip "
            f"{resolved_base_branch or 'base'}; refusing reuse/push/merge",
            classification="empty_pr",
            head=pr_head,
        )
    return pr_head


def ensure_up_to_date_branch(
    api: GitHub,
    repo: str,
    pr: dict[str, Any],
    *,
    head: str,
    timeout: int = 120,
    poll: int = 5,
    force: bool = False,
    branch: str = "",
    ls_remote: Callable[[GitHub, str, str], str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Update base without ever replacing a pushed SHA by a stale PR-cache SHA.

    A non-update/422 path returns the actual PR head only after stable PR
    reads.  A contradictory API head is resolved against direct remote git.
    Callers with a real checkout inject ``ls_remote`` so a 202-produced head
    receives the same exact remote-tip verification before checks are
    redispatched.

    ``mergeable_state`` считается асинхронно: ``unknown``/пусто опрашиваются
    до определённого состояния (с таймаутом). ``dirty``/``behind`` означают,
    что нужен update-branch (merge-upstream). ``force`` вызывается после
    405/409 от merge: пробуем update-branch даже без dirty, а 422 «обновлять
    нечего» не считаем отказом.
    """
    number = _parse_pr_number(pr, repo, head=head)
    try:
        current = api.get_pull(repo, number)
    except GitHubError as exc:
        if not _is_transient_github_error(exc):
            raise HarnessError(
                f"PR {repo}#{number}: cannot read PR for head sync "
                f"(HTTP {exc.status}): {str(exc.body or '')[:300]}"
            ) from exc
        raise HeadSyncError(
            f"cannot read PR {repo}#{number} for head sync: {exc}",
            classification="api_error",
            head=head,
        ) from exc
    except Exception as exc:  # noqa: BLE001 — API failure is transient, not task failure
        raise HeadSyncError(
            f"cannot read PR {repo}#{number} for head sync: {exc}",
            classification="api_error",
            head=head,
        ) from exc
    if not isinstance(current, Mapping) or not pull_head_sha(current):
        # `{}`/`None` must not fall through to the resolver, which used to
        # raise KeyError on the missing "number" and end as record_failure
        # (PR closed) instead of a transient head-sync pause.
        raise HeadSyncError(
            f"PR {repo}#{number}: GitHub returned a malformed PR payload for head sync",
            classification="api_error",
            head=head,
        )
    current = dict(current)
    if not branch:
        cur_head = current.get("head")
        pr_head = pr.get("head") if isinstance(pr, Mapping) else None
        branch = str(
            (cur_head.get("ref") if isinstance(cur_head, Mapping) else "")
            or (pr_head.get("ref") if isinstance(pr_head, Mapping) else "")
            or ""
        )
    if not branch:
        raise HeadSyncError(
            f"PR {repo}#{number}: cannot prove head branch",
            classification="branch_mismatch",
            head=head,
        )
    current_head = pull_head_sha(current)
    if current_head != head:
        # In particular, a reused PR may still return its pre-push head here.
        # The just-pushed caller SHA is the comparison anchor, never the stale
        # API value returned by this first GET.
        head, current, _ = resolve_authoritative_head(
            api,
            repo,
            current,
            pushed_sha=head,
            branch=branch,
            timeout=timeout,
            poll=poll,
            ls_remote=ls_remote,
        )
    deadline = time.monotonic() + timeout
    current = _poll_pull(
        api,
        repo,
        number,
        deadline=deadline,
        poll=poll,
        op="polling mergeable_state",
        head=head,
        initial=current,
        should_stop=lambda pr_data: _mergeable_state(pr_data) not in ("", "unknown"),
    )
    state = _mergeable_state(current)
    if state in ("", "unknown"):
        print(
            f"[pr] PR #{number}: mergeable_state unknown after {timeout}s; "
            "merge API decides",
            file=sys.stderr,
        )
        if not force:
            return _verified_polled_head(
                api,
                repo,
                current,
                head=head,
                branch=branch,
                timeout=timeout,
                poll=poll,
                ls_remote=ls_remote,
            )
    elif state not in ("dirty", "behind") and not force:
        return _verified_polled_head(
            api,
            repo,
            current,
            head=head,
            branch=branch,
            timeout=timeout,
            poll=poll,
            ls_remote=ls_remote,
        )
    head_sha = pull_head_sha(current) or head
    print(
        f"[pr] PR #{number} mergeable_state={state or 'unknown'}; "
        "requesting update-branch (merge-upstream)",
        file=sys.stderr,
    )
    try:
        api.put(
            f"/repos/{repo}/pulls/{number}/update-branch",
            {"expected_head_sha": head_sha},
        )
    except GitHubError as exc:
        body = str(exc.body or "").lower()
        already = "up to date" in body or "up-to-date" in body
        if exc.status == 422 and already:
            fresh = _get_validated_pr(api, repo, number, branch)
            print(f"[pr] PR #{number}: update-branch says already up to date",
                  file=sys.stderr)
            if pull_head_sha(fresh) != head_sha:
                return resolve_authoritative_head(
                    api, repo, fresh, pushed_sha=head_sha, branch=branch,
                    timeout=timeout, poll=poll, ls_remote=ls_remote,
                )[:2]
            # The initial read and this fresh read are the required stable
            # double-read, and neither contradicts the caller head.
            return head_sha, fresh
        if force and exc.status == 422:
            # Обновлять нечего (base уже в ветке) или GitHub не смог:
            # не считаем отказом, checks/merge дадут окончательный ответ.
            print(
                f"[pr] update-branch not needed (HTTP 422): {exc.body[:200]}",
                file=sys.stderr,
            )
            return head_sha, _fresh_pr(pr, current)
        if exc.status == 422:
            raise MergeConflictError(
                f"PR #{number}: ветка конфликтует с base, update-branch отклонён "
                f"(HTTP 422): {exc.body[:300]}. PR остаётся открытым: нужен "
                "ручной разбор конфликта или локальный rebase.",
                head=head_sha,
            ) from exc
        raise HarnessError(
            f"PR #{number}: mergeable_state={state or 'unknown'}, но GitHub отклонил "
            f"update-branch (HTTP {exc.status}): {exc.body[:300]}. Автоматическое "
            "обновление ветки недоступно — обновите ветку вручную (merge/rebase main) "
            "и перезапустите publish (`/harness publish`)."
        ) from exc
    fresh = _poll_pull(
        api,
        repo,
        number,
        deadline=deadline,
        poll=poll,
        op="polling updated head",
        head=head_sha,
        initial=current,
        should_stop=lambda pr_data: bool(
            pull_head_sha(pr_data) and pull_head_sha(pr_data) != head_sha
        ),
    )
    new_head = pull_head_sha(fresh)
    if new_head and new_head != head_sha:
        new_state = _mergeable_state(fresh) or "unknown"
        print(
            f"[pr] PR #{number} updated to {new_head[:12]} "
            f"(mergeable_state={new_state})",
            file=sys.stderr,
        )
        # dirty/unknown на новом head не конфликт: head уже обновлён,
        # mergeability GitHub ещё не пересчитал.
        if ls_remote is not None:
            return resolve_authoritative_head(
                api, repo, fresh, pushed_sha=new_head, branch=branch,
                timeout=timeout, poll=poll, ls_remote=ls_remote,
            )[:2]
        return new_head, fresh
    final_state = _mergeable_state(fresh or {}) or "unknown"
    if force:
        # Retry-цикл после 405/409 best-effort: если head не сменился,
        # окончательный вердикт даст checks/merge, а не этот вызов.
        print(
            f"[pr] PR #{number}: update-branch accepted, but head unchanged after "
            f"{timeout}s (mergeable_state={final_state}); continuing",
            file=sys.stderr,
        )
        return pull_head_sha(fresh or {}) or head_sha, _fresh_pr(pr, fresh or current)
    reason = (
        f"PR #{number}: update-branch запрошен, но за {timeout}s ветка не стала "
        f"mergeable (mergeable_state={final_state})."
    )
    if final_state == "dirty":
        raise MergeConflictError(
            reason + " Конфликты с base остаются; PR оставлен открытым.",
            head=head_sha,
        )
    raise HarnessError(
        reason + " Перезапустите publish (`/harness publish`) после проверки PR."
    )


def set_status(
    api: GitHub,
    repo: str,
    sha: str,
    state: str,
    description: str,
    target_url: str | None = None,
    *,
    context: str = CONTEXT,
) -> dict[str, Any]:
    return api.create_status(repo, sha, context, state, description, target_url)


def _evidence_failed(evidence: dict[str, Any]) -> bool:
    if "state" in evidence:
        return str(evidence.get("state") or "").strip().lower() in ("failure", "error")
    return (
        str(evidence.get("status") or "").strip().lower() == "completed"
        and str(evidence.get("conclusion") or "").strip().lower() in FAIL_CONCLUSIONS
    )


def _evidence_success(evidence: dict[str, Any]) -> bool:
    if "state" in evidence:
        return str(evidence.get("state") or "").strip().lower() == "success"
    return (
        str(evidence.get("status") or "").strip().lower() == "completed"
        and str(evidence.get("conclusion") or "").strip().lower() == "success"
    )


def wait_for_checks(
    api: GitHub,
    repo: str,
    sha: str,
    *,
    require_native_ci: bool,
    timeout: int = 600,
    poll: int = 15,
    require_external: bool = False,
    external_since: str | None = None,
    allow_skipped: bool = False,
    pr_number: int | None = None,
    max_transient_errors: int = 5,
) -> tuple[bool, str]:
    """Дождаться provenance-bound harness/verify, external/verify и native CI.

    ``external_since`` — ISO-метка pending-статуса, снятая ДО dispatch внешней
    проверки. Статус external/verify засчитывается только если его
    ``created_at`` строго больше метки: старый success на том же SHA (retry
    publish) не разрешает merge. Статус без ``created_at`` не доказывает
    свежесть = stale. Если ``require_external``, а метки нет, external не
    засчитывается никогда (fail closed).

    Статусы принимаются только для exact SHA и доверенного creator. Check
    runs принимаются только с exact SHA, numeric ``app.id`` и строгим
    same-repo Actions URL. Native evidence дополнительно должно иметь
    test/tests/coverage-подобное имя и provenance нативного CI; conclusion
    проверяется по allowlist (success/neutral, skipped только при
    ``allow_skipped``).

    Транзиентные ошибки сети/5xx не роняют ожидание сразу: до
    ``max_transient_errors`` повторов. Закрытый PR проверять бессмысленно:
    при ``pr_number`` состояние PR проверяется на каждом poll.
    """
    deadline = time.monotonic() + timeout
    last = "no checks yet"
    marker, marker_id = parse_marker(external_since)
    transient_errors = 0
    # Named-channel check runs must come from the explicitly configured
    # harness App; the reviewer identity is not an implicit substitute.
    harness_apps = _app_id_set(env(HARNESS_APP_ENV, ""))
    native_apps = _app_id_set(
        env(NATIVE_CI_APP_IDS_ENV, ""), DEFAULT_NATIVE_CI_APP_IDS
    )
    channel_creators = _creator_set(
        env(STATUS_CREATOR_ENV, "") or env("HARNESS_BOT_LOGIN", ""),
        DEFAULT_STATUS_CREATOR,
    )
    native_creators = _creator_set(
        env(NATIVE_STATUS_CREATORS_ENV, ""),
        DEFAULT_NATIVE_STATUS_CREATORS,
    )

    while time.monotonic() < deadline:
        try:
            if pr_number is not None:
                current_pr = api.get_pull(repo, pr_number) or {}
                if isinstance(current_pr, Mapping):
                    pr_state = str(current_pr.get("state") or "").lower()
                    if pr_state and pr_state != "open":
                        return False, f"PR #{pr_number} is {pr_state}, checks cannot pass"
            # Creator-bearing statuses from the SHA-bound list endpoint; the
            # combined payload has no creator and could never be trusted.
            raw_statuses = fetch_commit_statuses(api, repo, sha)
            checks = api.check_runs(repo, sha) or []
        except HarnessError as exc:
            if not is_transient_error(exc) or transient_errors >= max_transient_errors:
                return False, f"cannot read checks: {exc}"
            transient_errors += 1
            last = f"transient error, retrying: {exc}"
            time.sleep(poll)
            continue
        transient_errors = 0

        # Один context может прийти многократно: берём последний по
        # (created_at, id), а не первый попавшийся.
        statuses = latest_by_context(raw_statuses)

        # meta-review - независимый гейт: failure блокирует merge, даже если
        # формально это не native-тест. Решает последний прогон: retry после
        # failure не должен навсегда закрывать merge.
        review = latest_check_run(checks, REVIEW_CHECK_NAME)
        if (
            review is not None
            and str(review.get("status") or "").strip().lower() == "completed"
        ):
            conclusion = str(review.get("conclusion") or "").strip().lower()
            if conclusion in FAIL_CONCLUSIONS or conclusion not in (
                NATIVE_OK_CONCLUSIONS | {"skipped"}
            ):
                return False, (
                    f"{REVIEW_CHECK_NAME} failed: {conclusion or 'missing-conclusion'}"
                )

        def channel_evidence(name: str) -> dict[str, Any] | None:
            status = statuses.get(name)
            if (
                isinstance(status, dict)
                and _trusted_status(status, repo, sha, channel_creators)
            ):
                return status
            for check in checks:
                if (
                    isinstance(check, dict)
                    and str(check.get("name") or "") == name
                    and _trusted_check_run(check, repo, sha, harness_apps)
                ):
                    return check
            return None

        our = channel_evidence(CONTEXT)
        external = channel_evidence(EXTERNAL_CONTEXT)
        external_created = parse_timestamp((external or {}).get("created_at"))
        external_stale = bool(
            external is not None
            and _older_than_marker(external, external_created, marker, marker_id)
        )
        fresh_external = bool(
            require_external
            and external is not None
            and _evidence_success(external)
            and marker is not None
            and external_created is not None
            and not external_stale
        )

        native: list[dict[str, Any]] = []
        for name, status in statuses.items():
            if is_harness_status(status):
                continue
            if (
                is_native_test_name(name)
                and _trusted_status(status, repo, sha, native_creators)
            ):
                native.append(status)
        for check in checks:
            if not isinstance(check, Mapping):
                continue
            name = str(check.get("name") or "")
            if is_harness_check_run(check):
                continue
            if (
                name != REVIEW_CHECK_NAME
                and is_native_test_name(name)
                and _trusted_check_run(check, repo, sha, native_apps)
            ):
                native.append(check)

        failing: list[str] = []
        pending: list[str] = []
        for item in native:
            name = str(item.get("name") or item.get("context") or "native CI")
            if "state" in item:
                state = str(item.get("state") or "").strip().lower()
                if state == "success":
                    continue
                if state == "pending":
                    pending.append(name)
                else:
                    failing.append(f"{name}={state or 'missing-state'}")
                continue
            status = str(item.get("status") or "").strip().lower()
            conclusion = str(item.get("conclusion") or "").strip().lower()
            if status != "completed":
                pending.append(name)
                continue
            if conclusion in NATIVE_OK_CONCLUSIONS:
                continue
            if conclusion == "skipped" and allow_skipped:
                continue
            failing.append(f"{name}={conclusion or 'missing-conclusion'}")

        if failing:
            return False, f"native CI failed: {', '.join(sorted(set(failing)))}"
        if our and _evidence_failed(our):
            return False, f"{CONTEXT} failed: {our.get('description') or our.get('conclusion') or our.get('state')}"
        if external and _evidence_failed(external) and not external_stale:
            return False, (
                f"{EXTERNAL_CONTEXT} failed: "
                f"{external.get('description') or external.get('conclusion') or external.get('state')}"
            )
        if our is None:
            last = f"{CONTEXT} status is missing or has untrusted provenance"
        elif not _evidence_success(our):
            last = f"{CONTEXT} state is {our.get('state') or our.get('conclusion') or our.get('status')}"
        elif require_external and not fresh_external:
            if external is None:
                last = f"{EXTERNAL_CONTEXT} status is missing"
            elif not _evidence_success(external):
                last = f"{EXTERNAL_CONTEXT} state is {external.get('state') or external.get('conclusion')}"
            elif marker is None:
                last = f"{EXTERNAL_CONTEXT} cannot be proven fresh: no pending marker"
            elif external_created is None:
                last = f"{EXTERNAL_CONTEXT} has no created_at (stale)"
            else:
                last = (
                    f"{EXTERNAL_CONTEXT} success is stale "
                    f"(created_at <= {external_since})"
                )
        elif require_native_ci:
            if not native:
                last = "native CI checks are missing or have untrusted provenance"
            elif pending:
                last = "native CI is still running: " + ", ".join(sorted(set(pending)))
            else:
                return True, "all checks passed"
        else:
            return True, "harness/verify passed"
        time.sleep(poll)
    return False, f"timeout after {timeout}s: {last}"


def close_pr(api: GitHub, repo: str, number: int) -> None:
    try:
        api.update_pull(repo, number, state="closed")
    except HarnessError:
        pass
