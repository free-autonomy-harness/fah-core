# Security

## Модель прав

- GitHub App `free-autonomy-harness-bot`, не PAT. Токены downscope по job через
  `actions/create-github-app-token`.
- `work/agent`: `contents:read`; контейнер не получает GitHub-токен.
- `work/notify`: только dispatch `core/publish`.
- `core/publish`: единственный write/merge.
- Branch protection: PR + `harness/verify` + `external/verify` + родной CI + squash,
  direct push запрещён. Внешний проверяющий живёт в отдельном `harness-verify`.
- App permissions: Contents RW, PR RW, Issues RW, Statuses RW, Checks R,
  Actions RW, Secrets RW, Variables RW (переменные Actions `HARNESS_*` идут под
  отдельным правом `Variables`, не под `Actions` и не под `Secrets`),
  Workflows RW (для kernel PR), Metadata R.

## Кто может запускать агента

`core / dispatch` и `manage / settings` берут в работу только issue в
`harness-core` с лейблом `harness:task`, созданные `OWNER`, `MEMBER`,
`COLLABORATOR` или `CONTRIBUTOR` (то есть у кого уже были принятые коммиты).
Отдельно допускаются только явно перечисленные боты harness
(`TRUSTED_BOT_AUTHORS` + `HARNESS_TRUSTED_BOTS`): тест-юзер и Manage App
создают задачи со своими installation-токенами и имеют `author_association=NONE`.
Чужие issue с этим лейблом отклоняются: queue-label снимается,
ставится `harness:failed` и пишется комментарий. Шаблон issue не вешает
`harness:task` автоматически — его ставит поддерживающий после проверки.
Команды `/harness …` в issue_comment дополнительно требуют ту же доверенную
`author_association` комментария и не выполняются для PR. Bot/Bot-login (включая
собственные progress/state comments) игнорируются на уровне workflow и parser,
поэтому автоматический комментарий не запускает новый dispatch. Retry через task
или `/harness retry` снимает failed, но не обходит active/blocked/done.

## Патч

- Одноразовый clone target на base SHA.
- Рабочее дерево копируется без `.git`; hooks/external diff не участвуют.
- `git add -A; git diff --cached --binary`.
- Guard:
  - deny `.env`, `.env.*`, `*.pem`, `*.key`, `id_*`; шаблоны
    `.env.example`/`.env.sample`/`.env.template` разрешены (без реальных
    значений — их всё равно проверяют pattern-ы и gitleaks);
  - deny `.github/workflows/**` в target (в core — kernel approval);
  - deny сгенерированных каталогов: `node_modules/`, `dist/`, `build/`,
    `coverage/`, `.next/`, `.turbo/`, `*.map`; они же исключаются из патча
    на стороне worker (rsync);
  - deny клиентских секретов в добавленных строках: `import.meta.env.*KEY`,
    `VITE_*_KEY/TOKEN/SECRET`, `process.env.*KEY` и т.п.;
  - tests/deps только с `allow-tests`/`allow-deps` (tests в core разрешены);
    для sandbox `allow-deps`/`allow-assets` приходят из `auto_labels` манифеста
    и не требуют ручного лейбла (лимиты и скан секретов сохраняются).
    Отказ только из-за нехватки этих лейблов — мягкий: issue получает
    `harness:needs-labels` и комментарий с `run_id` для повтора publish,
    счётчик ошибок и `HARNESS_PAUSED` не трогаются;
  - symlinks, submodules, binary, файлы > 1 МБ; исключение — `assets/*.png/jpg/jpeg/webp/gif`
    с лейблом `allow-assets` и лимитом 1 МБ;
  - max 300 файлов / 2 МБ патча / 20k строк;
  - gitleaks только по добавленным строкам staged diff (`--pipe`, v8.30.1 в publish/verify-pr workflows);
- gitleaks в `work/agent` (ранний скан workspace до artifact);
  - kernel paths core -> `requires_approval`: publish dispatch'ит независимый AI-review
    (`meta-review` в harness-verify) и `manage / kernel-merge` (`manage-settings`) —
    merge только при зелёных гейтах (вердикт App ревьюера, `harness/verify` +
    `external/verify` + нативный `test`, без immune-путей `manage-settings/`/`verify/`,
    kill switches `HARNESS_META_EDIT_PAUSE`/`HARNESS_PAUSED` выключены); при недоступности
    контура — fallback на `harness:needs-approval`. Выключатель: `HARNESS_KERNEL_AUTO_MERGE=false`.

## Ключи моделей

- Ключи лежат только в GitHub Secrets `harness-work`.
- Wrapper передаёт в контейнер только ключ текущего маршрута через env-file
  mode 0600; файл удаляется после запуска.
- В логах ключи редактируются.
- **Egress allowlist**: контейнер запускается с `--cap-add=NET_ADMIN,NET_RAW`
  и кастомным entrypoint (`work/scripts/egress-allowlist.sh`), который
  настраивает iptables/ip6tables: default DROP OUTPUT (IPv4 и IPv6), разрешены
  только ESTABLISHED/RELATED, loopback, DNS (UDP/TCP 53), HTTP (80) и HTTPS (443)
  к API провайдеров и источникам легальных ассетов:
  - NVIDIA NIM: `integrate.api.nvidia.com` (все модели идут сюда)
  Плюс `models.dev` (метаданные провайдеров), `registry.npmjs.org`,
  `pypi.org`, `files.pythonhosted.org` для зависимостей.

## Проверки

- Verify запускается в отдельной копии дерева, чтобы тесты не попали в патч.
- Команды verify берутся из `core/targets/<alias>.yml`; они же передаются агенту
  в prompt как «реальные проверки». Текстовый self-report агента ничего не
  подтверждает — харнес верит только exit code этих команд.
- Внешний `external / verify` применяет патч к `base_sha` из артефакта (не к head,
  где патч уже закоммичен), гонит `verify/checks.yml` и ставит статус на head PR.
- Post-merge verify идёт на main; ошибка -> revert PR.
- Per-issue failures: 2 ошибки в одной issue -> `harness:blocked` только у неё;
  глобальная pause — на 3-й ошибке той же issue. Ошибка одной задачи не
  блокирует соседнюю.
- Kernel PR требуют ручного merge; CODEOWNERS дублирует это на уровне GitHub.

## Итерации

- Последний state-комментарий `<!-- harness-state v1 -->` — единственный источник
  плана для следующего прогона. Publish публикует его и при `finished=true`.
- `finished: true` при незавершённом `next` — противоречие, которое больше не
  должно попадать в патч незамеченным: промпт явно запрещает так писать.
- Жёсткого лимита «7 итераций» больше нет: продолжение — `harness:continue`,
  декомпозиция — саб-ишью. Запасной технический предохранитель
  `HARNESS_MAX_CONTINUES_PER_ISSUE` не является продуктовым лимитом задачи.

## TODO

- [x] gitleaks в `work/agent` (ранний скан workspace).
- [x] egress allowlist для контейнера (iptables в entrypoint).
- [ ] phase 3: подпись/аттестация артефактов, если понадобится.
