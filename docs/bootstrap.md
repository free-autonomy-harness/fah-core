# Bootstrap

Пошаговая установка harness. Все имена ниже — дефолтные; если репозитории
называются иначе, поправьте `core/targets/*.yml` и repo variables.

## 1. Репозитории

Создайте репозитории (private или public):

- `fah-core` — диспетчер, проверки, publish;
- `fah-work` — worker и model chain;
- `fah-verify` — отдельный внешний проверяющий `external / verify`;
- `fah-manage-settings` — доверенные workflow'ы управления репо и правами.

(Это имена после rename: прежние `harness-core`/`harness-work`/`harness-verify`/
`manage-settings` на GitHub редиректят на `fah-*`.)

Target-репозитории (например, `fain`) не создаются вручную: их
создаёт `manage / repo-new` (`mode=create`) по задаче, манифест —
`core/targets/<alias>.yml`. Репозитории должны иметь ветку `main`.

## 2. GitHub App `free-autonomy-harness-bot`

Settings -> Developer settings -> GitHub Apps -> New GitHub App.

- Homepage URL: любой (например, `https://github.com/OWNER/fah-core`).
- Webhook: выключен.
- Repository permissions:
  - Contents: Read and write
  - Pull requests: Read and write
  - Issues: Read and write
  - Commit statuses: Read and write
  - Checks: Read and write (write нужен ревьюеру мета-редактора — check run
    `meta-review`; живой факт 2026-12-08: с read токен ревьюера не создавался)
  - Actions: Read and write
  - Secrets: Read and write
  - Variables: Read and write (отдельное право `actions_variables`; именно оно
    даёт доступ к `HARNESS_PAUSED`, `HARNESS_DRY_RUN`, `HARNESS_FAILURES`)
  - Workflows: Read and write (нужно для kernel PR, меняющих `.github/workflows`)
  - Metadata: Read-only
- Install App на все репозитории организации (2026-12-08 — App установлен на
  все репо, включая новые `fain` (тогда ещё `harness-fain`),
  `fah-chronicle` — тогда `harness-chronicle`).

Сгенерируйте private key. `APP_ID` и `APP_PRIVATE_KEY` удобнее сделать
организационными secrets с видимостью **All repositories** — тогда их видят
все репозитории организации, включая `fah-verify`. Если secrets локальные,
добавьте их минимум в `fah-core`, `fah-work` и `fah-verify`:

- `APP_ID`
- `APP_PRIVATE_KEY` (содержимое `.pem`, полный PEM с реальными переносами строк; задать через `gh secret set APP_PRIVATE_KEY < key.pem`)

Имя приложения не влияет на аутентификацию: `actions/create-github-app-token`
использует только `APP_ID` и приватный ключ. Оно нужно лишь для атрибуции
коммитов. Бот-пользователь приложения — `free-autonomy-harness-bot[bot]`
(user ID `361107743`), поэтому author коммитов в `publish/apply.py` должен быть
`free-autonomy-harness-bot[bot] <361107743+free-autonomy-harness-bot[bot]@users.noreply.github.com>`.

Если `core / dispatch` падает на шаге `GitHub App token` с `Invalid keyData`,
секрет `APP_PRIVATE_KEY` содержит некорректный PEM. Убедитесь, что это полное
содержимое `.pem` (включая строки `BEGIN`/`END`) с реальными переносами строк,
без кавычек и экранированных `\n`, и что секрет задан в том же репозитории, где
запускается workflow. Проверить файл локально можно так:

```bash
openssl pkey -in key.pem -noout -check
gh secret set APP_PRIVATE_KEY < key.pem --repo OWNER/fah-core
gh secret set APP_PRIVATE_KEY < key.pem --repo OWNER/fah-work
gh secret set APP_PRIVATE_KEY < key.pem --repo OWNER/fah-verify
```

## 3. Secrets и variables

В `fah-work` -> Settings -> Secrets and variables -> Actions:

Secrets:

- `NVIDIA_API_KEY` — один ключ для всех пяти маршрутов NVIDIA из
  `work/scripts/model_chain.json` (Kimi, Mistral, GLM, MiniMax, Nemotron).

Variables (опционально):

- `HERMES_IMAGE` — digest образа; по умолчанию
  `nousresearch/hermes-agent@sha256:ef0650d523ee1b5ab32c779acabc446d9936869a9932591553688a62bcf0c42f`.
- `HERMES_SMOKE_TIMEOUT_SECONDS` — таймаут быстрого preflight в `check-models`
  (по умолчанию 300 сек). Не влияет на рабочие таймауты маршрутов.
- `HERMES_DISABLED_ROUTES` — создаётся автоматически гейтом `check-models`
  (упавшие маршруты, которые `work / agent` пропустит в этом прогоне).
- `HARNESS_CORE_REPO` — `OWNER/fah-core` (для `work/notify`).
- `HARNESS_WORK_REPO` — `OWNER/fah-work` (для `core/dispatch`).

В `fah-core` variables:

- `HARNESS_WORK_REPO` — `OWNER/fah-work`.
- `HARNESS_VERIFY_REPO` — `OWNER/fah-verify`; без него внешняя проверка не
  dispatch'ится и не требуется перед merge.
- `HARNESS_DRY_RUN` — `true` для phase 0, потом `false`; `core/publish` с
  `force_merge=true` обходит её по запросу оператора.
- `HARNESS_PAUSED` и `HARNESS_FAILURES` создаются автоматически.
- `WATCHDOG_MINUTES` (опционально) — override core watchdog; без переменной 450
  минут. Меняйте при изменении суммарного timeout work/model chain.

## 4. Labels

В `fah-core`:

```bash
GH_TOKEN=<token> python scripts/bootstrap_labels.py --repo OWNER/fah-core
```

Или создайте вручную:

| Label | Назначение |
|---|---|
| `harness:task` | открытая задача |
| `harness:active` | взята в работу |
| `harness:failed` | была ошибка |
| `harness:blocked` | вторая ошибка, не брать |
| `harness:done` | закрыта |
| `harness:needs-approval` | kernel PR ждёт approve |
| `harness:needs-labels` | guard ждёт `allow-deps` / `allow-tests` |
| `harness:dry-run` | PR создан без merge |
| `harness:continue` | незавершённая итерация в очереди на следующий прогон |
| `harness:publish` | повтор publish для существующего PR |
| `allow-tests` | разрешить менять tests |
| `allow-deps` | разрешить менять зависимости |
| `allow-assets` | разрешить бинарные ассеты в `assets/` (≤ 1 МБ) |
| `target:fain` | target fain (`fain`) |
| `target:console` | target console (`fah-console`) |
| `target:core` | target core |

## 5. Branch protection

Для `fah-core` и target-репо (например, `fain`):

- Require a pull request before merging.
- Require status checks:
  - `harness/verify` (commit status от `core/publish`);
  - `external/verify` (commit status от `fah-verify`);
  - для `fah-core` ещё `test` — это **имя job** в `.github/workflows/ci.yml`,
    а не имя workflow `ci`.
- «Require branches to be up to date» можно не включать: harness не делает update-branch.
- Allow squash merging; merge commit и rebase можно выключить.
- Restrict direct pushes (включить branch protection / ruleset).
- Не требовать approvals: PR создаёт bot, approve будет только для kernel.
- Не включать «Require signed commits»: bot-коммиты не подписаны.

Для `fah-work`: PR + `test`, direct push запрещён. Для `fah-verify`:
PR + `verify` (имя job в `verify.yml`).

Важно: branch protection не должна требовать `harness/verify` на `fah-work`.

Настройки применяет `manage / settings` из `fah-manage-settings/settings.yml` — там
же находятся актуальные списки required checks. `enforce_admins: false` означает,
что администраторы GitHub всё же могут обойти protection: это осознанный компромисс,
не «полный запрет direct push».

## 6. Первый push

```bash
cd core && git init -b main && git add -A && git commit -m "core: phase 0-2 skeleton"
git remote add origin git@github.com:free-autonomy-harness/fah-core.git && git push -u origin main

cd ../work && git init -b main && git add -A && git commit -m "work: hermes model chain"
git remote add origin git@github.com:free-autonomy-harness/fah-work.git && git push -u origin main

cd ../verify && git init -b main && git add -A && git commit -m "verify: external verifier"
git remote add origin git@github.com:free-autonomy-harness/fah-verify.git && git push -u origin main
```

Сначала запушьте `verify` и создайте target-репо: `core/dispatch` читает
base SHA из target, а `external/verify` — из verify.

## 7. Smoke моделей

В `fah-work` запустите `work / check-models` (workflow_dispatch). Должны
пройти шесть маршрутов в порядке `model_chain.json` (chain v2, 2026-12-07):
Kimi K3.1 Pro, GLM 5.3 Flash, MiniMax M3.1 Flash, Inkling 2 Small,
Mistral Large 4, Nemotron Super VL 120B A12B. У каждого
маршрута timeout 3300 с; расчёт общего бюджета цепочки и резервного core
watchdog описан в `docs/architecture.md`.

## 8. Phase 0: dry-run

1. `HARNESS_DRY_RUN=true` в `fah-core`.
2. Создайте issue (target можно не задавать — авто-triage определит его по
   тексту задачи, CV144; `[<alias>]` в title или лейбл `target:<alias>` —
   явный override):
   - title: `[<alias>] Add README`
   - labels: `harness:task`, `target:<alias>`
   - body:
     ```
     Details: Create README.md with project name and how to run.
     Done when: README.md exists and is not empty.
     Constraints: Only README.md.
     ```
3. Запустите `core / dispatch` вручную.
4. Проверьте цепочку: `work / agent` -> `work / notify` -> `core / publish`.
5. В issue появится PR и комментарий `Dry-run`; merge не произойдёт.
6. Проверьте патч и лог. Если всё ок — `HARNESS_DRY_RUN=false`, закройте
   dry-run issue или создайте новую задачу.

## 9. Phase 1: первый merge

С `HARNESS_DRY_RUN=false` создайте ту же задачу. Ожидаемый результат:

- PR в target-репо (`fain` или ваш alias) с `README.md`;
- status `harness/verify` = success;
- squash merge;
- issue закрыт с `harness:done`.

Повторите 3 раза, чтобы проверить стабильность.

## 10. Проверка предохранителей

- Создайте задачу, которая меняет `.env` — guard должен отклонить.
- Создайте core-задачу, меняющую `guard/rules.yml` — PR должен получить
  `harness:needs-approval` и не мержиться.
- Две ошибки в одной issue -> `harness:blocked` только у неё; третья ошибка
  той же issue -> `HARNESS_PAUSED=true`; `core / resume` снимает паузу и
  обнуляет per-issue счётчики.
