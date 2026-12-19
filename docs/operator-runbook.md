# Оператор: что нажимать и что это значит

Руководство для владельца, который не читает код: где смотреть статус, какие
«краны» есть и что делает каждый, что нужно завести руками, чем закончился
живой A/B и что делать утром. Техническая версия тех же фактов —
[`operations.md`](https://github.com/free-autonomy-harness/fah-docs/blob/main/operations/operations.md).

> **Имена репозиториев после rename (проверено 2026-12-15 через GitHub API:
> прежние имена `harness-*` отдают 301 на новые):** `harness-core` → `fah-core`,
> `harness-work` → `fah-work`, `harness-console` → `fah-console`,
> `harness-verify` → `fah-verify`, `manage-settings` → `fah-manage-settings`,
> `harness-chronicle` → `fah-chronicle`. Живые ссылки и инструкции ниже даны в
> новых именах; в исторических записях (даты, run id, номера PR/issue прошлых
> задач) прежние имена оставлены как были — на github.com такие ссылки
> редиректят. На Pages старые адреса **не** редиректят: живой адрес консоли —
> `https://free-autonomy-harness.github.io/fah-console/` (прежний
> `/harness-console/` после rename репо возвращает 404).

Названия вида `core / dispatch` — это workflow в GitHub Actions. Ручной запуск:
**Actions → нужный workflow → Run workflow**.

## 1. Что где смотреть

### Дневник `fah-core#15`

Первое место, где смотреть «что вообще происходит». Его заполняет `core / daily`
(cron 06:00 UTC; задержка GitHub на 1–2 часа здесь — норма, не инцидент):

- **Дневной дайджест** — очередь, активные задачи, провалы;
- **«Стоимость»** — оценка стоимости LLM-прогонов за окно из usage-артефактов
  work-репо (нет артефактов/доступа — честное «н/д», не ноль);
- **«Канареечный вопрос недели»** — новые задачи за 7 дней против закрытий за
  те же 7 дней: растёт ли backlog быстрее, чем закрывается;
- **«Итоги дня»** — закрытые issue: что сделано / что упало (у упавших —
  первая строка из «## Harness: ошибка»);
- **«Живые проекты»** — live URL и последний прогон каждого target;
- **вердикты тестирующего юзера** (`done / continue / new_tasks`, маркер
  `<!-- test-user:verdict -->`) и **отчёт прав App** от `manage / app-permissions`.

### Проектный отчёт «Итог:»

`core/scripts/project_report.py` собирает по каждому target-репо последний
вердикт тест-юзера, слитые PR (PR → задача → merge sha), свежие коммиты main и
открытые/закрытые задачи. Суть — одной строкой **«Итог:»**: сколько PR слито,
подтвердил ли тест-юзер, сколько задач в работе. С `--comment-issue N` отчёт
публикуется комментарием в дневник.

### Issue задач (`fah-core`)

Одна issue = одна задача; статус виден по меткам, в логи Actions лезть не нужно.
Описания лейблов — `core/scripts/bootstrap_labels.py`, таблица статусов и
переходов — в [`operations.md`](https://github.com/free-autonomy-harness/fah-docs/blob/main/operations/operations.md), раздел «Конечный автомат labels и ручной retry»:

| Лейбл | Что значит |
|---|---|
| `harness:task` | в очереди, ждёт свободный dispatch |
| `harness:active` | взята в работу; второй агент не запустится |
| `harness:continue` | многошаговая задача, идёт следующая итерация (ветка `harness/issue-N-continue`) |
| `harness:failed` | пайплайн остановлен, **ничего не смерджено**; вернуть: `/harness retry` или добавить `harness:task` — явный retry снимает `failed` |
| `harness:blocked` | либо 2 ошибки подряд в задаче, либо стоп-гард stagnation (`STAGNATION_LIMIT=2`, `bb4bde8`, см. §6); лейблом task не обходится — нужен разбор и снятие лейбла / `core / resume` |
| `harness:give-up` | агент явно «сдался» по нетранзиентной причине (причина обязательна в issue, см. §6 «Safe exit»); слот освобождён, PR не мержится, retry без снятия лейбла запрещён |
| `harness:backlog` | идея/находка, не в работе; автоматически продвигается в task по 1/день/проект |
| `harness:done` | закрыта после merge; финальный «## Harness: готово»: Сделано / Проверено / Осталось |
| `harness:dry-run` | PR создан без merge (per-issue: §2, `HARNESS_DRY_RUN`; оператор/ab_batch маркирует); решение за оператором |
| `harness:needs-approval` | kernel PR ждёт ручного approve |
| `harness:needs-labels` | не failure: guard ждёт `allow-deps` / `allow-tests` |
| `harness:publish` | повтор publish для уже созданного PR; для continue-задачи используйте ручной `core / publish` с run_id |
| `target:<alias>` | какой проект (например `fain`, `core`); без лейбла/префикса target выбирает авто-triage по тексту задачи (CV144) — лейбл или `[alias]` в title это ручной override |
| `harness:project` | umbrella-родитель проекта (учредительное issue target'а); вне очереди — dispatch его не берёт как задачу. **Применено** 2026-12-12 (ниже) |

Прогресс внутри issue — один комментарий «Harness: что происходит»
(`<!-- harness-progress v1 -->`): этапы от «Issue в очереди» до «Итог», у каждого
состояние `pending / running / done / failed / skipped` и ссылки на runs и PR.
Heartbeat в этом комментарии (`heartbeat_at`) — сигнал жизни для
idle-watchdog (см. §2, `HARNESS_ACTIVE_IDLE_MINUTES`).

### Один родитель на target (sub-issues) — применено 2026-12-12

Статус: **миграция + авто-линковка применены** (2026-12-12; дизайн —
`docs/plan/SUBISSUES_DESIGN.md`; авто-линковка в dispatch — `dadcce2`, CV175):

- umbrella-родитель = учредительное issue target'а, поле `founding_issue` в
  `core/targets/<alias>.yml` (fain=#25, console=#48); родитель получает лейбл
  `harness:project` и **не dispatch'ится** как задача — он вне очереди;
- 9 существующих issue уже прилинкованы к umbrella: console
  #66/#68/#75/#77/#81/#91 → #48, fain #79/#85/#86 → #25. Линковка двойная:
  маркер `Родитель: <core_repo>#N` в body issue + native sub_issues API;
  родители получили лейбл `harness:project`;
- миграция проведена скриптом `scripts/migrate_project_parents.py` —
  **dry-run по умолчанию** (только печатает план «issue #N → родитель #M»),
  реальная линковка — по флагу `--apply`, опционально `--include-closed`;
- новые issue с `target:<alias>` линкуются к родителю автоматически —
  `attach_to_project_parent()` в `core / dispatch` после резолва target
  (`dadcce2`, CV175, 2026-12-12): native sub_issue (по id, не по номеру) +
  маркер `Родитель: <core_repo>#N` в body + лейбл `harness:project` на
  родителе. Идемпотентно: маркер в body → no-op без запросов; fail-soft —
  линковка не роняет dispatch. A/B-пары (`<!-- ab-pair:`) и сам родитель
  исключены. Guard в обоих queue-циклах: `harness:project` в лейблах →
  `continue`, umbrella никогда не dispatch'ится;
- `ensure_parent_alive` (`dadcce2`, CV80): закрытый родитель с открытыми
  детьми переоткрывается, `harness:done` с него снимается;
- хелперы `add_sub_issue` / `reopen_issue` — в `scripts/common.py`, лейбл
  `harness:project` — в `bootstrap_labels.py`;
- `scripts/migrate_project_parents.py` исправлен (`dadcce2`): порядок
  add_sub_issue → маркер (частичный сбой не теряет связь навсегда), relink
  при маркере без связи, `_full_issue` дочитывает GraphQL-issue, fail-soft
  по каждому issue и alias'у. Тесты: 20 (миграция) + 13 (dispatch),
  полный suite **1157 OK** (2026-12-12).

### PR и check runs (`fain` / `fah-core`)

PR живёт в target-репо, а не в `fah-core`. На вкладке PR смотрите diff и
checks:

- `harness/verify` — внутренняя проверка publish (guard/verify на патче);
- `external/verify` — внешняя проверка из `fah-verify` (`external / verify`).
  Для Node/Vite-профиля это `npm ci`, typecheck, unit tests, production build и
  trusted Playwright против `vite preview`; после deploy — `verify-live` по
  `live_url`. Проверки конкретного target задаются его `core/targets/<alias>.yml`.

Зелёный run сам по себе не всегда означает merge: при dry-run merge намеренно
пропущен, а при `harness:needs-labels` Actions job может быть зелёным. Итог
сверяйте с progress-комментарием и лейблами issue
([`operations.md`](https://github.com/free-autonomy-harness/fah-docs/blob/main/operations/operations.md)).

### Новый пользовательский проект: «создай репо» одной issue (#88, `6039d97`)

Новый пользовательский репо заводится одной issue в `fah-core` (или
`[slug]` / `target:<alias>` в title). Дальше цепочка автоматическая:
triage `create_repo` (гейты: `HARNESS_AUTOCREATE_REPOS=1` + дневной кап
`HARNESS_AUTOCREATE_DAILY`) → доверенный `manage / repo-new` создаёт репо
(public по умолчанию — см. ниже [«Target-репо: public по умолчанию»](#target-репо-public-по-умолчанию)) →
**авто-регистрация target**: workflow `core / target-register` открывает PR с
манифестом `core/targets/<alias>.yml` (минимальный: `mode: app`,
`auto_labels: [allow-tests]`, `require_external_verify: true`) и ставит repo
variable-мост `HARNESS_TARGET_<ALIAS>` (JSON того же манифеста; дефисы → `_`,
верхний регистр). Оператору **не нужно** руками заводить
`core/targets/<alias>.yml`: `load_target` читает файл первым, переменную —
только если файла ещё нет (файл приоритетнее моста). PR с манифестом
**registration-only** и не закрывает issue создания репо: независимый
`verify / meta-review` проверяет именно скоуп манифеста, затем `manage /
kernel-merge` сливает после native `test` и строгого guard
(ветка `harness/target-register/<alias>` + ровно один
`targets/<alias>.yml`). Обычные kernel PR по-прежнему требуют оба статуса
`harness/verify` + `external/verify` — target-register-исключение их не
ослабляет. После merge мост удаляется автоматически: workflow
`core / target-register` на закрытии PR с `merged` снимает
`HARNESS_TARGET_<ALIAS>`, а reconcile-шаг при push в main чистит мосты всех
уже мигрированных target'ов (переменные alias'ов без `targets/*.yml` не
трогаются; ошибка API только логируется). Если target-репо ещё создаётся (404),
issue откладывается (`deferred`), а не падает — следующий dispatch подхватит.
Повторный repo-new идемпотентен: `_reconcile_first_issue` оставляет старший
bootstrap, младшие дубли закрывает; `core / issues-cleanup` также закрывает
точные дубли (title+body, НЕ A/B-пары) и завершает issue «Создать репо…»
после появления живого bootstrap. Живой факт 2026-12-12: #179 закрыт как
дубль #178; #166/#169/#170 завершены; target-register PR #171/#173/#174
смержены trusted-контуром.

Имя репо — **произвольное** (`a44d376`, CV174, 2026-12-12; решение владельца:
префикс `harness-` не навязывать): `build_repo_name("oauth-worker")` →
`oauth-worker`, `fah-xyz`/`harness-xyz` — как есть; `extract_create_repo_name`
достаёт и голый slug после фразы «создай репо …». Гейты прежние
(`HARNESS_AUTOCREATE_REPOS=1` + дневной кап `HARNESS_AUTOCREATE_DAILY`),
валидация `AUTO_SLUG_RE` сохранена. Живой факт: #166 (`oauth-worker`) —
triage create_repo отработал штатно. Public по умолчанию и запрет ручного
visibility-патча — см. [«Target-репо: public по умолчанию»](#target-репо-public-по-умолчанию).

### Target-репо: public по умолчанию

`manage / repo-new` создаёт репо только public — `"private": False` захардкожен
в обоих планах (`vite` target и `leaf`, `core/scripts/repo_new.py`): внешний
`external/verify` из `fah-verify` читает PR/head target-репо своим токеном
и без public-доступа merge-гейт не поставится, а Pages (`*.github.io` и project
pages) приватные репо не публикует. Единственный штатный путь — цепочка выше:
issue → triage `create_repo` (CV174) → доверенный `manage / repo-new`
(`mode=create`) → `core / target-register`. Если target вдруг оказался private —
**не** чиним это ручным visibility-патчем (`PATCH /repos {"private": false}`):
удаляем репо доверенным `manage / repo-new mode=delete` и пересоздаём штатной
цепочкой (живой факт #166: мусорный `oauth-worker` удалён именно так).
Инварианты: никаких ручных правок в target-репо, `core/targets/*.yml`,
target-лейблов и variables — только issue + штатный цикл; ручной `repo-new`
только когда автоматический путь объективно невозможен и это объяснено
владельцу.

## 2. Краны управления

Где менять: GitHub → репо `fah-core` → **Settings → Secrets and variables →
Actions → Variables** (если ниже не сказано иное).

| Переменная | Что делает | Как выключить / вернуть обычный режим |
|---|---|---|
| `HARNESS_PAUSED=true` | dispatch не берёт задачи: `core/scripts/dispatch.py` выходит с `HARNESS_PAUSED=true, skip`, задачи остаются в очереди. Харнес сам ставит паузу на 3-й ошибке в той же issue | `core / resume` или вручную `false`; предупреждение о resume — ниже |
| `HARNESS_DRY_RUN=true` | dry-run только A/B-issues (маркер `<!-- ab-pair:` в body); обычная задача при переменной=true идёт LIVE (merge) — батч не ломает обычный PR (#66: dry-run per-issue `1adfd71` снял конфликт — publish resume, runs success 11:36, PR#7 на merge). `core / publish`: A/B-issue → PR без merge (`harness:dry-run`), обычная → с merge. Для одного осознанного merge — `core / publish` с `force_merge=true` | вручную `false`; `core / resume` тоже ставит `false` глобально |
| `HARNESS_META_EDIT_PAUSE=true` | **Задаётся не в core**, а в `fah-manage-settings`; merger дополнительно читает её в `fah-work`. Значение `true` в любом месте запрещает `manage / harness-edit-merge` слить PR мета-редактора | снять `true` во всех заданных местах. Не задана = не на паузе; ошибка чтения или значение кроме `true`/`false` = merge запрещён (fail-closed) |
| `WATCHDOG_MINUTES` (число) | резервный watchdog (hard limit): если `harness:active` завис и notify потерян, после N минут снимаются active/task/continue и ставится `harness:failed` (`core/scripts/dispatch.py`). С `7283d41` — только резерв: основной сброс зависшего active делает idle-watchdog по heartbeat, см. `HARNESS_ACTIVE_IDLE_MINUTES` ниже | default **450**; обычно менять не нужно. Удаление переменной возвращает default в `core/.github/workflows/dispatch.yml` |
| `HARNESS_ACTIVE_IDLE_MINUTES` (число) | idle-watchdog (`7283d41`): у `harness:active` нет свежего heartbeat в progress-комментарии (`heartbeat_at`) дольше N минут → снимаются active/task/continue, ставится `harness:failed`, слот освобождается. Вернуть issue после сброса — `/harness retry` (или лейбл `harness:task`) | default **90** (запас на длинные модельные вызовы, выбросы до 90 мин по CV108); некорректное или неположительное значение → default. Оговорка: health heartbeat может освежать метку и маскировать зомби-агента — настоящий `last_activity` из run_chain в работе |
| `HARNESS_PROBE_BUDGET` (число) | максимум probe-прогонов (`playbook`/`retrieved`) на пакет A/B; сейчас заведено **50** (2026-12-06). `fah-shell/scripts/probe_budget.py`: превышение = exit 1, новые пробы не запускать | это гейт отчёта, **сам dispatch он не останавливает**. Нет переменной и `--budget`, нет доступа или значение не число = exit 2 (fail-closed) |

**`core / resume` — не точечная кнопка одной issue.** Он ставит
`HARNESS_PAUSED=false`, `HARNESS_DRY_RUN=false`, `HARNESS_FAILURES=0`, сбрасывает
per-issue failures и возвращает в очередь все открытые `failed` / `blocked` /
`dry-run` (`core/scripts/resume.py`). Для повтора одного failed обычно достаточно
`/harness retry` в этой issue. После A/B-батча проверьте вручную: Settings → Variables — `HARNESS_DRY_RUN=false` (core), `HERMES_DISABLED_ROUTES=none` (work; восстановление в `finally`, но проверять). Для явного «всё dry-run» — `HARNESS_DRY_RUN_ALL=true`. Для принудительного merge — `FORCE_MERGE`.

Для справки: `HARNESS_FAILURES` — агрегат ошибок с последнего `core / resume`,
нужен только для health; решение о блокировке принимает per-issue счётчик в
state-комментарии.

## 3. Секреты и права, которые заводит оператор

### Harness²: ревьюер и merger мета-правок

До живого прогона мета-редактора нужны три настройки. Всё fail-closed: без них
merge не пройдёт, а не пройдёт «тихо». **Обновление 2026-12-08:** секреты
`REVIEW_API_KEY` и `REVIEWER_APP_ID` заводить не нужно — workflow имеют
fallback на org secrets: `REVIEW_API_KEY` ← `NVIDIA_API_KEY` (org secret,
selected: fah-work + fah-verify), `REVIEWER_APP_ID` ← `APP_ID`
(основной бот, org secret). Отдельные секреты при необходимости
перекрывают fallback.

1. **`NVIDIA_API_KEY` как org secret (selected: fah-work + fah-verify +
   fah-core)** —
   ключ модели независимого ревьюера (`verify / meta-review`; модель по
   умолчанию `moonshotai/kimi-k3.1-pro`, override — переменная `REVIEW_MODEL`).
   Тот же org secret нужен и **fah-core** — для LLM-triage target/лейблов в
   `core / dispatch` (env добавлен в workflow, коммит `4a1765a`): если secret
   выбран как «selected repositories», `fah-core` обязан быть в списке.
   Без ключа triage fail-soft → clarify-вопрос оператору, очередь не падает.
   Нет ключа → check run `meta-review` = failure с «reviewer unavailable»,
   merger не сливает (`verify/README.md`). **2026-12-08: kimi отвечает пусто
   (живой факт — verdict «unavailable: NVIDIA API returned an empty answer»);
   у ревьюера нет fallback-цепочки, поэтому `REVIEW_MODEL` выставлен
   `minimaxai/minimax-m3.1-flash`** (fah-verify + fah-manage-settings).
    **2026-12-11: `REVIEW_MODEL=z-ai/glm-5.3-flash`** (fah-verify +
    fah-manage-settings) — minimax на kernel PR core#59 дважды дал unavailable
    (finish_reason=length при max_tokens 8192, затем read timeout при 16384);
    max_tokens в `meta_review` поднят до 16384 (verify@`1148016`).
2. **`REVIEWER_APP_ID`** — необязательный секрет в `fah-manage-settings`: числовой
   ID GitHub App ревьюера; по умолчанию берётся из org `APP_ID` (основной
   бот). Merger аутентифицирует вердикт по App id и отклоняет чужие check
   runs; ID должен отличаться от `MANAGE_APP_ID`
   (`fah-manage-settings/.github/workflows/harness-edit-merge.yml`).
3. **`HARNESS_OPERATOR`** — переменная репозитория `fah-manage-settings` или org,
   выставлена 2026-12-08 = `beassaf01`. **Права основного бота
   `free-autonomy-harness-bot`** (выданы 2026-12-08, установлен на все репо):
   metadata read; **actions, actions variables, checks, code, commit
   statuses, issues, pull requests, workflows — read & write**. Без
   `Checks: write` шаг создания токена ревьюера падает с «The level of
   access for permissions requested are not granted to this installation»
   (живой факт 2026-12-08, run `48052221458` — checks был read, поднят до
   write). Выдача прав — только UI GitHub.
   **Значение `HARNESS_OPERATOR` — учётная запись GitHub, доступная этому
   репозиторию**: ваш логин GitHub. Actor-гейт
   `manage / harness-edit-merge` разрешает ручной запуск только этому логину;
   не задана или не совпала — красный шаг без merge.

- **Параллельные слоты ключей** — функционал уже есть (CV136): variable `HARNESS_KEY_SLOTS=N` в core/work + секреты `NVIDIA_API_KEY_1..N`, слот = `issue % N` (0 → N); по умолчанию 1 — без дополнительных нумерованных ключей параллелизма нет.

Плюс **права Admin App**: `Pull requests: write` + `Checks: write`. Они записаны
в `fah-manage-settings/bootstrap/app-manifest.yml`, выдаются только в UI GitHub
руками. `Checks: read` недостаточно: живой run `47694129282` показал, что токен
с таким правом не выдавался.

Проверка прав: `manage / app-permissions` (cron 05:17 UTC + ручной запуск) снимает
факт через JWT установки и практические пробы, сравнивает с `app-manifest.yml` и
пишет отчёт в дневник `fah-core#15`. Если в отчёте «не хватает прав» — выдать
право в UI один раз. Эта проверка смотрит права Admin App; наличие
`REVIEW_API_KEY`, `REVIEWER_APP_ID` и `HARNESS_OPERATOR` отдельно проверяют
fail-closed шаги ревьюера и merger'а.

### Fain

Для `fain` **обязательных секретов нет**: RSS → JSON работает без них,
`GITHUB_TOKEN` выдаёт GitHub автоматически. Опционально в репо `fain`:
**`TELEGRAM_BOT_TOKEN`** + **`TELEGRAM_CHAT_ID`** — публикация ленты в канал (CV146),
и **`NVIDIA_API_KEY`** — ИИ-анализ новостей в Telegram-посте (CV148:
`news-update.yml` читает `secrets.NVIDIA_API_KEY`; без ключа fail-soft — пост уходит
без секции 🤖, живой анализ ждёт заводки секрета).

### Influencer

Leaf-проект `influencer` (репо `free-autonomy-harness/influencer`) — Telegram
FAH-инфлюенсер: 3 поста/день плюс ответы на replies в канале. Это отдельный
пользовательский проект, **не** `fah-connection` и **не** fain. Репо создано
через `manage / repo-new` 2026-12-11 (issue харнеса #84);
target-манифест в core добавляет Inkling — **in-flight, merge не утверждать**.

Ручные шаги владельца:
- завести в репо `influencer` секреты **`TELEGRAM_BOT_TOKEN`** и
  **`TELEGRAM_CHAT_ID`** (названия как в fain);
- добавить бота админом канала Telegram.

Правило: не трогать fain и существующий fain TG-канал; секреты только через
env/secrets репозитория; модуль `influencer` отключается независимо от
остального.

Статус: **не сделано / в работе** — в `influencer` ещё нет кода, секреты
владельца не заведены.

## 4. Живой A/B P1.3

Как устроен (факт 2026-12-06/07, `HARNESS_RECOVERY_AND_MEMORY_PLAN.md`, P1.3):

- 3 пары held-out issue **18–23** в `harness-core` (18/19 `truncate`, 20/21
  `formatDuration`, 22/23 `useDebouncedValue`); тела внутри пары идентичны,
  маркер `<!-- ab-pair:pairN -->`;
- каждая пара прогонялась в режимах `baseline` и `retrieved` с одного base SHA
  `fa49ca0` через `work / agent` (input `memory_mode=...`);
- dry-run: `HARNESS_DRY_RUN=true` + `HARNESS_PAUSED=true`; пары — A/B-issues с маркером `<!-- ab-pair:pairN -->`, merge запрещён; все 6
  прогонов success, созданы PR `sandbox#17–#22` без merge.

Числа `fah-shell/scripts/ab_report.py` (отчёт `.harness-state/ab_live/ab_report.md`,
артефакты там же, вне git):

- avg wall-time: **baseline 964.6 с vs retrieved 910.4 с** (по 3 прогонам);
- attempts: **1.33 / 1.33**; cost 0.0 (бесплатный ключ); retrieved получал 2
  урока в промпт; baseline-промпты внутри пар побайтово идентичны.

**Вердикт владельца от 2026-12-07 (P1.4): память и уроки оставляем и улучшаем;
retrieved по умолчанию НЕ включаем до ≥10 пар.** Retrieved здесь быстрее примерно
на 6%, но выборка маленькая, attempts одинаковые, а качество merge/verify в
dry-run не измерялось. Уроки, shadow-отчёты и retrieval продолжают работать;
следующий шаг — расширенный A/B. Вердикт записан в
`HARNESS_RECOVERY_AND_MEMORY_PLAN.md`, раздел P1.4.

Как включить для **одного ручного прогона**: `work / agent` →
`memory_mode=retrieved`; шаг Build prompt сам экспортирует
`HARNESS_MEMORY_ENABLED=true`. Обычный режим и откат для ручного прогона —
`memory_mode=shadow` (default): `HARNESS_MEMORY_ENABLED=false`, prompt не
меняется (`work/.github/workflows/agent.yml`).

Для **обычной очереди** сейчас ничего не включать. Включение retrieved по
умолчанию — отдельный шаг на пути запуска `work / agent`, rollback — вернуть
`HARNESS_MEMORY_ENABLED=false`; так записан P1.4. Это env на пути запуска, **не
repo variable `fah-core`**: добавление одноимённой переменной в Settings core
этот режим не переключает.

Dry-run PR сами по себе не доказывают качество merge: смотрите diff и check runs.
Порядок dry-run за issue: лейбл `harness:dry-run` → всегда dry-run;
`HARNESS_DRY_RUN_ALL=true` → все dry-run; `HARNESS_DRY_RUN=true` → только
A/B-issues (`<!-- ab-pair:` в body), обычные задачи live (merge).
Осознанный merge конкретного PR — `core / publish` с `force_merge=true`.
`core / resume` PR не мержет: он глобально снимает dry-run и возвращает задачи в
очередь (см. предупреждение в разделе 2).

## 5. A/B памяти (P1.4)

Расширенный A/B памяти: сравнение режимов `baseline` (без уроков) и `retrieved`
с уроками в промпте на одних и тех же задачах реальных проектов (`fain`). Один
батч — последовательные пары baseline → publish dry-run → retrieved → publish
dry-run, каждая пара — одна задача, два issue с маркером `<!-- ab-pair:pairN -->`
и общим `base_sha` (текущий main целевого репо на старте пары).

### `core / ab-batch` — запуск батча

Ручной безопасный запуск workflow `core / ab-batch` (только `workflow_dispatch`,
обязательный `confirm=run-ab` — защита от случайного старта до checkout/токенов).
Входы:

| Input | Что делает |
|---|---|
| `pairs_file` | YAML/JSON манифест со списком пар (см. `scripts/ab_batch.yml`); по умолчанию `scripts/ab_batch.yml` |
| `pairs` override | строка `pair11=46:47,pair12=70:71` — перебивает `pairs` из манифеста; несовместим с `create_issues=true` (fail-fast в валидации) |
| `model_route` | маршрут модели для pin, напр. `glm-5.3-flash-nvidia` |
| `target` | alias целевого проекта (по умолчанию `fain`) |
| `max_pairs` | максимум пар за один запуск (`--max-pairs`) |
| `dry_run` | `HARNESS_DRY_RUN=true` на время батча (merge невозможен); `--no-dry-run` выключает; по умолчанию включён |
| `create_issues=true` | для `new_pairs`: ищет `<!-- ab-pair:pairN -->`, переиспользует/переоткрывает issue, не ставит `harness:task`, не дублирует; несовместимо с `pairs` override |
| `max_new_pairs` (`--max-new-pairs N`) | потолок числа пар, **создаваемых** через `create_issues=true` за один запуск (`580e2fe`, 2026-12-12); без него создаются все `new_pairs` манифеста. Инцидент 12-12: create-issues создал сразу все pair17–53, лишние закрыты (62 + 12 issue) |
| `slot_wait_seconds` | сколько ждать свободный слот при `harness:active` (0 = сразу `slot_busy`). Ожидание идёт **отдельным шагом workflow до выдачи App-токена** (`ab_batch.py --wait-only` на `GITHUB_TOKEN`, `issues: read`; exit 0 = свободен, 3 = занят) — TTL App-токена (1 ч) на ожидание не тратится; `> 2700` (45 мин) → warning в логе и `report.warnings` |
| `confirm=run-ab` | обязательный флаг подтверждения запуска |

### 1 ключ = 1 слот

A/B запускает агентов напрямую, минуя dispatch-слоты. Перед батчем проверяется
очередь: если есть активные `harness:active` (обычная задача), слот занят —
батч не стартует со статусом `slot_busy` и **переменные не изменяются**. Это
подтверждено живым негативным прогоном run `48828345405`: слот занят, батч
остановился до `save_and_set_variables`, `HARNESS_DRY_RUN` и
`HERMES_DISABLED_ROUTES` остались без изменений.

С `slot_wait_seconds>0` батч не падает сразу, а ждёт освобождения основной
очереди до истечения тайм-аута; по истечении — `slot_busy` и остановка.

С `5f5ad91` (TTL-фикс, 2026-12-12) порядок шагов в `core / ab-batch` такой:

1. **Wait for free slot** — отдельный шаг **до** App-токена и без него, на
   `GITHUB_TOKEN` (`permissions: issues: read`): `ab_batch.py --wait-only`
   (exit 0 = слот свободен, 3 = занят после ожидания). App-токен на время
   ожидания не выпускается.
2. **App token** — выпускается после ожидания и покрывает только активную
   фазу (preflight → set variables → dispatch/poll → restore); его TTL 1 ч
   не съедается ожиданием слота (до фикса — инцидент 12-11, run `48832128829`:
   preflight/poll/restore падали с 401, час ожидания съедал токен).
3. **401 во время poll/restore** — теперь явная ошибка «GitHub token expired
   (TTL 1h) — перемотка слот-ожидания в отдельный шаг»; restore переменных
   при 401 повторяет попытку свежим клиентом из env, при неудаче пишет
   warning в `ab_batch_report.json` вместо тихого падения.

С `1872a24` (2026-12-12) A/B-агент тоже занимает слот: retrieved-агент
ставит `harness:active` на issue на время agent-фазы и снимает после
завершения run — обычная очередь dispatch видит занятый слот и не запускает
параллельную задачу (1 ключ = 1 слот; инцидент #47/#68 — параллельный
запуск консольных/fain-задач с A/B-агентом). Регресс тестов после фикса
закрыт `eadc884` (фикстура `FakeGitHub` терпит неизвестный issue; живой
регресс `ImportError: AB_PAIR_MARK` при разъезде коммитов — тоже закрыт,
dispatch run `48978835398` success).

### После батча: проверьте восстановление переменных

Батч сохраняет `HARNESS_DRY_RUN` (в core) и `HERMES_DISABLED_ROUTES` (в work)
перед стартом и восстанавливает в `finally` — включая `delete_variable`, если
переменной не было. После любого завершения батча (успех или падение) проверьте
руками: Settings → Secrets and variables → Actions → Variables — в
`fah-core` `HARNESS_DRY_RUN=false`, в `fah-work` `HERMES_DISABLED_ROUTES`
вернулась к прежнему значению (`none` или переменная удалена). Если в отчёте
warning про restore или батч упал с 401 — восстановите значения вручную
(инцидент 12-11, run `48832128829`: restore упал с 401, переменные
восстанавливали руками; с `5f5ad91` сценарий прикрыт — ожидание вне
App-токена + retry свежим клиентом).

### baseline/retrieved — одна задача, одна модель, последовательно

- каждая пара — одна задача, два issue (baseline + retrieved) с идентичными
  телами и одним `base_sha` (общий для обоих режимов);
- pin одной модели на пару — `HERMES_DISABLED_ROUTES` в `fah-work`
  выставляется в «все маршруты, кроме `model_route`»;
- `HARNESS_DRY_RUN=true` в `fah-core` на время батча: publish создаёт PR
  без merge только для A/B-issues (`<!-- ab-pair:`); обычные задачи live
  (merge).
- обе переменные (`HARNESS_DRY_RUN` в issue-репо, `HERMES_DISABLED_ROUTES` в
  work-репо) сохраняются перед стартом и восстанавливаются в `finally` —
  включая `delete_variable`, если переменной не было до батча;
- прогоны строго последовательны: baseline agent → publish dry-run →
  retrieved agent → publish dry-run; failed run останавливает батч, пара не
  засчитывается.

### `create_issues=true` для `new_pairs`

Для каждой пары из `new_pairs` манифеста скрипт ищет open+closed issue с
маркером `<!-- ab-pair:pairN -->`:
- найденное — переиспользуется (closed переоткрывается, метки приводятся к
  `harness:backlog`/`harness:dry-run`/`target:<alias>`, чужой `target:` снимается);
- недостающее — создаётся через GitHub API с теми же метками;
- `harness:task` не ставится — обычная очередь A/B-issue не подхватит;
- повторный запуск дублей не создаёт; номера пишутся в `ab_batch_report.json`.

Несовместимо с `pairs` override — fail-fast в шаге валидации.

### Итоговый отчёт: `python3 scripts/ab_compare.py <files-or-dirs> --format md`

Читает `ab_batch_report.json` (файл или директория рекурсивно) и печатает
Markdown-отчёт. Качество считается только по_done парам — обе руки (baseline и
retrieved) со статусом `success`; `provider_error` и `slot_busy` видны в
счётчиках, но из качества исключаются; неполные пары не засчитываются.
Вердикт выдаётся только при ≥50 сравнимых парах (`--min-pairs`), иначе
`insufficient_data`. Победитель: больше successful PR, затем меньше медианный
`wall_s`, затем меньше `cost_usd`, иначе `tie`.

### Текущее состояние (2026-12-12)

- шаблоны pair17–53 подготовлены в `new_pairs` манифеста `scripts/ab_batch.yml`;
- 2026-12-12: инцидент create-issues — созданы сразу все pair17–53, закрыто
  62 + 12 лишних issue; гейт `--max-new-pairs N` (`580e2fe`) ограничивает
  создаваемые пары, ставьте его всегда вместе с `create_issues=true`;
- 2026-12-11: pair11 (pair11=46:47) упал дважды — run `48828345405`
  (`slot_busy`) и `48832128829` (App-токен протух в ожидании слота, 401);
  фикс `5f5ad91` (ожидание слота отдельным шагом без App-токена, 401 → явная
  ошибка; CI green 2026-12-12 08:16), pair11 перезапущен после фикса;
- 2026-12-12: A/B-пул восстановлен (run `48977027004`, MiniMax) — 40 пар
  (80 issues) переоткрыты штатно через `prepare_existing_issue`, 0 дублей.
  Гигиена пула после: закрыто обратно 74 + 2 issue, open 29 (6 активных
  pair11–13 + 23 прочие). **Правило: пул НЕ должен быть открытым весь —
  открыта только активная пара**; `create_issues=true` переоткрывает пару
  по маркеру `<!-- ab-pair:pairN -->` сам (см. ниже);
- 2026-12-12: фикс слота `1872a24` (A/B-агент маркирует `harness:active` на
  agent-фазу) + фикс регресса тестов `eadc884` — подробно в «1 ключ = 1
  слот» выше;
- собрано 9/18 пар (pair6 не собран); 50 пар не считать выполненными до
  `done` → PR → отчёта.

### Ошибки 429 / provider_error

Не засчитываются как выполненные пары, батч останавливается — повторить позже,
когда спадёт нагрузка провайдера. Не включать `HARNESS_MEMORY_ENABLED` по
вкусу: retrieved по умолчанию выключен до расширенного A/B (≥50 пар и вердикт
владельца).

## 6. Разбор упавшего прогона

Упал = лейблы `harness:failed` / `harness:blocked` на issue. Порядок разбора:

1. Открыть issue в `fah-core` (фильтр по лейблу).
2. Открыть progress-комментарий «Harness: что происходит»
   (`harness-progress v1`): какая стадия `failed` и какие есть ссылки на runs/PR.
3. Перейти в run `fah-work` (`work / agent`) → артефакт `harness-output`
   (хранится 7 дней): `route-*.log`, `route-*.jsonl`, `meta.json`, `patch.diff`.
4. Прочитать причину в комментарии issue **«## Harness: ошибка»** — оттуда же её
   берёт дневной дайджест (`core/scripts/daily.py`).

Типовые случаи:

| Симптом | Что это | Что делать |
|---|---|---|
| NIM **429 / queue-limit / таймаут** | провайдер моделей, не нарушение задачи; wrapper идёт по цепочке маршрутов дальше | если прогон в итоге упал — подождать, проверить `work / check-models`, вернуть задачу лейблом `harness:task` (или `/harness retry`) |
| Guard отклонил патч | нарушение правил: например `node_modules` / `dist`, клиентский секрет, запрещённый путь | не ослаблять guard; переписать задачу/промпт и повторить прогон |
| Только `requires label …` / `harness:needs-labels` | guard ждёт явного разрешения на tests/deps; это не failure | если изменение действительно нужно, добавить указанные `allow-tests` / `allow-deps` и повторить `core / publish` с тем же `run_id` |
| Verify красный | тест/проверка target упала; смотреть `external / verify` в `fah-verify` и логи артефакта | чинить новой задачей с причиной из лога; если статус не выставлен, PR остаётся pending |
| Merge не проходит: base ушёл вперёд (`405`/конфликт) | publish перед merge обновляет ветку PR из base (`update-branch`); при конфликте генерируемых JSON (`data/*.json`, например `news.json`/`tg_state.json`) пересобирает их из актуального main + дельты PR и пушит только ветку PR. Если разрешить нельзя — PR **остаётся открытым**, issue получает `harness:failed`, в PR пишется диагностика | разобрать конфликт в PR вручную (или дождаться повторного прогона), затем `core / publish` с тем же `run_id`; PR автоматически не закрывается |
| `harness:active` завис, нет heartbeat | idle-watchdog (`7283d41`): heartbeat в progress-комментарии старше `HARNESS_ACTIVE_IDLE_MINUTES` (default 90, repo variable) → active снят, `harness:failed`, слот освобождён. Hard limit `WATCHDOG_MINUTES` (default 450) — резерв на потерянный notify | дождаться `harness:failed`, разобрать run, вернуть задачу — `/harness retry` |
| Stagnation: `harness:blocked` после 2 пустых итераций | стоп-гард `bb4bde8`: `STAGNATION_LIMIT=2` — 2 итерации подряд без изменений кода при зелёном verify и `finished=false` → `harness:blocked` + комментарий с оставшимися внешними пунктами; issue **не закрывается**, следующая итерация **не диспатчится**. Счётчик итераций считается core-side из последнего опубликованного state-комментария — модель не может его обнулить | внешние пункты (OAuth/прод/деплой после merge) решает оператор/test-user; разблокировать: снять `harness:blocked` вручную и вернуть в очередь (`/harness retry` / лейбл `harness:task`) либо `core / resume` — помнить, что resume глобален (§2) |

`harness:blocked` снимается через `core / resume`: сбрасываются счётчики и
возвращаются в очередь все открытые failed/blocked/dry-run, поэтому перед запуском
проверьте глобальное действие из раздела 2. Лейбл `harness:task` / `/harness retry`
`harness:blocked` **не** снимает — только ручное снятие лейбла или `core / resume`.

### Safe exit: агент явно «сдаётся» (`harness:give-up`)

Если задача **нетранзиентно** невыполнима (внешнее препятствие: требование вне
досягаемости target-репо, противоречие в постановке, недоступный внешний
ресурс, прямой запрет владельца), агент может явно «сдаться» вместо
бесконечных итераций: лейбл **`harness:give-up`** на issue **плюс причина в
issue** (комментарий «почему это нетранзиентно» обязателен — без причины лейбл
не считается валидным).

Инварианты safe exit:

- снимаются `harness:active` / `harness:task` / `harness:continue` — **слот
  освобождается сразу**, очередь не ждёт watchdog;
- **PR не мержится**: publish не доводит задачу до merge, открытый PR остаётся
  без merge (как в dry-run), issue не закрывается;
- **retry без снятия лейбла запрещён**: `/harness retry` и лейбл
  `harness:task` `harness:give-up` **не снимают** (как и `harness:blocked`) —
  сначала оператор читает причину в issue и вручную снимает `harness:give-up`;
  `core / resume` его пропускает (skip) — лишь после снятия задачу вернёт resume/task.
- **транзиентные сбои — не give-up**: 429/таймаут провайдера, падение раннера,
  потеря сети остаются обычным `harness:failed` и возвращаются штатным
  `/harness retry`.

Механизм реализован в #298 (`slice200-giveup`) и до его merge неактивен:
описанное выше — будущее поведение, не текущее.

**Anti-loop в промпте агента** (`cd7fa68`, work, 2026-12-12 — сторона work дедлока
#65, фикс подтверждён: PR#6 смержен, issue #65 done 2026-12-12; сторона core —
стоп-гард stagnation выше): внешние требования из Done-when
(OAuth, прод, деплой после merge, права оператора) — **не блокер** `finished=true`,
агент выносит их в `next` как внешние пункты для оператора/test-user; пустой diff +
зелёный verify — не повод для нового прогона (запрет повторных верификаций без
изменений кода); «число продолжений не ограничено» заменено на реальный лимит
`HARNESS_MAX_CONTINUES_PER_ISSUE` (repo variable `fah-work`, default **30**) —
при приближении к лимиту агент обязан эскалировать с внятным `next`.

**Если очередь молчит, не ждите cron.** В `core/.github/workflows/dispatch.yml`
расписание `*/15`, но GitHub реально запускает его с задержкой в часы (org-wide
cron starvation, #78 — закрыт 2026-12-12: fain news + self-kick live). Очередь будят события issue `labeled` и `closed` (закрытие
активной задачи освобождает слот сразу — живой фикс `core@bcacf66`,
регрессионный тест `core@dc006bd`) **и self-kick от health** (`7453d32`):
успешный `core / health` будит `core / dispatch` явным API-kick'ом, а не
`workflow_run`-триггером (health уже слушает завершение dispatch — взаимная
пара `workflow_run` зациклила бы события). Предохранители в
`scripts/dispatch_self_kick.py`: анти-цикл (health, запущенный `workflow_run`
от `core / dispatch`, → exit 0 без кика), guard дублей (dispatch уже
`queued`/`in_progress` — кик не шлёт), кап `DISPATCH_KICK_MINUTES` (repo
variable, default **15** мин); любая ошибка API — fail-soft, health не падает.
Live-подтверждено 2026-12-12: health run `48955065124` → dispatch run
`48955093151` (кап и анти-цикл работают).

Если очередь снова молчит: проверьте последний успешный прогон `core / health`
и в его логах шаг «Dispatch kick (bounded)»; в логах `core / dispatch` —
строку `dispatch trigger reason: health-self-kick`; проверьте переменную
`DISPATCH_KICK_MINUTES`; fallback — ручной запуск `core / dispatch`.

## 7. С чего начать день

1. **Дайджест** — открыть `fah-core#15`: очередь, активные, провалы; cron
   06:00 UTC может опоздать на 1–2 часа.
2. **Проектный отчёт** — «Живые проекты» и строка «Итог:»: слитые PR, вердикт
   тест-юзера, задачи в работе.
3. **Провалы** — issue с `harness:failed` / `harness:blocked`: прочитать «##
   Harness: ошибка», разобрать по разделу 6, затем `/harness retry` или осознанный
   `core / resume`. Issue с `harness:give-up` (safe exit, §6) — читать причину в
   issue: retry без снятия лейбла не сработает.
4. **Что требует оператора** — dry-run PR (diff и checks → `core / publish` с
   `force_merge=true`); `HARNESS_DRY_RUN=true` не ломает обычные PR (только
   A/B-issues с `<!-- ab-pair:`); `harness:needs-approval` (merge kernel PR вручную,
   закрыть issue), `harness:needs-labels` (allow-лейблы → повтор publish с тем же
   run_id).
5. **Пауза и секреты** — проверить `HARNESS_PAUSED`, отчёт `manage /
   app-permissions` и чек-лист Harness² из раздела 3; для fain обязательных
   секретов нет.

## 8. Вход в консоль (OAuth, P6)

Консоль живёт на `https://free-autonomy-harness.github.io/fah-console/`
(Pages `build_type=workflow` включён 2026-12-10, CV145; сайт отдаёт 200 —
проверено 2026-12-15: `/fah-console/` → 200, прежний `/harness-console/`
после rename репо → 404). Код входа (модули `auth`/`session` в `fah-console`)
смержен 2026-12-11 (CV147, PR `harness-console#3` — прежнее имя репо в номере
PR оставлено как исторический факт), живой дашборд — CV155 (PR #4); ручной
вход владельцем ни разу не проверялся (оговорка CV147/CV155). Строка этого
шага в инвентаре «Что остаётся руками» ниже.

### 8.1 Как оператор входит сегодня (degraded/PAT)

- Страница входа — **только GitHub OAuth**, без паролей и без поля PAT в UI.
  Кнопка «Войти через GitHub» неактивна, пока в браузере не заданы
  `clientId` + `exchangeUrl` (localStorage `oauth:app-config`,
  `src/auth/appConfig.ts`).
- Живой диагноз владельца 2026-12-11 (комментарий `harness-core#81`):
  `oauth:app-config` пуст → кнопка disabled, callback возвращает
  `config_missing`; без exchange endpoint authorization-code flow не
  завершается.
- Поэтому сейчас консоль в **degraded-режиме**: живой OAuth-вход
  невозможен, оператор смотрит те же данные напрямую — GitHub UI/API со
  своим PAT (спринт-план §5: «только PAT-режим»). Сам сайт при этом
  работает: deploy + live browser verify зелёные (run `48757379796`).

### 8.2 Ручные шаги владельца — GitHub OAuth App (API-невозможно, срок до 12-13)

App создаётся только в UI GitHub; client secret GitHub отдаёт только в UI и
по контракту не может лежать во фронтенде/Pages (проверка
`no-client-secrets` в `core/targets/console.yml`):

1. GitHub → Settings → Developer settings → OAuth Apps → **New OAuth App**
   (имя не критично: `fah-console` / `FAH Console` — факт из #81).
2. Homepage URL = `https://free-autonomy-harness.github.io/fah-console/`
   (Pages URL консоли — `deployment.url` в манифесте `targets/console.yml`;
   на main этот манифест пока старый — `harness-console` /
   `/harness-console/` — и обновляется до `/fah-console/` отдельным
   PR#258; эта docs-ветка манифест не меняет).
3. Authorization callback URL = тот же URL — корректно после merge ветки
   консоли `fix/auth-scopes-and-flow` (auth+rename; для манифеста —
   после merge core#258), а не на текущем main консоли: redirect по коду
   на этой ветке = origin + `BASE_PATH` `/fah-console/`
   (`defaultRedirectUri()` в `src/auth/webFlow.ts`,
   `BASE_PATH = '/fah-console/'` в `src/config.ts`), то есть
   `https://free-autonomy-harness.github.io/fah-console/`.
4. Публичный **Client ID** скопировать и ввести только в консоль: поле на
   странице входа (сохраняется в localStorage браузера
   `oauth:app-config`; код читает только его, env-/repo-variable-инжекции
   нет).
5. **Client Secret — только в exchange-воркере** (серверный обмен
   code→token); в Pages/репо/конфиг фронтенда — запрещено.
6. Scopes по коду auth-ветки консоли (`src/auth/oauth.ts`): обычный вход —
   `read:user public_repo` (`OAUTH_SCOPE`); «Войти с правами оператора»
   (блок ключей) — `read:user public_repo repo` (`OPERATOR_OAUTH_SCOPE`).
   Private-репо сверх этого не запрашиваются.

Статус: App `fah-console` создан, Client ID есть (факт в `harness-core#81`,
2026-12-11; в инвентаре ниже строка от 2026-12-11 говорит «ещё не создан» —
расхождение зафиксировано, не исправлено здесь), но в консоль clientId ещё
не введён. Срок по спринту — **до 12-13** (`docs/plan/JANUARY_SPRINT.md` §5,
шаг 1); если к checkpoint 12-14 решения нет — #74 уходит в буфер, консоль
остаётся в degraded-режиме.

### 8.3 `exchangeUrl` и serverless OAuth — воркер `oauth-worker-tool` (#166)

- Текущая реализация требует `exchangeUrl` (адрес exchange-прокси): без
  него callback падает с `config_missing`, вход не завершается.
- **Решение принято 2026-12-12 (`harness-core#166`)**: отдельный репо
  **`oauth-worker-tool`** — Cloudflare Worker для server-side обмена
  code→token (имя по issue #166; в ранних записях встречается `oauth-worker`).
  **Client Secret лежит только в воркере** (секрет воркера),
  во фронтенде/Pages/репо — по-прежнему запрещено (`no-client-secrets` в
  `core/targets/console.yml`).
- Обменный endpoint воркера — **`POST /exchange`** (алиасы `POST /token`,
  `POST /token/`; health `GET /health`/`/healthz` — `worker.js` в
  `oauth-worker-tool`): тело form-encoded `code` + `redirect_uri`, ответ
  `{access_token, token_type, scope}`. Консоль POST'ит на `exchangeUrl` как
  есть (`exchangeCodeForToken` в `src/auth/webFlow.ts`), поэтому в настройках
  вводится полный URL с путём, например
  `https://<worker-subdomain>.workers.dev/exchange`.
- **2026-12-15 (актуально):** репо `oauth-worker-tool` уже создано (issue #166
  закрыт), `worker.js` + `wrangler.toml` лежат в main; **deploy воркера —
  руками владельца** (`wrangler deploy`, секреты — `wrangler secret put`).
  После deploy публичный URL воркера с путём `/exchange` вводится как
  `exchangeUrl` только в консоль (поле на странице входа; сохраняется в
  localStorage `oauth:app-config` — код читает только его).
- Задача `harness-core#81` (open, `harness:task`, в очереди на 2026-12-12):
  реализация воркера и привязка `exchangeUrl`. Задача `harness-core#74`
  (open): OAuth-вход + личные хроника/права текущего пользователя.
  Статус: **в работе** — до живого входа консоль остаётся в degraded-режиме
  (§8.1), не считать сделанным.
- Статусы задач консоли на 2026-12-12 (вечер): #65 — **done** (PR
  `harness-console#6` merged, закрыта `harness:done`), #80 — **закрыт**;
  #66 — dry-run per-issue (`1adfd71`) снял конфликт: publish resume,
  runs success 11:36, PR#7 на merge.

### 8.4 Критерий готовности OAuth-входа

Живой вход владельцем: live URL → «Войти через GitHub» → redirect на
github.com → callback → консоль открылась с сессией владельца; ошибки API
401/403 показываются, а не маскируются (критерий спринта §4 для #74).
До этого момента OAuth-вход считается **не сделанным**.

## 9. Переименование `core`/`work` → `fah-core`/`fah-work` (CV156)

**Актуально 2026-12-15:** переименование репозиториев на GitHub уже выполнено
(проверено через API: `fah-core`/`fah-work`/`fah-console` отдают 200, прежние
`harness-*` → 301; Pages-адреса при этом не редиректят — живые
`/fah-console/`, `/fah-chronicle/`, прежние `/harness-*/` → 404). Раздел ниже —
историческая процедура, сохранена как журнал.

Статус: **готово к применению в ближайшем окне — не сделано** (2026-12-12:
`fah-core`/`fah-work` ещё 404; уже переименованы `fah-connection`,
`fah-chronicle`, `fah-verify`, `fah-manage-settings` и пользовательский
`fain`, который не переименовывается в `fah-fain`). Применять **только вне
активных agent/publish прогонов**.

Процедура — скрипт подготовлен: `/tmp/opencode/rename-core-work.sh` (5 шагов,
`set -euo pipefail`, остановка при падении тестов **до** коммитов):

1. **pre-check**: в core нет открытой метки `harness:active` (скрипт проверяет
   сам через API; при наличии — abort, окно не то);
2. **API rename** обоих репо: `PATCH /repos/{owner}/harness-core` с
   `{"name":"fah-core"}` и то же для `harness-work` → `fah-work`;
3. **sed-замены** `harness-core→fah-core`, `harness-work→fah-work` по 4 репо
   (core, work, verify, manage-settings), кроме исключений:
   `verify/tests/test_immunity.py` (immunity-лист иголок — не слепая замена),
   `docs/plan/` (внутренние планы, локально), `AGENTS.md`;
4. **тесты** всех 4 репо (`python -m unittest discover -s tests`) — коммиты
   только при зелёных;
5. **точечные коммиты + push** по каждому репо.

Руками после скрипта: `git remote set-url` в локальных клонах и правка README
«на GitHub пока `harness-*`» (`core/README.md`, `work/README.md`) — после
фактического rename. В тот же шаг по карте CV156 — token scopes
(`repositories:` в App-манифестах/workflow) и Pages `url`/`base_path`
(для `fah-verify`/`fah-manage-settings` уже обновлены).

## 10. Пилот freellmapi — failover между LLM-провайдерами (opt-in, `llm: freellmapi`)

Статус: **готово к pilot** (код смержен 2026-12-12, CV173: core `e9b2291`,
work `6631c28`; тесты work 462/462 OK). Живой прогон ещё не проводился —
осталось поднять роутер на публичном HTTPS, запускать по шагам ниже.

**Зачем.** Боль харнеса — NVIDIA NIM отвечает 429/503, агенты зависают на
модельном вызове (дальше их снимает idle-watchdog, §6). [freellmapi](https://github.com/tashfeenahmed/freellmapi)
— локальный OpenAI-compatible роутер (`http://localhost:3001/v1`) с failover
при 429/5xx между free-провайдерами (NVIDIA, Z.ai/GLM, Mistral, Groq, Cerebras,
DeepSeek), единый unified key, ключи провайдеров зашифрованы в SQLite на хосте.
Внедряем **opt-in**, не глобально: маркер в теле issue / флаг в A/B.

**Важно о границах (чтобы не было недоразумений).** freellmapi — **не
самостоятельный LLM-провайдер**: каталог моделей и маршрутизация (включая
failover при 429/5xx) встроены в локальный роутер, но сами free-tier квоты
предоставляют **внешние провайдеры** — доступны «whichever providers you've
added keys for» (по README; Quick start требует добавить provider keys).
Unified freellmapi key открывает доступ к локальному роутеру и **не заменяет
upstream keys**. Второй parallel slot при этом не создаётся (слоты считаются
по NVIDIA-ключам через `HARNESS_KEY_SLOTS` + `NVIDIA_API_KEY_1..N`, к
freellmapi это не относится). При **одном-единственном NVIDIA-ключе** failover
не сработает (направлять некуда) и практической выгоды почти нет — запросы
просто уйдут в NVIDIA. Для pilot нужен **минимум один независимый не-NVIDIA
провайдер** (Groq / Cerebras / Z.ai / Mistral / OpenRouter), лучше **2–3**:
тогда ценность роутера — объединение квот нескольких бесплатных провайдеров и
failover между ними. До их заведения прямой NVIDIA-путь проще (меньше moving
parts, тот же effective лимит).

### Как это устроено (по коду, `e9b2291` core / `6631c28` work)

- **Маркер.** Строка `llm: freellmapi` в теле issue (целая строка; регистр,
  пробелы и обратные кавычки — ок). `core / dispatch` (`scripts/dispatch.py`,
  `issue_llm`) при диспетче передаёт `llm=freellmapi` во вход `work / agent`.
  Без маркера — прежний NVIDIA-путь, ничего не меняется.
- **`work / agent`** (`agent.yml`): при `llm=freellmapi` env на шаге агента —
  `HERMES_BASE_URL` = repo variable `HARNESS_FREELLMAPI_BASE_URL` (default
  `http://localhost:3001/v1`), `FREELLMAPI_KEY` = secret, `HERMES_CHAIN_FILE` =
  repo variable `HARNESS_FREELLMAPI_CHAIN_FILE` (default
  `scripts/model_chain.freellmapi.json`). Без маркера/input все три пустые —
  поведение побайтово прежнее.
- **`run_chain.py`**: без `HERMES_BASE_URL` — прежние nvidia-маршруты. С ней
  провайдеры `freellmapi`/`openai` в цепочке валидны (model — свободный id
  роутера, `key_env` — любой ключ из окружения); Hermes вызывается с
  `--provider custom --base-url <url>`; для `host.docker.internal` добавляется
  `--add-host=host.docker.internal:host-gateway`; в env контейнера и
  egress-скрипта прокидываются `HERMES_BASE_URL`, `OPENAI_BASE_URL`,
  `OPENAI_API_KEY` (значение = ключ маршрута).
- **Preflight** (`preflight_once.py`): без `HERMES_BASE_URL` — как раньше,
  NVIDIA API; с ней — `POST <base>/chat/completions`, ключ: `FREELLMAPI_KEY`,
  иначе `NVIDIA_API_KEY`.
- **Egress-allowlist** (`egress-allowlist.sh`): дополнительно разрешён только
  `host:port` из `HERMES_BASE_URL`.
- **Subagent-монитор** (`run_agent.sh`): при `HERMES_BASE_URL` не стартует
  (он ходит в NVIDIA напрямую и с локальным роутером несовместим).
- **Цепочка по умолчанию** `scripts/model_chain.freellmapi.json`: одна запись
  `freellmapi-auto`, `provider: freellmapi`, `model: "auto"` (роутер сам
  выбирает модель), `key_env: FREELLMAPI_KEY`. Model id брать из
  `GET <base>/v1/models`; конкретные id при необходимости прописываются в этот
  файл или в свою цепочку через `HARNESS_FREELLMAPI_CHAIN_FILE`.

### Что завести в `fah-work`

| Где | Имя | Значение |
|---|---|---|
| repo variable | `HARNESS_FREELLMAPI_BASE_URL` | публичный HTTPS URL роутера с `/v1` (напр. `https://<host>/v1`); default `http://localhost:3001/v1` — с GitHub Actions runner не сработает |
| repo secret | `FREELLMAPI_KEY` | unified key роутера; любая непустая строка подойдёт, если роутер без auth |
| repo variable (опционально) | `HARNESS_FREELLMAPI_CHAIN_FILE` | путь к своей цепочке; default `scripts/model_chain.freellmapi.json` |

### Шаги владельца (pilot)

**Важно: агенты работают на GitHub Actions runners, поэтому `localhost`/`127.0.0.1`
на машине владельца им НЕ доступен.** Роутер должен быть на публичном HTTPS
endpoint'е. Варианты:
- **VPS / Fly.io / Render** — поднять Docker там, получить публичный HTTPS URL;
- **Cloudflare Tunnel** на своей машине — `cloudflared tunnel` → публичный
  `https://<...>.trycloudflare.com` (или свой hostname) → проброс на
  `localhost:3001`. Подходит, если нет VPS.

1. Установка: `curl -fsSL https://freellmapi.co/install.sh | bash`
   (нужен Node 20+; роутер слушает 127.0.0.1:3001 на хосте).
2. Публичный доступ: VPS (указать `HOST_BIND=0.0.0.0` + reverse proxy HTTPS)
   или Cloudflare Tunnel на `localhost:3001`. GitHub-hosted runners требуют
   именно **публичный HTTPS** — приватный/localhost адрес не подойдёт.
3. Dashboard `http://localhost:3001` (или публичный URL) → добавить upstream
   ключи провайдеров (README: доступны «whichever providers you've added keys
   for»). **Порог входа: минимум один независимый не-NVIDIA ключ** (Groq /
   Cerebras / Z.ai / Mistral / OpenRouter), лучше 2–3 — тогда работает
   объединение квот и failover. Только с `NVIDIA_API_KEY` failover некуда
   делать — практической выгоды почти нет и parallel slot не добавляется; в
   таком конфиге честнее остаться на прямом NVIDIA-пути (шаг 0: ничего не
   поднимать). Unified key (шаг 4) — это доступ к роутеру, он upstream keys не
   заменяет.
4. Unified key взять на странице Keys дашборда — им ходят агенты.
5. **Регистрация в freellmapi не нужна** (локальный аккаунт); регистрации нужны
   только у самих провайдеров ключей (Groq, Cerebras, …).
6. `GET https://<публичный-host>/v1/models` → снять model id; при желании
   прописать конкретные id в `scripts/model_chain.freellmapi.json` вместо
   `auto` (PR в `work`).
7. Завести в `fah-work` variable `HARNESS_FREELLMAPI_BASE_URL` и secret
   `FREELLMAPI_KEY` (таблица выше).
8. Тестовая issue с маркером `llm: freellmapi` в теле → дальше обычный путь
   dispatch → agent → verify → merge. Признак, что пошло через роутер: в
   командной строке Hermes `--provider custom --base-url ...`, в логах
   preflight — `OpenAI-compatible API`.

### Opt-in для A/B

- `llm: freellmapi` в теле issue — то же самое, что для обычной задачи:
  dispatch прокинет `llm=freellmapi`.
- `ab_batch.py` принимает `--llm freellmapi` (локально:
  `python scripts/ab_batch.py --llm freellmapi ...`) и поле `llm` у пары в
  манифесте (применимо к `pairs` и к `new_pairs`; значение у пары важнее
  глобального). Значение прокидывается в `agent.yml`; **новые issue,
  созданные батчем, получают маркер `llm: freellmapi` в теле автоматически**;
  `llm` попадает в отчёт.
- ⚠️ В workflow `core / ab-batch` input `llm` на 2026-12-12 **не добавлен**:
  через Actions `llm` задаётся только полем `llm` в манифесте
  (`scripts/ab_batch.yml`); input нужно добавлять отдельным изменением
  workflow.
- A/B pin (`model_route` + `HERMES_DISABLED_ROUTES`, §5) совместим: failover
  strict — только внутри группы одной модели.

### Откат и риски

- Откат для одной issue: убрать маркер из тела (или `/harness retry` после
  правки) — задача пойдёт прежним путём. Для A/B — убрать `llm` из манифеста
  / запустить без `--llm` (или `--llm ""`).
- Глобальный откат: удалить `HARNESS_FREELLMAPI_BASE_URL` и `FREELLMAPI_KEY`
  (или очистить их) — поведение побайтово прежнее.
- Риски: ещё один moving part (Docker роутера на хосте владельца); free-tier
  лимиты и качество доп. провайдеров; unified key лежит на хосте владельца.
  Помним: freellmapi — роутер с встроенным каталогом/маршрутизацией, а не
  самостоятельный LLM; квоты дают внешние провайдеры, и без независимых
  не-NVIDIA ключей failover не работает, квоты не объединяются, второй
  parallel slot не появляется — по сути запросы уходят лишь в NVIDIA.

### Покрытие моделей нашего стека

| Модель | Через freellmapi |
|---|---|
| GLM-5.3-flash | ✅ 4 провайдера |
| MiniMax M3.1 | ✅ |
| Mistral Large 4 | ✅ |
| Nemotron Super VL | ✅ 1 провайдер |
| DeepSeek | ✅ |
| Inkling / Kimi | ❌ — маршруты придётся менять или оставить на прямом NVIDIA |

## Резюме в пяти строках

- Начинайте с `fah-core#15`: дайджест и «Итог:» показывают состояние без чтения кода.
- Лейбл issue отвечает на «что с задачей», progress-комментарий — «на каком шаге и почему».
- `HARNESS_PAUSED` останавливает очередь, `HARNESS_DRY_RUN` запрещает merge, а `core / resume` действует глобально.
- Для Harness² нужны `REVIEW_API_KEY`, `REVIEWER_APP_ID`, `HARNESS_OPERATOR` и права App; для fain секреты необязательны.
- Память оставляем, но retrieved по умолчанию выключен до расширенного A/B минимум на 10 парах.


---

# Что остаётся руками (инвентарь P4.3)

> Факты — на 2026-12-08 (вечер), по коду, планам и журналу
> [`CAPABILITIES.md`](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/CAPABILITIES.md).
>
> Правило раздела: в регулярном цикле
> **daily → dispatch → agent → publish → verify → done** оператор не нужен.
> Всё, что ниже, — либо разовые настройки, либо реакция на сбой, либо
> сознательное «право вето».

В регулярном цикле харнеса оператор не нужен: задачи берутся, код пишется,
проверяется и сливается без человека. Ниже — перечень того, что GitHub не
даёт через API (права App, установка App, PAT, ключи провайдера), что пока не
автоматизировано, и что уже сделано. Пункты размечены: **API-невозможно**
(навсегда руками), **не автоматизировано** (технически можно, но доверенного
шага нет), **сделано** (больше не требуется). Один и тот же пункт бывает
«API-невозможно» только для текущего способа (например, `build_type=workflow`
ставится PAT'ом, но не App-токеном). После каждого живого прогона статусы
пересматриваются.

## Инвентарь

| Действие | Когда | Почему руками (API-невозможно / не автоматизировано) | Инструкция | Статус |
|---|---|---|---|---|
| Права Admin App `free-autonomy-harness-settings` в UI: `Pull requests: write`, `Checks: write` | перед любым живым прогоном, где нужен Admin App (merger мета-правок, `manage / spec-merge`), и после любой ротации ключа | **API-невозможно** — права существующей установки меняются только в UI GitHub; харнес умеет лишь читать факт | Org → Settings → GitHub Apps → `free-autonomy-harness-settings` → Repository permissions: Pull requests = Read and write, Checks = Read and write. Проверка факта: `manage / app-permissions` (cron 05:17 UTC + ручной запуск) пишет отчёт в `fah-core#15` | `pull_requests: write` — **сделано** (владелец, 2026-12-06; run `47627002710`: update-branch перестал давать 403). `checks: write` — **подтверждения выдачи в доках нет**: `fah-manage-settings/README.md` и `bootstrap/app-manifest.yml` до сих пор пишут «не выданы», при этом живой merge мета-правок 2026-12-08 (run `48067435843`) прошёл, то есть App сегодня читает check-runs. Факт снимает `manage / app-permissions` |
| Права основного бота `free-autonomy-harness-bot`: `Checks: write`, `Pull requests: write` | перед первым живым прогоном ревьюера мета-редактора | **API-невозможно** — выдача прав App только в UI GitHub | Org → Settings → GitHub Apps → `free-autonomy-harness-bot` → Repository permissions → Checks = Read and write, Pull requests = Read and write | **сделано** (2026-12-08): checks поднят с read до write (run `48052221458` — без write токен ревьюера не выдавался: «The level of access for permissions requested are not granted to this installation»). Итоговый набор по runbook §3: metadata read; actions, actions variables, checks, code, commit statuses, issues, pull requests, workflows — read & write |
| Установка bot-App `free-autonomy-harness-bot` на новый target-репо | при появлении нового проекта | **API-невозможно** — установить App может только владелец аккаунта (UI или PAT); App-токен Admin App не умеет ставить другие App | Settings → Install App → `free-autonomy-harness-bot` → выбрать репозиторий. Проверка покрытия: `core / app-check` (ручной запуск) печатает фактический `GET /installation/repositories` | **сделано** для текущего набора: App установлен на все репо (runbook §3, 2026-12-08). Для нового target — проверить покрытие (см. кандидат «сверка покрытия App» в автоматизируемых) |
| PAT: `build_type=workflow` для Pages нового target-репо | один раз на каждый target-репо с сайтом на workflow-сборке | **API-невозможно** для имеющихся токенов: installation-токен App → `POST /pages` = 403, `PUT /pages` для сайта, созданного `GITHUB_TOKEN`, = 403 (run `47560168121`); `GITHUB_TOKEN` → `PUT /pages` = 403 (run `47558712228`) | Создать PAT с правом Pages, `PUT /repos/OWNER/REPO/pages` c `{"build_type":"workflow"}`. Дальше сайт держит `manage / settings` (cron */30) | **сделано** для sandbox (manage run `47393500023`), lab (PAT владельца) и **console 2026-12-10** (`POST /pages` = 201, повторный deploy success; до этого `configure-pages` падал `Get Pages site failed: Not Found` → `Create Pages site failed: Resource not accessible by integration`). Для новых target — разовый шаг (CV95 = PARTIAL): если сайта нет, `POST /repos/OWNER/REPO/pages` с `{"build_type":"workflow"}`, если есть — `PUT`. Для **служебных листьев** PAT не нужен: `manage / repo-new` с `template=leaf` сам включает Pages «Deploy from a branch» (CV123, живой прогон `harness-leaf-test`) |
| Секреты `APP_ID` + `APP_PRIVATE_KEY` (core, work, verify) | первичная установка; ротация приватного ключа | **API-невозможно** — приватный ключ генерирует и отдаёт GitHub в UI (файл `.pem`), значение читает только владелец | Settings → Developer settings → GitHub Apps → App → Generate private key; `gh secret set APP_PRIVATE_KEY < key.pem --org OWNER --repos ...`; проверить: `openssl pkey -in key.pem -noout -check`. Имена `APP_ID`/`APP_PRIVATE_KEY` — org-level, видимость All repositories | **сделано** (bootstrap.md: org secrets, видны всем четырём репо) |
| Секреты `MANAGE_APP_ID` + `MANAGE_APP_PRIVATE_KEY` (fah-manage-settings) | первичная установка Admin App; ротация ключа | **API-невозможно** — ключ выдаёт GitHub в UI | `fah-manage-settings/README.md`, шаг 3: создать App по манифесту → скачать `.pem` → `gh secret set MANAGE_APP_ID/MANAGE_APP_PRIVATE_KEY --org OWNER --repos fah-manage-settings`. Имена заняты ботом в core/work — не трогать | **сделано** (App `free-autonomy-harness-settings` работает: installation id `186829886`, покрыто 7 репо) |
| Секрет `NVIDIA_API_KEY` (org, selected: fah-work + fah-verify + **fah-core**) | первичная установка; смена/истечение модельного ключа | **API-невозможно** — ключ выдаёт провайдер моделей, не GitHub | `fah-work` → Settings → Secrets → `NVIDIA_API_KEY` (один ключ на маршруты NVIDIA из `work/scripts/model_chain.json`). Тот же ключ обслуживает ревьюера мета-редактора (fallback `REVIEW_API_KEY`) и **LLM-triage в `core / dispatch`** (коммит `4a1765a`) — при «selected repositories» core обязан быть в списке доступа; без ключа triage fail-soft → clarify, очередь не падает | **work/verify — сделано** (все прогоны агента идут; ревьюер — живой approve/reject 2026-12-08); **core — владелец добавит 2026-12-11** (иначе авто-target не запускается) |
| Секрет `REVIEW_API_KEY` (fah-verify) | раньше — перед первым живым прогоном мета-редактора | **API-невозможно** (отдельный модельный ключ провайдера), **но обойдено**: workflow берёт org `NVIDIA_API_KEY`, если секрета нет | `fah-verify` → Secrets → `REVIEW_API_KEY` (перекрывает fallback; по умолчанию — org `NVIDIA_API_KEY`) | **сделано без отдельного секрета** (2026-12-08: fallback на org secrets; живой approve/reject подтверждены — CV122). Текущее значение ревьюера: `REVIEW_MODEL=z-ai/glm-5.3-flash` (2026-12-11; до этого minimax — на kernel PR core#59 дважды unavailable: finish_reason=length при 8192, затем read timeout при 16384; kimi на этом ключе отвечает пусто; max_tokens в `meta_review` поднят до 16384, verify@`1148016`) |
| Секрет `REVIEWER_APP_ID` (fah-manage-settings) | раньше — там же | **не автоматизировано** (числовой ID App известен только из UI), **но обойдено**: merger берёт org `APP_ID`, если секрет не задан; ID ревьюера всё равно fail-closed сверяется с `MANAGE_APP_ID` | `fah-manage-settings` → Secrets → `REVIEWER_APP_ID` = число (App ID, не client ID). Перекрывает fallback (по умолчанию — org `APP_ID`, основной бот) | **сделано без отдельного секрета** (2026-12-08, CV122: живой approve → merge и живой reject → merge отклонён) |
| Переменная `HARNESS_OPERATOR` (fah-manage-settings, repo или org) | перед первым живым прогоном мета-редактора | **не автоматизировано** — actor-гейт намеренно fail-closed: значение = логин человека, которому разрешён ручной запуск merger'а | `fah-manage-settings` → Settings → Variables → `HARNESS_OPERATOR` = ваш логин GitHub. Не задана или не совпала — красный шаг без merge | **сделано** (2026-12-08, значение `beassaf01`) |
| Переменная `REVIEW_MODEL` (fah-verify + fah-manage-settings) | если ревьюер не отвечает (пустой ответ модели, 429) | **не автоматизировано** — выбор модели ревьюера в переменной репозитория; харнес не переключает её сам | `fah-verify`/`fah-manage-settings` → Settings → Variables → `REVIEW_MODEL` = `nvidia/<model>` | **сделано** (2026-12-08: `minimaxai/minimax-m3.1-flash` — на kimi ревьюер возвращал «NVIDIA API returned an empty answer»; **2026-12-11: `z-ai/glm-5.3-flash`** — minimax на kernel PR core#59 дважды unavailable: finish_reason=length при max_tokens 8192, затем read timeout при 16384; max_tokens в `meta_review` поднят до 16384, verify@`1148016`) |
| Kill switch `HARNESS_META_EDIT_PAUSE` | вето на любые merge мета-правок; снятие паузы | **сознательное ручное действие** (не баг автоматизации): значение `true` в fah-manage-settings или в целевом репо запрещает `manage / harness-edit-merge` сливать PR; строгие значения только `true`/`false`, всё прочее = пауза | `fah-manage-settings` (и/или целевой репо) → Variables → `HARNESS_META_EDIT_PAUSE` = `true`; снятие = `false` или удаление переменной | **сделано** (не задана = не на паузе; чтение с ошибкой = merge запрещён) |
| Kernel PR в core (`harness/issue-*`) | PR в `core`, затрагивающий kernel-пути (`guard/`, `verify/`, `publish/`, `.github/`, `targets/`, `scripts/common.py`, …) или `.github/workflows/**` | **по умолчанию ручного действия не нужно**: `core/publish` dispatch'ит `meta-review` (независимый AI-ревьюер, fah-verify) и `manage / kernel-merge` (`fah-manage-settings`) — PR мержится автоматически, если вердикт ревьюера = success (check run `meta-review` на head SHA, App ревьюера) и все гейты зелёные (`harness/verify` + `external/verify` + нативный `test`, без immune-путей, kill switches выключены). `HARNESS_KERNEL_AUTO_MERGE=false` — отключить; fallback при недоступности контура — `harness:needs-approval` (ручной merge, шаги прежние) | Не требуется (контур отрабатывает сам). Вмешательство: PR остаётся открытым → смотрите check run `meta-review` и комментарий merger'а; при нужде — ручной merge как раньше | **сделано (код)**; живой прогон контура впереди (PR core#59 — первый кандидат, отправлен на meta-review 2026-12-11) |
| `core / resume` | после глобальной паузы (`HARNESS_PAUSED=true`) или серии блокировок | **не автоматизировано** — действие глобальное (снимает паузу, сбрасывает счётчики, возвращает failed/blocked/dry-run в очередь), решение «сейчас чинить всё» — за владельцем | Actions → `core / resume` → Run workflow. Перед запуском: понимать, что это снимает `HARNESS_DRY_RUN=false` глобально | **сделано** (инструмент есть; вызывается по факту сбоя) |
| `/harness retry` в issue | после падения задачи (`harness:failed`) | **не автоматизировано** — команда в issue от автора-участника org; решение «повторить» за владельцем | Комментарий `/harness retry` в issue задачи (или добавить лейбл `harness:task` вручную). Внимание: в dry-run-состоянии команда игнорируется — там нужен `core / resume` | **сделано** (команда разбирается в `core/scripts/dispatch.py`) |
| Лейблы `allow-tests` / `allow-deps` (`harness:needs-labels`) | guard требует явного разрешения менять тесты/зависимости | **не автоматизировано** — это разовое решение по конкретному патчу; манифест target может разрешить заранее через `auto_labels` (для fain — `allow-tests`/`allow-assets`), иначе лейбл ставит оператор | Добавить нужный лейбл в issue → повторить `core / publish` с тем же `run_id` | **сделано** (живой пример: fain — publish `47895214928` потребовал `allow-deps`) |
| Новый target: запись в `fah-manage-settings/settings.yml` | при создании нового проекта | **частично автоматизировано (#88, `6039d97`, 2026-12-12)**: репо и первое issue создаёт `manage / repo-new` (`mode=create`), protection подхватывается сам (`discover_repositories: true` → `default_protection`), манифест `core/targets/<alias>.yml` — тоже автоматом: `core / target-register` открывает PR + ставит variable-мост `HARNESS_TARGET_<ALIAS>` (см. §1, «создай репо»; репо всегда public — см. §1 [«Target-репо: public по умолчанию»](#target-репо-public-по-умолчанию)); PR мержится штатным контуром, после merge мост удаляется. Остаётся руками: `fah-manage-settings/settings.yml` не может менять агент (репо иммунно) → PR в fah-manage-settings делает человек; Pages-блок нового репо в `apply_pages` не покрывает (только явные записи списка) | 1) issue «создай репо …» в `fah-core` → triage → `manage / repo-new` → PR манифеста смержен контуром → 2) PR в `fah-manage-settings` с блоком репо в `settings.yml` (protection + `pages: enabled, build_type: workflow`) → merge → 3) scaffold доставляет deploy-workflow | **частично сделано** (2026-12-12, #88 закрыт `harness:done`): авто-регистрация манифеста работает; блок `settings.yml` — пока ручной PR |
| Служебный лист (хроника, будущие интеграции): создать репо + Pages | при появлении нового служебного листа | **API-возможно** — `manage / repo-new` с `template=leaf` делает всё: public-репо с `auto_init` (README) + Pages «Deploy from a branch» (`main`, `/`); без first_issue, target-лейблов/variables и манифеста `core/targets/<alias>.yml` | `manage / repo-new` (`template=leaf`, `name`) | **сделано** (CV123 → OK: живой прогон `harness-leaf-test` — репо создан, Pages source main /, target-обвязки нет; тестовый репо после проверки удалён) |
| Хроника (P4.1): создать `fah-chronicle` (создан 2026-12-08 как `harness-chronicle`, затем переименован), поставить App, включить Pages | один раз | **API-возможно** через `manage / repo-new` (`template=leaf`); установка App — UI | `manage / repo-new` (`template=leaf`) → Install App на `fah-chronicle` (`contents: write`, `pull_requests: write`) → Pages | **сделано** (2026-12-08): репо создано, App установлен, Pages живёт — https://free-autonomy-harness.github.io/fah-chronicle/ (актуальный адрес после rename; прежний `…/harness-chronicle/` на Pages теперь 404); PR #1 смержен, в дереве main `2026-12/2026-12-08.md` и `index.html` (CV117) |
| Хроника: merge PR хроники | раньше — каждый день | **больше не ручной** — с 2026-12-08 автономный режим: cron ежечасно (`17 * * * *`), `sync --merge` мержит свой PR сам; при dirty — fail-soft (PR остаётся открытым, следующий прогон смержит) | Ничего делать не нужно. Если PR завис (fail-soft не сработал) — открыть PR в `fah-chronicle` (ветка `harness/chronicle`), проверить diff, смержить | **сделано** (CV121 = OK, commit `941b52a`) |
| Запуск мета-редактора `core / harness-edit` | когда в память попал новый урок, который хочется превратить в правку харнеса | **не автоматизировано** — workflow поддерживает `workflow_dispatch` и `repository_dispatch`, но отправителя события типа `harness-edit` в коде нет (в репозиториях встречаются только `meta-review`, `verify-ref`, `verify-live`, `verify-patch`): живой прогон 2026-12-08 (CV122) был ручным запуском | Actions → `core / harness-edit` → Run workflow (`lesson_id`, `component`, `patch_file`/`inline_diff`) → дальше ревьюер и merger отработают сами | **не автоматизировано** (см. кандидат «авто-отправка dispatch после публикации урока») |
| Ничего в target-репо руками (включая workflow) | всегда | **правило владельца** (CV115): в target-репо пишет только харнес через issue → PR; ручной `news-update.yml` в fain был удалён как нарушение | Любую правку в target оформлять issue в `fah-core` с `target:<alias>`; для fain автообновление ленты — задача `harness-core#54` (историческая ссылка): workflow `.github/workflows/news-update.yml` живёт в fain и добавляется harness-PR | **сделано** (правило записано в плане, нарушение откачено коммитом `8fe14a44c6`; задача #54 **выполнена** — PR `fain#5` смержен 2026-12-10 через `allow_guard_paths`, CV142) |
| GitHub OAuth App для console (P6): создать App в GitHub и ввести публичный `clientId` в консоли | один раз, до первого живого login в `fah-console` (сайт live с 2026-12-10, но ручной вход владельцем не проверялся — оговорка CV147/CV155) | **API-невозможно** — OAuth App создаётся только в UI GitHub, client secret GitHub отдаёт только в UI; по контракту кода (`src/auth/appConfig.ts`) во frontend допустимы только публичные `clientId` и `exchangeUrl` — client secret в Pages/репо запрещён | GitHub → Settings → Developer settings → OAuth Apps → **New OAuth App**: Application name `fah-console`; Homepage URL `https://free-autonomy-harness.github.io/fah-console/`; Authorization callback URL тот же — после merge ветки консоли `fix/auth-scopes-and-flow` (и core#258 для манифеста; на текущем main консоли ещё не так, см. §8.2) redirect по коду = origin + `BASE_PATH` `/fah-console/`, то есть `https://free-autonomy-harness.github.io/fah-console/` (`defaultRedirectUri()` в `src/auth/webFlow.ts`, `BASE_PATH` в `src/config.ts`). Client ID скопировать и ввести только на странице входа console (публичный `clientId`, сохраняется в localStorage `oauth:app-config`; код читает только его, repo variable не подхватывается). Client Secret — **только в exchange-воркере** `oauth-worker-tool` (`wrangler secret put`; серверный обмен code→token), не в Pages/репо/конфиг фронтенда. Scopes по коду (`src/auth/oauth.ts`): обычный вход — `read:user public_repo` (`OAUTH_SCOPE`); «Войти с правами оператора» — `read:user public_repo repo` (`OPERATOR_OAUTH_SCOPE`). `exchangeUrl` (полный адрес обменного endpoint с путём) **обязателен** — без него callback не завершится (`config_missing`): `POST /exchange` (алиасы `POST /token`, `/token/`; health `GET /health`, `/healthz`) воркера `oauth-worker-tool`, например `https://<worker-subdomain>.workers.dev/exchange`; см. §8.3. Device Flow в коде — только запасной вариант из-за CORS (`DEVICE_FLOW_CORS_NOTE`). Проверка после настройки: live login → callback → console открывается, ошибки API 401/403 не маскируются. **2026-12-12:** exchange — отдельный репо `oauth-worker-tool` (#166; Cloudflare Worker, `POST /exchange`; deploy — владелец), см. §8.3 | **не сделано** (2026-12-11): ручной шаг владельца; App `fah-console` создан, clientId в консоль ещё не введён (§8.2) |

## Чек-лист живых сценариев — разметка 2026-12-09

Тот же инвентарь, но по сценарию цикла: что происходит само, а где всё ещё
касание владельца. Разметка по живым прогонам и коду на 2026-12-09
(вечер; cleanup 28→9 ишью, chronicle автономна, sandbox/lab удалены).
Отметки: `[x]` — работает само, `[ ]` — ручное касание; у каждого ручного
пункта — почему руками и гипотеза, как убрать (гипотезы здесь только
текстом: код в этом ишью не меняется).

### Dispatch и очередь

- [x] авто — dispatch поднимается сам: cron `*/15` плюс события issue
  `labeled`/`closed` и `issue_comment` (`core/.github/workflows/dispatch.yml`);
  закрытие активной задачи освобождает слот сразу, ждать cron не нужно.
- [x] авто — слоты ключей: `HARNESS_KEY_SLOTS` (CV136) — dispatch сам считает
  свободные слоты (`issue % N`) и не пускает две задачи в одну
  concurrency-группу (`core/scripts/dispatch.py:key_slot`).
- [x] авто — лейблы разрешений: `allow-deps` выдаётся сам по телу задачи,
  если та явно упоминает dependency-файлы (CV141,
  `core/scripts/common.py:auto_grant_labels`); на легитимных правках
  `package.json` лейбл `harness:needs-labels` больше не встаёт.
- [x] авто — watchdog снимает зависший `harness:active` без участия человека:
  idle-watchdog по heartbeat после `HARNESS_ACTIVE_IDLE_MINUTES` (default 90,
  `7283d41`) плюс hard limit `WATCHDOG_MINUTES` (450) резервом; ставится
  `harness:failed`, слот освобождается.

### Retry

- [x] почти авто — сам retry: один комментарий `/harness retry` в issue —
  команду разбирает dispatch (`apply_comment_command`), лейблы руками
  ставить и workflow запускать не нужно; dry-run-состояние игнорирует.
- [ ] ручное — решение «повторять ли»: после `harness:failed` никто не
  читает причину ошибки и не решает, осмысленно ли повторять — команда
  ждёт владельца. Гипотеза устранения: один автоматический retry с backoff
  внутри dispatch (счётчик уже есть в state-комментарии), с лимитом повторов
  и запретом для dry-run — кандидат «Авто-retry» в таблице ниже.

### needs-labels

- [x] авто — `allow-deps` по телу задачи (CV141, см. выше).
- [ ] ручное — `allow-tests`: анти-чит гейт — агент не должен ослаблять
  защищённые тесты, поэтому лейбл ставит только оператор. Гипотеза:
  сознательно не убирать (это право вето по конструкции guard); сузить
  боль можно перечнем типовых тестовых путей в `auto_labels` манифеста
  target, чтобы guard останавливался реже (кандидат в таблице ниже).

### Approve/reject и merge

- [x] авто — мета-правки Harness²: ревьюер-модель (approve/reject) и merger
  работают без человека (CV122), хроника мержит свой PR сама (CV121,
  cron ежечасно + `sync --merge`).
- [x] авто — kernel-PR в core: `core/publish` dispatch'ит `meta-review`
  (независимый AI-ревьюер, fah-verify; ревьюер вне контура агента) и
  `manage / kernel-merge` (`fah-manage-settings`, доверенный мерджер). Merge
  только при зелёном `meta-review` на head SHA (App ревьюера), зелёных
  `harness/verify` + `external/verify` + нативном `test`, без immune-путей
  (`manage-settings/`, `verify/`) и с выключенными kill switches; rebase —
  один, с полным перезапуском гейтов и свежим вердиктом на новом head SHA.
  Выключатель: `HARNESS_KERNEL_AUTO_MERGE=false`. Fallback при недоступности
  контура (нет `VERIFY_REPO`/`VERIFY_TOKEN`/`MANAGE_TOKEN` или dispatch не
  ушёл) — прежний `harness:needs-approval`. Гипотеза 2026-12-10 «не
  автоматизировать сам approve» пересмотрена владельцем 2026-12-11:
  автоматизируется не approve, а независимое ревью + доверенный merge.
  Живой прогон впереди; `PR core#59` — первый кандидат.
- [ ] ручное — merge dry-run PR (`HARNESS_DRY_RUN`): решение «этот PR
  годится» принимает оператор (`core / publish` с `force_merge=true`),
  `core / resume` PR не мержит. Гипотеза: авто-merge dry-run PR после
  зелёного `external/verify` и вердикта тест-юзера — только для target без
  kernel-путей и с дневным лимитом; пока сознательно не делано.
- [ ] ручное — запуск мета-редактора `core / harness-edit`: отправителя
  `repository_dispatch` типа `harness-edit` в коде нет (P-H2.2), живой
  прогон CV122 был ручным. Гипотеза: после публикации урока
  (`core / lessons`, mode=publish) харнес сам шлёт dispatch в core по
  образцу `meta-review` — кандидат в таблице ниже.

### Вердикты

- [ ] ручное — done-вердикт тестирующего юзера (`work / test-user`):
  закрытие задачи решает человек, а не харнес — правило владельца, маркер
  `<!-- test-user:verdict -->` в дневник ставится руками. Гипотеза:
  авто-запуск `work / test-user` после merge с черновиком вердикта по
  `Done when` изначального ишью; финальное «done/continue» — по-прежнему
  за владельцем.

### Секреты

- [x] авто — использование секретов: workflow читают org-секреты сами
  (fallback `REVIEW_API_KEY` ← `NVIDIA_API_KEY`, `REVIEWER_APP_ID` ←
  `APP_ID`, 2026-12-08) — отдельные репо-секреты для Harness² заводить не
  нужно.
- [ ] ручное — заведение и ротация секретов (`APP_ID` +
  `APP_PRIVATE_KEY`, `NVIDIA_API_KEY`, `MANAGE_APP_ID` +
  `MANAGE_APP_PRIVATE_KEY`): значения выдаёт GitHub/провайдер моделей в UI
  (файл `.pem`), через API создать нельзя. Гипотезы устранения нет — это
  постоянное «API-невозможно»; смягчение уже сделано (fallback на org).

### Variables

- [ ] ручное — постановка `HARNESS_PAUSED` / `HARNESS_DRY_RUN` /
  `WATCHDOG_MINUTES` / `HARNESS_ACTIVE_IDLE_MINUTES` / `HARNESS_PROBE_BUDGET`:
  значения меняются в UI
  Settings → Variables. Частично уже само: `core / resume` снимает паузу и
  dry-run без UI, health печатает значения в сводке каждые 10 минут.
  Гипотеза: расширить `core / resume` входами (`--watchdog N`,
  `--probe-budget N`) или научить `manage / settings` править variables по
  манифесту — тогда UI-касание останется только для нештатных ситуаций.

### Создание репо

- [x] авто — служебный лист: `manage / repo-new` (`template=leaf`) сам
  создаёт репо и включает Pages «Deploy from a branch» (CV123), protection
  подхватывается через `discover_repositories`.
- [x] авто — новый target-проект, манифест: issue «создай репо» → triage →
  `manage / repo-new` → `core / target-register` открывает PR с
  `core/targets/<alias>.yml` + variable-мост `HARNESS_TARGET_<ALIAS>`, PR
  мержится штатным контуром (#88, `6039d97`); после merge мост удалить.
- [ ] ручное — блок нового репо в `fah-manage-settings/settings.yml` (репо
  иммунно для агента — PR делает человек).

### Гигиена ишью и наблюдаемость

- [x] авто — issues-cleanup закрывает хлам сам (cron 06:23 UTC ежедневно;
  живой прогон 2026-12-09: 28→9 ишью), каждое закрытие — с комментарием
  «почему».
- [x] авто — `core / health` каждые 10 минут пишет сводку и с 2026-12-09
  сам проверяет progress/state-комментарии на взаимоисключающие
  утверждения (валидатор P4.3 «отчёт противоречит сам себе»,
  `core/scripts/progress_check.py`): противоречия — один комментарий в
  issue с маркером `harness-progress-check` + лог, падение цикла
  исключено (fail-soft).
- [ ] ручное — гигиена дневника: архивация `fah-core#15` запускается
  вручную (инпут `archive_days` в `core / daily`). Гипотеза: перевести в
  cron с тем же порогом дней — изменений кода почти нет, отдельное ишью.

## Автоматизируемо — кандидаты

Не «сделать», а конкретные пути, которые убирают ручной шаг. Приоритет — по
частоте и по риску. Кандидаты, закрытые автономным режимом, помечены.

| Кандидат | Что автоматизируем | Путь | Оценка риска | Куда в очередь |
|---|---|---|---|---|
| ~~Merge PR хроники~~ | ежедневный ручной merge в `harness-chronicle` | — | — | **закрыто** (CV121: cron ежечасно + `sync --merge`, свой PR мёржится сам) |
| Авто-отправка `repository_dispatch` типа `harness-edit` | ручной запуск мета-редактора `core / harness-edit` | после публикации урока (`core / lessons`, mode=publish) харнес сам шлёт dispatch в core по образцу, как `core / harness-edit` шлёт `meta-review` в fah-verify | средний: нужен белый список компонентов и тот же allow-list, что у merge-пути; иначе мета-правка может инициироваться без причины | P-H2.2 (план `HARNESS2_RECURSION_PLAN.md`) |
| Смысловая сверка хроники с дневником | «файл дня не врёт» — сейчас проверяется только redact и идемпотентность | регресс согласованности: числа из файла дня == числа из дайджеста `core / daily` и issue за день (требование P4.3 и правило AGENTS.md про баги отчётности) | низкий: тест, а не изменение поведения | P4.3 (критерий приёмки) |
| Проверка прав `checks: write` | ручную проверку «а выдано ли право» после выдачи | `manage / app-permissions` уже снимает факт и пишет отчёт в дневник — не хватает явного «список недостающих прав → шаг оператору» в дайджесте | низкий: отчёт уже есть, нужен только формат | P4.3 / CV110 |
| Сверка покрытия bot-App по репо | ручную установку App на новый target | `manage / settings` (уже видит все репо установки) сверял бы список target'ов из `core/targets/*.yml` с фактом `GET /installation/repositories` и писал в дневник «App не установлен на <repo>» | низкий: только чтение | P4.3 |
| Авто-approve `allow-tests`/`allow-deps` по правилам target | ручное добавление лейблов guard'а | расширить `auto_labels` (как в `core/targets/sandbox.yml`) на остальные target по манифесту, чтобы guard не останавливал типовое изменение | средний: ослабляет guard ровно на перечисленные пути — правило должно быть явным в манифесте, не «разрешить всё» | P4.3 |
| Авто-retry упавшей задачи | ручной `/harness retry` | один автоматический retry с backoff внутри `core/scripts/dispatch.py` (счётчик уже есть в state-комментарии) | средний: риск цикла падений; нужен лимит и запрет для dry-run-состояния | P4.3 |
| Публикация активной конфигурации Harness² в дневник | ручную проверку «какие App/переменные сейчас активны» | fah-manage-settings публиковал бы в дневник факт (без значений секретов): какой App-ID используется как ревьюер, задана ли `HARNESS_OPERATOR`, какая `REVIEW_MODEL` | низкий: это идентификаторы и имена, не ключи; actor-гейт при этом не трогается | P-H2.7 (план `HARNESS2_RECURSION_PLAN.md`) |
| Регресс согласованности отчётности | ручной разбор жалоб «счётчики не сходятся» | тест, который сверяет числа в дайджесте со списками (счётчики == списки, токены ≠ 0 при наличии usage) — это уже требование P4.3 | низкий: тест, а не изменение поведения | P4.3 (критерий приёмки) |

## Шаблон новой строки

| Действие | Когда | Почему руками (API-невозможно / не автоматизировано) | Инструкция | Статус |
|---|---|---|---|---|
| <что делает руками> | <в какой момент цикла> | <API-невозможно: какое право/endpoint недоступен, или не автоматизировано: почему нет довееренного шага> | <точные шаги: где в UI, что нажать, чем проверить> | <сделано / не сделано / не автоматизировано + дата и run id> |

Правила заполнения:

- «Когда» — привязка к моменту цикла или к сбою, а не к абстрактной
  периодичности;
- «Почему руками» — конкретный API/право, а не «так сложнее»;
- «Инструкция» — шаги, по которым это можно повторить без чтения кода;
- «Статус» — с датой и run id, если был живой факт; иначе без выдуманной
  даты.

## Расхождения план↔код↔доки (зафиксировать, не чинить здесь)

1. ~~**Права App: README против журнала плана.**~~ **Исправлено 2026-12-10:**
   README обновлён по живым фактам (pulls — run `47627002710`, checks —
   merge run `48067435843`); окончательный факт добирает
   `manage / app-permissions`.
2. ~~**[`bootstrap.md`](https://github.com/free-autonomy-harness/fah-docs/blob/main/guides/bootstrap.md) устарел по правам бота.**~~ **Исправлено
   2026-12-10:** checks write и установка App на все репо уже в документе,
   sandbox/lab заменены на target-репо, актуальные labels и первый push.
3. **PAT для Pages не упомянут в runbook §3.** Раздел 3 перечисляет секреты и
   права App, но разовый PAT-шаг (`build_type=workflow` для сайта, созданного
   `GITHUB_TOKEN`) там не описан, хотя он есть в плане (блок «Окружение vs
   harness», CV95 = PARTIAL). Для служебных листьев PAT больше не нужен
   (`template=leaf` сам включает Pages), для target-сайтов — нужен.
4. **План P4.3 говорит «approve на protected-пути», код — про kernel-пути
   core.** Guard помечает `requires_approval` для kernel-путей `core`
   (`core/targets/core.yml`) и для `.github/workflows/**` в `core`; в
   target-репо protected-путь approve'а не требует. Формулировка плана
   шире факта.
5. **Инвентарь сам по себе не закрывает P4.3.** Критерий приёмки P4.3 —
   чек-лист с разметкой **плюс** подтверждённый живой полностью автономный
   цикл **плюс** регрессия на «отчёт противоречит сам себе». Здесь есть
   только чек-лист; статус P4.3 остаётся `[ ]`.
6. **CV95 и план описывают создание Pages-сайта по-разному.** CV95: сайт
   создаёт scaffold (`configure-pages@v5`, enablement — живой run
   `47555813657`), а PAT нужен только для `build_type=workflow`. Блок
   «Окружение vs harness» в плане говорит «одноразовое создание Pages-сайта
   и `build_type` (PAT)». Фактически нужен только `build_type`.
7. **У мета-редактора нет автоматического триггера.** План P-H2.2 описывает
   доверенный процесс публикации памяти, но отправителя `repository_dispatch`
   типа `harness-edit` в коде нет (см. строку таблицы выше): живой прогон
   CV122 — ручной `workflow_dispatch`. До появления автоматического триггера
   запуск мета-редактора остаётся ручным шагом.
8. **CV118 (жизненный цикл SPEC) — PARTIAL:** правки 2026-12-08 (пересборка
   ветки снимка от base, честный комментарий о merge, привязка кодовых PR к
   задаче) ещё не прогонялись вживую — живого `work / test-user` с вердиктом
   `done` после правок не было. Это не ручной шаг владельца, но повод не
   считать цикл SPEC полностью закрытым.
9. **Строка CV110 в реестре устарела по статусу.** В `CAPABILITIES.md` CV110
   всё ещё `PARTIAL — код+тесты, до живого approve/reject`, хотя CV122 и
   журнал фиксируют живой approve (run `48052174129` → `48067435843` → merge)
   и живой reject (PR `harness-work#3`, merge отклонён). Реестр append-only:
   правильный ход — новая строка, а не переписывание CV110.
10. ~~**Текст runbook §3 «Harness²» местами сбит.**~~ **Исправлено 2026-12-10:**
    восстановлено предложение о значении `HARNESS_OPERATOR` в §3.
11. **`core / app-check` нигде не упомянут в доках.** Это единственный
    workflow, печатающий фактический `GET /installation/repositories`
    (покрытие App), но ни runbook (§6 «с чего начать день»), ни план его не
    называют.
