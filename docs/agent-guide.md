# Справочник агента: fah-core

Компактный рабочий справочник для агента и субагента, который работает в
`fah-core` — диспетчере и единственном write/merge-узле харнеса. Актуальные
имена инфраструктуры — `fah-*`; на GitHub часть репо ещё под старыми `harness-*`
(переименование CV156, выполняется вне активных agent/publish прогонов).

## Имена репо (fah-*)

| Назначение | Новое имя | На GitHub сейчас | Роль |
|---|---|---|---|
| Диспетчер / очередь / publish | `fah-core` | `harness-core` | этот репо: issues = задачи, dispatch, guard/verify, PR, merge, deploy |
| Воркер / агент | `fah-work` | `harness-work` | модель в Docker, патч артефактом |
| Внешний проверяющий | `fah-verify` | `fah-verify` | `external/verify`, meta-review (AI-ревьюер) |
| Настройки GitHub | `fah-manage-settings` | `fah-manage-settings` | protection, Pages, trusted merge, repo-new |
| Веб-консоль | `fah-console` | `harness-console` | дашборд владельца |
| Шина модулей | `fah-connection` | `fah-connection` | модули через `modules.json`, без правок ядра |
| Хроника | `fah-chronicle` | `fah-chronicle` | публичная хроника на Pages |
| Пользовательский проект | `fain` | `fain` | **не переименовывается** |

`fain` — пользовательский проект, не править руками. `sandbox`/`lab` — удалены
2026-12-09; манифесты `targets/sandbox.yml`/`targets/lab.yml` остались
архивными (`enabled: false`) только как фикстуры тестов.

## Манифесты и workflow (где что лежит)

- `core/targets/<alias>.yml` — манифест целевого проекта (`fain.yml`,
  `console.yml` в проде; `sandbox.yml`/`lab.yml` архивные).
- `core/guard/rules.yml` — правила проверки патча (запрещённые пути, секреты,
  лимиты, `allow-tests`/`allow-deps`/`allow-assets`).
- `core/scripts/dispatch.py` — `core / dispatch`: очередь `harness:task`,
  triage target, запуск `work/agent`, watchdog.
- `core/publish/run.py` — `core / publish`: prepare → clone → apply → guard →
  verify → PR → проверки → merge → deploy.
- `core/scripts/daily.py` — `core / daily`: дневной цикл, дайджест, тест-юзер,
  backlog → task (кап 1/день/проект).
- `core/scripts/resume.py` — `core / resume`: снять паузу, вернуть failed/blocked в очередь.
- `core/.github/workflows/` — dispatch.yml, publish.yml, daily.yml, health.yml, lessons.yml,
  target-register.yml, ab-batch.yml.

## Verify mode (site|app|python|bot) #87

Поле манифеста target `mode: site|app|python|bot`. Порядок разрешения режима:
1. явный `mode:` — приоритет;
2. `profile:` / `profiles:` — алиасы на режимы: `static-site → site`, `node-app` / `node-vite → app`;
3. автодетект по содержимому checkout'а (бот-маркеры → python → app → site).
Неизвестный mode/profile — fail-closed ошибка (падающая проверка, не silent skip).
site/app переиспользуют текущие проверки; python и bot — compile/tests/артефакты/безопасные
секреты без внешних сервисов. Во внешнем verify (`fah-verify`) `checks.yml` — секция `modes:`.

## Регистрация target после create_repo #88

После `triage create_repo` (задача требует новый репо) цепочка:
1. `_triage_create_repo` — гейты (`HARNESS_AUTOCREATE_REPOS=1`, дневной кэп `HARNESS_AUTOCREATE_DAILY`,
   валидное имя `<slug>` по `AUTO_SLUG_RE` (`^[a-z0-9][a-z0-9-]{1,30}$`)), доверенный workflow
   `manage / repo-new` создаёт репо, ставит лейбл `harness:autocreated`. `build_repo_name` принимает
   произвольные имена без принудительного `harness-` префикса: `oauth-worker`, `fah-xyz`,
   `harness-xyz` — как есть; `alias = repo_name` (полное имя как есть).
2. Авто-регистрация target — clarify **не нужен**: workflow `.github/workflows/target-register.yml`
   открывает PR с `targets/<alias>.yml`, а repo variable `HARNESS_TARGET_<ALIAS>` (JSON манифеста)
   работает мостом до merge.
3. `load_target` читает **файл первыми**, переменную — только если файла ещё нет (файл
   приоритетнее переменной).
4. При 404 target-репо (репо ещё создаётся асинхронно) issue **откладывается** (`deferred`) — не
   `failed`; следующий dispatch подхватит после создания репо.

**Правило ишью создания репо:** title должен содержать фразу создания («создай репо <имя>»,
«new repo <имя>») **БЕЗ `[alias]` скобок** — иначе dispatch берёт target из скобок и падает на
несуществующем репо. Имя извлекается детерминированно (`extract_create_repo_name`): из markdown-кода,
кавычек или голого slug после фразы создания; модель не зовётся.

## Лейблы и FSM

| Лейбл | Значение |
|---|---|
| `harness:task` | в очереди, ждёт dispatch |
| `harness:active` | взята в работу; повторный агент не запустится |
| `harness:continue` | следующая итерация многошаговой задачи |
| `harness:failed` | пайплайн остановлен, ничего не смерджено; `/harness retry` |
| `harness:blocked` | 2 ошибки подряд в этой issue; разбор + `core / resume` |
| `harness:give-up` | агент явно «сдался» по нетранзиентной причине (причина в issue); слот свободен, PR не мержится, retry без снятия лейбла запрещён |
| `harness:backlog` | идея, не в работе (продвигается 1/день/проект) |
| `harness:done` | закрыта после merge; финал «Сделано / Проверено / Осталось» |
| `harness:dry-run` | PR без merge (per-issue: лейбл → всегда dry-run; `HARNESS_DRY_RUN_ALL=true` → все; `HARNESS_DRY_RUN=true` → только A/B `<!-- ab-pair:`, иначе live) |
| `harness:needs-approval` | kernel PR ждёт approve (fallback; обычно авто-merge контуром) |
| `harness:needs-labels` | guard ждёт `allow-deps` / `allow-tests` |
| `harness:publish` | повтор publish для существующего PR |
| `target:<alias>` | целевой проект (ручной override авто-triage) |

FSM: `task` → `active` → (publish/done) или `failed` → `blocked` (2 ошибки) →
`resume` возвращает в `task`. `continue` — для итераций. Ручной retry снимает
`failed`, но не `blocked`/`give-up`. Глобальная пауза `HARNESS_PAUSED=true`
останавливает dispatch.

## Sub-issues / родитель целевого репо (миграция применена)

Один родитель на target — `founding_issue` (console #48, fain #25); лейбл
`harness:project` — umbrella, не dispatch'ится. 9 issues линковано
(#66/#68/#75/#77/#81/#91 → #48; #79/#85/#86 → #25). Маркер
`Родитель: <core_repo>#N` в body + native sub_issues API. Новые issues —
авто-линковка в dispatch (реализует GLM).
`scripts/migrate_project_parents.py` — dry-run по умолчанию, `--apply` для линковки.

## Статус на 2026-12-12

- #65 — PR#6 merged, issue done (дедлок-фикс подтверждён).
- #78 закрыт (fain news + self-kick live).

## Dry-run / live (per-issue, см. `compute_issue_dry_run` в `core/publish/run.py`)

Порядок (по приоритету):
1. `FORCE_MERGE` → всегда live (выключает любой dry-run).
2. Лейбл `harness:dry-run` на issue → всегда dry-run (оператор/ab_batch маркирует).
3. `HARNESS_DRY_RUN_ALL=true` → все issue dry-run (явный глобальный режим, opt-in).
4. `HARNESS_DRY_RUN=true` **и** `is_ab_pair(issue)` — маркер `<!-- ab-pair:` в теле — → dry-run только A/B-issues. Обычная задача при переменной=true идёт LIVE (merge): батч не ломает обычный PR (#66 PR#7).
5. Иначе → live (обычная задача мержится).

- Живой прогон: merge → deploy → `verify-live` (`external/verify` на `live_url`) → `harness:done`.
- `HARNESS_DRY_RUN=true` только на время A/B-эксперимента, сразу вернуть `false`. После батча проверьте: `HARNESS_DRY_RUN=false` (core), `HERMES_DISABLED_ROUTES=none` (work; restore в finally, но проверять).
- Для явного «всё dry-run» — `HARNESS_DRY_RUN_ALL=true`. Для принудительного merge — `FORCE_MERGE`.
- Dry-run PR не считается выполненной задачей.
- Для одного осознанного merge — `core / publish` с `force_merge=true`. `core / resume` сбрасывает `HARNESS_DRY_RUN=false` глобально.

## A/B памяти (P1.3 / P1.4)

- 3 пары held-out issue 18–23 (`<!-- ab-pair:pairN -->`), базовый SHA `fa49ca0`,
  режимы `baseline` / `retrieved`, dry-run; все 6 прогонов success,
  PR `sandbox#17–#22` без merge.
- `pair11` (pair11=46:47) **ещё не завершён** — ждёт свободный слот.
- 50 пар **не достигнуты**; retrieved по умолчанию выключен до ≥10 пар и вердикта
  владельца (P1.4).
- `work / agent` input `memory_mode=baseline|shadow|playbook|retrieved`;
  обычная очередь — `shadow` (prompt без изменений).

## Guard / безопасность

- Guard проверяет патч до PR: запрещённые пути (`.env`, ключи, workflows в
  target, `node_modules`/`dist`/build и т.п.), клиентские секреты в добавленных
  строках, лимиты (300 файлов / 2 МБ патча / 20k строк / 1 МБ файл),
  `allow-tests`/`allow-deps` для тестов/зависимостей, `allow-assets` для ассетов.
- Kernel-пути core (`guard/`, `publish/`, `verify/`, `.github/`, `targets/`,
  `scripts/common.py`) → `requires_approval`. Ручной merge не норма: авто-merge
  заменён контуром независимого AI-review (`verify / meta-review`) + trusted
  merge (`manage / kernel-merge`).
- Imмунные пути: `manage-settings/` и `verify/` — агент не может трогать.
- Серверный OAuth и event-store в target **ещё в работе** (не готовы).
- Gemini заменён на одну `NVIDIA_API_KEY` (CV148).

## Kernel auto-merge

- `core/publish` при `requires_approval` dispatch'ит `meta-review` (fah-verify)
  и `manage / kernel-merge` (manage-settings).
- Гейты: `meta-review` = `success` на head SHA; `harness/verify` +
  `external/verify` + нативный `test` = success; без immune-путей; kill
  switches `HARNESS_META_EDIT_PAUSE` / `HARNESS_PAUSED` выключены; multi-file PR
  разрешён.
- Контур недоступен → `harness:needs-approval` (ручной merge как fallback).

## OAuth-worker (fah-oauth-worker) #166

#166 `oauth-worker` — triage create_repo штатно: мусорный oauth-worker удалён
(`repo-new mode=delete`), PR#167 закрыт, variable удалена. Отдельный репо
`fah-oauth-worker` — Cloudflare Worker для code-exchange OAuth; секрет
хранится только в воркере. Агент пишет `worker.js` + `wrangler.toml`;
deploy — владелец.

## freellmapi (opt-in `llm: freellmapi`)

Публичный HTTPS endpoint (не localhost — агенты на GitHub runners): VPS/Fly.io/Render
или Cloudflare Tunnel на `localhost:3001`. Поддержка `HERMES_BASE_URL` + маркер —
реализует Inkling.

## Dispatch: самопробуждение без cron #78

Health (`core / health`) будит `core / dispatch` через явный API-kick, а не
`workflow_run`-триггер (health уже слушает завершение dispatch — взаимная пара
workflow_run зациклила бы события). Предохранители:
- анти-цикл: если health запущен `workflow_run` от `core / dispatch` → `exit 0`, кик не шлёт;
- guard от дублей: если прогон dispatch уже `queued`/`in_progress` — кик не шлёт;
- кап: не чаще одного кика за `DISPATCH_KICK_MINUTES` (по умолчанию 15 мин, repo variable).
Любая ошибка API — лог и `exit 0`; health никогда не падает из-за кика.

## ab-batch: ожидание слота и TTL токена

Ожидание свободного слота — отдельный шаг workflow **до** выдачи App-токена и без него:
`ab_batch.py --wait-only` на `GITHUB_TOKEN` (issues: read). App-токен выпускается после
ожидания, поэтому его TTL (1 ч) покрывает только активную фазу (preflight → set variables →
dispatch/poll → restore).
- guard: `slot_wait_seconds > 2700` (45 мин) → `::warning::` в лог и `report.warnings`;
- 401 во время poll/restore → явная ошибка «GitHub token expired (TTL 1h)…»; restore
  переменных повторяет попытку свежим клиентом из env, при неудаче — warning в report вместо
  тихого падения.
- `ab_batch --max-new-pairs N` (`580e2fe`) — лимит создаваемых пар (инцидент: create-issues
  создал все pair17–53, закрыто 62 + 12 лишних).

## Harness² durable lab

Запуск и сам workflow живут в `fah-shell` (`fah-shell / harness2-lab`); в core
копии нет — thin caller удалён 2026-12-19 как дубль листа.

Лаборатория живёт в `.harness-state/harness2-lab` (переопределить `HARNESS2_LAB_DIR`) — не в
`/tmp` (эфемерный). Путь приводится к абсолютному **до** `cd "$LAB_DIR"`.
Режимы `scripts/harness2_lab.sh`:
- `setup` — checkout/venv/JobBench setup (кэш dependencies);
- `check` — конфигурация без модельных вызовов;
- `run` — k=1, один домен/одна задача + judge + report (нужен `NVIDIA_API_KEY`);
- `path` — печатает разрешённые durable-пути, без сети и клонов; guard на не-clone каталог.
В CI (`fah-shell / harness2-lab`): `actions/cache` на `.harness-state/harness2-lab` (ключ по `hashFiles('scripts/harness2_lab.sh')`)
+ `actions/upload-artifact` для `runs/jb/` (персистентная копия результатов). `.gitignore`:
`.harness-state/`.

## Команды тестов (core)

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
python scripts/check_config.py    # манифесты, guard rules, workflowы
python scripts/check_docs.py      # битые ссылки, нумерация CVxx (авторитетный гейт CI)
python3 -m unittest tests.test_check_docs tests.test_report_consistency -q
```

Docs check в CI: локальный `scripts/check_docs.py` — авторитетный гейт;
дополнительно shadow-прогон того же скрипта из закреплённого checkout `fah-docs`
(fah-docs PR #17 merged; пин в `.github/workflows/ci.yml` = squash-main SHA
`cb19173a852cf5f2d3a354456b7554f5237535ae`).
Cutover: путь `guides/CAPABILITIES.md` + сортировка CVxx в реестре core, затем
снять shadow и удалить локальный скрипт.

## Запреты агента

- Не писать уроки, не править target-репо (sandbox/lab/fain) и контент-репо
  (хроника) руками, не закрывать/чистить issue напрямую, не подменять цикл
  ручными диспетчами.
- Не трогать `docs/plan/*` и `AGENTS.md` (внутренние документы сессии).
- Не делать `manage / repo-new`, не создавать `targets/*.yml` вручную — если
  можно выразить ишью, пишите ишью; triage/create_repo сделают сами.
