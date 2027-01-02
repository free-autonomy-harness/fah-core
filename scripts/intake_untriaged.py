#!/usr/bin/env python3
"""Intake полностью немаркированных issues (issue #322, run 50125204681).

Инцидент: workflow `core / dispatch` будил job только по issues с
`harness:task`/`target:*`, поэтому полностью unlabelled issue (issue #322,
`labels: []`, `author: beassaf01`, association MEMBER) не запускал dispatch
вообще — run 50125204681 завершился `skipped`, и issue никогда не доходил
до `triage_issue`. Даже schedule-прогон `scripts/dispatch.py` выбирает
только `harness:task`/`harness:continue`, поэтому без стартового лейбла
задача не попадает ни в одну очередь.

Этот pass выполняется ПЕРЕД `python scripts/dispatch.py` в том же шаге
workflow (см. `.github/workflows/dispatch.yml`) и выдаёт стартовый лейбл
open issue без единого `harness:*` и без единого `target:*`:

* автор из ALLOWED_TASK_AUTHORS (OWNER/MEMBER/COLLABORATOR(+CONTRIBUTOR по
  HARNESS_ALLOW_CONTRIBUTOR)) → `harness:task`;
* иначе доверенный бот (существующая семантика `scripts.dispatch`) →
  `harness:backlog`;
* недоверенный автор → skip без каких-либо мутаций;
* issue с любым `harness:*` или `target:*`, а также PR — no-op
  (идемпотентность: второй pass ничего не меняет).

Никакого LLM здесь нет: title/body/title-prefix triage, выдача
`target:*` и dispatch в work выполняет существующий `scripts/dispatch.py`
в том же прогоне (например, `[fain] ...` из заголовка issue #322 он
разберёт сам после появления `harness:task`).
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import GitHubError, HarnessError, env  # noqa: E402
from scripts.dispatch import (  # noqa: E402
    ALLOWED_TASK_AUTHORS,
    GitHub,
    association_allowed,
    author_allowed,
    issue_labels,
    log,
    unconfirmed_verdict_pending,
)

# Категория кандидата: лейблы, при наличии любого из которых issue уже
# обслуживается существующими механизмами (очереди/триажа/target-register).
_SKIP_PREFIXES = ("harness:", "target:")


def decide_label(association: str, login: str) -> str | None:
    """Стартовый лейбл для untriaged issue или ``None`` (skip без мутаций).

    Семантика полностью совпадает с ``intake_targeted_issues`` из
    ``scripts.dispatch``: association из ``ALLOWED_TASK_AUTHORS``
    (с учётом HARNESS_ALLOW_CONTRIBUTOR) → ``harness:task``, иначе
    доверенный бот → ``harness:backlog``, иначе skip.
    """
    if not author_allowed(association, login):
        return None
    return "harness:task" if association_allowed(association) else "harness:backlog"


def intake_untriaged_issues(api: Any, core_repo: str) -> list[int]:
    """Выдать стартовый лейбл open issue без harness:*/target:*.

    Возвращает номера issue, которым лейбл выдан в этом прогоне. Скан всей
    открытой очереди core (limit=500), как у ``intake_targeted_issues``.
    Ошибка выдачи лейбла конкретному issue логируется и не останавливает
    остальные; ошибка чтения списка — исключение наверх (main → exit 1).
    """
    intake: list[int] = []
    for issue in api.list_issues(core_repo, state="open", limit=500):
        if issue.get("pull_request"):
            continue
        labels = issue_labels(issue)
        if any(label.startswith(_SKIP_PREFIXES) for label in labels):
            continue
        if unconfirmed_verdict_pending(labels):
            # Вердикт ревьюера ещё не вынесен: стартовый harness:task не
            # выдаём, иначе агент стартует по неподтверждённому сигналу.
            log(
                f"intake-untriaged: issue #{issue.get('number')} skipped: "
                "unconfirmed без confirmed"
            )
            continue
        association = str(issue.get("author_association") or "").upper()
        login = str((issue.get("user") or {}).get("login") or "")
        label = decide_label(association, login)
        if label is None:
            log(f"intake-untriaged: issue #{issue.get('number')} skipped: untrusted author")
            continue
        number = int(issue["number"])
        try:
            api.add_labels(core_repo, number, [label])
        except Exception as exc:  # noqa: BLE001 — ошибка одного issue не блокирует остальные
            log(f"intake-untriaged: issue #{number}: не удалось выдать {label} ({exc}) — continue")
            continue
        log(f"intake-untriaged: issue #{number} -> {label}")
        intake.append(number)
    return intake


def main() -> int:
    # Доверенные association — тот же публичный контракт, что и в dispatch.
    log(f"intake-untriaged: trusted associations: {sorted(ALLOWED_TASK_AUTHORS)}")
    try:
        core_repo = env("GITHUB_REPOSITORY", required=True)
        api = GitHub()
        intake = intake_untriaged_issues(api, core_repo)
    except (GitHubError, HarnessError) as exc:
        # Fail-soft для вызывающего workflow: он всё равно продолжает к
        # scripts/dispatch.py (см. dispatch.yml); ненулевой exit виден в логе.
        print(f"intake-untriaged: failed ({exc})", file=sys.stderr)
        return 1
    log(f"intake-untriaged: labeled {len(intake)} issue(s): {intake}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
