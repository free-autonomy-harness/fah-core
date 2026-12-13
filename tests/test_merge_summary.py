"""P2.6: человеческий итог закрытия по PR — «Сделано / Проверено / Осталось».

Живой разбор core#17 показал: при merge в issue оставалась только техническая
шапка (PR/route/files/verify), а «что сделано и что осталось» понять было
нельзя. Блок вспомогательный — его сбой не должен мешать закрытию issue.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import publish.run as publish_run  # noqa: E402

ISSUE_BODY = """Задача: собрать приложение.

## Done when

- [ ] `npm run build` проходит
- [ ] unit-тесты проходят
"""

def _final_comment(core: mock.Mock) -> str:
    """record_success также пишет progress/state — ищем именно итоговый блок."""
    for call in core.comment.call_args_list:
        body = str(call.args[2])
        if "## Harness: готово" in body:
            return body
    raise AssertionError("финальный комментарий не найден")


VERIFY_REPORT = {
    "checks": [
        {"name": "build", "ok": True, "command": "npm run build"},
        {"name": "unit", "ok": True, "command": "npm test"},
    ]
}


class MergeSummaryBlockTest(unittest.TestCase):
    def _block(self, **overrides):
        kwargs = {
            "issue_title": "Собрать приложение",
            "issue_body": ISSUE_BODY,
            "pr": {"number": 5, "html_url": "https://example.invalid/pr/5"},
            "route": "minimax",
            "files": ["app.py", "README.md"],
            "verify_report": VERIFY_REPORT,
            "external_enabled": True,
            "deploy": {
                "state": "done",
                "detail": "deployment и live browser verify прошли",
                "url": "https://run/2",
            },
            "merge_sha": "abcdef1234567890",
        }
        kwargs.update(overrides)
        return publish_run.merge_summary_block(**kwargs)

    def test_has_three_human_sections_and_facts(self) -> None:
        block = self._block()
        self.assertIn("### Сделано", block)
        self.assertIn("### Проверено", block)
        self.assertIn("### Осталось", block)
        self.assertIn("Собрать приложение", block)
        self.assertIn("https://example.invalid/pr/5", block)
        self.assertIn("`abcdef123456`", block)  # короткий merge sha
        self.assertIn("app.py, README.md", block)
        self.assertIn("build=ok, unit=ok", block)
        self.assertIn("пройдена", block)
        self.assertIn("deployment и live browser verify прошли", block)
        self.assertIn("https://run/2", block)

    def test_uncovered_done_when_items_are_listed(self) -> None:
        block = self._block(
            issue_body="## Done when\n\n- [ ] сделать что-то без автопроверки\n",
        )
        self.assertIn("- [ ] сделать что-то без автопроверки", block)

    def test_all_covered_means_nothing_left(self) -> None:
        block = self._block()
        tail = block.split("### Осталось", 1)[1].strip()
        self.assertEqual(tail, "- —")

    def test_missing_deploy_and_disabled_external_are_honest(self) -> None:
        # run_deployment_gate в тестах может быть Mock — не словарь.
        block = self._block(deploy=mock.Mock(), external_enabled=False)
        self.assertIn("Deploy: не выполнялся", block)
        self.assertIn("выключена (manifest)", block)

    def test_missing_title_and_sha_do_not_crash(self) -> None:
        block = self._block(issue_title="", merge_sha="")
        self.assertIn("Задача: —", block)
        self.assertNotIn("```", block)

    def test_manually_verified_item_is_not_left_remaining(self) -> None:
        # Живой баг core#24: критерий «public/favicon.svg существует и ≤1 КБ»
        # агент проверил вручную и зафиксировал в отчёте, но финальный блок
        # показывал его как «uncovered» в разделе «Осталось».
        block = self._block(
            issue_body=(
                "## Done when\n\n"
                "- [ ] `npm run typecheck` проходит\n"
                "- [ ] `public/favicon.svg` существует и ≤1 КБ.\n"
            ),
            verify_report={
                "checks": [
                    {"name": "typecheck", "ok": True, "command": "npm run typecheck"}
                ]
            },
            manual_evidence=(
                "Готово. Все критерии проверены.\n"
                "- `public/favicon.svg` — 322 байта (≤ 1 КБ)\n"
            ),
        )
        self.assertNotIn("`public/favicon.svg` существует", block.split("### Осталось")[1])
        self.assertIn("подтверждено отчётом агента", block)
        self.assertIn("Ручная проверка агента", block)
        self.assertIn("Done when: 1/2 покрыто проверками", block)

    def test_item_without_manual_evidence_stays_remaining(self) -> None:
        block = self._block(
            issue_body="## Done when\n\n- [ ] `public/favicon.svg` существует и ≤1 КБ.\n",
            verify_report={"checks": []},
        )
        self.assertIn("`public/favicon.svg` существует", block.split("### Осталось")[1])
        self.assertIn("uncovered", block.split("### Осталось")[1])

    def test_files_line_shows_pr_files(self) -> None:
        block = self._block(files=["index.html", "public/favicon.svg"])
        self.assertIn("- Файлы: index.html, public/favicon.svg", block)


class PrChangedFilesTest(unittest.TestCase):
    """Живой баг core#24 (PR sandbox#23): в финальном merge-блоке было
    «Файлы: —».

    На финальной state-only итерации publish переиспользует PR прошлой
    итерации, а ``meta.base_sha`` — это tip накопленной continue-ветки, то
    есть тот же PR head. Поэтому ``git diff base_sha HEAD`` сравнивал commit
    с самим собой и список файлов был пуст.
    """

    def _git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            text=True,
            capture_output=True,
            check=True,
        )
        return proc.stdout.strip()

    def _make_publish_clone(self, root: Path) -> tuple[Path, str]:
        """Репозиторий как в publish: base + PR-коммит, clone на PR head."""
        origin = root / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", str(origin)], check=True, capture_output=True
        )
        work = root / "work"
        subprocess.run(
            ["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True
        )
        self._git(work, "config", "user.name", "test")
        self._git(work, "config", "user.email", "test@local")
        (work / "index.html").write_text("base\n", encoding="utf-8")
        self._git(work, "add", "-A")
        self._git(work, "commit", "-qm", "base")
        self._git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
        (work / "public").mkdir()
        (work / "public" / "favicon.svg").write_text("<svg/>\n", encoding="utf-8")
        self._git(work, "add", "-A")
        self._git(work, "commit", "-qm", "pr")
        head_sha = self._git(work, "rev-parse", "HEAD")
        self._git(work, "push", "-q", "origin", "HEAD:refs/heads/harness/issue-24-continue")

        # clone_target: полный clone + shallow fetch + checkout PR head.
        clone = root / "clone"
        subprocess.run(
            ["git", "clone", "-q", "--no-checkout", str(origin), str(clone)],
            check=True,
            capture_output=True,
        )
        self._git(clone, "fetch", "-q", "--depth=1", "origin", "harness/issue-24-continue")
        self._git(clone, "checkout", "-q", "--detach", "FETCH_HEAD")
        return clone, head_sha

    def test_diff_against_base_sha_is_empty_when_base_is_pr_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clone, head_sha = self._make_publish_clone(Path(tmp))
            # Механизм бага: base_sha == PR head → diff пуст.
            self.assertEqual(publish_run.changed_files(clone, head_sha), [])

    def test_files_are_taken_from_base_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clone, head_sha = self._make_publish_clone(Path(tmp))
            files = publish_run.pr_changed_files(clone, head_sha, "origin/main")
            self.assertEqual(files, ["public/favicon.svg"])

    def test_api_is_the_last_resort(self) -> None:
        target_api = mock.Mock()
        target_api.get.return_value = [{"filename": "public/favicon.svg"}]
        with mock.patch.object(publish_run, "changed_files", return_value=[]):
            files = publish_run.pr_changed_files(
                Path("/tmp"),
                "base-sha",
                "origin/main",
                target_api=target_api,
                target_repo="o/sandbox",
                pr={"number": 23},
            )
        self.assertEqual(files, ["public/favicon.svg"])
        target_api.get.assert_called_once()

    def test_api_failure_keeps_empty_list(self) -> None:
        target_api = mock.Mock()
        target_api.get.side_effect = RuntimeError("boom")
        with mock.patch.object(publish_run, "changed_files", return_value=[]):
            files = publish_run.pr_changed_files(
                Path("/tmp"),
                "base-sha",
                "origin/main",
                target_api=target_api,
                target_repo="o/sandbox",
                pr={"number": 23},
            )
        self.assertEqual(files, [])


class AgentEvidenceTest(unittest.TestCase):
    def test_evidence_text_collects_transcript_answer_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp)
            (artifact / "route-mistral-answer.md").write_text(
                "- `public/favicon.svg` — 322 байта\n", encoding="utf-8"
            )
            meta = {
                "attempts": [
                    {"kind": "route", "route": "mistral", "exit": 0, "transcript": "проверил"}
                ]
            }
            state = {"summary": "favicon проверен"}
            text = publish_run.agent_evidence_text(meta, state, artifact)
        self.assertIn("проверил", text)
        self.assertIn("public/favicon.svg", text)
        self.assertIn("favicon проверен", text)

    def test_evidence_text_is_empty_without_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            text = publish_run.agent_evidence_text({}, None, Path(tmp))
        self.assertEqual(text, "")


class RecordSuccessTest(unittest.TestCase):
    def test_posts_human_block_and_redacts_tokens(self) -> None:
        core = mock.Mock()
        core.issue_comments.return_value = []
        core.get_issue.return_value = {"number": 9, "labels": []}
        token = "ghp_" + "a" * 36
        publish_run.record_success(
            core,
            "o/core",
            9,
            pr={"number": 5, "html_url": "https://example.invalid/pr/5"},
            route="test",
            files=["app.py"],
            verify_report=VERIFY_REPORT,
            issue_title=f"Починить {token}",
            issue_body=ISSUE_BODY,
            merge_sha="abcdef1234567890",
        )
        core.add_labels.assert_any_call("o/core", 9, ["harness:done"])
        core.close_issue.assert_called_once_with("o/core", 9)
        posted = _final_comment(core)
        self.assertIn("## Harness: готово", posted)
        self.assertIn("### Сделано", posted)
        self.assertNotIn(token, posted)
        self.assertIn("***", posted)

    def test_summary_failure_does_not_block_closing(self) -> None:
        core = mock.Mock()
        core.issue_comments.return_value = []
        core.get_issue.return_value = {"number": 9, "labels": []}
        with mock.patch.object(
            publish_run,
            "merge_summary_block",
            side_effect=RuntimeError("boom"),
        ):
            publish_run.record_success(
                core,
                "o/core",
                9,
                pr={"number": 5, "html_url": "https://example.invalid/pr/5"},
                route="test",
                files=["app.py"],
                verify_report=VERIFY_REPORT,
            )
        core.close_issue.assert_called_once_with("o/core", 9)
        posted = _final_comment(core)
        self.assertIn("## Harness: готово", posted)
        # Технический fallback сохраняет прежнюю информацию.
        self.assertIn("https://example.invalid/pr/5", posted)


if __name__ == "__main__":
    unittest.main()
