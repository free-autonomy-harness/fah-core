# Architecture

Один issue = одна многошаговая задача. Состояние между прогонами хранится в
комментарии `<!-- harness-state v1 -->`, а накопленный код — в ветке
`harness/issue-N-continue`. Жёсткого лимита «N/7» больше нет: продолжение —
`harness:continue`, параллельная декомпозиция — саб-ишью. Каждая итерация с
изменениями даёт PR; verification-only задача может завершиться без PR, но её
финальный комментарий должен содержать отчёт агента и покрытие Done when.

## Роли

- `work` — Hermes worker. Read-only checkout target, патч как artifact. GitHub-токен
  в контейнер не передаётся; контейнер получает только ключ выбранного маршрута.
- `core` — диспетчер, guard/verify, PR, merge, revert. Единственный репозиторий
  с write/merge. **Все issues, очередь, саб-ишью и дневник живут здесь.**
- `manage-settings` — отдельный Admin App для protection/Pages/создания репо;
  кода агента не получает и не пишет.
- `harness-verify` — независимый внешний проверяющий `external/verify`.
- target (прод — `fain`; `sandbox`/`lab` удалены 2026-12-09, их манифесты
  архивные `enabled: false`) — код, PR и `SPEC.md`; локальных harness-issues
  там быть не должно.
- служебные листья (`fah-chronicle`, `harness-integrations`) — не target'ы:
  создаются `manage / repo-new` с `template=leaf` (public + `auto_init` +
  Pages «Deploy from a branch», без первого issue/манифеста — CV123),
  `homepage` = Pages URL (CV124); пишут в них только доверенные PR из core.

## Цепочка

1. `core/dispatch` (cron 15m, manual, `issues:labeled` для task/continue/publish
   или доверенная команда `/harness …` в issue):
   - проверяет `HARNESS_PAUSED` (если `true` — выход без обработки issue);
   - не запускает второй прогон, если есть `harness:active`;
   - берёт старейшую (по `created_at`) `harness:task` или `harness:continue`, ставит `harness:active`; саб-ишью тест-юзера продвигаются в `harness:task` немедленно (P4.8, CV135), дневной кап — только для новых идей daily;
   - явный retry лейблом `harness:task` снимает `harness:failed`, но не обходит
     `harness:blocked` и `harness:give-up` (safe exit: нетранзиентная причина в
     issue, слот освобождён, PR не мержится); обычная ошибка оставляет только
     `harness:failed`, без неоднозначной пары queue-label + failed;
   - для continue берёт base SHA ветки `harness/issue-N-continue`, иначе
     `harness/issue-N` / `main`;
   - читает `targets/<alias>.yml`, dispatch `work/agent`.
2. `work/agent`:
   - checkout target на base SHA с `persist-credentials: false`;
   - host забирает title/body issue, последний state-комментарий, точные ID
     моделей из `model_chain.json` и команды verify из манифеста, затем рендерит prompt;
   - `run_chain.py` по очереди запускает Hermes в Docker (`--init`, без PID 1
     warning) для каждого маршрута;
   - workspace сбрасывается перед попыткой; ключ передаётся только в свой контейнер;
   - harness сам запускает обязательные read-only **explore** до вызова модели и
     **review** итогового diff; дополнительные вызовы идут через atomic queue
     `.harness-subagents/` с route deadline (оставшееся время main route);
   - при nonzero Hermes диагностика читается из `usage-<route>.json` (failure,
     api_calls, duration, turn_exit_reason), а не из хвоста stderr с обрывком prompt;
   - память: рабочая очередь — shadow (snapshot читается только в `memory.json`,
     prompt byte-identical baseline). Для явного A/B `work/agent` принимает
     `memory_mode=baseline|playbook|retrieved`: playbook добавляет статические
     правила из `memory/playbook.md`, retrieved — lessons из snapshot;
   - `node_modules/`, `dist/`, `build/`, `coverage/` исключаются при сборке патча;
   - патч прогоняет verify-команды манифеста до того, как маршрут считается успешным;
   - успешный патч собирается в чистом worktree на base SHA;
   - artifact `harness-output` (`meta.json`, `patch.diff`, `usage*.json`, `memory.json`, логи).
3. `work/notify` (workflow_run):
   - скачивает `meta.json`;
   - dispatch `core/publish` с target/issue/run_id.
4. `core/publish`:

   - скачивает artifact из `work` по `actions/download-artifact` (cross-repo token);
   - чистый clone target на base SHA;
   - `git apply --index --binary`;
   - guard (пути, сгенерированные каталоги, клиентские секреты, режимы, binary,
     размеры, labels, gitleaks);
   - verify: сначала команды манифеста, затем профили из `verify/profiles.py`
     (манифест объявляет только `profile: node-app|static-site`, команды
     генерируются по фактическому содержимому workdir — package.json/lockfile/
     scripts либо HTML-структура сайта; fail-closed: неполное окружение падает,
     а не пропускается);
   - commit + push ветки (`-continue` для итераций), PR, status `harness/verify`.
     Body PR единый (`publish/pr.py::pr_body`): cross-repo `Closes <issue URL>`
     + route/model/attempts/base/head; при reused PR body обновляется на каждой
     итерации (`refresh_pr_body`);
   - при `require_external_verify` и заданном `HARNESS_VERIFY_REPO` dispatch'ит
     `harness-verify`; тот применяет патч к `base_sha` и ставит `external/verify`
     на head PR — без него merge не произойдёт;
   - state итерации публикуется комментарием всегда, включая `finished=true`;
   - multi-run: `finished=false` → поставить `harness:continue`, завершить cleanup
     active/task/failed и после записи state/progress явно dispatch'ить следующий
     `core/dispatch`. Ранний label-event видит active и выходит, поэтому следующий
     прогон не стартует до готовности state; cron остаётся резервным wake-up;
   - dry-run: PR без merge (`force_merge=true` обходит);
   - kernel core: PR → независимый AI review (`meta-review` в harness-verify) →
     доверенный merge (`manage / kernel-merge`); при недоступности контура —
     fallback на `harness:needs-approval` (ручной merge);
   - иначе wait CI -> squash merge -> post-merge verify -> post-deploy gate;
   - post-deploy gate (`publish/deploy.py`, только при `deployment` в манифесте
     target): ждать Actions deployment на `merge_sha` (имена workflow из
     `deployment.workflow_names`, не старый Jekyll run), затем dispatch
     `verify-live` в `HARNESS_VERIFY_REPO` с `live_url` из манифеста —
     внешний verifier гоняет trusted browser против опубликованного URL и
     ставит `external/verify` на `merge_sha`; gate ждёт success статуса.
     Только после этого выставляется `harness:done` и закрывается issue;
   - ошибка (в т.ч. на post-deploy gate): revert PR + issue + `harness:failed`;
     исключение — таймаут ожидания деплоя и bookkeeping-сбой gate: merge
     остаётся, задача эскалируется `harness:needs-approval` (таймаут не
     доказывает сбой; revert только на подтверждённом failure деплоя);
     счётчик per-issue: 2 ошибки в одной issue → `harness:blocked` только у неё,
     3-я ошибка той же issue → глобальная `HARNESS_PAUSED=true`;
     ветка `-continue` при ошибке не удаляется.
5. `core/resume` снимает pause, сбрасывает failures и возвращает failed/blocked в
   task/continue по сохранённому state, затем явно будит dispatch.

## Профили verify и post-deploy gate

Манифест `targets/<alias>.yml` объявляет только намерение, не команды:

- `profile: static-site|node-app` — профиль target'а; команды генерирует
  `verify/profiles.py` по фактическому содержимому workdir. Если поле не
  объявлено, профиль определяется автоматически (`package.json` с
  зависимостями или vite-конфигом → `node-app`, иначе `static-site`).
  Исторический список `profiles:` и имя `node-vite` (синоним `node-app`)
  поддерживаются для совместимости.
- `node-app` — полный node-vite набор: `npm ci`, typecheck, unit/coverage,
  production build. Fail-closed: нет lockfile или обязательных scripts —
  падающая проверка с понятным сообщением, а не silent skip. Внешний verifier
  (`harness-verify`) добавляет trusted Playwright smoke против production
  `vite preview` (Chromium ставится явно, артефакт
  `browser-diagnostics-<sha>` со скриншотом/console/network).
- `static-site` — статический сайт: структура HTML и локальные ссылки, без
  `npm ci` (node-зависимостей у сайта нет). Неизвестное имя профиля —
  ошибка загрузки манифеста (fail-closed), а не «всё зелёное».
- `deployment: {kind: github-pages, url: ..., workflow_names: [...]}` —
  включает post-deploy gate после squash merge: ожидание Actions deployment
  именно на `merge_sha` (имена workflow из манифеста + `workflow_name`,
  постранично и с фильтром ветки/события/environment), затем dispatch
  `verify-live` с `live_url` во внешний verifier; gate ждёт СВЕЖИЙ
  `external/verify` success на `merge_sha`, и только потом выставляется
  `harness:done` / закрывается issue. Подтверждённый failure деплоя/live —
  `harness:failed` + revert; таймаут или bookkeeping-сбой gate merge не
  откатывают, а эскалируются в `harness:needs-approval`.

## Модели и watchdog

Актуальные ID и порядок chain находятся в `work/scripts/model_chain.json`. Для
расчёта core watchdog используются шесть маршрутов (chain v2, решение
владельца 2026-12-07 — по убыванию способностей в кодинге; Inkling 2 Small —
между MiniMax и Mistral):

| Маршрут | Model call timeout |
|---|---:|
| Kimi K3.1 Pro | 3300 с |
| GLM 5.3 Flash | 3300 с |
| MiniMax M3.1 Flash | 3300 с |
| Inkling 2 Small | 3300 с |
| Mistral Large 4 | 3300 с |
| Nemotron Super VL 120B A12B | 3300 с |

Перед каждым основным вызовом выполняется отдельный `2+2` preflight с жёстким
лимитом 300 секунд; failed/empty/timeout пропускает модель без запуска Hermes.
После failed main-route накопленные правки не сбрасываются: следующая модель
получает workspace, `harness-state` и ограниченный redacted handoff. Сабагенты
читают тот же `model_chain.json` и идут в том же порядке fallback, но используют
таймаут конкретного subagent-запроса, а не многочасовой main timeout.

Сумма model calls — **330 минут** (6 × 55); шесть preflight по 300 секунд
добавляют до 30 минут, итого **360 минут до setup/verify**. Общий мягкий бюджет
`HARNESS_CHAIN_BUDGET_SECONDS=19800` (330 мин) останавливает цепочку до
следующего маршрута, сохраняя partial. GitHub-hosted job принудительно ограничен
360 минутами, поэтому `work/notify` обязан очистить `harness:active` и при таком
принудительном завершении. Core watchdog по умолчанию равен **450 минутам** и
служит резервом на потерянный notify, а не способом продлить GitHub job. При
изменении chain или общего timeout work согласуйте `WATCHDOG_MINUTES` в core.

## Живой статус задачи

`<!-- harness-progress v1 -->` — один обновляемый комментарий в issue, который
показывает текущий этап конвейера (очередь → dispatch → агент → патч → verify →
PR → внешняя проверка → merge → итог). Обновляется dispatch'ом, work/notify и
core/publish; детали короткие и проходят редукцию секретов. Каждый upsert ставит
`heartbeat_at`; `core/health` обновляет тот же комментарий для активного агента.
State-комментарий `<!-- harness-state v1 -->` по-прежнему отдельный — это план
итераций; краткая summary между `harness-summary`-маркерами живёт в теле issue.
Оба state-upsert выполняются через одну реализацию и не подписаны на
`issues:edited`, поэтому обновление summary не создаёт цикл запусков.

## Пакет A/B и бюджет проб

Пакет A/B — серия «проб» на свежих held-out issue: прогоны с одного base SHA в
режимах `baseline`/`playbook`/`retrieved` (`memory_mode` в `work/agent`;
фактический режим прогона пишется в `memory.json`). Пробой считается только
экспериментальный режим (`playbook`/`retrieved`): baseline/shadow прогоны не
тратят бюджет пакета.

Как считать и гейтить (P-H2.6):

- Артефакты пакета выгружаются в один каталог: подкаталог на прогон с
  `meta.json`, `memory.json` и `usage*.json` — тот же формат, что у
  `fah-shell/scripts/ab_report.py` (скрипт живёт в `fah-shell`, не в core).
- `python3 fah-shell/scripts/probe_budget.py --artifacts DIR [--budget N]`
  считает пробы (режим из `derive_mode` ∈ {playbook, retrieved}), суммирует
  стоимость из `usage*.json` (`scripts/usage.aggregate`) и печатает строку
  «проб: N, стоимость: $X, бюджет: Y, остаток: Z».
- Бюджет — максимум проб на пакет (не на issue): `--budget N` или repo
  variable `HARNESS_PROBE_BUDGET` в harness-core (читается через GH_TOKEN;
  `--repo` переопределяет репозиторий). Fail-closed: нет ни флага, ни
  переменной (нет токена, 404, значение не число) — явная ошибка и exit 2;
  скрипт никогда не подразумевает «бюджет 0» и «без лимита».
- Коды выхода: 0 — в бюджете; 1 — превышен (таблица с пробами/стоимостью/
  остатком печатается в обоих случаях); 2 — ошибка конфигурации/входа.

При исчерпании бюджета оператор не запускает новые пробы: вывод добирается из
уже собранных артефактов (`fah-shell/scripts/ab_report.py` по тем же
каталогам), фактическая стоимость пакета и новое значение бюджета
фиксируются в HARNESS2_RECURSION_PLAN.md. Скрипт — гейт отчётности рядом с
`ab_report` в `fah-shell`: он не трогает и не блокирует ядро dispatch.

## Мета-редактор харнеса

`core / harness-edit` — доверенный PR-only процесс для точечной правки
компонента по опубликованному уроку (`core/scripts/harness_edit.py`). Workflow
запускается вручную (`workflow_dispatch`) или доверенным
`repository_dispatch` (`event_type=harness-edit`). Он читает `harness-work` из
repo variable `HARNESS_WORK_REPO`; вход — `lesson_id`, `component` и либо
`patch_file`, либо inline unified diff.

Урок-источник берётся только из `work/memory/published.json`: PR body содержит
его `id` и `source_run`. Diff проходит fail-closed guard до push/PR:

- изменяется ровно один файл;
- файл обязан совпадать с выбранным компонентом;
- файл уже существует и является обычным tracked text-файлом;
- `git apply --check --index` и последующая проверка индекса должны пройти.

Компонентная карта P-H2.5 (`COMPONENT_FILES` в `harness_edit.py`):

| Компонент | Файл в workspace | Мета-редактор | Кто владеет изменением |
|---|---|---:|---|
| system prompt + subagent protocol | `work/scripts/prompt.md` | да | `core / harness-edit`, PR-only |
| rules/playbook | `work/memory/playbook.md` | да | `core / harness-edit`, PR-only |
| memory snapshot | `work/memory/published.json` | нет | только `core / lessons` publish |
| experience index | `work/memory/EXPERIENCE.md` | нет | только `core / lessons` publish |
| model chain | `work/scripts/model_chain.json` | нет | только оператор |
| guard/publish/targets/workflows | `core/guard/**`, `core/publish/**`, `core/targets/**`, `core/.github/**` | нет | вне досягаемости редактора |

На успешном guard создаётся ветка и PR в `harness-work` с label
`harness:meta-edit`. Этот компонент **не merge'ит PR**: независимый ревьюер и
доверенный merger живут вне `core`; merge выполняется только отдельным
процессом после ревью и всех его гейтов.

## Хроника, интеграции и гигиена (P4 / A6)

- **Хроника** — лист `fah-chronicle` (Pages,
  https://free-autonomy-harness.github.io/fah-chronicle/ — канонический URL,
  не `harness-chronicle`): `core / chronicle` собирает
  факты дня (`YYYY-MM/YYYY-MM-DD.md`) и сайт `index.html`. Анкоры сайта —
  стабильный контракт для карточки P4.7 и консоли: `#r-<alias>` (секция
  репозитория), `#d-<alias>-<YYYY-MM-DD>` (карточка дня). Формат v2 (P4.6,
  CV131): факты группируются по репозиториям → внутри по дням; задачи — по
  событиям issue (создана / взята в работу / PR / закрыта) с блоком
  «Сделано/Проверено/Осталось», плюс провалы и вердикты тест-юзера; фонового
  шума (прогоны Actions, дайджест, health, dispatch-кики) нет вообще —
  App-токен хроники не просит `actions: read`. Автономный режим (CV121):
  часовой cron + `workflow_run` после `core / daily` и `core / publish`;
  `sync --merge` мержит свой PR сам. A6-аудит встраивается автоматически
  (секция файла дня + карточка сайта, CV134).
- **Интеграции** — лист `harness-integrations` (CV132): `repository_dispatch`
  `harness-event` из `work / notify` и `core / daily` → коннекторы (Telegram и
  др.), fail-soft; падение интеграции не влияет на цикл задач. Telegram по
  решению владельца — мини-ап (сайт хроники), секреты бота опциональны.
- **Гигиена ishью** (CV133): `core / issues-cleanup` сам закрывает хлам —
  A/B-эксперименты по возрасту от `created_at`, `harness:failed`/`harness:dry-run`
  по давности без активности, ishью с удалённым target-репо; каждое закрытие —
  комментарий-причина + `harness:archive`; дневник и активные не трогаются.
- **Аудит A6** (CV134): `core/scripts/audit_autonomy.py` — 7 дней дневника,
  0 cap-нарушений и 0 kernel-push вне PR (PASS 2026-12-09, `audit-autonomy.md`).

## Границы

- Патч применяется в чистый clone на base SHA; рабочее дерево агента копируется
  без `.git`.
- `guard/`, `verify/`, `publish/`, `.github/`, `targets/`, dispatch/publish scripts,
  `scripts/common.py` — kernel core: PR + ручной approve.
- Остальной core (docs, tests, helpers) может мержиться автоматически.
- Verify всегда берёт манифест из base-версии core, не из патча.

## Dry-run

`HARNESS_DRY_RUN=true` (repo variable core) доводит прогон до PR и status, но не
мержит и не закрывает issue. Используется в phase 0.
