# Void

Void — проект типобезопасного фреймворка серверной архитектуры и общих контрактов на [Flick](https://github.com/bondiano/flick-lang). Сервер и клиент разделяют общий контракт маршрутов, запросов, ответов и ошибок; UI, рендеринг, SSR/гидратация, клиентский роутинг и базовые формы делегируются [`flick-ui`](https://github.com/bondiano/flick-ui) ([ADR-0004](docs/adr/0004-backend-and-contract-scope-over-flick-ui.md)). Целевые сборки — **Go**, **Flick VM** и **JS** (для переносимых ядер и контрактов).

**Статус: в workspace репозитория реализованы отдельные библиотечные пакеты (`0.1.0`) и интеграционный пример Conduit; остальные материалы в `docs/` — проектные предложения.** Наличие пакета в workspace не означает публикацию в реестре и не гарантирует стабильный API: публичные контракты и структура модулей могут меняться.

## Реализованные пакеты workspace

Перечисленные библиотеки входят в корневой [`flick.toml`](flick.toml) и проверяются в этом репозитории:

| Пакет | Модуль | Область | Проверяемые цели |
|---|---|---|---|
| [`packages/void-core`](packages/void-core) | `Void.Core` | Типизированные точки расширения (`Slot`, `Contribution`, `Resolved`, детерминированное поэтапное упорядочение вкладов) | VM, Go, JS (`rt`, `effect`) |
| [`packages/void-auth`](packages/void-auth) | `Void.Auth` | Ядро аутентификации (`Identity`, `Viewer`, `AuthAttempt`, `Redacted`/`SigningKey`, проверка паролей, стратегии сессий) | VM, Go, JS |
| [`packages/void-auth-jwt`](packages/void-auth-jwt) | `Void.Auth.Jwt` | Кодек HS256 JWT поверх `void-auth` | VM, Go, JS |
| [`packages/void-auth-http`](packages/void-auth-http) | `Void.Auth.Http` | Разбор HTTP-заголовка `Authorization` и проверка схем поверх `void-auth` | VM, Go, JS |
| [`packages/void-db-pg`](packages/void-db-pg) | `Void.Db.Pg` | Транзакции с откатом по доменной ошибке, общая история миграций PostgreSQL 17 | Go |
| [`packages/void-bus-pg`](packages/void-bus-pg) | `Void.Bus.Pg` | Запись события вместе с доменной сущностью, FIFO по партиции и дедупликация по подписчику | Go |
| [`packages/void-jobs-pg`](packages/void-jobs-pg) | `Void.Jobs.Pg` | Конкурентный захват задач через `SKIP LOCKED`, защита от устаревшего `LeaseToken` | Go |
| [`packages/void-auth-pg`](packages/void-auth-pg) | `Void.Auth.Throttle.Pg` | Ограничение попыток входа между экземплярами приложения | Go |
| [`packages/void-mail-http`](packages/void-mail-http) | `Void.Mail.Http` | Отправка писем через Resend HTTPS, без автоповтора при неопределённом исходе | Go |
| [`packages/void-policy`](packages/void-policy) | `Void.Policy` | Чистые политики доступа (`Policy`, `AccessDecision`, непрозрачный `Permit`) | VM, Go, JS |
| [`packages/void-rest`](packages/void-rest) | `Void.Rest` | Транспорт-независимые операции (`PathTemplate`, строгий `ParsedQuery`, `SuccessKind`, `Permit`, HTTP-адаптер `Problem` и мост к `HttpApi`) | VM, Go, JS (`rt`, `effect`) |
| [`packages/void-openapi`](packages/void-openapi) | `Void.OpenApi` | Явная публикация операций (`Publication`, `PublicationSet`), вклад через слот `Void.Core`, экспорт OpenAPI 3.1 и проверка совместимости (`Compat`) | VM, Go, JS (`rt`, `effect`) |
| [`packages/void-cli`](packages/void-cli) | `Void.Cli` | Команды пакетов, список маршрутов и построение URL по типизированной REST-операции | VM, Go, JS (`rt`, `effect`) |
| [`packages/void-dash`](packages/void-dash) | `Void.Dash` | Локальный снимок смонтированных слотов, обработчиков и политик без данных запросов | VM, Go, JS (`rt`, `effect`); HTTP — Go и JS |
| [`packages/void-dev`](packages/void-dev) | `Void.Dev` | Повторный запуск серверного сценария после готовности новой версии обработчика | VM, Go, JS (`rt`, `effect`); HTTP — Go и JS |
| [`packages/void-admin`](packages/void-admin) | `Void.Admin` | Серверные таблицы только для чтения: явная публикация, доступ по `Permit`, выбор колонок, фильтры, сортировка и пагинация без UI | VM, Go, JS (`rt`, `effect`) |
| [`packages/void-grpc`](packages/void-grpc) | `Void.Grpc` | Унарный Connect: явная публикация процедур, `POST` с `application/proto` и `Connect-Protocol-Version: 1`, лимиты декодирования и проверка прав | Ядро: VM, Go, JS (`rt`, `effect`); HTTP: Go, JS |
| [`packages/void-mcp`](packages/void-mcp) | `Void.Mcp` | Инструменты MCP только для чтения: явная публикация, фильтрация `tools/list` по правам и повторная авторизация при `tools/call` | Ядро: VM, Go, JS (`rt`, `effect`); HTTP: Go, JS |
| [`packages/void-security`](packages/void-security) | `Void.Security` | Защита браузерных записей (`OriginPolicy`, `Csrf`, `Headers`, HTTP-middleware и заголовки безопасности) | VM, Go, JS (`rt`, `effect`) |
| [`packages/void-submit-contract`](packages/void-submit-contract) | `Void.Submit.Contract` | UI-независимый контракт надёжных мутаций (4 исхода записи, непрозрачные ошибки и идентификаторы) | VM, Go, JS |
| [`packages/void-submit-core`](packages/void-submit-core) | `Void.Submit.Core` | Чистый UI-независимый MVU-протокол надёжных мутаций и сверки чтением | VM, Go, JS |
| [`packages/void-submit-ui`](packages/void-submit-ui) | `Void.Submit.Ui` | Временные браузерные привязки под pre-MVU Flick `0.5.0` (подлежат упразднению при переходе на `flick-ui` в `#57`, см. [ADR-0004](docs/adr/0004-backend-and-contract-scope-over-flick-ui.md)) | JS |

В [`examples/conduit/`](examples/conduit) находится автономное интеграционное приложение Conduit, связывающее эти пакеты (включая [сервер на Go](examples/conduit/server/README.md) и клиент на JS с приёмкой `T01`–`T12`).

### Быстрая проверка

В чистой копии репозитория сначала установите зафиксированные зависимости (`pnpm install --frozen-lockfile && just install-locked`), затем можно запустить узкую проверку отдельного пакета или полную проверку workspace:

```sh
# Узкая проверка Void.Auth на Flick VM (для Go или JS: --target go / --target js)
flick test --package void-auth --forbid-only --warnings-as-errors --target vm

# Полная проверка workspace (fmt, check, VM/Go/JS тесты, compile-fail и SQL hygiene)
just verify

# Адаптеры Go: одноразовые PostgreSQL 17 в Docker и локальный HTTP-сервер
just check-adapters
just check-adapters --only jobs-pg
```

### PostgreSQL: одна транзакция на логическую запись

Соберите миграции приложения и адаптеров в один список с постоянными возрастающими номерами. Передайте **всю историю** в `Void.Db.Pg.migrate`: у `Database.Migrate` единый журнал на базу. Не меняйте уже применённые шаги и не запускайте отдельный список с версии 1 для каждого пакета.

Внутри `Void.Db.Pg.transaction` используйте один предоставленный `Database` для доменной записи и `append`. Верните `Err` при отказе любой операции: обычный `Database.transaction` считает возвращённое значение `Err` успешным завершением. Вложенная транзакция создаёт savepoint, а не независимый коммит. При `CommitUnknown` сначала сверяйте результат по устойчивому идентификатору, не повторяйте запись вслепую. Атомарность записи в outbox не гарантирует однократное выполнение внешнего эффекта.

### Команды пакетов и локальная диагностика

```sh
flick run --project packages/void-cli --target go --entry Void.Cli.Example -- routes
flick run --project packages/void-cli --target go --entry Void.Cli.Example -- url item --path id=a/b --query tag=new
flick run --project packages/void-cli --target go --entry Void.Cli.Example -- count
```

Команда `url` печатает `/items/a%2Fb?tag=new`. Передавайте декодированные значения, не секреты. `Void.Cli.operations` принимает явный список операций. Для выбранного набора OpenAPI используйте `Void.Cli.published` и передайте остальные смонтированные маршруты для проверки коллизий. Нативный `Cli` на JS `rt` требует `@flick-lang/effect-ts` версии `0.5.0` в `package.json` приложения.

[Пример сборки](packages/void-dash/test/Void/Dash/ServerTest.fl) получает маршруты и локальный снимок из одних регистраций. Снимок показывает и неопубликованные операции, но не открывает HTTP-эндпоинт. Заполняйте `AllowList` проверенными константами, а не данными запросов или автоматически собранными именами. Снимок описывает только эту сборку, не произвольные обработчики за её пределами.

### Реплей после правки серверного обработчика

Запустите `flick dev --project tests/dev-replay --target go`. В [обработчике](tests/dev-replay/src/Main.fl) замените `status = Some 200` на `status = Some 503` и сохраните файл. Вместо `replay: passed (LiveHttp)` новая сборка выведет `replay: failed (LiveHttp) at step 1`. Верните `200`, чтобы увидеть успешный запуск.

`flick dev` отвечает за пересборку и смену процесса. Каждый запуск открывает свой loopback-сервер, выполняет проверку после привязки порта и закрывает сервер. Для сценариев с записью используйте только изолированные данные: новая сборка запускает сценарий заново, а не восстанавливает состояние предыдущего процесса.

## Документация и проектирование

Документация разделена на реализованные решения и предпроектные заметки. Предложения в `docs/decisions/` и карта в `docs/modules.md` — контекст проектирования, а не утверждённая спецификация, не список готовых возможностей и не обещание будущих модулей.

- [Глоссарий предметной области](GLOSSARY.md) — канонические термины и запрещённые синонимы.
- [Принятые ADR](docs/adr) — зафиксированные архитектурные решения для реализованного кода.
- [План и реализация Void.Submit](docs/submit/README.md) — общий контракт S0, параллельные задачи и интеграция S6.
- [12 сценариев приёмки Void.Submit](docs/submit/acceptance.md) — от валидации до гонок между чтением и записью.
- [Карта модулей](docs/modules.md) — проектный обзор направлений с учётом границ [ADR-0004](docs/adr/0004-backend-and-contract-scope-over-flick-ui.md), не перечень готовых или обещанных модулей.

## Архитектурные предложения

| № | Содержание |
|---|---|
| 1–19 | [Контракт, маршруты и чтение данных](docs/decisions/01-contract-data.md) |
| 20–43 | [Аутентификация, запись и запуск сервера](docs/decisions/02-server.md) |
| 44–81 | [Клиент, формы, кеш и серверный UI](docs/decisions/03-client.md) |
| 82–109 | [Модули Flick, плагины и валидация](docs/decisions/04-plugins.md) |
| 110–129 | [HTTP DSL, интеграции, OpenAPI и совместимость](docs/decisions/05-http.md) |
| 130–151 | [Проекции, ввод, Submit и коллекции](docs/decisions/06-submit.md) |
| 152–163 | [Репозитории, проверки и старт разработки](docs/decisions/07-repo-tests.md) |

### Сквозные темы — читать вместе

- **Submit:** №3–5, 38, 45, 55, 58–62, 70, 85, 100, 105, 136–148, 151, 160–163. Сначала ядро переходов, затем привязки к формам, контракту и браузеру.
- **Контракт и безопасность:** №1–10, 15–16, 20–25, 33, 36, 39, 53, 67–68, 97–109, 110–130. Ограничения сервера обязательны независимо от видимости в UI, OpenAPI или MCP.
- **БД и конкурентная запись:** №11–19, 21–23, 26–38, 82–83, 133, 136–137, 152–159. Зафиксировать границу транзакции, проверку версии и смысл нулевого результата до написания адаптера.
- **Кеш, коллекции, realtime:** №44–57, 62–66, 69, 73–81, 141–142, 148–151. Версия запроса, версия черновика и версия строки в БД — разные понятия.
- **Генерация:** №84–112, 113–125, 130–135, 138–140, 160. Сначала типизированные функции, затем синтаксис и диагностика. Экспериментальные генераторы не определяют контракт всего фреймворка.

## Границы проекта

[Реализация Conduit на Flick](https://github.com/bondiano/flick-lang/tree/f3d9be1684322226f1297cde75b6494c703b1e8c/examples/conduit) — ориентир поведения RealWorld. Ссылки на код и [справочник языка](https://github.com/bondiano/flick-lang/tree/f3d9be1684322226f1297cde75b6494c703b1e8c/docs/src/content/docs/ru/reference) привязаны к ревизии [`f3d9be1`](https://github.com/bondiano/flick-lang/commit/f3d9be1684322226f1297cde75b6494c703b1e8c) (`v0.5.0`). Возможности каждого хоста нужно проверять отдельно. Упомянутые в документах экспериментальные генераторы и прототипы не входят в этот репозиторий и не нужны для чтения предложений.

**Разделение ответственности в экосистеме ([ADR-0004](docs/adr/0004-backend-and-contract-scope-over-flick-ui.md)):** `bondiano/flick-lang` отвечает за язык, `std` и низкоуровневые `http`/`sql`/`rpc`; [`bondiano/flick-ui`](https://github.com/bondiano/flick-ui) (и стандартный пакет `ui` в Flick) отвечает за переносимый MVU, рендеринг HTML/DOM/SSR/гидратацию, клиентский роутинг (`Ui.Router`), базовые формы (`deriving Form`, `Ui.Form`), доступные виджеты (`Ui.Kit`), `Ui.Store`/`Ui.Query`, UI-тесты и UI DevTools. **Void** фокусируется на серверной архитектуре и общих контрактах (аутентификация, политики и `Permit`, защита браузерных записей, работа с БД и SQL, прикладные операции, REST/OpenAPI/MCP, realtime-каналы, фоновые задачи/события, жизненный цикл и сквозные `scenario`-проверки), безопасной серверной стыковке с `flick-ui` SSR и опциональном UI-независимом протоколе надёжных мутаций (`void-submit-contract`, `void-submit-core`). Собственный UI/HTML/HTMX/Datastar-рендеринг и серверные UI-компоненты в Void не разрабатываются.

Обозначение `token : Credential String` в предпроектных заметках использует прозрачный псевдоним как маркер, не как защиту значения. `repository`, `projection`, `endpoints`, `collection`, `compose`, `Submit.to` и `scenario` в `docs/decisions/` описывают проектные наброски, а не утверждённый или гарантированный API.

[Старый Void на Janet](https://bondiano.github.io/void-old/) служит ориентиром для модульности и расширений. Другие ключевые источники идей, API и паттернов реализации: [Loco.rs](https://loco.rs/docs/tutorials/your-first-app/) — серверная и fullstack-эргономика (`AppContext`, контроллеры, воркеры, CLI-задачи, in-process тесты), [Phoenix](https://hexdocs.pm/phoenix/) — контексты, пайплайны, маршрутизация и realtime-каналы, Ecto — изменения и репозитории, Laravel — инструменты разработчика, а [Lustre (Gleam)](https://hexdocs.pm/lustre/) — паттерны чистого MVU для переносимых автоматов вроде `Void.Submit.Core` (сам UI и SSR принадлежат `flick-ui`).

## Как уточнять решения

Номер предложения остаётся постоянным. Новому предложению присваивается следующий свободный номер с указанием, что оно уточняет или заменяет. Например, №137 уточняет приоритет проверки версии относительно №136. При параллельной работе интегратор координирует нумерацию и изменения общих интерфейсов.

Закрыто в `Void.Submit`: публичные сигнатуры Submit (контракт `s0-v4`), подключение к Conduit через автономную копию в `examples/conduit/` без изменения эталона, подтверждение записи без доступного тела ответа (№147, [ADR-0002](docs/adr/0002-pure-mvu-submit-and-write-outcomes.md)).

## Лицензия

Код Void распространяется под лицензией [MIT](LICENSE) (`Copyright (c) 2026 Void contributors`). Библиотечные пакеты в `packages/void-*/` включают копию `LICENSE` в каталоге пакета, чтобы `flick pack` помещал её в архив исходников (`package/LICENSE`). Сторонние файлы и уведомления (например, [`e2e/vendor/realworld/LICENSE`](e2e/vendor/realworld/LICENSE)) сохраняют собственные условия использования.
