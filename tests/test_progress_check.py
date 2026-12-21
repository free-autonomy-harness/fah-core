"""P4.3: регрессия «отчёт противоречит сам себе» (валидатор progress/state).

Один и тот же отчёт не должен утверждать взаимоисключающее: «задача
закрыта» при незалитом PR, «все шаги ✅» при лейбле ``harness:failed``,
``finished: true`` при упавшем этапе, «всё готово» в summary при
непустом next. Валидатор — чистая функция ``find_contradictions`` на
тексте (progress-комментарий + state + строка labels), интеграция в
``core / health`` — fail-soft с одним комментарием-отчётом на issue
(anti-spam: тело сравнивается дословно).
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import health, progress_check  # noqa: E402
from scripts.common import (  # noqa: E402
    PROGRESS_MARKER,
    HarnessError,
    render_progress,
    state_comment,
)

BOT = "free-autonomy-harness-bot[bot]"


def bot_comment(body: str, comment_id: int = 1) -> dict[str, Any]:
    return {"id": comment_id, "body": body, "user": {"login": BOT}}


def human_comment(body: str, comment_id: int = 2) -> dict[str, Any]:
    return {"id": comment_id, "body": body, "user": {"login": "someone-else"}}


def all_done_progress() -> dict[str, Any]:
    return {
        "queued": {"state": "done"},
        "dispatch": {"state": "done"},
        "agent": {"state": "done"},
        "patch": {"state": "done"},
        "verify": {"state": "done"},
        "pr": {"state": "done"},
        "external": {"state": "done"},
        "merge": {"state": "done"},
        "deploy": {"state": "done"},
        "done": {"state": "done"},
    }


class FindContradictionsTest(unittest.TestCase):
    def test_clean_report_is_silent(self) -> None:
        """Живой цикл (работа продолжается, PR слит) — ни одного противоречия."""
        progress = {
            "queued": {"state": "done"},
            "dispatch": {"state": "done"},
            "agent": {"state": "done"},
            "pr": {"state": "done"},
            "merge": {"state": "done"},
        }
        text = progress_check.collect_issue_text(
            render_progress(progress),
            state_comment(
                {
                    "iteration": 2,
                    "finished": False,
                    "plan": ["шаг 1", "шаг 2"],
                    "summary": "сделан первый шаг",
                    "next": "довести тесты",
                }
            ),
            ["harness:continue", "target:core"],
        )
        self.assertEqual(progress_check.find_contradictions(text), [])

    def test_done_claim_with_pending_pr(self) -> None:
        """«Задача закрыта» при этапе Pull request = pending — противоречие."""
        progress = {"agent": {"state": "done"}, "pr": {"state": "pending"}}
        text = progress_check.collect_issue_text(
            render_progress(progress),
            state_comment({"iteration": 1, "finished": True}),
            [],
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("pending", contradictions[0])
        self.assertIn("Pull request", contradictions[0])

    def test_done_label_with_pending_merge(self) -> None:
        """Лейбл harness:done + этап Merge pending — противоречие."""
        progress = {"pr": {"state": "done"}, "merge": {"state": "pending"}}
        text = progress_check.collect_issue_text(
            render_progress(progress), "", ["harness:done"]
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Merge", contradictions[0])
        self.assertIn("harness:done", contradictions[0])

    def test_all_done_with_failed_label(self) -> None:
        """Все этапы ✅ при лейбле harness:failed — противоречие."""
        text = progress_check.collect_issue_text(
            render_progress(all_done_progress()), "", ["harness:failed"]
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("harness:failed", contradictions[0])

    def test_give_up_state_is_a_known_terminal_stage(self) -> None:
        """``done.state="give-up"`` не теряется валидатором как неизвестное."""
        progress = {
            "agent": {"state": "done"},
            "done": {"state": "give-up"},
        }
        comments = [bot_comment(render_progress(progress))]
        self.assertEqual(progress_check.scan_issue(comments, [], bot=BOT), [])

        # Если failed остался рядом с terminal give-up, это уже противоречие.
        contradictions = progress_check.scan_issue(
            comments, ["harness:failed"], bot=BOT
        )
        self.assertEqual(len(contradictions), 1)
        self.assertIn("harness:failed", contradictions[0])

    def test_give_up_state_is_recognized_in_markdown_fallback(self) -> None:
        """Старый markdown-комментарий без JSON тоже понимает give-up."""
        body = (
            "## Harness: что происходит\n"
            "- ✅ **Агент и модель**: done\n"
            "- ⏹️ **Итог**: give-up\n"
        )
        text = progress_check.collect_issue_text(
            body, "", ["harness:failed"]
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("harness:failed", contradictions[0])

    def test_failed_stage_with_failed_label_is_consistent(self) -> None:
        """Упавший этап + лейбл harness:failed — это согласовано, не противоречие."""
        progress = {
            "agent": {"state": "done"},
            "patch": {"state": "failed", "detail": "guard reject"},
        }
        text = progress_check.collect_issue_text(
            render_progress(progress), "", ["harness:failed"]
        )
        self.assertEqual(progress_check.find_contradictions(text), [])

    def test_finished_true_with_failed_stage(self) -> None:
        """state finished=true при упавшем этапе — противоречие."""
        progress = {"pr": {"state": "failed"}}
        text = progress_check.collect_issue_text(
            render_progress(progress),
            state_comment({"iteration": 3, "finished": True}),
            [],
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("finished: true", contradictions[0])
        self.assertIn("failed", contradictions[0])

    def test_summary_vse_gotovo_with_next_step(self) -> None:
        """summary «всё готово» + непустой next — противоречие (правило оркестратора)."""
        text = progress_check.collect_issue_text(
            "",
            state_comment(
                {
                    "iteration": 1,
                    "finished": False,
                    "summary": "всё готово, задача закрыта",
                    "next": "поправить flaky-тест",
                }
            ),
            [],
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("next", contradictions[0])

    def test_summary_vse_gotovo_with_noop_next_is_silent(self) -> None:
        """«Всё готово» с пустым/заглушечным next — не противоречие."""
        for next_value in ("", "—", "нет", "ничего", "нет следующих шагов"):
            text = progress_check.collect_issue_text(
                "",
                state_comment({"summary": "всё готово", "next": next_value}),
                [],
            )
            self.assertEqual(
                progress_check.find_contradictions(text),
                [],
                f"next={next_value!r} не должен считаться незавершённым шагом",
            )

    def test_summary_vse_gotovo_with_pipeline_next_is_silent(self) -> None:
        """next про merge/verify/деплой ведёт харнес: по #377 это agent_finished."""
        for next_value in (
            "Merge PR #386",
            "мержить",
            "готово к merge",
            "ready to merge",
            "запустить внешнюю проверку",
            "дождаться checks",
            "live-проверка на проде после деплоя",
        ):
            text = progress_check.collect_issue_text(
                "",
                state_comment({"finished": True, "summary": "всё готово", "next": next_value}),
                [],
            )
            self.assertEqual(
                progress_check.find_contradictions(text),
                [],
                f"next={next_value!r} описывает шаг конвейера, не работу агента",
            )

    def test_summary_vse_gotovo_with_merge_after_fix_still_flags(self) -> None:
        """Явная работа агента в next отменяет скидку на шаг конвейера."""
        for next_value in ("merge после фикса теста", "Merge PR, потом чинить flaky"):
            text = progress_check.collect_issue_text(
                "",
                state_comment({"summary": "всё готово", "next": next_value}),
                [],
            )
            contradictions = progress_check.find_contradictions(text)
            self.assertEqual(len(contradictions), 1, f"next={next_value!r}")
            self.assertIn("next", contradictions[0])

    def test_summary_vse_gotovo_with_more_pipeline_forms_is_silent(self) -> None:
        """merge-ready / ожидание проверок / merge после ревью ведёт харнес."""
        for next_value in (
            "merge-ready",
            "дождаться проверок",
            "wait for checks",
            "мержить после ревью",
        ):
            text = progress_check.collect_issue_text(
                "",
                state_comment({"finished": True, "summary": "всё готово", "next": next_value}),
                [],
            )
            self.assertEqual(
                progress_check.find_contradictions(text),
                [],
                f"next={next_value!r} описывает шаг конвейера",
            )

    def test_summary_vse_gotovo_with_negated_or_english_work_next_flags(self) -> None:
        """Отрицание merge и английская работа агента не дают разрешения."""
        for next_value in (
            "не merge",
            "не надо merge",
            "отменить merge",
            "не деплой",
            "fix before merge",
            "merge after fixing tests",
        ):
            text = progress_check.collect_issue_text(
                "",
                state_comment({"summary": "всё готово", "next": next_value}),
                [],
            )
            contradictions = progress_check.find_contradictions(text)
            self.assertEqual(len(contradictions), 1, f"next={next_value!r}")
            self.assertIn("next", contradictions[0])

    def test_markdown_only_without_json(self) -> None:
        """Старые комментарии без JSON-блока тоже проверяются (markdown-фолбэк)."""
        body = (
            "## Harness: состояние итерации\n"
            "- Завершено: **да ✅**\n"
            "\n"
            "## Harness: что происходит\n"
            "- ✅ **Агент и модель**: done\n"
            "- ⏳ **[Pull request](https://github.com/o/r/pull/1)**: pending\n"
        )
        contradictions = progress_check.find_contradictions(body)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Pull request", contradictions[0])

    def test_previous_run_archive_is_ignored(self) -> None:
        """Архив прошлого прогона в <details> не считается текущим утверждением."""
        body = (
            "## Harness: что происходит\n"
            "- ❌ **Агент и модель**: failed — timeout\n"
            "\n"
            "<details><summary>Предыдущий прогон (архив)</summary>\n"
            "- ✅ **Итог**: done\n"
            "- ✅ **Merge**: done\n"
            "</details>\n"
        )
        text = progress_check.collect_issue_text(
            body, "", ["harness:failed"]
        )
        self.assertEqual(progress_check.find_contradictions(text), [])

    def test_empty_and_garbage_are_silent(self) -> None:
        """Пустой текст, мусор и битый JSON не ломают валидатор."""
        for text in ("", "   ", "случайный текст без маркеров", "labels: harness:failed"):
            self.assertEqual(progress_check.find_contradictions(text), [])
        broken = PROGRESS_MARKER + "\n```json\n{not json\n```\n"
        self.assertEqual(progress_check.find_contradictions(broken), [])

    def test_contradiction_list_is_deterministic(self) -> None:
        """Один и тот же текст даёт один и тот же список (для dedupe по телу).

        finished с непустым next = agent_finished, поэтому pending PR сам по
        себе больше не противоречие; несколько правил даёт упавший этап.
        """
        progress = {
            "agent": {"state": "done"},
            "patch": {"state": "failed"},
            "pr": {"state": "pending"},
        }
        text = progress_check.collect_issue_text(
            render_progress(progress),
            state_comment({"finished": True, "summary": "все сделано", "next": "ждать"}),
            ["harness:failed"],
        )
        first = progress_check.find_contradictions(text)
        second = progress_check.find_contradictions(text)
        self.assertEqual(first, second)
        self.assertGreaterEqual(len(first), 2)

    def test_scan_issue_reads_only_bot_comments(self) -> None:
        """Чужие комментарии не участвуют: валидатор смотрит отчёт харнеса."""
        contradictory = render_progress({"pr": {"state": "pending"}}) + "\nЗавершено: **да ✅**"
        comments = [human_comment(contradictory)]
        self.assertEqual(progress_check.scan_issue(comments, [], bot=BOT), [])
        comments = [human_comment(contradictory), bot_comment(contradictory)]
        self.assertTrue(progress_check.scan_issue(comments, [], bot=BOT))


class FakeApi:
    """Минимальный клиент для sync_comment: комментарии в памяти."""

    def __init__(self, comments: list[dict[str, Any]] | None = None, fail_update: bool = False):
        self.comments = list(comments or [])
        self.posted: list[tuple[str, int, str]] = []
        self.updated: list[tuple[int, str]] = []
        self.fail_update = fail_update

    def issue_comments(self, repo: str, number: int) -> list[dict[str, Any]]:
        return list(self.comments)

    def comment(self, repo: str, number: int, body: str) -> dict[str, Any]:
        self.posted.append((repo, number, body))
        item = {"id": 100 + len(self.posted), "body": body, "user": {"login": BOT}}
        self.comments.append(item)
        return item

    def update_comment(self, repo: str, comment_id: int, body: str) -> dict[str, Any]:
        if self.fail_update:
            raise HarnessError("comment deleted between GET and PATCH")
        self.updated.append((comment_id, body))
        for item in self.comments:
            if int(item["id"]) == int(comment_id):
                item["body"] = body
        return {"id": comment_id}


class SyncCommentTest(unittest.TestCase):
    def test_creates_once_and_does_not_spam(self) -> None:
        """Повторный прогон health с тем же телом ничего не пишет (anti-spam)."""
        api = FakeApi()
        contradictions = ["задача объявлена закрытой, но этап «Pull request» — pending"]
        self.assertEqual(
            progress_check.sync_comment(api, "o/r", 7, contradictions, bot=BOT),
            "created",
        )
        self.assertEqual(
            progress_check.sync_comment(api, "o/r", 7, contradictions, bot=BOT),
            "same",
        )
        self.assertEqual(len(api.posted), 1)
        self.assertEqual(api.updated, [])
        self.assertIn(progress_check.CONTRADICTION_MARKER, api.posted[0][2])

    def test_updates_when_contradictions_change(self) -> None:
        api = FakeApi()
        progress_check.sync_comment(api, "o/r", 7, ["противоречие A"], bot=BOT)
        self.assertEqual(
            progress_check.sync_comment(
                api, "o/r", 7, ["противоречие A", "противоречие B"], bot=BOT
            ),
            "updated",
        )
        self.assertEqual(len(api.updated), 1)
        self.assertIn("противоречие B", api.updated[0][1])

    def test_resolves_when_contradictions_gone(self) -> None:
        """Противоречия исчезли — комментарий отмечает это один раз, без спама."""
        api = FakeApi()
        progress_check.sync_comment(api, "o/r", 7, ["противоречие A"], bot=BOT)
        self.assertEqual(progress_check.sync_comment(api, "o/r", 7, [], bot=BOT), "resolved")
        self.assertIn("не воспроизводятся", api.updated[0][1])
        self.assertEqual(progress_check.sync_comment(api, "o/r", 7, [], bot=BOT), "same")
        self.assertEqual(len(api.posted), 1)
        self.assertEqual(len(api.updated), 1)

    def test_clean_issue_gets_no_comment(self) -> None:
        api = FakeApi()
        self.assertEqual(progress_check.sync_comment(api, "o/r", 7, [], bot=BOT), "clean")
        self.assertEqual(api.posted, [])
        self.assertEqual(api.updated, [])

    def test_update_failure_falls_back_to_create(self) -> None:
        """PATCH упал (комментарий удалён между GET и PATCH) — отчёт не теряется."""
        existing = bot_comment(progress_check.render_check_comment(["старое"]), 55)
        api = FakeApi(comments=[existing], fail_update=True)
        action = progress_check.sync_comment(api, "o/r", 7, ["новое"], bot=BOT)
        self.assertEqual(action, "created")
        self.assertEqual(len(api.posted), 1)
        self.assertIn("новое", api.posted[0][2])

    def test_infinite_comment_id_does_not_crash(self) -> None:
        """int(Infinity) из JSON API не роняет health: отчёт создаётся заново."""
        existing = bot_comment(progress_check.render_check_comment(["старое"]), 55)
        existing["id"] = float("inf")
        api = FakeApi(comments=[existing])
        action = progress_check.sync_comment(api, "o/r", 7, ["новое"], bot=BOT)
        self.assertEqual(action, "created")
        self.assertEqual(api.updated, [])
        self.assertIn("новое", api.posted[0][2])

    def test_render_is_deterministic_and_deduplicated(self) -> None:
        first = progress_check.render_check_comment(["B", "A", "B"])
        second = progress_check.render_check_comment(["A", "B"])
        self.assertEqual(first, second)
        self.assertIn("1. A", first)
        self.assertIn("2. B", first)


class HealthIntegrationTest(unittest.TestCase):
    """Интеграция в core / health: строка в сводке, fail-soft, без новых GET."""

    ISSUE = {"number": 7, "labels": [{"name": "harness:failed"}]}

    def test_reports_contradiction_in_summary_line(self) -> None:
        contradictory = render_progress(all_done_progress())
        api = FakeApi(comments=[bot_comment(contradictory)])
        line = health.progress_check_line(api, "o/r", self.ISSUE, api.comments, BOT)
        self.assertIn("ОТЧЁТ ПРОТИВОРЕЧИТ СЕБЕ", line)
        self.assertIn("#7", line)
        # Комментарий-отчёт опубликован в issue.
        self.assertEqual(len(api.posted), 1)
        self.assertIn("все этапы progress-блока завершены", api.posted[0][2])

    def test_clean_issue_adds_no_line(self) -> None:
        """Согласованный отчёт (работа продолжается) — ни строки, ни комментария."""
        issue = {"number": 7, "labels": [{"name": "harness:continue"}]}
        progress = {
            "agent": {"state": "done"},
            "pr": {"state": "done"},
            "merge": {"state": "done"},
        }
        api = FakeApi(comments=[bot_comment(render_progress(progress))])
        self.assertEqual(
            health.progress_check_line(api, "o/r", issue, api.comments, BOT),
            "",
        )
        self.assertEqual(api.posted, [])

    def test_api_failure_is_fail_soft(self) -> None:
        """Ошибка API/валидатора — строка с fail-soft, не исключение."""

        class BrokenApi(FakeApi):
            def comment(self, repo: str, number: int, body: str) -> dict[str, Any]:
                raise HarnessError("network down")

        contradictory = render_progress(all_done_progress())
        api = BrokenApi(comments=[bot_comment(contradictory)])
        line = health.progress_check_line(api, "o/r", self.ISSUE, api.comments, BOT)
        self.assertIn("fail-soft", line)

    def test_unexpected_error_is_fail_soft(self) -> None:
        """Даже неожиданное исключение валидатора не покидает health."""

        class ExplodingApi(FakeApi):
            def comment(self, repo: str, number: int, body: str) -> dict[str, Any]:
                raise RuntimeError("boom")

        contradictory = render_progress(all_done_progress())
        api = ExplodingApi(comments=[bot_comment(contradictory)])
        line = health.progress_check_line(api, "o/r", self.ISSUE, api.comments, BOT)
        self.assertIn("fail-soft", line)
        self.assertIn("boom", line)


class ReviewFixesTest(unittest.TestCase):
    """P1–P6: уточнения правил после ревью progress_check."""

    def collect(self, progress, state_body: str, labels=()):
        return progress_check.collect_issue_text(
            render_progress(progress) if progress is not None else "",
            state_body,
            list(labels),
        )

    def test_rule2_requires_every_stage_terminal(self) -> None:
        """P1: один pending этап снимает «все этапы завершены»."""
        progress = {
            "agent": {"state": "done"},
            "patch": {"state": "skipped"},
            "pr": {"state": "pending"},
        }
        text = self.collect(progress, "", ["harness:failed"])
        self.assertEqual(progress_check.find_contradictions(text), [])

    def test_rule2_still_fires_when_all_stages_terminal(self) -> None:
        text = self.collect(all_done_progress(), "", ["harness:failed"])
        self.assertEqual(len(progress_check.find_contradictions(text)), 1)

    def test_negated_all_done_summary_is_not_a_claim(self) -> None:
        """P2: «не всё готово» не является done-утверждением."""
        for summary in (
            "не всё готово",
            "ещё не все готово: падают тесты",
            "не полностью завершена",
        ):
            with self.subTest(summary=summary):
                text = self.collect(
                    None,
                    state_comment({"summary": summary, "next": "чинить"}),
                    [],
                )
                self.assertEqual(progress_check.find_contradictions(text), [])

    def test_non_negated_all_done_summary_still_fires(self) -> None:
        text = self.collect(
            None, state_comment({"summary": "всё готово", "next": "чинить"}), []
        )
        self.assertEqual(len(progress_check.find_contradictions(text)), 1)

    def test_broad_prefix_removed(self) -> None:
        """P2: «задача полностью …» больше не считается «готово»."""
        text = self.collect(
            None,
            state_comment({"summary": "задача полностью провалена", "next": "чинить"}),
            [],
        )
        self.assertEqual(progress_check.find_contradictions(text), [])

    def test_finished_string_true_counts_as_done_claim(self) -> None:
        """P3: finished может прийти строкой "true"."""
        text = self.collect(
            {"pr": {"state": "failed"}},
            state_comment({"iteration": 3, "finished": "true"}),
            [],
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("finished: true", contradictions[0])

    def test_nested_archive_details_are_stripped(self) -> None:
        """P5: вложенный <details> вырезается целиком, хвост наружу не течёт."""
        body = (
            "## Harness: состояние итерации\n"
            "- Завершено: **да ✅**\n\n"
            "<details><summary>outer</summary>\n"
            "<details><summary>inner</summary>\n"
            "- ⏳ **[Pull request](https://x/pull/1)**: pending\n"
            "</details>\n"
            "- ⏳ **[Merge](https://x/pull/1)**: pending\n"
            "</details>\n"
        )
        self.assertEqual(progress_check.find_contradictions(body), [])

    def test_rule1_accounts_for_failed_stage(self) -> None:
        """P6: done-лейбл при упавшем PR — тоже противоречие."""
        text = self.collect({"pr": {"state": "failed"}}, "", ["harness:done"])
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Pull request", contradictions[0])
        self.assertIn("failed", contradictions[0])

    def test_has_items_is_based_on_items_not_rendered_text(self) -> None:
        """P4: has_items = bool(items), а не поиск фразы в теле."""
        api = FakeApi()
        with mock.patch.object(
            progress_check,
            "render_check_comment",
            return_value="найдены взаимоисключающие",
        ):
            action = progress_check.sync_comment(api, "o/r", 7, [], bot=BOT)
        self.assertEqual(action, "clean")
        self.assertEqual(api.posted, [])


class AgentVsPipelineFinishedTest(unittest.TestCase):
    """#322/P4.3: finished агента ≠ закрытие конвейера.

    Контракт агента (fah-work prompt): внешние шаги (external verify,
    meta-review, merge) не блокер ``finished`` — они живут в ``next``.
    Валидатор не должен объявлять такой отчёт закрытым или противоречивым
    из-за pending-этапов конвейера; упавший этап остаётся противоречием.
    """

    def collect(self, progress, state, labels=()):
        return progress_check.collect_issue_text(
            render_progress(progress) if progress is not None else "",
            state_comment(state),
            list(labels),
        )

    def test_finished_with_external_next_is_agent_finished_not_closure(self) -> None:
        """#322: finished=true + pending PR/verify/merge + next про external.

        Единственное противоречие — реально упавший guard (правило 3);
        pending-этапы конвейера не выдаются за закрытую задачу.
        """
        progress = {
            "agent": {"state": "done"},
            "patch": {"state": "failed", "detail": "guard reject"},
            "verify": {"state": "running"},
            "pr": {"state": "pending"},
            "external": {"state": "pending"},
            "merge": {"state": "pending"},
            "done": {"state": "failed"},
        }
        text = self.collect(
            progress,
            {
                "iteration": 2,
                "finished": True,
                "summary": "код и доступные проверки готовы",
                "next": "external verify + App meta-review + merge PR; live smoke",
            },
            ["harness:failed"],
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Патч и guard", contradictions[0])
        self.assertIn("failed", contradictions[0])
        self.assertNotIn("объявлена закрытой", contradictions[0])
        self.assertNotIn("не завершены", contradictions[0])

    def test_finished_with_pending_pr_and_empty_next_stays_loud(self) -> None:
        """Пустой next = заявка на закрытие: pending PR по-прежнему противоречие."""
        text = self.collect(
            {"pr": {"state": "pending"}},
            {"iteration": 1, "finished": True},
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Pull request", contradictions[0])
        self.assertIn("pending", contradictions[0])
        # Явно: конвейер не закрыт, «тихого» success нет.
        self.assertFalse(
            progress_check.pipeline_finished({"pr": "pending"})
        )

    def test_legacy_markdown_without_state_does_not_claim_finished(self) -> None:
        """Без state JSON правило 5 молчит: finished не на чем утверждать.

        done-sources legacy-текста не потеряны: «Завершено: да» при pending PR
        по-прежнему ловится правилом 1 (поведение base).
        """
        legacy_pending = (
            "## Harness: что происходит\n"
            "- ✅ **Агент и модель**: done\n"
            "- ⏳ **Патч и guard**: pending\n"
        )
        text = progress_check.collect_issue_text(legacy_pending, "", [])
        self.assertEqual(progress_check.find_contradictions(text), [])
        legacy_done = (
            "## Harness: что происходит\n"
            "- ⏳ **Pull request**: pending\n"
            "- Завершено: **да**\n"
        )
        text = progress_check.collect_issue_text(legacy_done, "", [])
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Pull request", contradictions[0])

    def test_done_label_with_finished_and_next_keeps_rule5(self) -> None:
        """harness:done закрывает задачу независимо от next: правило 5 в силе."""
        text = self.collect(
            {"patch": {"state": "pending"}},
            {"finished": True, "next": "merge PR"},
            ["harness:done"],
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Патч и guard", contradictions[0])

    def test_pipeline_finished_is_derived_from_stages_not_from_finished(self) -> None:
        """pipeline_finished смотрит только на этапы конвейера."""
        all_done = {key: item["state"] for key, item in all_done_progress().items()}
        self.assertTrue(progress_check.pipeline_finished(all_done))
        self.assertTrue(progress_check.pipeline_finished({"merge": "done"}))
        for stages in (
            {},
            {"agent": "done"},
            {"pr": "pending"},
            {"external": "running"},
            {"merge": "failed"},
            {"done": "give-up"},
        ):
            with self.subTest(stages=stages):
                self.assertFalse(progress_check.pipeline_finished(stages))

    def test_agent_finished_accepts_string_true(self) -> None:
        """finished строкой "true" остаётся agent_finished (P3-совместимость)."""
        self.assertTrue(progress_check.agent_finished({"finished": "true"}))
        self.assertTrue(progress_check.agent_finished({"finished": True}))
        self.assertFalse(progress_check.agent_finished({"finished": "no"}))
        self.assertFalse(progress_check.agent_finished(None))

    def test_agent_finished_accepts_da_string(self) -> None:
        """Docstring обещает "да": русский отчёт не должен терять finished.

        Молчаливый пропуск здесь скрывал правило 3 (finished при failed-этапе).
        """
        self.assertTrue(progress_check.agent_finished({"finished": "да"}))
        self.assertTrue(progress_check.agent_finished({"finished": " Да "}))
        text = self.collect(
            {"patch": {"state": "failed"}}, {"iteration": 1, "finished": "да"}
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("failed", contradictions[0])

    def test_agent_finished_non_dict_is_false_not_crash(self) -> None:
        """Враждебный вход: list вместо state не бросает AttributeError."""
        self.assertFalse(progress_check.agent_finished(["finished", True]))  # type: ignore[arg-type]

    def test_pipeline_finished_fails_closed_on_non_string_values(self) -> None:
        """Unhashable/list значения этапов не роняют TypeError и не закрывают конвейер."""
        self.assertFalse(progress_check.pipeline_finished({"merge": ["done"]}))  # type: ignore[dict-item]
        self.assertFalse(progress_check.pipeline_finished({"merge": {"state": "done"}}))  # type: ignore[dict-item]
        self.assertTrue(progress_check.pipeline_finished({"merge": "done"}))


class FinishedStageConsistencyTest(unittest.TestCase):
    """#342: finished: true требует завершённых этапов конвейера."""

    def collect(self, progress, state):
        return progress_check.collect_issue_text(
            render_progress(progress) if progress is not None else "",
            state_comment(state),
        )

    def test_finished_true_with_pending_patch(self) -> None:
        """finished=true при patch=pending — явная ошибка, не молчаливый success."""
        text = self.collect(
            {"agent": {"state": "done"}, "patch": {"state": "pending"}},
            {"iteration": 2, "finished": True},
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("finished: true", contradictions[0])
        self.assertIn("Патч и guard", contradictions[0])
        self.assertIn("pending", contradictions[0])

    def test_finished_true_with_running_verify(self) -> None:
        """verify=running так же несовместим с finished=true, как pending."""
        text = self.collect(
            {"verify": {"state": "running"}},
            {"iteration": 2, "finished": True},
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Проверки target", contradictions[0])
        self.assertIn("running", contradictions[0])

    def test_finished_true_with_running_pr(self) -> None:
        """running PR/merge считается незавершённым этапом правила 1."""
        text = self.collect(
            {"pr": {"state": "running"}},
            {"iteration": 2, "finished": True},
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Pull request", contradictions[0])
        self.assertIn("running", contradictions[0])

    def test_finished_true_with_unfinished_external(self) -> None:
        """external в наборе обязательных: и pending, и running флагаются."""
        for stage_state in ("pending", "running"):
            with self.subTest(stage_state=stage_state):
                text = self.collect(
                    {"external": {"state": stage_state}},
                    {"iteration": 2, "finished": True},
                )
                contradictions = progress_check.find_contradictions(text)
                self.assertEqual(len(contradictions), 1)
                self.assertIn("Внешняя проверка", contradictions[0])
                self.assertIn(stage_state, contradictions[0])

    def test_finished_true_with_multiple_unfinished_stages_lists_all(self) -> None:
        """Несколько незавершённых этапов — одно сообщение с перечислением."""
        text = self.collect(
            {"patch": {"state": "pending"}, "verify": {"state": "running"}},
            {"iteration": 2, "finished": True},
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Патч и guard", contradictions[0])
        self.assertIn("Проверки target", contradictions[0])
        self.assertIn("этапы", contradictions[0])
        self.assertIn("не завершены", contradictions[0])

    def test_finished_true_with_failed_stage_reports_only_rule_3(self) -> None:
        """failed-этап не дублируется правилом 5 (оно только pending/running)."""
        text = self.collect(
            {"patch": {"state": "failed"}},
            {"iteration": 2, "finished": True},
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("failed", contradictions[0])
        self.assertNotIn("не завершён", contradictions[0])

    def test_finished_true_with_pending_patch_markdown_fallback(self) -> None:
        """Fallback без JSON: markdown-строка patch=pending тоже ловится."""
        body = (
            "## Harness: что происходит\n"
            "- ✅ **Агент и модель**: done\n"
            "- ⏳ **Патч и guard**: pending\n"
        )
        text = progress_check.collect_issue_text(
            body, state_comment({"iteration": 2, "finished": True})
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Патч и guard", contradictions[0])

    def test_finished_true_with_all_stages_done_is_silent(self) -> None:
        """Валидный кейс: finished=true и все этапы завершены."""
        text = self.collect(
            all_done_progress(), {"iteration": 2, "finished": True}
        )
        self.assertEqual(progress_check.find_contradictions(text), [])

    def test_finished_true_ignores_absent_stages(self) -> None:
        """Не записанный в JSON этап не считается pending: не спамим."""
        text = self.collect(
            {"pr": {"state": "done"}, "merge": {"state": "done"}},
            {"iteration": 2, "finished": True},
        )
        self.assertEqual(progress_check.find_contradictions(text), [])

    def test_finished_false_with_all_stages_done_is_silent(self) -> None:
        """Обратное направление намеренно не флагается: finished=false безопасно.

        Проверка односторонняя: «ещё не finished» при завершённых этапах —
        штатное переходное окно (state пишется раньше/позже progress), а не
        противоречие; спамить issue за него нельзя.
        """
        text = self.collect(
            all_done_progress(), {"iteration": 2, "finished": False}
        )
        self.assertEqual(progress_check.find_contradictions(text), [])


class MergeBlockerTest(unittest.TestCase):
    """D4: подмножество противоречий блокирует merge, остальное остаётся advisory."""

    def collect(self, progress, state, labels=()):
        return progress_check.collect_issue_text(
            render_progress(progress) if progress is not None else "",
            state_comment(state) if state is not None else "",
            list(labels),
        )

    def test_failed_stage_with_finished_blocks(self):
        """finished=true при merge=failed: это блокер merge, а не заметка."""
        text = self.collect(
            {"pr": {"state": "done"}, "merge": {"state": "failed"}},
            {"iteration": 3, "finished": True},
        )
        blockers = progress_check.find_merge_blockers(text)
        self.assertEqual(len(blockers), 1)
        self.assertIn("finished: true", blockers[0])
        self.assertIn("Merge", blockers[0])
        self.assertIn("failed", blockers[0])

    def test_owned_pending_stages_are_advisory_only(self):
        """Штатный финал: merge=pending и external=running ведёт сам publish."""
        progress = {
            "patch": {"state": "pending"},
            "pr": {"state": "done"},
            "external": {"state": "running"},
            "merge": {"state": "pending"},
        }
        text = self.collect(progress, {"iteration": 2, "finished": True})
        self.assertEqual(progress_check.find_merge_blockers(text), [])
        # Advisory-отчёт эти строки по-прежнему видит: не блокируем, но не молчим.
        self.assertTrue(progress_check.find_contradictions(text))

    def test_patch_pending_is_advisory_not_blocker(self):
        """patch в progress не переводится в done, поэтому не блокер."""
        text = self.collect({"patch": {"state": "pending"}}, {"finished": True})
        self.assertEqual(len(progress_check.find_contradictions(text)), 1)
        self.assertEqual(progress_check.find_merge_blockers(text), [])

    def test_summary_done_with_next_blocks(self):
        text = self.collect(
            None,
            {"finished": False, "summary": "всё готово", "next": "чинить flaky-тест"},
        )
        blockers = progress_check.find_merge_blockers(text)
        self.assertEqual(len(blockers), 1)
        self.assertIn("next", blockers[0])

    def test_finished_with_failed_label_blocks(self):
        text = self.collect({}, {"finished": True}, ["harness:failed"])
        blockers = progress_check.find_merge_blockers(text)
        self.assertEqual(len(blockers), 1)
        self.assertIn("harness:failed", blockers[0])

    def test_all_done_stages_with_failed_label_blocks(self):
        """Все этапы терминальны, но висит harness:failed: merge запрещён."""
        progress = {
            "patch": {"state": "done"},
            "pr": {"state": "done"},
            "external": {"state": "skipped"},
            "merge": {"state": "done"},
        }
        text = self.collect(progress, {"finished": False}, ["harness:failed"])
        blockers = progress_check.find_merge_blockers(text)
        self.assertEqual(len(blockers), 1)
        self.assertIn("все этапы progress-блока завершены", blockers[0])

    def test_summary_done_with_merge_next_is_not_blocker(self):
        """«Всё готово» + next «Merge PR»: agent_finished, не блокер (#377)."""
        text = self.collect(
            {"pr": {"state": "done"}, "merge": {"state": "pending"}},
            {"finished": True, "summary": "Всё готово", "next": "Merge PR #386"},
        )
        self.assertEqual(progress_check.find_merge_blockers(text), [])

    def test_summary_done_with_waiting_checks_next_is_not_blocker(self):
        """merge-ready / ожидание проверок / merge после ревью не блокер."""
        for next_value in ("merge-ready", "дождаться проверок", "wait for checks"):
            text = self.collect(
                {},
                {"finished": True, "summary": "всё готово", "next": next_value},
            )
            self.assertEqual(
                progress_check.find_merge_blockers(text), [], next_value
            )

    def test_summary_done_with_negated_merge_next_blocks(self):
        """«Не merge»/«отменить merge» не разрешение, а противоречие."""
        for next_value in ("не merge", "не надо merge", "отменить merge", "fix before merge"):
            text = self.collect(
                {},
                {"finished": True, "summary": "всё готово", "next": next_value},
            )
            blockers = progress_check.find_merge_blockers(text)
            self.assertEqual(len(blockers), 1, next_value)
            self.assertIn("next", blockers[0])

    def test_impossible_subagent_counters_block(self):
        text = self.collect(
            {},
            {"finished": True, "subagents": {"calls": 1, "failed": 2}},
        )
        blockers = progress_check.find_merge_blockers(text)
        self.assertEqual(len(blockers), 1)
        self.assertIn("failed=2", blockers[0])
        self.assertIn("calls=1", blockers[0])

    def test_infinite_subagent_counters_block_without_crash(self):
        """Infinity из json.loads: блокер, а не OverflowError трейсбеком.

        ``int(float('inf'))`` бросает OverflowError, а не ValueError: раньше
        исключение уходило из валидатора в publish и закрывало PR с удалением
        ветки вместо keep_pr. Неконечный счётчик — невозможное число.
        """
        text = self.collect(
            {},
            {"finished": True, "subagents": {"calls": float("inf"), "failed": 1}},
        )
        self.assertIn("Infinity", text)
        blockers = progress_check.find_merge_blockers(text)
        self.assertEqual(len(blockers), 1)
        self.assertIn("calls=inf", blockers[0])

    def test_hostile_json_infinite_counters_block_without_crash(self):
        """Реальный JSON 1e999 → float('inf') не роняет гейт трейсбеком.

        ``int(float('inf'))`` бросает OverflowError, а не ValueError: без его
        перехвата исключение уходило из валидатора в publish и закрывало PR с
        удалением ветки. Неконечный счётчик остаётся невозможным числом, то
        есть блокером merge, а не разрешением.
        """
        hostile = (
            "<!-- harness-state v1 -->\n```json\n"
            '{"finished": true, "subagents": {"calls": 1e999, "failed": 2}}\n'
            "```"
        )
        blockers = progress_check.find_merge_blockers(hostile)
        self.assertEqual(len(blockers), 1)
        self.assertIn("calls=inf", blockers[0])

    def test_empty_and_legacy_text_does_not_block(self):
        """Пустой/битый/старый текст не выдумывает блокеров (и не падает)."""
        broken = PROGRESS_MARKER + "\n```json\n{not json\n```\n"
        for text in ("", "   ", "labels: harness:active", broken):
            self.assertEqual(progress_check.find_merge_blockers(text), [])

    def test_old_markdown_format_is_checked(self):
        """Старый формат без JSON-маркеров тоже блокируется при противоречии."""
        body = (
            "## Harness: состояние итерации\n"
            "- Завершено: **да ✅**\n\n"
            "## Harness: что происходит\n"
            "- ❌ **Merge**: failed\n"
        )
        self.assertTrue(progress_check.find_merge_blockers(body))

    def test_blockers_are_subset_of_advisory_contradictions(self):
        samples = [
            self.collect({"merge": {"state": "failed"}}, {"finished": True}),
            self.collect({"pr": {"state": "pending"}}, {"finished": True}),
            self.collect({}, {"finished": True, "summary": "всё готово", "next": "x"}),
            self.collect({}, {"finished": True, "subagents": {"calls": 0, "failed": 1}}),
            self.collect({"external": {"state": "running"}}, {"finished": True}),
        ]
        for text in samples:
            with self.subTest(text=text[:80]):
                self.assertLessEqual(
                    set(progress_check.find_merge_blockers(text)),
                    set(progress_check.find_contradictions(text)),
                )

    def test_scan_merge_blockers_reads_only_bot_comments(self):
        contradictory = (
            render_progress({"merge": {"state": "failed"}})
            + "\n"
            + state_comment({"finished": True})
        )
        self.assertEqual(
            progress_check.scan_merge_blockers(
                [human_comment(contradictory)], [], bot=BOT
            ),
            [],
        )
        self.assertTrue(
            progress_check.scan_merge_blockers(
                [bot_comment(contradictory)], [], bot=BOT
            )
        )


class ArchiveAndMalformedStageTest(unittest.TestCase):
    """Архив прошлого прогона не аргумент; кривое значение этапа не теряется."""

    @staticmethod
    def archived_progress(progress: dict[str, Any]) -> str:
        return (
            "<details><summary>Предыдущий прогон (архив)</summary>\n\n"
            + PROGRESS_MARKER
            + "\n```json\n"
            + json.dumps(progress)
            + "\n```\n\n</details>"
        )

    def test_archived_progress_json_is_not_a_current_claim(self) -> None:
        """JSON-маркер внутри <details> не возвращает старые failed/pending."""
        text = (
            self.archived_progress(
                {"pr": {"state": "failed"}, "merge": {"state": "pending"}}
            )
            + "\n\n"
            + state_comment({"iteration": 1, "finished": True})
        )
        self.assertEqual(progress_check.find_contradictions(text), [])

    def test_current_progress_after_archive_wins(self) -> None:
        """Если свежий прогресс идёт после архива, читается свежий."""
        text = (
            self.archived_progress({"pr": {"state": "failed"}})
            + "\n\n"
            + render_progress({"pr": {"state": "done"}, "merge": {"state": "done"}})
            + "\n\n"
            + state_comment({"iteration": 1, "finished": True})
        )
        self.assertEqual(progress_check.find_contradictions(text), [])

    def test_bare_string_stage_state_is_not_silently_dropped(self):
        """{"patch": "failed"} — упавший этап, а не «этапа нет»."""
        text = (
            PROGRESS_MARKER
            + "\n```json\n"
            + json.dumps({"patch": "failed"})
            + "\n```\n\n"
            + state_comment({"iteration": 1, "finished": True})
        )
        contradictions = progress_check.find_contradictions(text)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("Патч и guard", contradictions[0])
        self.assertIn("failed", contradictions[0])


class NextHeuristicTableTest(unittest.TestCase):
    """Таблица next-эвристики: прежние фразы + уточнение негации.

    Негация относится к шагу конвейера, только если стоит при самом
    действии; идиомы «блокеров нет» — разрешение, а явная работа агента
    и «не merge» по-прежнему блок.
    """

    CASES = {
        # шаг конвейера -> разрешение (прежнее поведение)
        "Merge PR #386": True,
        "мержить": True,
        "готово к merge": True,
        "ready to merge": True,
        "запустить внешнюю проверку": True,
        "дождаться checks": True,
        "live-проверка на проде после деплоя": True,
        "merge-ready": True,
        "дождаться проверок": True,
        "wait for checks": True,
        "waiting for CI": True,
        "мержить после ревью": True,
        "merge after review": True,
        "deploy": True,
        # негация/отмена самого шага -> блок
        "не merge": False,
        "не надо merge": False,
        "отменить merge": False,
        "не деплой": False,
        "do not merge": False,
        "don't merge": False,
        "no merge": False,
        "не мержить пока": False,
        "merge not needed": False,
        # явная работа агента -> блок (в т.ч. английская)
        "fix before merge": False,
        "merge after fixing tests": False,
        "merge после фикса теста": False,
        "Merge PR, потом чинить flaky": False,
        # идиомы «блокеров нет» -> разрешение, а не «no merge»
        "Merge PR, no blockers": True,
        "merge PR, нет блокеров": True,
        "blockers: none": True,
        "no issues blocking": True,
        "merge after checks, no failures": True,
    }

    def test_next_heuristic_table(self) -> None:
        for next_value, allowed in self.CASES.items():
            with self.subTest(next=next_value):
                text = progress_check.collect_issue_text(
                    "",
                    state_comment(
                        {
                            "finished": True,
                            "summary": "всё готово",
                            "next": next_value,
                        }
                    ),
                    [],
                )
                contradictions = progress_check.find_contradictions(text)
                if allowed:
                    self.assertEqual(contradictions, [], next_value)
                else:
                    self.assertEqual(len(contradictions), 1, next_value)
                    self.assertIn("next", contradictions[0], next_value)


if __name__ == "__main__":
    unittest.main()
