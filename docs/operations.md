# Operations

## Живой статус в issue

В каждой issue с задачей бот ведёт **один** комментарий с маркером
`<!-- harness-progress v1 -->` и обновляет его на месте:

```
Issue в очереди → Диспетчер → work/agent → Агент и модель →
Патч и guard → Проверки target → Pull request → Внешняя проверка → Merge → Итог
```

Каждый шаг имеет состояние `pending / running / done / failed / skipped` и
короткую деталь (base SHA, маршрут, модель, номер PR, итог проверок).
Комментарий создаётся dispatcher'ом, обновляется `work/agent`, `work/notify` и
`core/publish`. Старый state-комментарий `<!-- harness-state v1 -->` остаётся
отдельно — он используется как план следующей итерации. Поле `heartbeat_at`
обновляется при каждом upsert; health каждые 10 минут обновляет активный прогон.

## Конечный автомат labels и ручной retry

| Состояние | Переход |
|---|---|
| `harness:task` / `harness:continue` | Dispatch снимает queue-label и ставит `harness:active`. Явный `task` при одновременном `failed` означает retry и сначала снимает `failed`. |
| `harness:active` | Второй agent не запускается. Ошибка dispatch/publish снимает active/task/continue и оставляет `harness:failed`. |
| Незавершённая итерация | Publish ставит `harness:continue`, снимает active/task/failed, сохраняет state/progress и явно запускает следующий dispatch. Ранний `issues:labeled` ещё видит active и выходит, поэтому запуск не зависит только от гонки событий. |
| `harness:failed` | Terminal до явного retry: добавьте `harness:task` (для продолжения по незавершённому state можно `core / resume`). |
| `harness:blocked` | Не обходится лейблом task; требуется разбор и `core / resume`. |
| `harness:give-up` | Safe exit: агент явно «сдался» по нетранзиентной причине (причина обязательна в issue). Active/task/continue сняты, слот свободен, PR не мержится. Не снимается retry/лейблом `task` — только ручное снятие после разбора. Транзиентные сбои — обычный `harness:failed`. |
| `harness:needs-labels` | Не failure: добавьте указанные allow-labels и повторите publish с тем же run_id. Actions job может быть green — итог смотрите в live progress. |
| Завершение | `harness:done`; dry-run и kernel approval являются отдельными состояниями ожидания оператора. |

В open issue доступны команды от доверенного пользователя (OWNER/MEMBER/
COLLABORATOR/CONTRIBUTOR): `/harness run` или `/harness start`, `/harness retry`,
`/harness continue`, `/harness publish`. Команда применяет соответствующий label и
сразу выполняет обычный dispatch. Обычные комментарии ничего не запускают;
комментарии ботов (включая progress/state/notify) отфильтрованы и не образуют
цикл. Команды не обходят active/blocked/done и проверки автора issue.

Команда не теряется, даже если её issue_comment-прогон был отменён конкуренси
или упал (инцидент #48 от 2026-12-09): каждый прогон `core / dispatch` — на
любом событии (schedule, workflow_dispatch, issues, issue_comment) — перед
проходом очереди дособирает свежие `/harness …`-команды сканом комментариев
репо (`scripts/dispatch.py:rescue_comment_commands`). Позиция скана — repo
variable `HARNESS_COMMENT_WATERMARK` (id последнего обработанного комментария,
id возрастают со временем), поэтому команда применяется ровно один раз и
повторные прогоны её не дублируют. Первый прогон после включения скана историю
не проигрывает: без watermark берутся только команды моложе
`HARNESS_COMMAND_RESCUE_MINUTES` минут (env, по умолчанию 30). Команды в тредах
PR и комментарии ботов/посторонних игнорируются; при недоступности variables-API
скан просто пропускается или пересканируется на следующем прогоне — применение
команды идемпотентно (guards dry-run/active/blocked/done). Прогоны не
перекрываются: concurrency-группа `core-dispatch` с `cancel-in-progress: false`
выстраивает их в очередь.

Комментарий называется `Harness: что происходит`. Каждый upsert обновляет поле
`heartbeat_at`; новый комментарий создаётся только если живого комментария бота
с маркером ещё нет. Heartbeat приходит от `core/health`, а переходы также пишут
`core/resume` и `scripts/notify.py`. Краткая summary между
`<!-- harness-summary v1 -->` и `<!-- /harness-summary -->` обновляется в теле
issue. Summary меняет только `body`; `issues:edited` не запускает dispatch.

## Ежедневно

- **Автоматически (без человека):** `core / daily` по cron 06:00 UTC — компактный
  дайджест в дневник (`harness-core#15`), затем проектный отчёт P2.9 отдельным
  комментарием только при изменении содержимого, обновление карточек проектов
  P4.7 (см. ниже), dispatch тестирующего юзера по живым проектам, продвижение
  одного `harness:backlog` → `harness:task` (кап 1/день/проект). GitHub в этом
  org будит cron с задержкой 1–2 ч — это норма, не инцидент.
- Проверить `harness:blocked` и `HARNESS_PAUSED`.
- Посмотреть `core / selftest` и `work / check-models`.
- Проверить usage/стоимость: `python scripts/usage.py --dir <artifact>`.
- Убедиться, что dispatch не пропускает cron (история `core / dispatch`).
- Без человека также идут `core / chronicle` (часовой cron + `workflow_run`
  после daily/publish, свой PR мержится сам) и `core / issues-cleanup`
  (см. ниже).
- Права Admin App: `manage / app-permissions` (cron 05:17 UTC + ручной) сам
  снимает факт и пишет отчёт в дневник — если в отчёте «не хватает прав»,
  новое право выдаётся в UI GitHub руками, но **спрашивать владельца не
  нужно**: достаточно, чтобы он сделал это один раз.

## Карточка проекта (P4.7)

Umbrella-ишью проекта (`founding_issue` из `targets/<alias>.yml`) не
закрывается после `done` — это карточка проекта. `core / daily` держит в нём
**одно** сообщение с маркером `<!-- harness-project-card v1 -->` (в теле же
остаётся legacy-маркер `<!-- test-user-card v1 -->`: по нему
`target_register._test_user_summary` находит карточку в umbrella и читает
последнюю строку `Последний вердикт:`; писатель теперь один — core) и
обновляет его на месте
(`scripts/project_report.py --card`), а не пишет новый комментарий на каждый
вердикт. В карточке:

- ссылки на репозиторий/живой проект, консоль и **хронику проекта**:
  канонический URL сайта хроники + анкор `#r-<alias>` (контракт хроники S4;
  `#d-<alias>-<YYYY-MM-DD>` — карточка дня);
- статус надзора (от `SPEC.md` проекта на ветке из манифеста, от исходного
  ишью или «неизвестно (нет доступа к target)», если target-репо не виден
  токену daily) и последний вердикт тест-юзера с датой и ссылкой на
  комментарий;
- открытые задачи проекта с состоянием: саб-ишью umbrella плюс ещё не
  привязанные к нему открытые issue с `target:<alias>` (помечены «не
  привязана к карточке»); закрытые саб-ишью показаны счётчиком.

Повторный прогон с теми же фактами ничего не пишет (идемпотентно). Ошибка
чтения комментариев/обновления не приводит к дублю: карточка не обновляется,
шаг краснеет (exit 1; в `daily` шаг идёт с `continue-on-error`), остальные
проекты и шаги daily продолжаются.

## Хроника и гигиена ishью (автономно, без оператора)

- `core / chronicle` — хроника в листе `fah-chronicle` (Pages
  https://free-autonomy-harness.github.io/fah-chronicle/ — канонический URL).
  Анкоры сайта стабильны: `#r-<alias>` (секция репозитория) и
  `#d-<alias>-<YYYY-MM-DD>` (карточка дня) — на них ссылаются карточка P4.7 и
  консоль. Формат v2 (P4.6,
  CV131): факты дня группируются по репозиториям → внутри по дням; задачи — по
  событиям issue с блоком «Сделано/Проверено/Осталось», плюс провалы и вердикты
  тест-юзера; фонового шума (прогоны Actions, дайджест, health) нет. Запуск:
  cron `17 * * * *` + `workflow_run` после `core / daily` и `core / publish`;
  `sync --merge` мержит свой PR сам (CV121). A6-аудит — автоматически в файле
  дня и карточке сайта (CV134).
- `core / issues-cleanup` (CV133) — харнес сам закрывает хлам в ishью:
  A/B-эксперименты (маркер `<!-- ab-pair: -->`) по возрасту от `created_at`
  (не от `updated_at` — resume его обновляет), `harness:failed` и
  `harness:dry-run` по давности без активности, ishью с удалённым target-репо
  (`sandbox`/`lab` стёрты 2026-12-09). Каждое закрытие — комментарий-причина +
  лейбл `harness:archive`; дневник и активные не трогаются, непрогнанные пары
  (backlog) не хоронятся. Живой запуск 2026-12-09: открытых ishью 28 → 9.

## Ручные workflow

| Workflow | Когда |
|---|---|
| `core / dispatch` | запустить очередь вне cron |
| `core / publish` | повторить публикацию artifact (target, issue, run_id, work_repo, при необходимости `force_merge=true`) |
| `core / resume` | снять pause, сбросить failures, вернуть открытые failed/blocked в очередь |
| `core / daily` | дневной цикл вне cron (дайджест, проектный отчёт, тест-юзер, продвижение backlog, wake dispatch); `diary_issue`, `dispatch_test_user`; ручная гигиена — `archive_days=N` сворачивает старые/повторные отчёты через `minimizeComment` (пусто = не архивировать; вердикты и state/progress не трогаются) |
| `core / chronicle` | обновить хронику вне расписания (v2: факты по репо → дни, без шума; cron ежечасно + `workflow_run` после `core / daily`/`core / publish`; свой PR в `fah-chronicle` мержится сам через `sync --merge`) |
| `core / issues-cleanup` | ручная гигиена ishью (A/B-эксперименты по возрасту от `created_at`, `harness:failed`/`harness:dry-run` по давности, сироты удалённых target-репо); `--dry-run` печатает план без изменений |
| `core / state` | аварийно обновить state/план issue (обычный конвейер пишет state сам) |
| `core / selftest` | тесты, config check, guard dry-run |
| `core / scaffold` | доверенная доставка Pages workflow в target (на пустом репо без `package.json` fail-closed) |
| `work / agent` | ручной прогон агента; `memory_mode=baseline|shadow|playbook|retrieved` для A/B (P1.3) |
| `work / check-models` | preflight (5-минутный API preflight) или `full` (полный smoke маршрута через Hermes-образ, проверяет вызов, транскрипт и откат на legacy); можно выбрать один маршрут |
| `work / test-user` | ручное ревью живого проекта тест-юзером (`live_url`, `issue`, `spec_repo`, `target_alias`, `diary_issue`) |
| `work / cost-report` | пересчитать и приклеить usage существующего прогона в state-комментарий |
| `work / lessons-extract` | извлечь урок(и) из артефакта прогона `work / agent` (`run_id`) и открыть PR со снапшотом памяти + `EXPERIENCE.md` (CV130, P-H2.4) |
| `manage / settings` | применить protection/Pages/рабочие ветки из `settings.yml` (обычно cron); в т.ч. `homepage` = Pages URL для сайтов (CV124) |
| `manage / app-permissions` | самопроверка прав Admin App и отчёт в дневник |
| `manage / repo-new` | создать/удалить target-репо (`mode=test|create|delete`, `template=vite`); боевое issue создаётся в `harness-core`. Служебный лист: `template=leaf` — public + auto_init + Pages «Deploy from a branch», без target-обвязки (CV123) |
| `manage / spec-merge` | доверенный merge SPEC PR (только data-файл `SPEC.md`) |
| `external / verify` (в `harness-verify`) | вручную перепроверить патч; нужен target, target_repo, work_repo, run_id, head_sha; `verify-ref` — уже запушенный head |

Повтор publish вручную (UI: Actions → `core / publish` → Run workflow,
`force_merge=true` обходит `HARNESS_DRY_RUN`):

```bash
GH_TOKEN=... python scripts/notify.py \
  --repo OWNER/harness-core \
  --target fain --issue 25 --run-id 123456789 \
  --work-repo OWNER/harness-work
```

Для многошаговой задачи лейбл `harness:publish` **не подходит**: он ищет ветку
`harness/issue-N-<run_id>`, а continue-задача живёт в `harness/issue-N-continue`.
Используйте ручной `core / publish` с известным run_id из `work/agent`.

## Инциденты

| Симптом | Действие |
|---|---|
| Вторая ошибка подряд | issue -> `harness:blocked` **только у неё**, `HARNESS_FAILURES` (агрегат) растёт; глобальная пауза — на третьей ошибке в той же issue; разобрать лог, затем `core / resume` (он обнуляет счётчик этой issue) |
| Post-merge verify упал | auto-revert PR + issue; проверить target и manifest |
| Revert не удался | harness ставит pause; вручную откатить main и разобрать |
| Модель 429/5xx | wrapper идёт по chain; проверить `work / check-models` |
| Маршрут молчит (нет изменений файлов) | watchdog маршрута снимет контейнер после `ROUTE_IDLE_SECONDS` (1200 с) и цепочка пойдёт дальше; в отчёте маршрута `idle_killed` + возраст простоя |
| Маршрут умер (SIGTERM/timeout/обрыв) | его правки остаются в workspace и сохраняются как `partial-<route>.diff` в артефакте; следующий маршрут продолжает с них |
| Все маршруты упали | если правки есть и гейт их не отклонил — `meta.status=partial`, publish откроет PR `[partial]` **без merge** и поставит `harness:continue`; пустой патч или отклонение гейта — `harness:failed`; в обоих случаях смотреть `route-*.log`/`route-*.jsonl` в artifact |
| Guard отклонил патч | issue `harness:failed`; при необходимости добавить `allow-tests`/`allow-deps` |
| Guard: только `requires label …` | issue `harness:needs-labels`; добавить лейбл и повторить `core / publish` с тем же `run_id` (счётчик ошибок не растёт). Для target с `auto_labels` в манифесте (например, `fain`: `allow-assets`/`allow-tests`) лейблы выставляются автоматически — вручную не нужны |
| Сводка прошлого прогона пропала после рестарта | откройте `<details>` внутри единого live progress: dispatch архивирует предыдущие stages там |
| Guard: `node_modules`/`dist`/client secret | агент вёл сгенерированные файлы или ключ в бандл; переписать задачу/промпт, повторить прогон |
| `external / verify` failure | смотреть job в `harness-verify`: токен, `base_sha`, проверки из `verify/checks.yml`; статус не выставлен — PR останется в pending |
| Dispatch молчит при живом `harness:task` | проверить `HARNESS_PAUSED`/active/blocked; для failed выполнить `/harness retry` или добавить task — одновременный failed теперь снимается как явный retry |
| Команда `/harness …` не применилась (issue_comment-прогон отменён/упал) | перепост не нужен: следующий dispatch-прогон дособерёт команду сканом комментариев (watermark `HARNESS_COMMENT_WATERMARK`); факт применения — строки `comment rescue` в логе dispatch |
| `harness:active` завис, notify потерян | watchdog снимет active/task/continue и поставит failed после `WATCHDOG_MINUTES` (по умолчанию 450 мин); затем разобрать run и сделать manual retry |
| Kernel PR ждёт approve | merge вручную, затем закрыть issue |
| Dry-run PR | проверить diff, перезапустить publish с `force_merge=true` |
| Задача отклонена: `author_association=NONE` | автор — не участник org. Для живых людей это нормальный отказ. Если задачу создал **наш бот** (тест-юзер, manage App), авторство должно проходить: список доверенных ботов в `core/scripts/dispatch.py` (`TRUSTED_BOT_AUTHORS` + env `HARNESS_TRUSTED_BOTS`) |
| `Неизвестный target '<alias>'` | задача не называет проект: alias берётся из лейбла `target:<alias>` (или из заголовка `[<alias>] ...`). Задачи тест-юзера обязаны получать alias из `core/targets` — workflow `work / test-user` принимает input `target_alias` |
| SPEC PR падает с HTTP 422 | обновление уже существующего `SPEC.md` требует blob `sha`. `work/scripts/test_user.py` берёт стабильную ветку `harness/spec-<исходное ишью>`, сам читает `sha`, не создаёт PR, если содержимое совпадает или открытый PR уже есть |
| SPEC PR конфликтует с main (`mergeable_state=dirty`) | снимок кладётся в ветку `harness/spec-<исходное ишью>`, которую харнес пересобирает от актуального base (`force: true`) — PR снова одно-коммитный и мержится. Такой конфликт жил в 2026-12-05 (harness-sandbox#15): ветка осталась на старом base, снимок потерялся. Если такой PR уже открыт — закройте его (бот), следующий вердикт создаст снимок заново |
| `manage / settings` падает на «Upgrade to GitHub Pro» | приватное репо в бесплатной org: branch protection недоступна. Пропуск этого репо (остальное применяется) — `manage-settings/scripts/apply.py`; смоук-репо `harness-test-*` исключены через `exclude_prefixes` |
| `manage / repo-new` падает на переменных | `/repos/{repo}/actions/variables` требует репозиторного права **Variables**, а не Actions. Переменные — fail-soft (пропуск с причиной), создание репо не падает |
| Права App кажутся «выданными», но шаги 403 | права установки читаются через JWT (`GET /app/installations`) или практическими пробами; `GET /installation` для installation-токена не существует (404). Факт снимает `manage / app-permissions` (отчёт в дневник) |

## Переменные состояния

- `HARNESS_PAUSED` — `true` останавливает dispatch.
- `HARNESS_FAILURES` — **агрегат**: сколько всего ошибок публикации с
  последнего `core / resume` (только для health). Решение о блокировке
  принимает **per-issue** счётчик `failures` в state-комментарии issue:
  2 ошибки в одной issue → `harness:blocked` на ней (остальные issue
  продолжают работать); 3-я ошибка в той же issue → глобальная пауза.
- `HARNESS_DRY_RUN` — `true` запрещает merge.
- `WATCHDOG_MINUTES` — repo variable core, override резервного watchdog. Default
  450 минут: chain v2 — бюджеты маршрутов 3300 с × 6 = 330 мин, preflight
  6×300 секунд — ещё 30, плюс запас на setup/verify/publish (расчёт —
  `docs/architecture.md`, «Модели и watchdog»). При hard stop GitHub-hosted
  work/job на 360 минутах active должен очистить notify; watchdog нужен только
  если notify потерян. Сумма бюджетов **меньше** лимита job'а — раньше
  (7200+5400+3×3600 с = 390 мин) job-timeout мог убить job до загрузки артефакта.
- `HARNESS_CHAIN_BUDGET_SECONDS` (work, default 19800) — общий бюджет цепочки
  (chain v2, 6 маршрутов); при исчерпании цепочка останавливается мягко **до**
  следующего маршрута, и накопленная работа уходит в partial, а не в /dev/null.

## Очистка

- Ветки `harness/issue-*` удаляются при ошибке publish, **кроме** `-continue`:
  в ней лежит накопленный патч многошаговой задачи. Успешные ветки можно
  удалять после merge (GitHub делает это автоматически при настройке).
- Artifact `harness-output` хранится 7 дней.
- `HARNESS_PAUSED`/`HARNESS_FAILURES` можно сбросить `core / resume`.

## Финал задачи без PR

Verification-only задача (агент ничего не менял, но `finished=true`) может
закрыться без PR — только теперь финальный комментарий содержит evidence, а
не одно «verify пройден»:

- `## Что проверил агент` — отчёт из уже загруженного artifact: transcript
  последнего route-attempt (`meta.json`), `route-*-answer.md`, `summary`
  из `harness-state.json`; секреты redact'ятся, текст обрезается до 4000
  символов, при полном отсутствии отчёта это пишется явно;
- `## Покрытие Done when` — таблица «пункт → вид проверки → чем покрыто →
  статус» по фактически пройденным checks; это эвристика для ручной оценки,
  не доказательство качества и не gate: нераспознанный критерий остаётся
  «не покрыто».

Живой пример `core#14` (run `47289402248`): агент выполнил build/HTTP/MIME
проверки, но старый финал этого не показывал, а последующий ручной
`core / state` затёр summary. Теперь отчёт агента виден в самом issue, а
cost-хвост сохраняется при обновлении state.

## Осталось (обновлено 2026-12-09)

- P1.4: память (retrieved) **выключена** по вердикту владельца 2026-12-09 —
  A/B продолжается до **≥50 пар** на реальных проектах (`fain`), пара — одна
  задача baseline/retrieved на одной модели (pin `HERMES_DISABLED_ROUTES`);
  расширенный пакет уже собран: 10 пар (порог ≥10 пройден);
- живые хвосты реестра: CV128 (финальный merge-блок на живом прогоне),
  CV129 (publish-прогон профиля `static-site`), CV131 (живой прогон хроники v2);
- горизонт P6–P8 (админ-консоль → Telegram/NYAD → «промпт → готовый проект») —
  PLANNED (CV125–CV127), в очередь не берём;
- scout (разведка по репозиторию до планирования).

Закрыто: живой пакет A/B (CV108, 10 пар), Harness² approve+reject вживую
(CV110/CV122), авто-извлечение уроков (CV130, P-H2.4), A6 — аудит PASS
2026-12-09 (`audit-autonomy.md`, CV134), issues-cleanup 28→9 (CV133),
хроника автономна + v2 применена (CV121/CV131), leaf-режим и homepage
(CV123/CV124), P4.7 карточка проекта + P4.8 саб-ишью сразу (CV135),
P2.5, A5 (`harness-lab` live 2026-12-05; репо удалено 2026-12-09),
P3.3 (`fain` live, CV112).

## Проверка пути отката (canary)

Путь отката (`core/publish/revert.py`) — страховка автономии: при падении
post-deploy gate харнес откатывает merge отдельным PR и **не мержит его,
пока внешняя проверка не зелёная**. Путь проверен вживую 2026-12-04
(канарейка: фикстура-коммит → revert PR → `verify-ref` → merge):

- на revert-коммите до merge: `harness/verify=success`,
  `external/verify=success`;
- внешний прогон: `harness-verify` run `47321590439` (success);
- после merge отката состояние `main` вернулось к исходному (net-zero).

Повторная проверка (по запросу, вручную): создать в target-репо безобидный
коммит-фикстуру, затем прогнать `revert_merge()` с реальными токенами —
процедура описана в коммите `core` «P2.4 canary». Автоматизированный
canary-инструмент (создание фикстуры + проверка net-zero) — в остатке
работ; сейчас проверка выполняется вручную.

## Руководство оператора

Человеческая версия этого файла — «что нажимать и что это значит»: дневник,
лейблы, краны (переменные), секреты оператора, живой A/B P1.3, разбор упавшего
прогона, начало дня — [`operator-runbook.md`](operator-runbook.md).
