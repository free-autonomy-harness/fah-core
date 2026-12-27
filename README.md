# FAH — Free Autonomy Harness

**Этот репозиторий — `fah-core`** (единая нумерация `fah-*` по карте CV156, см. ниже).

**Простыми словами:** FAH — это автономный конвейер разработки. Вы пишете
задачу в виде issue в этом репозитории — дальше всё делает сам: AI-агент читает
задачу и пишет код, харнес открывает pull request, прогоняет проверки, сливает
PR и выкатывает изменения на сайт. Руками запускать workflow не нужно.

`fah-core` — диспетчер и единственный write/merge-узел харнеса. **Все задачи и
дневник живут в issues этого репозитория**; target-репозитории (продукты вроде
`fain`) содержат только код, PR и `SPEC.md`.

## Быстрый старт: задача за 3 шага

1. Откройте [new issue в этом репо](https://github.com/free-autonomy-harness/fah-core/issues/new/choose),
   шаблон **Harness task**.
2. Заполните поля: заголовок, `Details` (что именно сделать), `Done when`
   (проверяемый критерий готовности), `Constraints` (ограничения). Лейбл
   `harness:task` шаблон ставит сам; target выберет автоматический triage по
   тексту задачи (ручной override — префикс `[alias]` в заголовке или лейбл
   `target:<alias>`).
3. Готово. Диспетчер, агент, PR, проверки, merge и deploy запустятся сами.
   Статус задачи виден прямо в issue: лейблы + один обновляемый комментарий
   «Harness: что происходит».

**Не запускайте `core / dispatch` и другие workflow вручную** — это служебные
кнопки харнеса; очередь будят события issue и cron.

## Что происходит с issue по шагам

1. **triage** — target определяется автоматически по тексту issue.
2. **dispatch** (`core / dispatch`) — берёт старейшую задачу, ставит
   `harness:active`, читает манифест `targets/<alias>.yml` и запускает
   `work / agent` в `fah-work`.
3. **agent** (`work / agent`) — модель в Docker читает issue и накопленный
   state, пишет код, собирает патч в артефакт `harness-output` (цепочка
   маршрутов NVIDIA с fallback; обязательные read-only explore и review).
4. **publish** (`core / publish`) — применяет патч к чистому clone на base
   SHA, прогоняет guard (пути, секреты, зависимости, лимиты) и verify,
   создаёт PR в target-репо и ставит статус `harness/verify`.
5. **checks** — на PR должны быть зелёные `harness/verify`, `external/verify`
   (внешний проверяющий из `fah-verify`) и нативный CI. Перед любым
   автоматическим merge срабатывает детерминированный fail-closed гейт
   (`scripts/premerge_gate.py`): нехватка доказательств блокирует merge.
6. **merge** — обычные PR сливаются автоматически (squash) после свежего
   независимого AI-review `meta-review` на точном head SHA
   (`dispatch_and_wait_meta_review`) и гейта `premerge_gate.py`. Kernel-PR в
   `fah-core` идут через автономный контур: независимый AI-review
   (`verify / meta-review`) + доверенный merger (`manage / kernel-merge`) —
   ручной merge не нужен (CV152, живой merge CV154). В `fah-manage-settings`
   живут и остальные доверенные контуры: `manual-dev-merge` + `merge-train`
   (frozen manual-dev каналы, exact SHA), `auto-channel` (policy-PR каналов),
   `channel-cleanup` (отключение каналов на merged/closed PR) и `config-sync`
   (разнос identity-карты `fah.config.yml`).
7. **deploy** — post-deploy gate ждёт деплой на merge SHA и внешнюю
   live-проверку (`verify-live`) против URL из манифеста.
8. **done** — issue получает `harness:done` и закрывается с финальным блоком
   «Сделано / Проверено / Осталось».

При ошибке: revert PR, лейбл `harness:failed`, повтор — командой
`/harness retry` в issue. Две ошибки в одной issue → `harness:blocked` только
у неё; третья → глобальная пауза `HARNESS_PAUSED` (снимается `core / resume`).

## Архитектура FAH: кто за что

| Репозиторий | Роль |
|---|---|
| `fah-core` | этот репо: очередь (issues), диспетчер, guard/verify, PR+merge, дневник, сборка хроники |
| `fah-work` | воркер: AI-цепочка моделей в Docker, патч артефактом |
| `fah-shell` | Harness²-lab и отчёты (`harness2_lab.sh`, `candidate_report.py`, `ab_report.py`), memory-publish/memory-facts, Q2-селектор ключей `key_select.py` |
| `fah-verify` | независимый внешний проверяющий `external/verify` + AI-ревьюер `meta-review` |
| `fah-manage-settings` | настройки GitHub (protection/Pages/репо) отдельным Admin App + доверенные merge (SPEC/meta-edit/kernel/manual-dev) и каналы (`merge-train`, `auto-channel`, `channel-cleanup`, `config-sync`) |
| `fah-connection` | шина модулей-интеграций (например, Telegram); модули подключаются через `modules.json` без правок ядра |
| `fah-console` | веб-консоль владельца: проекты, задачи, ссылки |
| `fah-proxy` | owner-only serverless прокси к org-level GitHub Actions variables/secrets для консоли |
| `fah-docs` | публичная документация: гайды агентов, runbook, `CAPABILITIES.md`, `scripts/check_docs.py` |
| `dev-oauth` | Cloudflare Worker обмена GitHub OAuth `code`→token для входа в консоль (бывш. `oauth-worker-tool`; target-манифест `targets/oauth-worker-tool.yml`) |
| `fah-chronicle` | публичная «Хроника»: что сделано, по дням (сайт на Pages) |
| `fain` | пользовательский проект (лента новостей ИИ) — **не переименовывается** |

**Harness²** (два кандидата + assembler) живёт в `fah-work` (секция
`harness2` в `fah.config.yml`, `scripts/harness2.py`, `scripts/assembler_layer.py`;
в `agent`/`task-runner` включено по умолчанию, выключатель
`HARNESS2_ENABLED=0`), в `fah-shell` (lab, отчёты, кандидаты) и в `fah-verify`
(схема `review.harness2` для meta-review, по умолчанию `enabled: false`).

Единая нумерация инфраструктуры `fah-*` (CV156): карта имён и статус
переименования ведутся в [guides/CAPABILITIES.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/CAPABILITIES.md) (репозиторий `fah-docs`).

## Живые ссылки

- Консоль владельца: <https://free-autonomy-harness.github.io/fah-console/>
- Проект fain: <https://free-autonomy-harness.github.io/fain/>
- Хроника: <https://free-autonomy-harness.github.io/fah-chronicle/>
- Дневник (что происходит каждый день): [issue #15](https://github.com/free-autonomy-harness/fah-core/issues/15)
- Очередь задач: [issues этого репо](https://github.com/free-autonomy-harness/fah-core/issues?q=label%3Aharness%3Atask)
- Организация: <https://github.com/free-autonomy-harness>

## Секреты и права: что реально нужно завести руками

Разовая настройка (подробный инвентарь — [runbooks/operator-runbook.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/runbooks/operator-runbook.md)):

- **Три GitHub App** и их секреты: бот `free-autonomy-harness-bot`
  (`APP_ID`/`APP_PRIVATE_KEY`, org secrets), Admin App
  `free-autonomy-harness-settings` (`MANAGE_APP_ID`/`MANAGE_APP_PRIVATE_KEY`,
  только в `fah-manage-settings`) и reviewer App (секрет `REVIEWER_APP_ID` в
  `fah-verify` и `fah-manage-settings` + variable `EXPECTED_REVIEWER_APP_ID` в
  `fah-verify`; `meta-review` fail-closed сверяет id через `GET /app`,
  `REVIEWER_APP_ID` ≠ `MANAGE_APP_ID`). Права App выдаются только в UI GitHub.
- **Ключи моделей — очереди NVIDIA Q1/Q2.** Q1 `issue`: base `NVIDIA_API_KEY`
  и нечётные `NVIDIA_API_KEY_1/3/5…` (агент, LLM-triage; org secret нужен и в
  `fah-core`); Q2 `service`: чётные `NVIDIA_API_KEY_2/4/6…` (meta-review,
  `fah-shell`, test-user), без fallback между очередями. Имена — в секретах
  `NVIDIA_API_KEY_1..16`; ключ выбирает селектор `scripts/key_slots.py
  select-queue --queue <issue|service>` в `fah-work` и `scripts/nvidia_key.py`
  в `fah-core`; отсутствующий ключ — fail-closed. Ёмкость параллельных слотов
  = Σ лимитов живых ключей: `providers.<name>.limit` из `fah.config.yml` ×
  число живых ключей (`limit: 5` на живой ключ у SubQ; override
  `HARNESS_KEY_LIMIT_<PROVIDER>`); у NVIDIA `limit > 1` параллельных слотов
  не даёт — ёмкость равна числу живых ключей (1 слот на ключ). Variable
  `HARNESS_KEY_SLOTS` — fallback-коридор, когда живых ключей нет либо жив
  только базовый `NVIDIA_API_KEY` без нумерованных `NVIDIA_API_KEY_<N>`
  (`nvidia_key_indices`). Провайдер `subq` (Q4–Q6:
  `SUBQ_API_KEY`, `SUBQ_API_KEY_2..16`) объявлен в `fah.config.yml` и
  allowlist `fah-work`, но в dispatch ключи SubQ не передаются (спящий).
- **Опционально по проектам:** `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID`,
  `NVIDIA_API_KEY` в `fain` (без него всё работает fail-soft).
- **OAuth для входа в консоль** — App создан 2026-12-11, живой вход оператора
  подтверждён 2026-12-17; Client Secret живёт только в exchange-воркере
  `dev-oauth`, Client ID вводится в самой консоли (localStorage).

В регулярном цикле (issue → агент → PR → checks → merge → deploy) человек не
нужен вообще.

## Устаревшее (не используйте)

- `harness-sandbox` / `harness-lab` **удалены** 2026-12-09; их манифесты
  `targets/sandbox.yml`/`lab.yml` остались архивными (`enabled: false`) как
  фикстуры тестов.
- Имена `harness-*` заменены на `fah-*` — см. таблицу выше (CV156).
- Gemini в `fain` заменён на один `NVIDIA_API_KEY` (CV148).
- Ручной merge — больше не норма: kernel PR сливает автономный контур
  AI-review + trusted merger; `harness:needs-approval` — только fallback, когда
  этот контур недоступен.

## Карта документации: какой документ для кого

| Документ | Для кого | Что внутри |
|---|---|---|
| `README.md` (этот файл) | для обычных людей | что такое FAH простым языком, быстрый старт, жизненный цикл, ссылки, секреты |
| [guides/agent-guide-core.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/agent-guide-core.md) | для агента / харнеса | точные workflow и скрипты, лейблы и FSM, манифесты target'ов, dry-run vs live, A/B, kernel auto-merge, guard/verify, модульность `fah-connection`, тесты |
| [runbooks/operator-runbook.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/runbooks/operator-runbook.md) | для оператора | статусы и «краны», секреты и права, живой A/B, разбор упавшего прогона, инвентарь того, что остаётся руками |
| [guides/CAPABILITIES.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/CAPABILITIES.md) | живой реестр фактов | append-only реестр возможностей CVxx со статусами и датами живых проверок |
| [architecture/architecture.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/architecture/architecture.md), [operations/operations.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/operations/operations.md), [guides/security.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/security.md), [guides/spec-flow.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/spec-flow.md), [guides/bootstrap.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/bootstrap.md) | для погружения | техническая детализация: цепочка, эксплуатация, безопасность, SPEC.md, установка с нуля |

Документация живёт в репозитории `fah-docs`; ссылки выше — абсолютные на
`main` этого листа.

Внутренние планы живут локально в `docs/plan/` и не публикуются.

## Что лежит в этом репо (коротко)

`scripts/` — dispatch/daily/publish-скрипты и утилиты; `guard/` — проверка
патча до PR; `verify/` — проверки target'ов и профили `static-site`/`node-app`;
`publish/` — clone/apply/guard/verify/PR/merge/post-deploy/revert; `deploy/` —
доставка Pages workflow в target; `targets/` — манифесты target-репозиториев;
`tests/`, `.github/workflows/`. Подробная карта — в
[guides/agent-guide-core.md](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/agent-guide-core.md).

## Локальная проверка

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
python scripts/check_config.py   # манифесты, guard rules, workflow всех репо
```

Документация и её `scripts/check_docs.py` живут в `fah-docs`; локальный
`scripts/check_docs.py` и оригиналы docs/ из core удалены (сплит #282 закрыт).
В полном workspace (`verify`, `work`, `manage-settings` рядом с core)
`python scripts/check_config.py` проверяет workflow и соседних репо. Числа
тестов не зашиты в документацию — они растут с каждым регрессионным
исправлением.
