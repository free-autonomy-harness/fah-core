#!/usr/bin/env python3
"""P4.3: валидатор «отчёт противоречит сам себе» для progress/state-ишью.

Владелец (2026-12-07): «отчёты противоречат сам себе» — один комментарий
утверждает взаимоисключающее: «задача закрыта» при незалитом PR, «все шаги
✅» при лейбле ``harness:failed``. Такой отчёт хуже отсутствия отчёта:
оператор читает «всё готово» и уходит. Валидатор возвращает список
противоречий, health публикует их в issue (fail-soft: ошибка валидатора
никогда не роняет цикл).

Правила (пары утверждений, которые не могут быть верны одновременно):

1. заявка на закрытие конвейера (лейбл ``harness:done``; ``"finished": true``
   в state или строка «Завершено: да» без оставшихся шагов в ``next``) при
   этапе «Pull request»/«Merge» в состоянии ``pending``/``running``;
2. все этапы progress-блока ``done``/``skipped``/``give-up`` при лейбле
   ``harness:failed`` (``give-up`` — допустимое терминальное состояние:
   done-этап ``queued=done`` + ``done=give-up`` противоречит только failed);
3. ``"finished": true`` в state при этапе в состоянии ``failed``;
4. ``summary`` заявляет «всё готово», а ``next`` указывает следующий шаг
   (правило оркестратора: «либо доделай, либо оставь finished: false»);
5. заявка на закрытие конвейера при этапе «Патч и guard»/«Проверки
   target»/«Внешняя проверка» в состоянии ``pending``/``running`` (#342:
   «задача завершена» при незавершённом конвейере — явная ошибка отчёта,
   а не молчаливый success; ``pr``/``merge`` и ``failed`` уже ловят
   правила 1 и 3).

``"finished": true`` сам по себе не означает закрытия конвейера. По
контракту агента (fah-work prompt: внешние шаги — не блокер ``finished``)
он означает «агент закончил свой turn», а PR/verify/merge/deploy ведёт
харнес уже после агента; оставшиеся шаги агент обязан перечислить в
``next``. Поэтому при непустом ``next`` ``finished`` не считается
done-утверждением, а закрытие конвейера считается отдельно
(``pipeline_finished``) по этапам progress. ``finished`` вместе с упавшим
этапом остаётся противоречием (правило 3): свой turn нельзя объявлять
законченным поверх failed.

Текст для проверки собирает ``collect_issue_text``: тело progress-комментария
(``<!-- harness-progress v1 -->``) + тело state-комментария
(``<!-- harness-state v1 -->``) + строка ``labels: ...``. JSON парсится из
маркированных блоков; если JSON нет, этапы читаются из markdown-строк
(архив «предыдущего прогона» в ``<details>`` не учитывается).

Публикация — ``sync_comment``: один комментарий с маркером на issue.
Повторные прогоны health (каждые 10 минут) не спамят: тело желаемого
комментария сравнивается дословно, PATCH только при изменениях.

Валидатор двухуровневый. Health использует ``find_contradictions`` как
fail-soft-отчёт. Publish перед merge/kernel-dispatch вызывает
``find_merge_blockers``: подмножество противоречий, которые нельзя
объяснить текущей работой publish (failed-этап при done-утверждении,
``finished: true`` вместе с ``harness:failed``, «всё готово» с непустым
``next``, невозможные счётчики), блокирует merge. Pending/running этапов
pr/external/merge в merge-контексте не блокируют: их прямо сейчас ведёт
сам publish, а этап patch в progress вообще не переводится в done.
"""
from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.common import (  # noqa: E402
    PROGRESS_MARKER,
    PROGRESS_STAGES,
    STATE_MARKER,
    HarnessError,
    extract_marked_json,
    latest_marked_comment,
    truthy,
)

# Маркер комментария-отчёта о противоречиях (как harness-progress/harness-state).
CONTRADICTION_MARKER = "<!-- harness-progress-check v1 -->"

# Русские названия этапов из PROGRESS_STAGES — попадают в текст противоречия.
STAGE_LABEL_RU: dict[str, str] = {key: label for key, label in PROGRESS_STAGES}
STAGE_LABEL_BY_RU: dict[str, str] = {label.lower(): key for key, label in PROGRESS_STAGES}

_STAGE_STATES = {"pending", "running", "done", "failed", "skipped", "give-up"}

# Незавершённые состояния этапа: finished: true при них невозможен.
_UNFINISHED_STATES = {"pending", "running"}

# Этапы конвейера, которые обязаны быть завершены при finished: true.
# Набор намеренно ограничен этапами между агентом и merge:
# - pr/merge проверяет правило 1 (done-утверждение при pending/running), а не
#   это правило, иначе на одно противоречие было бы два сообщения;
# - failed-этапы любого вида ловит правило 3;
# - agent идёт до patch: незавершённый агент при finished обычно тянет за
#   собой pending patch/verify и будет виден там;
# - deploy/done относятся к публикации после merge и могут законно отставать
#   от finished в state (живой smoke, внешний оператор), поэтому не флагаются.
# external здесь — этап «Внешняя проверка» progress-конвейера (core
# external/verify), а не «внешние требования» агента из CV166: откладывание
# последних на оператора не отменяет незавершённый этап конвейера; если этап
# неприменим, его помечают skipped, а не pending.
_FINISHED_REQUIRED_STAGES = ("patch", "verify", "external")

# Этапы конвейера после агента: их ведёт харнес (PR, external verify,
# merge, deploy, итог). finished агента их не закрывает — см. pipeline_finished.
_PIPELINE_STAGES = ("pr", "external", "merge", "deploy", "done")

# Правила, которые блокируют merge (``find_merge_blockers``), а не только
# комментируются health'ом. Набор намеренно узкий: в момент merge publish
# сам ведёт pr/external/merge, а этап patch в progress не переводится в
# done, поэтому pending/running-правила дали бы ложный блок на каждом
# штатном merge. Блокируют только утверждения, которые нельзя объяснить
# текущей работой: уже случившийся failed при done-утверждении,
# невозможные счётчики, «всё готово» с непустым next и finished вместе с
# harness:failed.
MERGE_BLOCKING_RULES = frozenset({
    "done-vs-failed-stage",
    "all-done-vs-failed-label",
    "finished-vs-failed-stage",
    "summary-vs-next",
    "finished-vs-failed-label",
    "impossible-counters",
})

# done-утверждения в тексте комментария.
DONE_LABEL = "harness:done"
FINISHED_TRUE_RE = re.compile(r'"finished"\s*:\s*true', re.IGNORECASE)
FINISHED_LINE_RE = re.compile(r"завершено\s*:\s*\*{0,2}\s*да\b", re.IGNORECASE)

# Лейбл failed в тексте (строка labels/… из collect_issue_text или деталь этапа).
FAILED_LABEL = "harness:failed"

# markdown-строка этапа: «- ⏳ **[Pull request](url)**: pending» либо
# «- ✅ **Итог**: done». Достаточно двух форм: с ссылкой и без.
_MARKDOWN_STATE_RE = r"(?:\]\([^)]*\))?\s*\*\*\s*:\s*([a-z-]+)"

# Фразы «всё готово» в summary state-комментария (правило оркестратора).
# Только полные утверждения: широкий префикс «задача полностью» ловил
# «задача полностью провалена» как «готово».
SUMMARY_DONE_PHRASES = (
    "всё готово",
    "все готово",
    "всё сделано",
    "все сделано",
    "всё выполнено",
    "все выполнено",
    "полностью завершена",
)

# Отрицание непосредственно перед фразой: «не всё готово», «ещё не все готово».
_NEGATION_BEFORE_RE = re.compile(r"(?:^|[^\wа-яё])(?:не|not|no)\s*$", re.IGNORECASE)

# «Пустые» значения next, которые не считаются незавершённым шагом.
NEXT_NOOP = {
    "",
    "-",
    "—",
    ".",
    "нет",
    "ничего",
    "none",
    "nothing",
    "n/a",
    "нет шагов",
    "нет следующего шага",
    "нет следующих шагов",
    "задача завершена",
}


def _norm(text: str) -> str:
    return " ".join(str(text or "").split()).lower()


_DETAILS_TAG_RE = re.compile(r"<details\b[^>]*>|</details\s*>", re.IGNORECASE)


def _strip_archive(text: str) -> str:
    """Убрать архив «предыдущего прогона»: прошлый прогон не аргумент.

    Теги считаются с балансом вложенности: <details> может быть вложенным
    (архив внутри архива), и наивный regex до первого </details> оставлял
    внутренний архив в тексте как «текущее утверждение».
    """
    source = str(text or "")
    out: list[str] = []
    depth = 0
    kept_from = 0
    for match in _DETAILS_TAG_RE.finditer(source):
        token = match.group(0)
        if token.startswith("</"):
            if depth == 0:
                continue  # лишний закрывающий тег — оставляем как текст
            depth -= 1
            if depth == 0:
                kept_from = match.end()
        else:
            if depth == 0:
                out.append(source[kept_from : match.start()])
            depth += 1
    if depth == 0:
        out.append(source[kept_from:])
    # Незакрытый <details> тянется до конца: остаток не доверяем.
    return "".join(out)


def _safe_marked_json(text: str, marker: str) -> dict[str, Any] | None:
    """extract_marked_json, который никогда не бросает исключение."""
    try:
        data = extract_marked_json(str(text or ""), marker)
    except Exception:  # noqa: BLE001 — битый JSON не должен ломать проверку
        return None
    return data if isinstance(data, dict) else None


def _archive_ranges(text: str) -> list[tuple[int, int]]:
    """Границы ``<details>``-архивов (с балансом вложенности, как _strip_archive)."""
    ranges: list[tuple[int, int]] = []
    depth = 0
    start = 0
    for match in _DETAILS_TAG_RE.finditer(text):
        if match.group(0).startswith("</"):
            if depth == 0:
                continue
            depth -= 1
            if depth == 0:
                ranges.append((start, match.end()))
        else:
            if depth == 0:
                start = match.start()
            depth += 1
    if depth > 0:
        ranges.append((start, len(text)))
    return ranges


def _marked_json_outside_archive(text: str, marker: str) -> dict[str, Any] | None:
    """_safe_marked_json, но маркер внутри <details>-архива не считается.

    Текстовый анализ уже выбрасывает архив (``_strip_archive``); JSON-блок
    прошлого прогона внутри <details> не должен возвращаться как текущее
    утверждение. Маркер вне архива разбирается ровно как раньше.
    """
    source = str(text or "")
    ranges = _archive_ranges(source)
    position = 0
    while True:
        index = source.find(marker, position)
        if index < 0:
            return None
        if not any(start <= index < end for start, end in ranges):
            return _safe_marked_json(source[index:], marker)
        position = index + len(marker)


def _stage_states_from_json(progress: dict[str, Any]) -> dict[str, str]:
    """Состояния этапов текущего прогона из JSON progress-блока.

    Вложенный ``previous_run`` (архив) не учитывается: он описывает прошлый
    прогон, а не текущее утверждение.
    """
    out: dict[str, str] = {}
    for key, _label in PROGRESS_STAGES:
        item = progress.get(key)
        # Голое строковое значение этапа ("failed") понимаем как state:
        # молча терять упавший этап нельзя, это скрывает противоречие.
        if isinstance(item, str):
            item = {"state": item}
        if not isinstance(item, dict):
            continue
        state = str(item.get("state") or "").strip().lower()
        if state in _STAGE_STATES:
            out[key] = state
    return out


def _stage_states_from_markdown(text: str) -> dict[str, str]:
    """Fallback без JSON: состояния этапов из markdown-строк рендера."""
    out: dict[str, str] = {}
    for line in _strip_archive(text).splitlines():
        norm_line = _norm(line)
        for key, label in PROGRESS_STAGES:
            if key in out or label.lower() not in norm_line:
                continue
            match = re.search(
                re.escape(label.lower()) + _MARKDOWN_STATE_RE, norm_line
            )
            if match and match.group(1) in _STAGE_STATES:
                out[key] = match.group(1)
    return out


def _stage_states(text: str, progress: dict[str, Any] | None) -> dict[str, str]:
    if progress is not None:
        return _stage_states_from_json(progress)
    return _stage_states_from_markdown(text)


def agent_finished(state: dict[str, Any] | None) -> bool:
    """Агент объявил свой turn законченным.

    ``finished`` в state может быть bool, "true"/"да" строкой и т.п. Это
    утверждение об агенте, а не о конвейере: PR/verify/merge/deploy после
    него ведёт харнес (см. ``pipeline_finished``).
    """
    if not isinstance(state, dict):
        return False
    value = _norm(state.get("finished"))
    return truthy(value) or value == "да"


def pipeline_finished(stages: dict[str, str] | None) -> bool:
    """Конвейер закрыт: после агента нет незавершённых/упавших этапов.

    Чистая функция над состояниями этапов progress. Пустой или неизвестный
    набор закрытием не считается: отсутствие отчёта не доказательство.
    ``deploy`` может законно отставать от merge (live smoke у оператора),
    поэтому merge=done уже считается закрытием и без этапа «Итог».
    """
    recorded = {
        key: value for key, value in (stages or {}).items() if key in _PIPELINE_STAGES
    }
    if not recorded:
        return False
    if any(
        # Не-строковое значение этапа не доказывает завершение: fail-closed
        # вместо TypeError на unhashable (list/dict) враждебного входа.
        not isinstance(value, str)
        or value in _UNFINISHED_STATES
        or value == "failed"
        for value in recorded.values()
    ):
        return False
    if "give-up" in recorded.values():
        return False
    return recorded.get("done") == "done" or recorded.get("merge") == "done"


def _finished_claims_closure(
    state: dict[str, Any] | None, stages: dict[str, str]
) -> bool:
    """``finished: true`` заявляет закрытие конвейера только при пустом next.

    Если ``next`` называет оставшиеся шаги (по контракту агента внешние шаги
    живут там, пока ``finished`` уже true), это agent_finished: PR/verify/
    merge ведёт харнес, и pending-этапы конвейера не противоречат отчёту.
    Уже закрытый конвейер (``pipeline_finished``) заявлять нечего.
    Без state JSON (legacy markdown-комментарий) заявки нет: ``finished``
    утверждать не на чем. Прежнее поведение для done-sources там сохраняет
    ``find_contradictions`` отдельно.
    """
    if not agent_finished(state):
        return False
    if pipeline_finished(stages):
        return False
    return _norm((state or {}).get("next")) in NEXT_NOOP


def _done_sources(
    raw: str, state: dict[str, Any] | None, *, pipeline_claim: bool
) -> list[str]:
    """Какие именно done-утверждения найдены (для текста противоречия)."""
    norm = _norm(raw)
    sources: list[str] = []
    if DONE_LABEL in norm:
        sources.append(f"лейбл `{DONE_LABEL}`")
    if pipeline_claim:
        if FINISHED_TRUE_RE.search(norm) or agent_finished(state):
            sources.append("state: `finished: true`")
        if FINISHED_LINE_RE.search(norm):
            sources.append("строка «Завершено: да»")
    return sources


def _claims_all_done(summary: str) -> bool:
    """Есть ли в summary неотрицаемое утверждение «всё готово».

    «не всё готово» и «ещё не все готово» содержат ту же подстроку, но
    означают обратное; отрицание проверяется прямо перед фразой.
    """
    text = _norm(summary)
    for phrase in SUMMARY_DONE_PHRASES:
        start = 0
        while True:
            index = text.find(phrase, start)
            if index < 0:
                break
            prefix = text[max(0, index - 16) : index]
            if not _NEGATION_BEFORE_RE.search(prefix):
                return True
            start = index + len(phrase)
    return False


# next, который описывает шаги конвейера (merge/verify/checks/deploy), а не
# оставшуюся работу агента: по #377 finished с таким next — agent_finished,
# конвейер ещё ведёт харнес. Такой next не противоречит summary «всё готово».
_PIPELINE_NEXT_RE = re.compile(
    r"(?:"
    r"готов[аоы]?\s+к\s+(?:merge|мерж\w*)|"
    r"ready\s+(?:to|for)\s+merge|"
    r"merge[-\s]?ready|"
    r"(?:merge|мерж\w*)\s*(?:pr\b|пул\w*|pull|#\d+)|"
    r"(?:merge|мерж\w*)\s*$|"
    r"(?:merge|мерж\w*)\s+(?:after|после)\s+"
    r"(?:review|ревью|checks?|провер\w*)|"
    r"(?:pr|pull request)\s*#?\d*[^\n]{0,20}?(?:merge|мерж\w*)|"
    r"(?:запустить|дождаться|проверить|ждать)\s+(?:внешн\w*\s+)?"
    r"(?:провер\w*|checks?|чек\w*|meta-?review|ревью|review)|"
    r"(?:wait(?:ing)?|await|watch|run|check|verify)\s+(?:for\s+)?(?:the\s+)?"
    r"(?:external\s+)?(?:checks?|ci|tests?|review|verification|verify)|"
    r"внешн\w*\s+(?:провер\w*|verify)|"
    r"(?:депло\w*|deploy\w*)"
    r")",
    re.IGNORECASE,
)
# Явная работа агента в next отменяет скидку на шаг конвейера: «merge после
# фикса теста» — это не только merge. Английские формы важны: next часто
# пишется по-английски («fix before merge»).
_NEXT_WORK_RE = re.compile(
    r"(?:фикс|чинить|починить|исправить|поправить|доделать|доработать|"
    r"написать|дописать|переделать|довести|тест|код\b|"
    r"\bfix(?:es|ing|ed)?\b|\bdebug\w*|\bimplement\w*|\bpatch(?:ing|ed)?\b|"
    r"\brefactor\w*|\binvestigat\w*|\bwrit(?:e|ing)\b)",
    re.IGNORECASE,
)
# Действие конвейера, которое может быть отменено негацией.
_NEXT_ACTION = r"(?:merge|мерж\w*|депло\w*|deploy\w*|verify|провер\w*)"
_NEXT_NEGATION = (
    r"(?:не|нет|нельзя|no|not|don'?t|отмен\w*|cancel\w*|стоп|stop|blocked?)"
)
# Отрицание/отмена шага конвейера не разрешение: «не merge» и «отменить
# деплой» противоречат summary «всё готово», а не объясняют его. Негация
# относится к шагу, только если стоит вплотную к самому действию:
# «no blockers» или «blockers: none» — не «no merge».
_NEXT_NEGATED_STEP_RE = re.compile(
    rf"{_NEXT_NEGATION}\s+(?:\w+\s+){{0,2}}?{_NEXT_ACTION}"
    rf"|{_NEXT_ACTION}\s+(?:\w+\s+){{0,1}}?{_NEXT_NEGATION}",
    re.IGNORECASE,
)
# Идиомы «всё чисто»: снятие блокеров, а не отмена шага. Вырезаются перед
# проверкой негации, иначе «Merge PR, no blockers» читалось бы как «no merge».
_NEXT_CLEARANCE_RE = re.compile(
    r"(?:"
    r"\b(?:no|zero|0)\s+(?:\w+\s+){0,2}?(?:blockers?|issues?|problems?|failures?)\b|"
    r"\bнет\s+(?:\w+\s+){0,2}?блокеров?\b|"
    r"\bblockers?\s*:\s*(?:none|no|0|нет)\b|"
    r"\b(?:not|nothing)\s+(?:\w+\s+){0,2}?block(?:ed|ing)\b"
    r")",
    re.IGNORECASE,
)


def _next_is_pipeline_step(next_value: str) -> bool:
    """next описывает шаг конвейера, а не оставшуюся работу агента (#377).

    Отрицание («не merge», «отменить деплой») не даёт разрешения: это
    по-прежнему противоречие с summary «всё готово». Негация при постороннем
    слове («no blockers», «blockers: none») шаг не отменяет: это идиома
    «блокеров нет», и она разрешение, а не запрет.
    """
    text = _norm(next_value)
    if _NEXT_NEGATED_STEP_RE.search(_NEXT_CLEARANCE_RE.sub(" ", text)):
        return False
    if _NEXT_WORK_RE.search(text):
        return False
    if _NEXT_CLEARANCE_RE.search(text):
        return True
    return bool(_PIPELINE_NEXT_RE.search(text))


@dataclass(frozen=True)
class _Finding:
    """Одно противоречие и набор правил, которыми оно объясняется."""

    rules: frozenset[str]
    message: str


def _nonneg_int(value: Any) -> int | None:
    """Неотрицательное целое из внешнего JSON; мусор и Infinity → None.

    ``int(float('inf'))`` бросает OverflowError, а не ValueError: без него
    исключение уходило из валидатора в publish, и PR закрывался с удалением
    ветки вместо keep_pr.
    """
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def _find(text: str) -> list[_Finding]:
    raw = str(text or "")
    if not raw.strip():
        return []

    progress = _marked_json_outside_archive(raw, PROGRESS_MARKER)
    state = _marked_json_outside_archive(raw, STATE_MARKER)
    # Архив прошлого прогона выбрасываем из текстового анализа: строки
    # «предыдущего прогона» не описывают текущее состояние задачи.
    stripped = _strip_archive(raw)
    norm = _norm(stripped)
    stages = _stage_states(stripped, progress)

    findings: list[_Finding] = []

    # finished с непустым next = agent_finished, а не закрытие конвейера:
    # внешние шаги (verify/merge) агент по контракту пишет в next.
    finished_claim = _finished_claims_closure(state, stages)
    # Legacy markdown без state JSON разделить не даёт: для done-sources
    # сохраняем прежнее поведение (строка «Завершено: да»), но правило 5
    # ниже без state не заявляет finished, которого нет.
    done_sources = _done_sources(
        stripped,
        state,
        pipeline_claim=finished_claim if state is not None else True,
    )
    # failed-этап так же несовместим с done-утверждением, как pending:
    # «задача закрыта» при упавшем PR/merge — противоречие. Если state сам
    # утверждает finished: true, failed-этап уже ловит правило 3 — не дублируем.
    failed_counts = not agent_finished(state)
    unfinished_stages = [
        key
        for key in ("pr", "merge")
        if stages.get(key) in _UNFINISHED_STATES
        or (failed_counts and stages.get(key) == "failed")
    ]
    if done_sources and unfinished_stages:
        names = " / ".join(
            f"«{STAGE_LABEL_RU[key]}» ({stages[key]})" for key in unfinished_stages
        )
        # pending/running штатны, пока publish сам ведёт PR/merge; failed —
        # уже случившийся сбой, его merge-гейт не пропускает.
        rules = (
            {"done-vs-failed-stage"}
            if any(stages[key] == "failed" for key in unfinished_stages)
            else {"done-vs-unfinished-stage"}
        )
        findings.append(
            _Finding(
                frozenset(rules),
                "задача объявлена закрытой (" + ", ".join(done_sources)
                + f"), но этап {names}",
            )
        )

    failed_stages = sorted(key for key, st in stages.items() if st == "failed")
    failed_claim = FAILED_LABEL in norm
    # Все записанные этапы терминальны (и хотя бы один done) при лейбле
    # failed: skipped-only отчёт не считается «всё завершено».
    all_stages_finished = bool(stages) and all(
        st in {"done", "skipped", "give-up"} for st in stages.values()
    )
    if failed_claim and "done" in stages.values() and all_stages_finished:
        findings.append(
            _Finding(
                frozenset({"all-done-vs-failed-label"}),
                f"все этапы progress-блока завершены (done/skipped/give-up), "
                f"но задача помечена `{FAILED_LABEL}`",
            )
        )

    if agent_finished(state) and failed_stages:
        names = ", ".join(f"«{STAGE_LABEL_RU[key]}»" for key in failed_stages)
        findings.append(
            _Finding(
                frozenset({"finished-vs-failed-stage"}),
                "state утверждает `finished: true`, но этап " + names + " — failed",
            )
        )

    # #342: заявка на закрытие конвейера требует завершённых этапов. pr/merge
    # ловит правило 1, failed-этапы — правило 3; патч, проверки target и
    # внешняя проверка в pending/running раньше проходили молча, и отчёт
    # «задача завершена» выглядел успехом при живом конвейере. finished с
    # непустым next сюда не входит: это agent_finished, конвейер ещё ведёт
    # харнес (см. docstring правил 1 и 5). Лейбл harness:done закрывает
    # задачу независимо от next (как в правиле 1), поэтому возвращает
    # правило 5 в силу; без state finished не заявляется вовсе.
    closure_claim = finished_claim or (
        DONE_LABEL in norm and agent_finished(state)
    )
    if closure_claim:
        unfinished = [
            key
            for key in _FINISHED_REQUIRED_STAGES
            if stages.get(key) in _UNFINISHED_STATES
        ]
        if unfinished:
            names = ", ".join(
                f"«{STAGE_LABEL_RU[key]}» ({stages[key]})" for key in unfinished
            )
            if len(unfinished) == 1:
                message = (
                    "state утверждает `finished: true`, но этап "
                    + names
                    + " не завершён"
                )
            else:
                message = (
                    "state утверждает `finished: true`, но этапы "
                    + names
                    + " не завершены"
                )
            findings.append(
                _Finding(frozenset({"finished-vs-unfinished-stage"}), message)
            )

    # finished вместе с harness:failed — прямое противоречие независимо от
    # этапов: задача не может быть одновременно завершённой и помеченной
    # провалившейся (правило 2 требует ещё и все этапы терминальными).
    # failed-этап при finished уже ловит правило 3 выше — не дублируем.
    if agent_finished(state) and failed_claim and not failed_stages:
        findings.append(
            _Finding(
                frozenset({"finished-vs-failed-label"}),
                f"state утверждает `finished: true`, "
                f"но задача помечена `{FAILED_LABEL}`",
            )
        )

    if isinstance(state, dict):
        summary = _norm(state.get("summary"))
        next_value = _norm(state.get("next"))
        # «Всё готово» + next про merge/verify/деплой не противоречие: по #377
        # next держит шаги конвейера, которые ведёт харнес (agent_finished).
        # Противоречие остаётся, если next обещает ещё работу агента.
        if (
            _claims_all_done(summary)
            and next_value not in NEXT_NOOP
            and not _next_is_pipeline_step(next_value)
        ):
            findings.append(
                _Finding(
                    frozenset({"summary-vs-next"}),
                    "summary заявляет «всё готово», но next указывает следующий шаг: "
                    + f"«{str(state.get('next')).strip()[:120]}»",
                )
            )
        # Счётчики, которые не могут быть правдой одновременно: неудачных
        # сабагентов больше, чем всех вызовов. Это невозможное число, а не
        # стилистика отчёта.
        subagents = state.get("subagents")
        if isinstance(subagents, dict):
            calls = _nonneg_int(subagents.get("calls"))
            failed = _nonneg_int(subagents.get("failed"))
            # Infinity/NaN из json.loads: int() бросает OverflowError (для NaN
            # хватает ValueError), и раньше это уходило трейсбеком из
            # валидатора в publish: PR закрывался, ветка удалялась вместо
            # keep_pr. Неконечный счётчик — тоже невозможное число.
            nonfinite = [
                f"{name}={subagents[name]!r}"
                for name in ("calls", "failed")
                if isinstance(subagents.get(name), float)
                and not math.isfinite(subagents[name])
            ]
            if nonfinite:
                findings.append(
                    _Finding(
                        frozenset({"impossible-counters"}),
                        "счётчики сабагентов не конечные числа: "
                        + ", ".join(nonfinite),
                    )
                )
            elif calls is not None and failed is not None and failed > calls:
                findings.append(
                    _Finding(
                        frozenset({"impossible-counters"}),
                        "счётчики сабагентов не сходятся: "
                        f"failed={failed} > calls={calls}",
                    )
                )
    return findings


def _messages(findings: Iterable[_Finding]) -> list[str]:
    # Порядок детерминированный и без дублей: тело комментария-отчёта
    # сравнивается дословно, поэтому нестабильный список ломал бы dedupe.
    return sorted(dict.fromkeys(finding.message for finding in findings))


def find_contradictions(text: str) -> list[str]:
    """Список противоречий в тексте (progress + state + labels); [] — чисто.

    Чистая функция: никакого API, никакого I/O — тестируется на строках.
    Это fail-soft-набор для health: сюда входят и противоречия, которые в
    момент merge объясняются текущей работой publish (см.
    ``find_merge_blockers``).
    """
    return _messages(_find(text))


def find_merge_blockers(text: str) -> list[str]:
    """Противоречия, при которых merge/kernel-dispatch запрещён (D4).

    Подмножество ``find_contradictions`` с явным порогом: только то, что
    нельзя списать на этапы, которые publish ведёт прямо сейчас
    (``MERGE_BLOCKING_RULES``). Чистая функция; пустой текст или старый
    формат без маркеров даёт [] — отсутствие отчёта не выдумывает
    противоречий, а merge и так отдельно требует ``finished: true``.
    """
    return _messages(
        finding for finding in _find(text) if finding.rules & MERGE_BLOCKING_RULES
    )


def collect_issue_text(
    progress_body: str,
    state_body: str,
    labels: Iterable[str] = (),
) -> str:
    """Склеить тексты задачи: progress-комментарий + state + лейблы.

    Лейблы добавляются строкой ``labels: ...`` — правила валидатора
    («harness:done», «harness:failed») работают на тексте, поэтому факт
    лейблов подмешивается явно.
    """
    parts = [str(progress_body or ""), str(state_body or "")]
    named = [str(label).strip() for label in (labels or ()) if str(label).strip()]
    if named:
        parts.append("labels: " + ", ".join(named))
    return "\n\n".join(part for part in parts if part.strip())


def _issue_text(
    comments: list[dict[str, Any]],
    labels: Iterable[str],
    bot: str,
) -> str:
    """Текст последних bot-блоков progress/state + лейблы (без новых GET)."""
    progress = latest_marked_comment(comments, PROGRESS_MARKER, bot)
    state = latest_marked_comment(comments, STATE_MARKER, bot)
    return collect_issue_text(
        str((progress or {}).get("body") or ""),
        str((state or {}).get("body") or ""),
        labels,
    )


def scan_issue(
    comments: list[dict[str, Any]],
    labels: Iterable[str] = (),
    *,
    bot: str = "",
) -> list[str]:
    """Противоречия по готовому списку комментариев issue (без новых GET)."""
    return find_contradictions(_issue_text(comments, labels, bot))


def scan_merge_blockers(
    comments: list[dict[str, Any]],
    labels: Iterable[str] = (),
    *,
    bot: str = "",
) -> list[str]:
    """Противоречия-блокеры merge по комментариям issue (без новых GET).

    Тот же вход, что у ``scan_issue``, но выход урезан до
    ``find_merge_blockers``: publish не должен останавливаться на
    pending/running этапах, которые ведёт сам.
    """
    return find_merge_blockers(_issue_text(comments, labels, bot))


def render_check_comment(contradictions: Iterable[str] = ()) -> str:
    """Тело комментария-отчёта; детерминировано для dedupe по дословному телу."""
    items = sorted(dict.fromkeys(str(item).strip() for item in (contradictions or ()) if str(item).strip()))
    lines = [CONTRADICTION_MARKER, "## Harness: отчёт противоречит сам себе", ""]
    if items:
        lines += [
            "В progress/state-комментарии найдены взаимоисключающие утверждения "
            "(валидатор P4.3, fail-soft — на работу цикла не влияет):",
            "",
        ]
        lines += [f"{index}. {item}" for index, item in enumerate(items, 1)]
        lines += ["", "_Приведите отчёт задачи к одному мнению: либо продолжаем, либо закрыто._", ""]
    else:
        lines += [
            "Ранее найденные противоречия в актуальных комментариях задачи "
            "больше не воспроизводятся.",
            "",
        ]
    return "\n".join(lines)


def sync_comment(
    api: Any,
    repo: str,
    number: int,
    contradictions: Iterable[str] = (),
    *,
    bot: str,
    comments: list[dict[str, Any]] | None = None,
) -> str:
    """Опубликовать/обновить комментарий-отчёт; вернуть действие.

    Anti-spam: health зовёт это каждые 10 минут, поэтому комментарий
    создаётся один раз и дальше только редактируется; при неизменном теле
    записи нет вовсе. Список ``comments`` передаётся готовым (health уже
    скачал комментарии), чтобы не дёргать API второй раз.
    """
    # has_items решает, что делать с комментарием, и не должен зависеть от
    # текста рендера (подстрочный поиск ломался, если фраза попадала в сам
    # текст противоречия). Источник истины — список items.
    items = sorted(
        dict.fromkeys(
            str(item).strip()
            for item in (contradictions or ())
            if str(item).strip()
        )
    )
    body = render_check_comment(items)
    has_items = bool(items)
    if comments is None:
        comments = api.issue_comments(repo, number)
    existing = latest_marked_comment(list(comments), CONTRADICTION_MARKER, bot)
    if existing is not None and str(existing.get("body") or "") == body:
        return "same"
    if existing is not None:
        # id приходит из JSON API: кривое значение не должно ронять health
        # трейсбеком (int(Infinity) → OverflowError).
        comment_id = _nonneg_int(existing.get("id"))
        if comment_id is not None:
            try:
                api.update_comment(repo, comment_id, body)
                return "updated" if has_items else "resolved"
            except HarnessError:
                pass  # комментарий удалён между GET и PATCH — создадим новый
    if has_items:
        api.comment(repo, number, body)
        return "created"
    return "clean"
