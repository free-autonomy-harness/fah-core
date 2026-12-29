"""Тесты A5 groundwork: план создания репо и клиент GitHub — без сети."""
from __future__ import annotations

import base64
import http.client
import io
import json
import sys
import unittest
import urllib.error
from unittest import mock

from scripts import repo_new
from scripts.repo_new import (
    BOOTSTRAP_ISSUE_MARKER,
    GitHub,
    RepoError,
    _reconcile_first_issue,
    create_initial_commit,
    pages_homepage,
    plan_repo_bootstrap,
    validate_repo_name,
)


def _mock_response(payload: bytes):
    """Ответ urlopen, пригодный для использования в `with`."""
    resp = mock.MagicMock()
    resp.__enter__.return_value = resp
    resp.read.return_value = payload
    return resp


class ValidateRepoNameTest(unittest.TestCase):
    def test_valid_names(self) -> None:
        for name in ("app-vite", "a1", "task.42", "x_y", "  task-1  "):
            self.assertEqual(validate_repo_name(name), name.strip())

    def test_single_char_is_too_short(self) -> None:
        # Первый символ + минимум ещё один: одиночный символ запрещён.
        with self.assertRaises(RepoError):
            validate_repo_name("a")

    def test_empty_rejected(self) -> None:
        with self.assertRaises(RepoError):
            validate_repo_name("")
        with self.assertRaises(RepoError):
            validate_repo_name("   ")

    def test_uppercase_rejected(self) -> None:
        with self.assertRaises(RepoError):
            validate_repo_name("My-Task")
        with self.assertRaises(RepoError):
            validate_repo_name("TASK")

    def test_internal_space_rejected(self) -> None:
        with self.assertRaises(RepoError):
            validate_repo_name("my task")

    def test_too_long_rejected(self) -> None:
        # 39 символов — граница (1 + 38), ещё допустимо; 40 — уже нет.
        self.assertEqual(validate_repo_name("a" * 39), "a" * 39)
        with self.assertRaises(RepoError):
            validate_repo_name("a" * 40)

    def test_leading_dot_rejected(self) -> None:
        with self.assertRaises(RepoError):
            validate_repo_name(".task")

    def test_leading_hyphen_rejected(self) -> None:
        with self.assertRaises(RepoError):
            validate_repo_name("-task")

    def test_error_mentions_expected_format(self) -> None:
        with self.assertRaisesRegex(RepoError, "a-z0-9"):
            validate_repo_name("Bad!")


class JsonLimitsTest(unittest.TestCase):
    """Ответ API не доверенный: лимиты json не должны давать трейсбек."""

    def test_invalid_json_limits_become_repo_error(self) -> None:
        gh = GitHub(token="t0k")
        payloads = [('{"a": ' * 100000 + "1" + "}" * 100000).encode()]
        if sys.get_int_max_str_digits():
            payloads.append(('{"n": ' + "9" * 5000 + "}").encode())
        for raw in payloads:
            with self.subTest(size=len(raw)):
                resp = _mock_response(raw)
                with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
                    with self.assertRaisesRegex(RepoError, "invalid JSON"):
                        gh.request("GET", "/x")

    def test_invalid_json_snippet_is_redacted(self) -> None:
        # Обрезок тела в тексте ошибки не должен эхо'ить токен.
        token = "ghp-secret-token"
        gh = GitHub(token=token)
        raw = b"not json " + token.encode() + b" " + b"x" * 500
        resp = _mock_response(raw)
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            with self.assertRaisesRegex(RepoError, "invalid JSON") as caught:
                gh.request("GET", "/x")
        self.assertNotIn(token, str(caught.exception))
        self.assertIn("***", str(caught.exception))


class InvalidJsonSnippetBoundaryTokenTest(unittest.TestCase):
    """Токен, разрезанный границей сниппета (200 байт), не эхо'ится."""

    # 39 символов, как у реального ghp_-токена из фаззинга.
    TOKEN = "ghp_" + "0123456789abcdefghijklmnopqrstuvwxy"

    def _message_with_token_at(self, offset: int) -> str:
        gh = GitHub(token=self.TOKEN)
        raw = b"x" * offset + self.TOKEN.encode() + b"y" * 100
        resp = _mock_response(raw)
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        return str(caught.exception)

    def test_cut_token_prefix_is_masked(self) -> None:
        # На смещениях 162..199 от токена выживает 38..1 символов: хвостовой
        # префикс ≥4 не должен попадать в сниппет.
        for offset in range(162, 200):
            with self.subTest(offset=offset):
                message = self._message_with_token_at(offset)
                survived = min(200 - offset, len(self.TOKEN) - 1)
                self.assertNotIn(self.TOKEN, message)
                if survived >= repo_new.MIN_SECRET_TAIL:
                    self.assertNotIn(self.TOKEN[:survived], message)
                    self.assertIn("***", message)

    def test_full_token_inside_snippet_is_still_redacted(self) -> None:
        gh = GitHub(token=self.TOKEN)
        raw = b"not json " + self.TOKEN.encode() + b" " + b"x" * 500
        resp = _mock_response(raw)
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        message = str(caught.exception)
        self.assertNotIn(self.TOKEN, message)
        self.assertIn("***", message)


class HttpErrorBodyLimitsTest(unittest.TestCase):
    """Тело HTTP-ошибки API читается с cap, а не целиком в память."""

    @staticmethod
    def _http_error(body: bytes) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            "https://api.github.com/x", 500, "error", {}, io.BytesIO(body)
        )

    def test_error_body_is_capped_and_redacted(self) -> None:
        token = "ghp-secret-token"
        body = (f"invalid token {token} " + "x" * 10_000_000).encode()
        gh = GitHub(token=token)
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=self._http_error(body)):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        self.assertLessEqual(len(caught.exception.body), repo_new.MAX_ERROR_BODY)
        self.assertNotIn(token, caught.exception.body)

    def test_error_body_under_cap_is_kept_and_redacted(self) -> None:
        token = "ghp-secret-token"
        body = f'{{"message": "bad token {token}"}}'.encode()
        gh = GitHub(token=token)
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=self._http_error(body)):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        self.assertEqual(caught.exception.body, '{"message": "bad token ***"}')
        self.assertIn("GitHub API 500", str(caught.exception))

    def test_error_read_is_capped_at_source(self) -> None:
        # read вызван с лимитом: тело сверх cap не материализуется целиком.
        exc = self._http_error(b"x" * (repo_new.MAX_ERROR_BODY + 1))
        read = mock.Mock(wraps=exc.read)
        exc.read = read
        gh = GitHub(token="t")
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=exc):
            with self.assertRaises(RepoError):
                gh.request("GET", "/x")
        read.assert_called_once_with(repo_new.MAX_ERROR_BODY)


class HttpErrorBodyBoundaryTokenTest(unittest.TestCase):
    """Токен, разрезанный cap'ом тела, не оставляет хвостового префикса ≥4."""

    # 39 символов, как у реального ghp_-токена из фаззинга (8/39 выживало).
    TOKEN = "ghp_" + "0123456789abcdefghijklmnopqrstuvwxy"

    @staticmethod
    def _http_error(body: bytes) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            "https://api.github.com/x", 500, "error", {}, io.BytesIO(body)
        )

    def _body_with_prefix(self, size: int) -> str:
        # Токен начинается ровно за cap'ом так, что выживают первые size
        # символов; дальше тело продолжается, но уже не читается.
        body = (
            b"x" * (repo_new.MAX_ERROR_BODY - size)
            + self.TOKEN[:size].encode()
            + b"y" * 100
        )
        gh = GitHub(token=self.TOKEN)
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=self._http_error(body)):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        return caught.exception.body

    def test_cut_token_prefix_of_at_least_four_is_masked(self) -> None:
        for size in (4, 8, len(self.TOKEN) - 1):
            with self.subTest(size=size):
                body = self._body_with_prefix(size)
                self.assertNotIn(self.TOKEN[:size], body)
                self.assertNotIn(self.TOKEN, body)
                self.assertTrue(body.endswith("***"))

    def test_three_char_tail_is_not_masked(self) -> None:
        # Порог 4: трёхсимвольный огрызок секретом не считаем.
        body = self._body_with_prefix(3)
        self.assertTrue(body.endswith(self.TOKEN[:3]))

    def test_full_token_is_still_redacted(self) -> None:
        gh = GitHub(token=self.TOKEN)
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open",
            side_effect=self._http_error(f"boom {self.TOKEN} boom".encode()),
        ):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        self.assertNotIn(self.TOKEN, caught.exception.body)
        self.assertIn("***", caught.exception.body)


class ErrorBodyReadFailureTest(unittest.TestCase):
    """Тело HTTP-ошибки может не дочитаться: наружу только RepoError."""

    @staticmethod
    def _http_error(status: int = 500) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            "https://api.github.com/x", status, "error", {}, io.BytesIO(b"boom")
        )

    def test_incomplete_read_becomes_repo_error(self) -> None:
        # Усечённое тело (Content-Length больше реального) → IncompleteRead
        # из exc.read(); он не должен вылетать наружу сырым.
        exc = self._http_error()
        exc.read = mock.Mock(side_effect=http.client.IncompleteRead(b"partial", 100))
        gh = GitHub(token="t0k")
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=exc):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        message = str(caught.exception)
        self.assertIn("GitHub API 500", message)
        self.assertIn("unreadable", message)

    def test_read_oserror_and_value_error_become_repo_error(self) -> None:
        for error in (OSError("reset by peer"), ValueError("read of closed file")):
            with self.subTest(error=type(error).__name__):
                exc = self._http_error()
                exc.read = mock.Mock(side_effect=error)
                gh = GitHub(token="t0k")
                with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=exc):
                    with self.assertRaises(RepoError):
                        gh.request("GET", "/x")

    def test_status_is_preserved_for_idempotent_branches(self) -> None:
        # ensure_label/put_repo_variable смотрят на exc.status (409/422):
        # ошибка чтения тела не должна его терять.
        exc = self._http_error(409)
        exc.read = mock.Mock(side_effect=http.client.IncompleteRead(b"", 1))
        gh = GitHub(token="t0k")
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=exc):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        self.assertEqual(caught.exception.status, 409)


class SuccessReadFailureTest(unittest.TestCase):
    """resp.read() успешного ответа может упасть OSError: наружу только RepoError."""

    def test_connection_reset_on_success_read_becomes_repo_error(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(b"")
        resp.read.side_effect = ConnectionResetError("connection reset by peer")
        resp.__exit__.return_value = False  # не подавлять исключение в `with`
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        message = str(caught.exception)
        self.assertIn("ConnectionResetError", message)
        self.assertIn("network error", message)
        self.assertIsInstance(caught.exception.__cause__, ConnectionResetError)

    def test_generic_oserror_on_success_read_becomes_repo_error(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(b"")
        resp.read.side_effect = OSError("read failed")
        resp.__exit__.return_value = False
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            with self.assertRaises(RepoError):
                gh.request("GET", "/x")


class PathInErrorMessageTest(unittest.TestCase):
    """Path caller-controlled: мегабайтный путь не раздувает текст RepoError."""

    TOKEN = "ghp-secret-token"
    HUGE_PATH = "/x/" + TOKEN + "/" + "a" * 2_000_000

    def _error(self, *, error=None, response=None) -> RepoError:
        gh = GitHub(token=self.TOKEN)
        if response is not None:
            patcher = mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=response)
        else:
            patcher = mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=error)
        with patcher:
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", self.HUGE_PATH)
        return caught.exception

    def test_huge_path_is_capped_and_redacted(self) -> None:
        http_error = urllib.error.HTTPError(
            "https://api.github.com/x", 500, "error", {}, io.BytesIO(b"boom")
        )
        cases = {
            "http": {"error": http_error},
            "network": {"error": urllib.error.URLError("boom")},
            "timeout": {"error": TimeoutError("timed out")},
            "protocol": {"error": http.client.BadStatusLine("bogus")},
            "invalid-json": {"response": _mock_response(b"not json")},
        }
        for name, kwargs in cases.items():
            with self.subTest(mode=name):
                message = str(self._error(**kwargs))
                self.assertLessEqual(len(message), 1000)
                self.assertNotIn(self.TOKEN, message)
                self.assertIn("/x/", message)

    def test_normal_path_is_printed_in_full(self) -> None:
        gh = GitHub(token=self.TOKEN)
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open", side_effect=urllib.error.URLError("boom")
        ):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/repos/acme/app")
        self.assertEqual(
            str(caught.exception),
            "GitHub API network error for "
            "https://api.github.com/repos/acme/app: boom",
        )


class InvalidUrlErrorMessageTest(unittest.TestCase):
    """InvalidURL несёт весь URL: в сообщении он обрезан и без токена."""

    TOKEN = "ghp-secret-token"

    def test_huge_invalid_path_message_is_capped_and_redacted(self) -> None:
        # Пробел в path → http.client.InvalidURL (HTTPException-ветка);
        # urlopen падает до сети, но str(exc) содержит весь URL.
        gh = GitHub(token=self.TOKEN)
        for size in (2_000_000, 10_000_000):
            with self.subTest(size=size):
                with self.assertRaises(RepoError) as caught:
                    gh.request("GET", "/x/" + self.TOKEN + "/" + "a" * size + " b")
                message = str(caught.exception)
                self.assertLessEqual(len(message), 1000)
                self.assertNotIn(self.TOKEN, message)
                self.assertIn("protocol error", message)


class CallerStringErrorMessageTest(unittest.TestCase):
    """Caller-строки в тексте ошибки обрезаны: 2MB вход → короткое сообщение."""

    HUGE = "a" * 2_000_000

    def test_huge_repo_name_message_is_capped(self) -> None:
        with self.assertRaises(RepoError) as caught:
            validate_repo_name(self.HUGE)
        message = str(caught.exception)
        self.assertLessEqual(len(message), 1000)
        self.assertIn("invalid repo name", message)

    def test_huge_template_message_is_capped(self) -> None:
        with self.assertRaises(RepoError) as caught:
            plan_repo_bootstrap(
                "app-vite", org="acme", alias="vite-app", template=self.HUGE
            )
        message = str(caught.exception)
        self.assertLessEqual(len(message), 1000)
        self.assertIn("unsupported template", message)

    def test_huge_full_name_in_ensure_homepage_is_capped(self) -> None:
        gh = GitHub(token="t0k")
        with self.assertRaises(RepoError) as caught:
            gh.ensure_homepage(self.HUGE, "")
        message = str(caught.exception)
        self.assertLessEqual(len(message), 1000)
        self.assertIn("пустой homepage", message)

    def test_huge_full_name_in_pages_workflow_message_is_capped(self) -> None:
        gh = GitHub(token="t0k")
        err = urllib.error.HTTPError(
            "https://api.github.com/x", 409, "Conflict", {}, io.BytesIO(b"{}")
        )
        current = _mock_response(b'{"build_type": "workflow"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=[err, current]):
            with self.assertRaises(RepoError) as caught:
                gh.enable_pages_from_branch(f"{self.HUGE}/{self.HUGE}")
        message = str(caught.exception)
        self.assertLessEqual(len(message), 1000)
        self.assertIn("workflow-сборке", message)

    def test_huge_branch_and_path_in_pages_workflow_message_are_capped(self) -> None:
        gh = GitHub(token="t0k")
        err = urllib.error.HTTPError(
            "https://api.github.com/x", 409, "Conflict", {}, io.BytesIO(b"{}")
        )
        current = _mock_response(b'{"build_type": "workflow"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=[err, current]):
            with self.assertRaises(RepoError) as caught:
                gh.enable_pages_from_branch("acme/app", self.HUGE, self.HUGE)
        message = str(caught.exception)
        self.assertLessEqual(len(message), 1000)
        self.assertIn("workflow-сборке", message)

    def test_huge_full_name_branch_and_path_message_is_capped(self) -> None:
        # Худший случай: три caller-controlled поля по 2MB. Даже с per-field
        # cap их сумма с суффиксами не должна превысить 1000 символов.
        gh = GitHub(token="t0k")
        err = urllib.error.HTTPError(
            "https://api.github.com/x", 409, "Conflict", {}, io.BytesIO(b"{}")
        )
        current = _mock_response(b'{"build_type": "workflow"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=[err, current]):
            with self.assertRaises(RepoError) as caught:
                gh.enable_pages_from_branch(
                    f"{self.HUGE}/{self.HUGE}", self.HUGE, self.HUGE
                )
        message = str(caught.exception)
        self.assertLessEqual(len(message), 1000)
        self.assertIn("workflow-сборке", message)

    def test_normal_branch_and_path_in_pages_workflow_message_unchanged(self) -> None:
        gh = GitHub(token="t0k")
        err = urllib.error.HTTPError(
            "https://api.github.com/x", 409, "Conflict", {}, io.BytesIO(b"{}")
        )
        current = _mock_response(b'{"build_type": "workflow"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=[err, current]):
            with self.assertRaises(RepoError) as caught:
                gh.enable_pages_from_branch("acme/app", "main", "/docs")
        self.assertIn("(main/docs)", str(caught.exception))

    def test_huge_alias_message_is_capped(self) -> None:
        for template in ("vite", "leaf"):
            with self.subTest(template=template):
                with self.assertRaises(RepoError) as caught:
                    plan_repo_bootstrap(
                        "app-vite",
                        org="acme",
                        alias=self.HUGE + "!",
                        template=template,
                    )
                message = str(caught.exception)
                self.assertLessEqual(len(message), 1000)
                self.assertIn("invalid target alias", message)

    def test_binary_invalid_json_with_huge_path_is_capped(self) -> None:
        # Худший случай сниппета: 200 байт по 4 символа (\xNN) + 10MB path.
        gh = GitHub(token="t0k")
        resp = _mock_response(b"\xff" * 10_000_000)
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x/" + "a" * 10_000_000)
        message = str(caught.exception)
        self.assertLessEqual(len(message), 1000)
        self.assertIn("invalid JSON", message)

    def test_normal_messages_unchanged(self) -> None:
        with self.assertRaises(RepoError) as caught:
            validate_repo_name("Bad!")
        self.assertEqual(
            str(caught.exception),
            "invalid repo name 'Bad!': ожидается lowercase "
            "^[a-z0-9][a-z0-9._-]{1,38}$",
        )
        with self.assertRaises(RepoError) as caught:
            plan_repo_bootstrap(
                "app-vite", org="acme", alias="vite-app", template="bogus"
            )
        self.assertEqual(
            str(caught.exception),
            "unsupported template 'bogus': expected 'vite' or 'leaf' "
            "(#228: template обязателен и валидируется до плана)",
        )
        for template in ("vite", "leaf"):
            with self.subTest(template=template):
                with self.assertRaises(RepoError) as caught:
                    plan_repo_bootstrap(
                        "app-vite", org="acme", alias="Bad Alias", template=template
                    )
                self.assertEqual(
                    str(caught.exception), "invalid target alias 'Bad Alias'"
                )
        gh = GitHub(token="t0k")
        with self.assertRaises(RepoError) as caught:
            gh.ensure_homepage("acme/app", "")
        self.assertEqual(
            str(caught.exception),
            "ensure_homepage acme/app: пустой homepage — Pages URL неизвестен "
            "(owner пуст), ставить нечего",
        )
        resp = _mock_response(b"not json")
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        self.assertEqual(
            str(caught.exception),
            "invalid JSON from https://api.github.com/x: b'not json'",
        )


class ReasonRedactionTest(unittest.TestCase):
    """reason/timeout/HTTPException-текст внешний: токен редактируется."""

    TOKEN = "ghp-secret-token"

    def _message(self, error: BaseException) -> str:
        gh = GitHub(token=self.TOKEN)
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=error):
            with self.assertRaises(RepoError) as caught:
                gh.request("GET", "/x")
        return str(caught.exception)

    def test_url_error_reason_is_redacted(self) -> None:
        message = self._message(urllib.error.URLError(f"boom {self.TOKEN}"))
        self.assertNotIn(self.TOKEN, message)
        self.assertIn("***", message)

    def test_timeout_text_is_redacted(self) -> None:
        message = self._message(TimeoutError(f"timed out {self.TOKEN}"))
        self.assertNotIn(self.TOKEN, message)
        self.assertIn("***", message)

    def test_http_exception_text_is_redacted_and_capped(self) -> None:
        message = self._message(
            http.client.BadStatusLine(self.TOKEN + " " + "x" * 10_000)
        )
        self.assertNotIn(self.TOKEN, message)
        self.assertLessEqual(len(message), 1000)

    def test_normal_protocol_error_keeps_detail(self) -> None:
        # Редакция не должна стирать сам текст протокольной ошибки.
        message = self._message(http.client.BadStatusLine("bogus"))
        self.assertIn("BadStatusLine", message)
        self.assertIn("bogus", message)


class PagesHomepageTest(unittest.TestCase):
    """P4.4: Pages URL строится из owner + ИМЕНИ репо, не из alias."""

    def test_url_is_owner_github_io_repo_slash(self) -> None:
        self.assertEqual(
            pages_homepage("acme", "app-vite"), "https://acme.github.io/app-vite/"
        )

    def test_repo_name_used_not_alias_shape(self) -> None:
        # targets/*.yml: alias console → репо fah-console, base_path
        # /fah-console/ — сегмент пути всегда имя репозитория.
        self.assertEqual(
            pages_homepage("free-autonomy-harness", "fah-console"),
            "https://free-autonomy-harness.github.io/fah-console/",
        )

    def test_empty_owner_returns_empty_not_placeholder(self) -> None:
        # Owner неизвестен — URL не выдумываем (никакого OWNER.github.io
        # в значении homepage быть не должно).
        self.assertEqual(pages_homepage("", "app-vite"), "")
        self.assertEqual(pages_homepage("   ", "app-vite"), "")

    def test_whitespace_is_stripped(self) -> None:
        self.assertEqual(
            pages_homepage("  acme  ", "  app-vite  "),
            "https://acme.github.io/app-vite/",
        )

    def test_invalid_name_rejected_fail_explicit(self) -> None:
        with self.assertRaises(RepoError):
            pages_homepage("acme", "Bad Name")

    def test_invalid_name_rejected_even_without_owner(self) -> None:
        # Пустой owner не отключает проверку имени: опечатка в имени репо
        # не должна проглатываться молча.
        with self.assertRaises(RepoError):
            pages_homepage("", "Bad Name")


class PlanRepoBootstrapTest(unittest.TestCase):
    def plan(self, **kwargs):
        kwargs.setdefault("org", "acme")
        kwargs.setdefault("alias", "vite-app")
        kwargs.setdefault("template", "vite")
        return plan_repo_bootstrap("app-vite", **kwargs)

    def test_steps_in_order(self) -> None:
        ids = [step["id"] for step in self.plan()["steps"]]
        self.assertEqual(
            ids,
            [
                "create_repo",
                "settings",
                "initial_commit",
                "labels",
                "variables",
                "first_issue",
            ],
        )
        self.assertEqual(ids[0], "create_repo")
        self.assertEqual(ids[-1], "first_issue")

    def test_first_issue_done_when_lists_local_checkable_commands(self) -> None:
        body = self.plan()["first_issue"]["body"]
        self.assertIn("Done when", body)
        # Критерии проверяемые агентом локально: конкретные команды и
        # артефакты сборки, никаких внешних проверок.
        for command in ("npm ci", "npm run typecheck", "npm test", "npm run build"):
            self.assertIn(command, body)
        self.assertIn("dist", body)
        self.assertIn("/src/main.tsx", body)
        self.assertTrue(self.plan()["first_issue"]["title"])

    def test_first_issue_done_when_has_no_deploy_or_http_criterion(self) -> None:
        # Логическая дыра A5: deploy-workflow у нового репо ещё нет — его
        # доставляет доверенный `core / scaffold` после первого зелёного PR,
        # а менять .github/workflows агент не может (guard). Критерии
        # «workflow зелёный»/«страница 200» делали bootstrap невыполнимым
        # на первом прогоне (вечный harness:continue).
        body = self.plan()["first_issue"]["body"]
        self.assertNotIn("workflow `deploy`", body)
        self.assertNotIn("HTTP 200", body)
        self.assertNotIn("curl", body)

    def test_first_issue_done_when_requires_playwright_and_lockfile(self) -> None:
        # Без devDependency @playwright/test и закоммиченного lockfile
        # внешний профиль node-app падает (fail-closed) — поэтому это
        # отдельный пункт Done when.
        body = self.plan()["first_issue"]["body"]
        self.assertIn("@playwright/test", body)
        self.assertIn("lockfile", body)

    def test_first_issue_done_when_has_no_url_criterion(self) -> None:
        # Живой URL — только справка в теле, не критерий Done when:
        # страница появится после scaffold, а не в этой задаче.
        body = self.plan()["first_issue"]["body"]
        self.assertIn("Live URL после scaffold: https://acme.github.io/app-vite/", body)
        done_when = body.split("## Done when", 1)[1].split("Live URL", 1)[0]
        self.assertNotIn("https://", done_when)

    def test_first_issue_body_forbids_workflows_and_names_scaffold(self) -> None:
        # Задача обязана объяснять, почему workflows не создаются, и кто
        # доставит deploy-workflow после первого зелёного PR.
        body = self.plan()["first_issue"]["body"]
        self.assertIn(".github/workflows", body)
        self.assertIn("core / scaffold", body)

    def test_first_issue_task_creates_minimal_vite_app(self) -> None:
        body = self.plan()["first_issue"]["body"]
        self.assertIn("Vite", body)
        self.assertIn("`package.json`", body)
        self.assertIn("`typecheck`", body)
        self.assertIn("`build`", body)
        self.assertIn("base path `/app-vite/`", body)

    def test_first_issue_lives_in_core_not_in_target_repo(self) -> None:
        # Живой баг A5: задача в target-репо осиротела — dispatch читает только
        # core. Значит первое issue обязано жить в <org>/fah-core.
        plan = self.plan()
        issue = plan["first_issue"]
        self.assertEqual(issue["repo"], "acme/fah-core")
        step = next(s for s in plan["steps"] if s["id"] == "first_issue")
        self.assertEqual(step["repo"], "acme/fah-core")
        self.assertNotEqual(issue["repo"], plan["full_name"])
        self.assertEqual(plan["issue_repo"], "acme/fah-core")

    def test_first_issue_labels_are_task_and_target(self) -> None:
        labels = self.plan()["first_issue"]["labels"]
        self.assertIn("harness:task", labels)
        self.assertIn("target:vite-app", labels)

    def test_first_issue_title_starts_with_alias(self) -> None:
        title = self.plan()["first_issue"]["title"]
        self.assertTrue(title.startswith("[vite-app] "), title)

    def test_first_issue_body_names_target_repo_and_live_url(self) -> None:
        body = self.plan()["first_issue"]["body"]
        self.assertIn("acme/app-vite", body)  # target-репо
        self.assertIn("https://acme.github.io/app-vite/", body)  # живой URL
        # Owner известен — заглушки OWNER в теле быть не должно.
        self.assertNotIn("OWNER", body)

    def test_issue_repo_can_be_overridden(self) -> None:
        plan = self.plan(issue_repo="other/fah-core")
        self.assertEqual(plan["first_issue"]["repo"], "other/fah-core")
        step = next(s for s in plan["steps"] if s["id"] == "first_issue")
        self.assertEqual(step["repo"], "other/fah-core")

    def test_labels_include_harness_task_and_backlog(self) -> None:
        names = [x["name"] for x in self.plan()["labels"]]
        self.assertIn("harness:task", names)
        self.assertIn("harness:backlog", names)
        self.assertIn("allow-tests", names)
        self.assertIn("allow-deps", names)

    def test_labels_only_from_harness_and_allow_families(self) -> None:
        for label in self.plan()["labels"]:
            self.assertGreater(len(label["name"]), 0)
            self.assertTrue(
                label["name"].startswith("harness:")
                or label["name"].startswith("allow-")
            )
            self.assertRegex(label["color"], r"^[0-9A-Fa-f]{6}$")

    def test_variables_are_harness_placeholders(self) -> None:
        variables = {v["name"]: v["value"] for v in self.plan()["variables"]}
        self.assertTrue(variables)
        for key in variables:
            self.assertTrue(key.startswith("HARNESS_"))
        self.assertEqual(variables["HARNESS_TARGET"], "vite-app")
        self.assertEqual(variables["HARNESS_TEMPLATE"], "vite")

    def test_runtime_variables_are_create_only(self) -> None:
        # RN-4: повторный repo-new не сбрасывает счётчики.
        variables = {v["name"]: v for v in self.plan()["variables"]}
        self.assertTrue(variables["HARNESS_FAILURES"].get("create_only"))
        self.assertTrue(variables["HARNESS_MAX_ITERATIONS"].get("create_only"))
        self.assertFalse(variables["HARNESS_TARGET"].get("create_only"))

    def test_full_name_uses_org(self) -> None:
        plan = self.plan()
        self.assertEqual(plan["full_name"], "acme/app-vite")
        self.assertEqual(plan["steps"][0]["repo"], "acme/app-vite")

    def test_homepage_is_pages_url_in_create_step_and_top_level(self) -> None:
        # P4.4: автоматически при создании — в шаге create_repo (его
        # executor отдаёт в POST /orgs/{org}/repos) и зеркально сверху.
        plan = self.plan()
        expected = "https://acme.github.io/app-vite/"
        self.assertEqual(plan["homepage"], expected)
        self.assertEqual(plan["steps"][0]["homepage"], expected)

    def test_homepage_uses_repo_name_not_alias(self) -> None:
        # alias=console, репо fah-console (как targets/console.yml):
        # URL обязан быть /fah-console/, а не /console/.
        plan = plan_repo_bootstrap(
            "fah-console", org="free-autonomy-harness", alias="console",
            template="vite",
        )
        self.assertEqual(
            plan["homepage"],
            "https://free-autonomy-harness.github.io/fah-console/",
        )

    def test_homepage_empty_when_owner_unknown(self) -> None:
        # Без org owner неизвестен: homepage честно пуст, а не заглушка.
        plan = self.plan(org="")
        self.assertEqual(plan["homepage"], "")
        self.assertEqual(plan["steps"][0]["homepage"], "")

    def test_settings_step_does_not_duplicate_homepage(self) -> None:
        # settings-PATCH исполнитель шлёт всегда; homepage там дублировать
        # нельзя — существующий корректный не перезаписываем без нужды
        # (для него есть ensure_homepage).
        plan = self.plan()
        settings = next(s for s in plan["steps"] if s["id"] == "settings")
        self.assertNotIn("homepage", settings["settings"])

    def test_explicit_vite_template(self) -> None:
        plan = plan_repo_bootstrap("app-vite", org="acme", alias="t", template="vite")
        self.assertEqual(plan["template"], "vite")

    def test_template_is_required_no_implicit_default(self) -> None:
        # #228: implicit default vite убран — вызов без template невозможен.
        with self.assertRaises(TypeError):
            plan_repo_bootstrap("app-vite", org="acme", alias="t")  # type: ignore[call-arg]

    def test_unknown_template_rejected_before_plan(self) -> None:
        # #228: неизвестный шаблон — RepoError до плана и любых мутаций.
        with self.assertRaisesRegex(RepoError, "unsupported template 'app'"):
            plan_repo_bootstrap("app-vite", org="acme", alias="t", template="app")

    def test_missing_template_rejected_before_plan(self) -> None:
        with self.assertRaisesRegex(RepoError, "unsupported template"):
            plan_repo_bootstrap("app-vite", org="acme", alias="t", template="")

    def test_without_org_full_name_is_bare_name(self) -> None:
        plan = plan_repo_bootstrap("app-vite", org="", alias="t", template="vite")
        self.assertEqual(plan["full_name"], "app-vite")

    def test_plan_is_pure_no_network(self) -> None:
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open", side_effect=AssertionError("no network")
        ):
            plan = plan_repo_bootstrap("app-vite", org="acme", alias="vite", template="vite")
        self.assertTrue(plan["steps"])

    def test_invalid_name_rejected(self) -> None:
        with self.assertRaises(RepoError):
            plan_repo_bootstrap("Bad Name", org="acme", alias="t", template="vite")

    def test_invalid_alias_rejected(self) -> None:
        with self.assertRaises(RepoError):
            plan_repo_bootstrap("app", org="acme", alias="Bad Alias", template="vite")

    def test_unknown_template_rejected(self) -> None:
        # RN-10: template валидируется ровно как vite|leaf, а не «всё кроме leaf».
        with self.assertRaisesRegex(RepoError, "template"):
            plan_repo_bootstrap("app", org="acme", alias="t", template="vite-plus")


class LeafPlanTest(unittest.TestCase):
    """template=leaf: служебный лист — public + auto_init + Pages из ветки.

    Лист — не target: у него нет очереди задач, поэтому ни первого issue
    в fah-core, ни target-лейблов/variables, ни манифеста target'а.
    """

    def plan(self, **kwargs):
        kwargs.setdefault("org", "acme")
        kwargs.setdefault("alias", "chronicle")
        kwargs.setdefault("template", "leaf")
        return plan_repo_bootstrap("fah-chronicle", **kwargs)

    def step(self, step_id: str, **kwargs):
        plan = self.plan(**kwargs)
        return next(s for s in plan["steps"] if s["id"] == step_id)

    def test_steps_are_create_repo_then_pages_branch(self) -> None:
        ids = [step["id"] for step in self.plan()["steps"]]
        self.assertEqual(ids, ["create_repo", "pages_branch"])

    def test_no_first_issue_labels_or_variables(self) -> None:
        plan = self.plan()
        ids = [step["id"] for step in plan["steps"]]
        self.assertNotIn("first_issue", ids)
        self.assertNotIn("labels", ids)
        self.assertNotIn("variables", ids)
        self.assertEqual(plan["first_issue"], {})
        self.assertEqual(plan["labels"], [])
        self.assertEqual(plan["variables"], [])

    def test_no_target_manifest_and_no_issue_queue(self) -> None:
        # У листа нет очереди задач: issue_repo пуст, target-манифест не нужен.
        plan = self.plan()
        self.assertEqual(plan["issue_repo"], "")
        self.assertEqual(plan["template"], "leaf")

    def test_create_repo_step_is_public_with_auto_init(self) -> None:
        step = self.step("create_repo")
        self.assertIs(step["private"], False)
        self.assertIs(step["auto_init"], True)
        self.assertEqual(step["repo"], "acme/fah-chronicle")

    def test_homepage_is_pages_url_in_create_step_and_top_level(self) -> None:
        # P4.4 для листа: homepage = тот Pages URL, что включит шаг
        # pages_branch (Deploy from a branch, main /).
        plan = self.plan()
        expected = "https://acme.github.io/fah-chronicle/"
        self.assertEqual(plan["homepage"], expected)
        self.assertEqual(self.step("create_repo")["homepage"], expected)

    def test_homepage_empty_when_owner_unknown(self) -> None:
        plan = plan_repo_bootstrap(
            "fah-chronicle", org="", alias="chronicle", template="leaf"
        )
        self.assertEqual(plan["homepage"], "")
        create = next(s for s in plan["steps"] if s["id"] == "create_repo")
        self.assertEqual(create["homepage"], "")

    def test_description_is_service_leaf(self) -> None:
        description = self.step("create_repo")["description"]
        self.assertIn("leaf", description)
        self.assertIn("доверенными PR", description)

    def test_pages_branch_step_source_is_main_root(self) -> None:
        step = self.step("pages_branch")
        self.assertEqual(step["source"], {"branch": "main", "path": "/"})
        self.assertEqual(step["repo"], "acme/fah-chronicle")

    def test_alias_is_optional_for_leaf(self) -> None:
        plan = plan_repo_bootstrap(
            "fah-chronicle", org="acme", alias="", template="leaf"
        )
        self.assertEqual(plan["alias"], "fah-chronicle")

    def test_invalid_alias_still_rejected(self) -> None:
        with self.assertRaises(RepoError):
            plan_repo_bootstrap(
                "fah-chronicle", org="acme", alias="Bad Alias", template="leaf"
            )

    def test_invalid_name_rejected(self) -> None:
        with self.assertRaises(RepoError):
            plan_repo_bootstrap(
                "Bad Name", org="acme", alias="chronicle", template="leaf"
            )

    def test_leaf_plan_is_pure_no_network(self) -> None:
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open", side_effect=AssertionError("no network")
        ):
            plan = self.plan()
        self.assertTrue(plan["steps"])

    def test_vite_plan_untouched_by_leaf_support(self) -> None:
        # Совместимость: template=vite (по умолчанию) — прежний план, шаг
        # в шаг: create_repo → settings → initial_commit → labels →
        # variables → first_issue.
        plan = plan_repo_bootstrap(
            "app-vite", org="acme", alias="vite-app", template="vite"
        )
        self.assertEqual(plan["template"], "vite")
        self.assertEqual(
            [step["id"] for step in plan["steps"]],
            [
                "create_repo",
                "settings",
                "initial_commit",
                "labels",
                "variables",
                "first_issue",
            ],
        )
        self.assertTrue(plan["labels"])
        self.assertTrue(plan["variables"])
        self.assertTrue(plan["first_issue"])
        self.assertNotIn("auto_init", plan["steps"][0])


class ReconcileFirstIssueTest(unittest.TestCase):
    """Повторный repo-new не плодит bootstrap-дубликаты."""

    def issue(self, number: int, created: str) -> dict:
        return {
            "number": number,
            "created_at": created,
            "title": "[vite-app] Bootstrap acme/app-vite: репозиторий к работе",
            "labels": [{"name": "harness:task"}, {"name": "target:vite-app"}],
        }

    def plan_issue(self) -> dict:
        return plan_repo_bootstrap(
            "app-vite", org="acme", alias="vite-app", template="vite"
        )["first_issue"]

    def issue(
        self,
        number: int,
        created: str,
        *,
        labels: list[str] | None = None,
        body: str = "",
        title: str | None = None,
        author: str = "free-autonomy-harness-settings[bot]",
    ) -> dict:
        return {
            "number": number,
            "created_at": created,
            "title": title or "[vite-app] Bootstrap acme/app-vite: репозиторий к работе",
            "body": body,
            "user": {"login": author},
            "labels": [{"name": name} for name in (
                labels or ["harness:task", "target:vite-app"]
            )],
        }

    def test_no_match_creates_exactly_one(self) -> None:
        gh = mock.Mock()
        gh.list_open_issues.return_value = []
        gh.create_issue.return_value = {"number": 10}
        outcome, payload = _reconcile_first_issue(gh, self.plan_issue())
        self.assertEqual(outcome, "created")
        self.assertEqual(payload["number"], 10)
        gh.create_issue.assert_called_once()
        # RN-10: тело созданной задачи несёт маркер идемпотентного поиска.
        self.assertIn(BOOTSTRAP_ISSUE_MARKER, gh.create_issue.call_args.args[2])

    def test_all_labels_ensured_before_create(self) -> None:
        # RN-1: GitHub отклоняет create_issue с несуществующим лейблом.
        gh = mock.Mock()
        gh.list_open_issues.return_value = []
        gh.create_issue.return_value = {"number": 10}
        _reconcile_first_issue(gh, self.plan_issue())
        gh.ensure_label.assert_any_call(
            "acme/fah-core", "harness:task", "1D76DB"
        )
        # target:* получает единый цвет, а не дефолтный EDEDED.
        gh.ensure_label.assert_any_call(
            "acme/fah-core", "target:vite-app", "BFD4F2"
        )
        self.assertEqual(gh.ensure_label.call_count, 2)

    def test_existing_match_body_is_canonicalized(self) -> None:
        # RN-9: старый bootstrap-ишью без маркера обновляется до канонического
        # тела (маркер + актуальный текст), а не остаётся как был.
        gh = mock.Mock()
        gh.list_open_issues.return_value = [self.issue(10, "2026-01-01T00:00:00Z")]
        outcome, payload = _reconcile_first_issue(gh, self.plan_issue())
        self.assertEqual(outcome, "updated")
        self.assertEqual(payload["number"], 10)
        gh.create_issue.assert_not_called()
        gh.update_issue.assert_called_once()
        number, kwargs = gh.update_issue.call_args.args[1], gh.update_issue.call_args.kwargs
        self.assertEqual(number, 10)
        self.assertIn(BOOTSTRAP_ISSUE_MARKER, kwargs["body"])
        self.assertIn("Target-репозиторий (код, PR, SPEC): acme/app-vite", kwargs["body"])

    def test_existing_match_with_same_body_is_noop(self) -> None:
        gh = mock.Mock()
        planned = self.plan_issue()
        body = f"{BOOTSTRAP_ISSUE_MARKER}\n\n{planned['body']}"
        gh.list_open_issues.return_value = [
            self.issue(10, "2026-01-01T00:00:00Z", body=body)
        ]
        outcome, _ = _reconcile_first_issue(gh, planned)
        self.assertEqual(outcome, "existing")
        gh.update_issue.assert_not_called()

    def test_marker_finds_issue_even_if_title_changed(self) -> None:
        # RN-10: идемпотентный поиск по маркеру, а не только по title.
        gh = mock.Mock()
        gh.list_open_issues.return_value = [
            self.issue(
                10,
                "2026-01-01T00:00:00Z",
                body=f"{BOOTSTRAP_ISSUE_MARKER}\n\nстарое тело",
                title="[vite-app] Bootstrap (переименовано)",
            )
        ]
        outcome, payload = _reconcile_first_issue(gh, self.plan_issue())
        self.assertEqual(payload["number"], 10)
        self.assertEqual(outcome, "updated")
        gh.create_issue.assert_not_called()

    def test_duplicates_keep_oldest_and_close_newer(self) -> None:
        gh = mock.Mock()
        gh.list_open_issues.return_value = [
            self.issue(178, "2026-01-01T00:00:00Z"),
            self.issue(179, "2026-02-01T00:00:00Z"),
        ]
        outcome, payload = _reconcile_first_issue(gh, self.plan_issue())
        self.assertEqual(outcome, "deduplicated")
        self.assertEqual(payload["number"], 178)
        gh.close_issue.assert_called_once_with("acme/fah-core", 179, mock.ANY)
        self.assertIn("#178", gh.close_issue.call_args.args[2])
        gh.create_issue.assert_not_called()

    def test_duplicate_with_state_label_is_not_closed(self) -> None:
        # RN-8: дубликат уже в работе (harness:active) закрывать нельзя.
        gh = mock.Mock()
        gh.list_open_issues.return_value = [
            self.issue(178, "2026-01-01T00:00:00Z"),
            self.issue(
                179,
                "2026-02-01T00:00:00Z",
                labels=["harness:task", "target:vite-app", "harness:active"],
            ),
        ]
        _, payload = _reconcile_first_issue(gh, self.plan_issue())
        self.assertEqual(payload["number"], 178)
        gh.close_issue.assert_not_called()

    def test_human_issue_with_same_title_is_not_touched(self) -> None:
        """P2: человеческая issue с тем же title не PATCH-ится и не закрывается."""
        gh = mock.Mock()
        gh.list_open_issues.return_value = [
            self.issue(10, "2026-01-01T00:00:00Z", author="alice", body="ручная")
        ]
        gh.create_issue.return_value = {"number": 11}
        outcome, payload = _reconcile_first_issue(gh, self.plan_issue())
        self.assertEqual(outcome, "created")
        self.assertEqual(payload["number"], 11)
        gh.update_issue.assert_not_called()
        gh.close_issue.assert_not_called()
        gh.create_issue.assert_called_once()

    def test_marker_in_middle_of_body_is_not_trusted(self) -> None:
        """P2: маркер в середине тела (цитата/подделка) не матчит bootstrap."""
        gh = mock.Mock()
        gh.list_open_issues.return_value = [
            self.issue(
                10,
                "2026-01-01T00:00:00Z",
                author="alice",
                body=f"цитата\n{BOOTSTRAP_ISSUE_MARKER}\nещё текст",
            )
        ]
        gh.create_issue.return_value = {"number": 12}
        outcome, payload = _reconcile_first_issue(gh, self.plan_issue())
        self.assertEqual(outcome, "created")
        self.assertEqual(payload["number"], 12)
        gh.update_issue.assert_not_called()
        gh.close_issue.assert_not_called()

    def test_bot_issue_marker_in_middle_does_not_match(self) -> None:
        """P2: даже бот-ишью с маркером в середине тела не считается bootstrap."""
        gh = mock.Mock()
        gh.list_open_issues.return_value = [
            self.issue(
                10,
                "2026-01-01T00:00:00Z",
                author="free-autonomy-harness-settings[bot]",
                body=f"цитата\n{BOOTSTRAP_ISSUE_MARKER}\nещё текст",
                title="другой заголовок",
            )
        ]
        gh.create_issue.return_value = {"number": 12}
        outcome, payload = _reconcile_first_issue(gh, self.plan_issue())
        self.assertEqual(outcome, "created")
        self.assertEqual(payload["number"], 12)
        gh.update_issue.assert_not_called()
        gh.close_issue.assert_not_called()

    def test_bot_issue_with_duplicate_title_still_deduplicated(self) -> None:
        """P2: бот-ишью с тем же title по-прежнему canonical/dedup."""
        gh = mock.Mock()
        gh.list_open_issues.return_value = [
            self.issue(178, "2026-01-01T00:00:00Z", body="а"),
            self.issue(179, "2026-02-01T00:00:00Z", body="б"),
        ]
        outcome, payload = _reconcile_first_issue(gh, self.plan_issue())
        self.assertEqual(outcome, "deduplicated")
        self.assertEqual(payload["number"], 178)
        gh.close_issue.assert_called_once()

    def test_canonical_prefers_exact_label_set(self) -> None:
        # RN-8: canonical — ишью с ТОЧНЫМ набором лейблов, а не «старшая».
        gh = mock.Mock()
        busy = self.issue(
            178,
            "2026-01-01T00:00:00Z",
            labels=["harness:task", "target:vite-app", "harness:active"],
        )
        exact = self.issue(179, "2026-02-01T00:00:00Z")
        gh.list_open_issues.return_value = [busy, exact]
        outcome, payload = _reconcile_first_issue(gh, self.plan_issue())
        self.assertEqual(payload["number"], 179)
        # busy-ишью с state-лейблом не закрывается.
        gh.close_issue.assert_not_called()


class InitialCommitPlanTest(unittest.TestCase):
    """Шаг initial_commit: README.md создаёт default-ветку пустого репо."""

    def plan(self, **kwargs):
        kwargs.setdefault("org", "acme")
        kwargs.setdefault("alias", "vite-app")
        kwargs.setdefault("template", "vite")
        return plan_repo_bootstrap("app-vite", **kwargs)

    def step(self, **kwargs):
        plan = self.plan(**kwargs)
        return next(s for s in plan["steps"] if s["id"] == "initial_commit")

    def test_step_sits_between_settings_and_labels(self) -> None:
        ids = [s["id"] for s in self.plan()["steps"]]
        self.assertLess(ids.index("settings"), ids.index("initial_commit"))
        self.assertLess(ids.index("initial_commit"), ids.index("labels"))

    def test_step_data_path_content_message(self) -> None:
        step = self.step()
        self.assertEqual(step["path"], "README.md")
        self.assertEqual(
            step["content"],
            "# app-vite\n\nTarget-репозиторий harness; задачи и надзор — "
            "в `fah-core` (target:vite-app).\n",
        )
        # Двойной \n после заголовка, финальный \n, без лишних пробелов.
        self.assertTrue(step["content"].endswith("\n"))
        self.assertFalse(step["content"].endswith("\n\n"))
        self.assertEqual(
            step["message"], "bootstrap: initial commit for target app-vite"
        )

    def test_step_reflects_name_and_alias(self) -> None:
        step = self.step(alias="task-42")
        self.assertEqual(step["content"], (
            "# app-vite\n\nTarget-репозиторий harness; задачи и надзор — "
            "в `fah-core` (target:task-42).\n"
        ))
        self.assertEqual(
            step["message"], "bootstrap: initial commit for target app-vite"
        )

    def test_plan_mirrors_step_at_top_level(self) -> None:
        plan = self.plan()
        step = next(s for s in plan["steps"] if s["id"] == "initial_commit")
        self.assertEqual(plan["initial_commit"]["path"], step["path"])
        self.assertEqual(plan["initial_commit"]["content"], step["content"])
        self.assertEqual(plan["initial_commit"]["message"], step["message"])

    def test_plan_stays_pure_with_initial_commit(self) -> None:
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open", side_effect=AssertionError("no network")
        ):
            plan = self.plan()
        self.assertTrue(plan["initial_commit"]["content"])


class CreateInitialCommitTest(unittest.TestCase):
    """create_initial_commit: PUT contents, base64, идемпотентность."""

    STEP = {
        "path": "README.md",
        "content": (
            "# app-vite\n\nTarget-репозиторий harness; задачи и надзор — "
            "в `fah-core` (target:vite-app).\n"
        ),
        "message": "bootstrap: initial commit for target app-vite",
    }

    def gh(self) -> GitHub:
        gh = GitHub(token="t0k")
        gh.request = mock.Mock(return_value={"content": {"path": "README.md"}})
        gh.get_repo = mock.Mock(return_value={"default_branch": "main"})
        return gh

    def test_puts_base64_content_with_message_on_default_branch(self) -> None:
        gh = self.gh()
        self.assertEqual(
            create_initial_commit(gh, "acme/app-vite", dict(self.STEP)), "created"
        )
        gh.request.assert_called_once()
        method, path, payload = gh.request.call_args.args
        self.assertEqual(method, "PUT")
        self.assertEqual(path, "/repos/acme/app-vite/contents/README.md")
        self.assertEqual(payload["message"], self.STEP["message"])
        self.assertEqual(payload["branch"], "main")
        self.assertEqual(
            base64.b64decode(payload["content"]).decode("utf-8"),
            self.STEP["content"],
        )
        gh.get_repo.assert_called_once_with("acme/app-vite")

    def test_step_branch_overrides_repo_default(self) -> None:
        gh = self.gh()
        step = {**self.STEP, "branch": "trunk"}
        create_initial_commit(gh, "acme/app-vite", step)
        self.assertEqual(gh.request.call_args.args[2]["branch"], "trunk")

    def test_missing_repo_lookup_falls_back_to_main(self) -> None:
        gh = self.gh()
        gh.get_repo = mock.Mock(return_value={})
        create_initial_commit(gh, "acme/app-vite", dict(self.STEP))
        self.assertEqual(gh.request.call_args.args[2]["branch"], "main")

    def test_409_existing_file_is_idempotent_skip(self) -> None:
        # 409 сам по себе не значит «уже есть»: GET contents подтверждает файл.
        gh = self.gh()
        gh.request = mock.Mock(side_effect=RepoError.api(409, "conflict", "u"))
        gh.get = mock.Mock(return_value={"path": "README.md"})
        self.assertEqual(
            create_initial_commit(gh, "acme/app-vite", dict(self.STEP)), "exists"
        )
        gh.get.assert_called_once_with(
            "/repos/acme/app-vite/contents/README.md?ref=main"
        )

    def test_422_existing_file_is_idempotent_skip(self) -> None:
        gh = self.gh()
        gh.request = mock.Mock(
            side_effect=RepoError.api(422, '{"message": "already_exists"}', "u")
        )
        gh.get = mock.Mock(return_value={"path": "README.md"})
        self.assertEqual(
            create_initial_commit(gh, "acme/app-vite", dict(self.STEP)), "exists"
        )

    def test_409_file_missing_reraises_original(self) -> None:
        gh = self.gh()
        original = RepoError.api(409, "conflict", "u")
        gh.request = mock.Mock(side_effect=original)
        gh.get = mock.Mock(side_effect=RepoError.api(404, "Not Found", "u"))
        with self.assertRaises(RepoError) as ctx:
            create_initial_commit(gh, "acme/app-vite", dict(self.STEP))
        self.assertIs(ctx.exception, original)

    def test_422_without_existing_file_reraises(self) -> None:
        gh = self.gh()
        original = RepoError.api(422, '{"message": "Invalid request."}', "u")
        gh.request = mock.Mock(side_effect=original)
        gh.get = mock.Mock(side_effect=RepoError.api(404, "Not Found", "u"))
        with self.assertRaises(RepoError) as ctx:
            create_initial_commit(gh, "acme/app-vite", dict(self.STEP))
        self.assertIs(ctx.exception, original)

    def test_404_reraises_fail_closed(self) -> None:
        gh = self.gh()
        gh.request = mock.Mock(side_effect=RepoError.api(404, "no repo", "u"))
        with self.assertRaises(RepoError):
            create_initial_commit(gh, "acme/app-vite", dict(self.STEP))

    def test_http_regression_empty_repo_gets_default_branch(self) -> None:
        # Живой баг A5: mode=create оставлял репо пустым (без ветки main),
        # protection и Pages получали 404 «Branch not found». PUT contents
        # обязан уйти на default-ветку и тем самым её создать.
        gh = GitHub(token="t0k")
        repo_resp = _mock_response(b'{"default_branch": "main"}')
        put_resp = _mock_response(b'{"content": {"path": "README.md"}}')
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open", side_effect=[repo_resp, put_resp]
        ) as urlopen:
            self.assertEqual(
                create_initial_commit(gh, "acme/app-vite", dict(self.STEP)),
                "created",
            )
        put_req = urlopen.call_args_list[1].args[0]
        self.assertEqual(put_req.get_method(), "PUT")
        self.assertTrue(
            put_req.full_url.endswith("/repos/acme/app-vite/contents/README.md")
        )
        body = json.loads(put_req.data)
        self.assertEqual(body["message"], self.STEP["message"])
        self.assertEqual(body["branch"], "main")
        self.assertEqual(
            base64.b64decode(body["content"]).decode("utf-8"),
            self.STEP["content"],
        )


class SyncMethodsTest(unittest.TestCase):
    """Синхронные шаги: настоящий GitHub с подменёнными HTTP-методами."""

    def test_ensure_label_422_confirms_existing_by_get(self) -> None:
        # 422 может значить и «уже есть», и «невалидный цвет»: exists только
        # если GET /labels/{name} реально отдал лейбл (200).
        gh = GitHub(token="t0k")
        gh.post = mock.Mock(side_effect=RepoError.api(422, "already_exists", "u"))
        gh.get = mock.Mock(return_value={"name": "harness:task"})
        self.assertEqual(gh.ensure_label("o/r", "harness:task", "1D76DB", "d"), "exists")
        gh.post.assert_called_once()
        gh.get.assert_called_once_with("/repos/o/r/labels/harness%3Atask")

    def test_ensure_label_409_confirms_existing_by_get(self) -> None:
        gh = GitHub(token="t0k")
        gh.post = mock.Mock(side_effect=RepoError.api(409, "conflict", "u"))
        gh.get = mock.Mock(return_value={"name": "x"})
        self.assertEqual(gh.ensure_label("o/r", "x", "ededed"), "exists")

    def test_ensure_label_422_without_label_reraises_original(self) -> None:
        # GET 404: лейбла нет, значит 422 был настоящей ошибкой (имя/цвет).
        gh = GitHub(token="t0k")
        original = RepoError.api(422, '{"message": "Invalid color"}', "u")
        gh.post = mock.Mock(side_effect=original)
        gh.get = mock.Mock(side_effect=RepoError.api(404, "Not Found", "u"))
        with self.assertRaises(RepoError) as ctx:
            gh.ensure_label("o/r", "x", "ZZZZZZ")
        self.assertIs(ctx.exception, original)

    def test_ensure_label_get_error_propagates(self) -> None:
        gh = GitHub(token="t0k")
        gh.post = mock.Mock(side_effect=RepoError.api(422, "already_exists", "u"))
        gh.get = mock.Mock(side_effect=RepoError.api(500, "boom", "u"))
        with self.assertRaisesRegex(RepoError, "GitHub API 500"):
            gh.ensure_label("o/r", "x", "ededed")

    def test_ensure_label_reraises_other_errors(self) -> None:
        gh = GitHub(token="t0k")
        gh.post = mock.Mock(side_effect=RepoError.api(404, "no repo", "u"))
        with self.assertRaises(RepoError):
            gh.ensure_label("o/r", "x", "ededed")

    def test_ensure_label_created_on_success(self) -> None:
        gh = GitHub(token="t0k")
        gh.post = mock.Mock(return_value={"name": "x"})
        self.assertEqual(gh.ensure_label("o/r", "x", "ededed"), "created")

    def test_put_repo_variable_creates_with_post(self) -> None:
        gh = GitHub(token="t0k")
        gh.post = mock.Mock(return_value=None)
        gh.patch = mock.Mock()
        self.assertEqual(gh.put_repo_variable("o/r", "HARNESS_TARGET", "v"), "created")
        gh.post.assert_called_once_with(
            "/repos/o/r/actions/variables",
            {"name": "HARNESS_TARGET", "value": "v"},
        )
        gh.patch.assert_not_called()

    def test_put_repo_variable_409_falls_back_to_patch(self) -> None:
        gh = GitHub(token="t0k")
        gh.post = mock.Mock(side_effect=RepoError.api(409, "already exists", "u"))
        gh.patch = mock.Mock(return_value=None)
        self.assertEqual(gh.put_repo_variable("o/r", "HARNESS_TARGET", "v2"), "updated")
        # GitHub требует в PATCH и name, и value.
        gh.patch.assert_called_once_with(
            "/repos/o/r/actions/variables/HARNESS_TARGET",
            {"name": "HARNESS_TARGET", "value": "v2"},
        )

    def test_put_repo_variable_create_only_does_not_reset(self) -> None:
        # RN-4: повторный repo-new не сбрасывает FAILURES/MAX_ITERATIONS.
        gh = GitHub(token="t0k")
        gh.post = mock.Mock(side_effect=RepoError.api(409, "already exists", "u"))
        gh.patch = mock.Mock()
        for name in ("HARNESS_FAILURES", "HARNESS_MAX_ITERATIONS"):
            self.assertEqual(gh.put_repo_variable("o/r", name, "0"), "exists")
        gh.patch.assert_not_called()

    def test_put_repo_variable_explicit_create_only(self) -> None:
        gh = GitHub(token="t0k")
        gh.post = mock.Mock(side_effect=RepoError.api(409, "already exists", "u"))
        gh.patch = mock.Mock()
        self.assertEqual(
            gh.put_repo_variable("o/r", "HARNESS_TEMPLATE", "leaf", create_only=True),
            "exists",
        )
        gh.patch.assert_not_called()

    def test_put_repo_variable_reraises_other_errors(self) -> None:
        gh = GitHub(token="t0k")
        gh.post = mock.Mock(side_effect=RepoError.api(403, "forbidden", "u"))
        gh.patch = mock.Mock()
        with self.assertRaises(RepoError):
            gh.put_repo_variable("o/r", "X", "v")
        gh.patch.assert_not_called()


class PagesBranchTest(unittest.TestCase):
    """Pages «Deploy from a branch»: POST /repos/{full}/pages c `source`."""

    def test_posts_source_branch_and_path(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"build_type": "legacy"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            result = gh.enable_pages_from_branch("o/r", "main", "/")
        self.assertEqual(result, "created")
        req = urlopen.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertTrue(req.full_url.endswith("/repos/o/r/pages"))
        self.assertEqual(
            json.loads(req.data), {"source": {"branch": "main", "path": "/"}}
        )

    def test_defaults_to_main_root(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"build_type": "legacy"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            gh.enable_pages_from_branch("o/r")
        req = urlopen.call_args.args[0]
        self.assertEqual(
            json.loads(req.data), {"source": {"branch": "main", "path": "/"}}
        )

    def test_409_falls_back_to_put(self) -> None:
        # Pages уже включены с другой веткой → PUT с новым source.
        gh = GitHub(token="t0k")
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/o/r/pages", 409, "Conflict", {}, io.BytesIO(b"{}")
        )
        current = _mock_response(
            b'{"build_type": "legacy", "source": {"branch": "old", "path": "/"}}'
        )
        ok = _mock_response(b'{"build_type": "legacy"}')
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open", side_effect=[err, current, ok]
        ) as urlopen:
            result = gh.enable_pages_from_branch("o/r")
        self.assertEqual(result, "updated")
        put_req = urlopen.call_args_list[2].args[0]
        self.assertEqual(put_req.get_method(), "PUT")
        self.assertTrue(put_req.full_url.endswith("/repos/o/r/pages"))
        self.assertEqual(
            json.loads(put_req.data), {"source": {"branch": "main", "path": "/"}}
        )

    def test_409_with_same_source_is_idempotent_no_put(self) -> None:
        gh = GitHub(token="t0k")
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/o/r/pages", 409, "Conflict", {}, io.BytesIO(b"{}")
        )
        current = _mock_response(
            b'{"build_type": "legacy", "source": {"branch": "main", "path": "/"}}'
        )
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open", side_effect=[err, current]
        ) as urlopen:
            result = gh.enable_pages_from_branch("o/r")
        self.assertEqual(result, "exists")
        self.assertEqual(len(urlopen.call_args_list), 2)  # POST + GET, без PUT

    def test_409_on_workflow_site_is_error_not_silent_keep(self) -> None:
        # Leaf-репо обязан деплоиться из ветки: workflow-сборку не «оставляем»
        # молча, а рапортуем ошибку (fail-closed).
        gh = GitHub(token="t0k")
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/o/r/pages", 409, "Conflict", {}, io.BytesIO(b"{}")
        )
        current = _mock_response(b'{"build_type": "workflow"}')
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open", side_effect=[err, current]
        ) as urlopen:
            with self.assertRaisesRegex(RepoError, "workflow"):
                gh.enable_pages_from_branch("o/r")
        self.assertEqual(len(urlopen.call_args_list), 2)  # POST + GET, без PUT

    def test_other_error_reraises_fail_closed(self) -> None:
        gh = GitHub(token="t0k")
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/o/r/pages", 404, "Not Found", {}, io.BytesIO(b"{}")
        )
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=err):
            with self.assertRaises(RepoError):
                gh.enable_pages_from_branch("o/r")


class EnsureHomepageTest(unittest.TestCase):
    """ensure_homepage: идемпотентно, корректное не трогаем, ошибки — наружу."""

    URL = "https://acme.github.io/app/"

    def gh(self, current_homepage: str) -> GitHub:
        gh = GitHub(token="t0k")
        gh.get_repo = mock.Mock(return_value={"homepage": current_homepage})
        gh.patch = mock.Mock(return_value=None)
        return gh

    def test_already_correct_is_exists_without_patch(self) -> None:
        gh = self.gh(self.URL)
        self.assertEqual(gh.ensure_homepage("acme/app", self.URL), "exists")
        gh.patch.assert_not_called()

    def test_trailing_slash_difference_is_exists_without_patch(self) -> None:
        # Тот же URL без завершающего `/` — корректен, PATCH не нужен.
        gh = self.gh("https://acme.github.io/app")
        self.assertEqual(gh.ensure_homepage("acme/app", self.URL), "exists")
        gh.patch.assert_not_called()

    def test_missing_homepage_is_patched(self) -> None:
        gh = self.gh("")
        self.assertEqual(gh.ensure_homepage("acme/app", self.URL), "updated")
        gh.patch.assert_called_once_with(
            "/repos/acme/app", {"homepage": self.URL}
        )

    def test_different_homepage_is_patched(self) -> None:
        gh = self.gh("https://example.com/old/")
        self.assertEqual(gh.ensure_homepage("acme/app", self.URL), "updated")
        gh.patch.assert_called_once_with(
            "/repos/acme/app", {"homepage": self.URL}
        )

    def test_empty_expected_is_explicit_error_without_requests(self) -> None:
        gh = self.gh("")
        with self.assertRaisesRegex(RepoError, "пустой homepage"):
            gh.ensure_homepage("acme/app", "")
        gh.get_repo.assert_not_called()
        gh.patch.assert_not_called()

    def test_read_error_propagates_not_masked_as_exists(self) -> None:
        gh = self.gh(self.URL)
        gh.get_repo = mock.Mock(
            side_effect=RepoError.api(500, "boom", "u")
        )
        with self.assertRaisesRegex(RepoError, "GitHub API 500"):
            gh.ensure_homepage("acme/app", self.URL)
        gh.patch.assert_not_called()

    def test_patch_error_propagates_not_masked_as_updated(self) -> None:
        gh = self.gh("")
        gh.patch = mock.Mock(
            side_effect=RepoError.api(403, "forbidden", "u")
        )
        with self.assertRaisesRegex(RepoError, "GitHub API 403"):
            gh.ensure_homepage("acme/app", self.URL)


class GitHubHttpTest(unittest.TestCase):
    """Проверка путей/заголовков через подмену urlopen — реальных запросов нет."""

    def test_request_sends_required_headers(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"full_name": "o/r"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            gh.get_repo("o/r")
        req = urlopen.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/repos/o/r"))
        headers = {key.lower(): value for key, value in req.header_items()}
        self.assertEqual(headers["authorization"], "Bearer t0k")
        self.assertEqual(headers["accept"], "application/vnd.github+json")
        self.assertEqual(headers["user-agent"], "free-autonomy-harness")
        self.assertEqual(headers["x-github-api-version"], "2022-11-28")

    def test_no_token_omits_authorization(self) -> None:
        gh = GitHub(token="")
        resp = _mock_response(b"{}")
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            gh.get_repo("o/r")
        req = urlopen.call_args.args[0]
        headers = {key.lower(): value for key, value in req.header_items()}
        self.assertNotIn("authorization", headers)

    def test_create_repo_in_org_posts_name_description_private(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"full_name": "acme/app"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            repo = gh.create_repo("app", description="d", private=False, org="acme")
        self.assertEqual(repo["full_name"], "acme/app")
        req = urlopen.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertTrue(req.full_url.endswith("/orgs/acme/repos"))
        self.assertEqual(
            json.loads(req.data),
            {"name": "app", "description": "d", "private": False},
        )

    def test_create_repo_without_org_posts_to_user(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"full_name": "me/app"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            gh.create_repo("app")
        req = urlopen.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/user/repos"))

    def test_create_repo_homepage_in_payload(self) -> None:
        # P4.4: homepage = Pages URL для сайтов (при создании репо).
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"full_name": "acme/app"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            gh.create_repo(
                "app", org="acme", homepage="https://acme.github.io/app/"
            )
        payload = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(payload["homepage"], "https://acme.github.io/app/")

    def test_create_repo_repairs_homepage_missing_in_response(self) -> None:
        # P4.4: POST принял homepage, но ответ его не подтвердил →
        # обязателен fallback ensure_homepage, а не молчаливый «успех».
        gh = GitHub(token="t0k")
        gh.ensure_homepage = mock.Mock(return_value="updated")
        resp = _mock_response(b'{"full_name": "acme/app"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            gh.create_repo("app", org="acme", homepage="https://acme.github.io/app/")
        gh.ensure_homepage.assert_called_once_with(
            "acme/app", "https://acme.github.io/app/"
        )

    def test_create_repo_skips_repair_when_response_homepage_matches(self) -> None:
        gh = GitHub(token="t0k")
        gh.ensure_homepage = mock.Mock(return_value="exists")
        resp = _mock_response(
            b'{"full_name": "acme/app", "homepage": "https://acme.github.io/app/"}'
        )
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            gh.create_repo("app", org="acme", homepage="https://acme.github.io/app/")
        gh.ensure_homepage.assert_not_called()

    def test_create_repo_auto_init_adds_flag(self) -> None:
        # Leaf-репо: auto_init создаёт default-ветку с README — Pages
        # «Deploy from a branch» без ветки не включается.
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"full_name": "acme/app"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            gh.create_repo(
                "app", description="d", private=False, org="acme", auto_init=True
            )
        req = urlopen.call_args.args[0]
        self.assertEqual(
            json.loads(req.data),
            {
                "name": "app",
                "description": "d",
                "private": False,
                "auto_init": True,
            },
        )

    def test_create_repo_without_auto_init_keeps_payload_unchanged(self) -> None:
        # Совместимость: обычное создание репо — тело запроса байт-в-байт
        # прежнее (никакого auto_init).
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"full_name": "acme/app"}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            gh.create_repo("app", description="d", private=False, org="acme")
        req = urlopen.call_args.args[0]
        self.assertEqual(
            json.loads(req.data),
            {"name": "app", "description": "d", "private": False},
        )

    def test_create_issue_sends_labels(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"number": 1}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            gh.create_issue("o/r", "T", "B", labels=["harness:task"])
        req = urlopen.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertTrue(req.full_url.endswith("/repos/o/r/issues"))
        self.assertEqual(
            json.loads(req.data),
            {"title": "T", "body": "B", "labels": ["harness:task"]},
        )

    def test_create_issue_without_labels_omits_field(self) -> None:
        gh = GitHub(token="t0k")
        resp = _mock_response(b'{"number": 1}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            gh.create_issue("o/r", "T", "B")
        req = urlopen.call_args.args[0]
        # Поле labels не отправляется, когда оно не передано.
        self.assertEqual(json.loads(req.data), {"title": "T", "body": "B"})

    def test_list_labels_reads_pages(self) -> None:
        gh = GitHub(token="t0k")
        first = _mock_response(json.dumps([{"name": "a"}] * 100).encode())
        second = _mock_response(json.dumps([{"name": "b"}]).encode())
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open", side_effect=[first, second]
        ) as urlopen:
            labels = gh.list_labels("o/r")
        self.assertEqual(len(labels), 101)
        self.assertIn("page=2", urlopen.call_args_list[1].args[0].full_url)

    def test_http_error_becomes_repo_error(self) -> None:
        gh = GitHub(token="t0k")
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/o/r", 404, "Not Found", {}, io.BytesIO(b"{}")
        )
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=err):
            with self.assertRaisesRegex(RepoError, r"GitHub API 404"):
                gh.get_repo("o/r")

    def test_http_error_body_redacts_token(self) -> None:
        # Тело ответа внешнее и может эхом вернуть токен: в текст ошибки нельзя.
        gh = GitHub(token="ghp-secret-token")
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/o/r",
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"message": "bad credentials ghp-secret-token"}'),
        )
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", side_effect=err):
            with self.assertRaises(RepoError) as caught:
                gh.get_repo("o/r")
        self.assertNotIn("ghp-secret-token", str(caught.exception))
        self.assertIn("***", str(caught.exception))

    def test_timeout_becomes_repo_error(self) -> None:
        # RN-6: socket timeout не должен вылетать сырым TimeoutError.
        gh = GitHub(token="t0k")
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open", side_effect=TimeoutError("timed out")
        ):
            with self.assertRaisesRegex(RepoError, "timeout"):
                gh.get_repo("o/r")

    def test_http_exception_becomes_repo_error(self) -> None:
        # RN-6: RemoteDisconnected/IncompleteRead и т.п. → RepoError.
        gh = GitHub(token="t0k")
        with mock.patch(
            "scripts.repo_new._HTTP_OPENER.open",
            side_effect=http.client.RemoteDisconnected("remote closed"),
        ):
            with self.assertRaisesRegex(RepoError, "protocol error"):
                gh.get_repo("o/r")


class SecurityHardeningTest(unittest.TestCase):
    """Тесты hardening-правок: bytes-редакция, SSRF, full_name, лимиты."""

    def test_invalid_json_redacts_token_with_special_chars_before_repr(self) -> None:
        # Токен с кавычкой, обратным слэшем и не-ASCII при repr(bytes)
        # экранируется; редакция в bytes до repr не даёт ему утечь.
        token = "ghp'\\я-secret"
        gh = GitHub(token=token)
        raw = b"not json " + token.encode("utf-8") + b" tail"
        resp = _mock_response(raw)
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            with self.assertRaisesRegex(RepoError, "invalid JSON") as caught:
                gh.request("GET", "/x")
        message = str(caught.exception)
        self.assertNotIn("secret", message)
        self.assertNotIn("ghp", message)
        self.assertIn("***", message)

    def test_request_rejects_untrusted_absolute_urls_without_network(self) -> None:
        gh = GitHub(token="ghp-secret")
        bad_urls = [
            "https://evil.com/repos/o/r",
            "http://evil.com/repos/o/r",
            "HTTP://evil.com/repos/o/r",
            "http://api.github.com/repos/o/r",
            "https://api.github.com.evil.com/repos/o/r",
            "https://user@api.github.com/repos/o/r",
            "https://api.github.com:8443/repos/o/r",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with mock.patch("scripts.repo_new._HTTP_OPENER.open") as urlopen:
                    with self.assertRaisesRegex(RepoError, "untrusted URL"):
                        gh.request("GET", url)
                urlopen.assert_not_called()

    def test_request_rejects_prefix_mismatch_for_api_with_path(self) -> None:
        gh = GitHub(token="ghp-secret", api="https://ghe.internal/api/v3")
        with mock.patch("scripts.repo_new._HTTP_OPENER.open") as urlopen:
            with self.assertRaisesRegex(RepoError, "untrusted URL"):
                gh.request("GET", "https://ghe.internal/other/endpoint")
        urlopen.assert_not_called()

    def test_request_allows_matching_api_url(self) -> None:
        gh = GitHub(token="ghp-secret")
        resp = _mock_response(b'{"ok": true}')
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp) as urlopen:
            result = gh.request("GET", "https://api.github.com/repos/o/r")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(
            urlopen.call_args.args[0].full_url,
            "https://api.github.com/repos/o/r",
        )

    def test_full_name_rejects_traversal_and_invalid_formats(self) -> None:
        gh = GitHub(token="t0k")
        bad_names = [
            "",
            "owner",
            "../evil",
            "owner/../evil",
            "owner/repo..x",
            "./repo",
            "owner/.",
            "owner/repo/extra",
            "owner/repo?x=1",
            "owner/repo#frag",
            "owner/repo ",
        ]
        for bad in bad_names:
            calls = [
                lambda b=bad: gh.get_repo(b),
                lambda b=bad: gh.ensure_homepage(b, "https://example.com"),
                lambda b=bad: gh.enable_pages_from_branch(b),
                lambda b=bad: gh.put_repo_variable(b, "K", "V"),
                lambda b=bad: gh.list_labels(b),
                lambda b=bad: gh.ensure_label(b, "lbl", "ffffff"),
                lambda b=bad: gh.create_issue(b, "T", "B"),
                lambda b=bad: gh.list_open_issues(b),
                lambda b=bad: gh.update_issue(b, 1, body="B"),
                lambda b=bad: gh.close_issue(b, 1, "dup"),
                lambda b=bad: create_initial_commit(gh, b, {"path": "README.md"}),
            ]
            for fn in calls:
                with self.subTest(bad=bad):
                    with mock.patch("scripts.repo_new._HTTP_OPENER.open") as urlopen:
                        with self.assertRaisesRegex(RepoError, "full_name"):
                            fn()
                    urlopen.assert_not_called()

    def test_response_body_exceeding_max_raises_repo_error(self) -> None:
        gh = GitHub(token="t0k")
        oversized = b"{" + b" " * repo_new.MAX_RESPONSE_BODY
        resp = _mock_response(oversized)
        with mock.patch("scripts.repo_new._HTTP_OPENER.open", return_value=resp):
            with self.assertRaisesRegex(RepoError, "response too large"):
                gh.request("GET", "/x")
        resp.read.assert_called_once_with(repo_new.MAX_RESPONSE_BODY + 1)

    def test_list_labels_and_issues_enforce_max_pages(self) -> None:
        self.assertEqual(repo_new.MAX_LIST_PAGES, 100)
        gh = GitHub(token="t0k")
        full_label_page = [{"name": "lbl"}] * 100
        with mock.patch.object(gh, "get", return_value=full_label_page):
            with self.assertRaisesRegex(RepoError, "exceeded max_pages=2"):
                gh.list_labels("o/r", max_pages=2)
        full_issue_page = [{"number": 1}] * 100
        with mock.patch.object(gh, "get", return_value=full_issue_page):
            with self.assertRaisesRegex(RepoError, "exceeded max_pages=2"):
                gh.list_open_issues("o/r", max_pages=2)


if __name__ == "__main__":
    unittest.main()
