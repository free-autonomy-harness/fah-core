# FAH — Free Autonomy Harness

**Этот репозиторий — `fah-core`** (на GitHub пока `harness-core`; переименование
в `fah-*` идёт по карте CV156, см. ниже).

**Простыми словами:** FAH — это автономный конвейер разработки. Вы пишете
задачу в виде issue в этом репозитории — дальше всё делает сам: AI-агент читает
задачу и пишет код, харнес открывает pull request, прогоняет проверки, сливает
PR и выкатывает изменения на сайт. Руками запускать workflow не нужно.

`fah-core` — диспетчер и единственный write/merge-узел харнеса. **Все задачи и
дневник живут в issues этого репозитория**; target-репозитории (продукты вроде
`fain`) содержат только код, PR и `SPEC.md`.

## Быстрый старт: задача за 3 шага

1. Откройте [new issue в этом репо](https://github.com/free-autonomy-harness/harness-core/issues/new/choose),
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
   `harness:active`, читает манифест `core/targets/<alias>.yml` и запускает
   `work / agent` в `fah-work`.
3. **agent** (`work / agent`) — модель в Docker читает issue и накопленный
   state, пишет код, собирает патч в артефакт `harness-output` (цепочка
   маршрутов NVIDIA с fallback; обязательные read-only explore и review).
4. **publish** (`core / publish`) — применяет патч к чистому clone на base
   SHA, прогоняет guard (пути, секреты, зависимости, лимиты) и verify,
   создаёт PR в target-репо и ставит статус `harness/verify`.
5. **checks** — на PR должны быть зелёные `harness/verify`, `external/verify`
   (внешний проверяющий из `fah-verify`) и нативный CI.
6. **merge** — обычные PR сливаются автоматически (squash). Kernel-PR в
   `fah-core` идут через автономный контур: независимый AI-review
   (`verify / meta-review`) + доверенный merger (`manage / kernel-merge`) —
   ручной merge не нужен (CV152, живой merge CV154).
7. **deploy** — post-deploy gate ждёт деплой на merge SHA и внешнюю
   live-проверку (`verify-live`) против URL из манифеста.
8. **done** — issue получает `harness:done` и закрывается с финальным блоком
   «Сделано / Проверено / Осталось».

При ошибке: revert PR, лейбл `harness:failed`, повтор — командой
`/harness retry` в issue. Две ошибки в одной issue → `harness:blocked` только
у неё; третья → глобальная пауза `HARNESS_PAUSED` (снимается `core / resume`).

## Архитектура FAH: кто за что

| Репозиторий | На GitHub сейчас | Роль |
|---|---|---|
| `fah-core` | `harness-core` | этот репо: очередь (issues), диспетчер, guard/verify, PR+merge, дневник, сборка хроники |
| `fah-work` | `harness-work` | воркер: AI-цепочка моделей в Docker, патч артефактом |
| `fah-verify` | `fah-verify` | независимый внешний проверяющий `external/verify` + AI-ревьюер `meta-review` |
| `fah-manage-settings` | `fah-manage-settings` | настройки GitHub (protection/Pages/репо) отдельным Admin App + доверенные merge (SPEC/meta-edit/kernel) |
| `fah-connection` | `fah-connection` | шина модулей-интеграций (например, Telegram); модули подключаются через `modules.json` без правок ядра |
| `fah-console` | `harness-console` | веб-консоль владельца: проекты, задачи, ссылки |
| `fah-chronicle` | `fah-chronicle` | публичная «Хроника»: что сделано, по дням (сайт на Pages) |
| `fain` | `fain` | пользовательский проект (лента новостей ИИ) — **не переименовывается** |

Единая нумерация инфраструктуры `fah-*` (CV156, PARTIAL): уже переименованы
`fah-verify`, `fah-manage-settings`, `fah-connection`, `fah-chronicle`;
`fah-core`/`fah-work`/`fah-console` — следующие по карте, вне активных прогонов.

## Живые ссылки

- Консоль владельца: <https://free-autonomy-harness.github.io/harness-console/>
- Проект fain: <https://free-autonomy-harness.github.io/fain/>
- Хроника: <https://free-autonomy-harness.github.io/fah-chronicle/>
- Дневник (что происходит каждый день): [issue #15](https://github.com/free-autonomy-harness/harness-core/issues/15)
- Очередь задач: [issues этого репо](https://github.com/free-autonomy-harness/harness-core/issues?q=label%3Aharness%3Atask)
- Организация: <https://github.com/free-autonomy-harness>

## Секреты и права: что реально нужно завести руками

Разовая настройка (подробный инвентарь — [operator-runbook в fah-docs](https://github.com/free-autonomy-harness/fah-docs/blob/main/runbooks/operator-runbook.md)):

- **Два GitHub App** и их секреты: бот `free-autonomy-harness-bot`
  (`APP_ID`/`APP_PRIVATE_KEY`, org secrets) и Admin App
  `free-autonomy-harness-settings` (`MANAGE_APP_ID`/`MANAGE_APP_PRIVATE_KEY`,
  только в `fah-manage-settings`). Права App выдаются только в UI GitHub.
- **Один ключ моделей** `NVIDIA_API_KEY` (org secret; для LLM-triage он нужен и
  в `fah-core`). Опционально — несколько ключей `NVIDIA_API_KEY_1..N` + variable
  `HARNESS_KEY_SLOTS=N` для параллельных слотов.
- **Опционально по проектам:** `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID`,
  `NVIDIA_API_KEY` в `fain` (без него всё работает fail-soft).
- OAuth App для входа в консоль — **ещё не создан** (ручной шаг владельца).

В регулярном цикле (issue → агент → PR → checks → merge → deploy) человек не
нужен вообще.

## Устаревшее (не используйте)

- `harness-sandbox` / `harness-lab` **удалены** 2026-12-09; их манифесты
  `targets/sandbox.yml`/`lab.yml` остались архивными (`enabled: false`) как
  фикстуры тестов.
- Имена `harness-*` заменяются на `fah-*` — см. таблицу выше (CV156).
- Gemini в `fain` заменён на один `NVIDIA_API_KEY` (CV148).
- Ручной merge — больше не норма: kernel PR сливает автономный контур
  AI-review + trusted merger; `harness:needs-approval` — только fallback, когда
  этот контур недоступен.

## Документация

Публичная документация FAH живёт в репозитории
[`fah-docs`](https://github.com/free-autonomy-harness/fah-docs):

- [agent-guide-core](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/agent-guide-core.md)
  — для агента / харнеса: точные workflow и скрипты, лейблы и FSM, манифесты
  target'ов, dry-run vs live, A/B, kernel auto-merge, guard/verify,
  модульность `fah-connection`, тесты.
- [operator-runbook](https://github.com/free-autonomy-harness/fah-docs/blob/main/runbooks/operator-runbook.md)
  — для оператора: статусы и «краны», секреты и права, живой A/B, разбор
  упавшего прогона, инвентарь того, что остаётся руками.
- [CAPABILITIES](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/CAPABILITIES.md)
  — живой реестр фактов: append-only реестр возможностей CVxx со статусами
  и датами живых проверок.
- [architecture](https://github.com/free-autonomy-harness/fah-docs/blob/main/architecture/architecture.md),
  [operations](https://github.com/free-autonomy-harness/fah-docs/blob/main/operations/operations.md),
  [security](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/security.md),
  [spec-flow](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/spec-flow.md),
  [bootstrap](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/bootstrap.md)
  — для погружения: техническая детализация: цепочка, эксплуатация,
  безопасность, SPEC.md, установка с нуля.

Планы workspace (`docs/plan/*.md`) — внутренние документы сессии, в публичный
репозиторий не публикуются.

## Что лежит в этом репо (коротко)

`scripts/` — dispatch/daily/publish-скрипты и утилиты; `guard/` — проверка
патча до PR; `verify/` — проверки target'ов и профили `static-site`/`node-app`;
`publish/` — clone/apply/guard/verify/PR/merge/post-deploy/revert; `deploy/` —
dostavка Pages workflow в target; `targets/` — манифесты target-репозиториев;
`memory/`, `tests/`, `.github/workflows/`. Подробная карта — в
[agent-guide-core в fah-docs](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/agent-guide-core.md).

## Локальная проверка

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
python scripts/check_config.py   # манифесты, guard rules, workflow всех репо
```

CI дополнительно запускает `check_docs.py` из закреплённого checkout `fah-docs`
(shadow, `continue-on-error`): скрипт fah-docs ждёт `guides/CAPABILITIES.md` и
строгую сортировку CVxx, а локальная копия `scripts/check_docs.py` удалена вместе
с `docs/` (документация переехала в fah-docs) — shadow пока только показывает
расхождения.

Все четыре репо сразу: `./check_all.sh` из корня workspace. Числа тестов не
зашиты в документацию — они растут с каждым регрессионным исправлением.
