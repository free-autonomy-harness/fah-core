"""Выбор потока ревью для dispatch meta-review (схема владельца 2026-12-17).

Все meta-review выполняются в fah-verify через ОДИН NVIDIA API key;
параллельные ревью распределяются по декларативным потокам (1: minimax →
glm, 2: inkling → mistral, 3: kimi). Источник правды списка потоков и
моделей — ``fah-verify: scripts/review_streams.py``; dispatcher здесь
только выбирает СВОБОДНЫЙ поток с наименьшим номером по live active
meta-review runs и несёт выбор + ordered fallback metadata в payload.

Контракт (общий с ревьюером): k активных meta-review прогонов fah-verify
считаются занимающими потоки 1..k по порядку; новый запрос берёт
минимальный свободный (0 активных → поток 1, 1 → поток 2, 2 → поток 3,
≥3 → поток 1 с пометкой shared). Гонка между dispatcher'ами снимается
ревьюером: свежий список активных прогонов на старте ревью смещает
назначение на следующий свободный поток. Выбор потока — оптимизация, а
не гейт: ошибка API возвращает ``None`` и dispatch уходит без stream
(ревьюер выберет поток сам по своему свежему списку); это не делает
merge fail-closed и не меняет вердиктов.
"""
from __future__ import annotations

from typing import Any

META_REVIEW_WORKFLOW_FILE = "meta-review.yml"

# Число декларативных потоков ревью. Источник правды — fah-verify
# (scripts/review_streams.py); при расширении списка потоков там значение
# здесь обновляется тем же PR (расхождение деградирует только к share,
# вердикты и гейты не страдают).
REVIEW_STREAM_COUNT = 3


def count_active_meta_review_runs(gh: Any, verify_repo: str) -> int | None:
    """Число активных (in_progress/queued) meta-review прогонов fah-verify.

    Любая ошибка API/неожиданный payload → ``None`` (fail-soft: выбор
    потока не гейт; dispatch уйдёт без stream-полей).
    """
    total = 0
    for status in ("in_progress", "queued"):
        try:
            data = gh.get(
                f"/repos/{verify_repo}/actions/workflows/"
                f"{META_REVIEW_WORKFLOW_FILE}/runs?status={status}&per_page=1"
            )
        except Exception:  # noqa: BLE001 — выбор потока не должен ронять dispatch
            return None
        if not isinstance(data, dict):
            return None
        value = data.get("total_count")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        total += value
    return total


def select_review_stream(
    gh: Any, verify_repo: str
) -> tuple[int | None, int | None, str | None]:
    """Свободный поток с наименьшим номером + ordered fallback metadata.

    Возвращает ``(stream, assumed_active, fallback_streams)``; при ошибке
    API — ``(None, None, None)`` и dispatch выполняется без stream-полей
    (ревьюер выберет поток сам по своему свежему списку активных
    прогонов).
    """
    active = count_active_meta_review_runs(gh, verify_repo)
    if active is None:
        return None, None, None
    bounded = min(max(active, 0), REVIEW_STREAM_COUNT)
    if bounded < REVIEW_STREAM_COUNT:
        stream = bounded + 1
    else:
        # Все потоки заняты: ревью идёт наименьшем номере параллельно
        # (share), гонку снимает ревьюер свежим списком.
        stream = 1
    fallbacks = [str(sid) for sid in range(1, REVIEW_STREAM_COUNT + 1) if sid != stream]
    return stream, active, ",".join(fallbacks)


def stream_payload_fields(
    stream: int | None, assumed_active: int | None, fallback_streams: str | None
) -> dict[str, Any]:
    """Поля stream metadata для client_payload meta-review.

    Пустой dict при ``stream is None`` — payload совместим со старым
    ревьюером (лишние поля он игнорирует, но не отправляем их без выбора).
    """
    if stream is None:
        return {}
    fields: dict[str, Any] = {
        "stream": int(stream),
        "fallback_streams": str(fallback_streams or ""),
    }
    if assumed_active is not None:
        # Audit metadata: на каком счётчике активных прогонов dispatcher
        # делал выбор (ревьюер сверяет со своим свежим списком).
        fields["assumed_active"] = int(assumed_active)
    return fields
