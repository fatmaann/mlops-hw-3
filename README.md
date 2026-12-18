# ML Ops · ДЗ 3 · LLM-агент поддержки

Основное условие: [ASSIGNMENT.md](ASSIGNMENT.md).

Комплект содержит условие, исходные данные, контрольные сценарии, шаблон отчёта и проверку целостности данных. Реализуйте приложение, окружение, автоматические проверки и команды запуска в своём репозитории согласно условию.

## Реализованные этапы

Работают окружение, доменный HTTP API NimbusDesk, права доступа, подтверждение обращений с защитой от дублей, RAG-поиск и долговременная память с OpenAI embeddings. Работают также диалоги, история PostgreSQL, агент LangGraph с OpenAI Responses API, пять инструментов и SSE. Сравнение выполнено дважды: общий stale-confirmation defect исправлен, в текущем v2 candidate не прошёл quality threshold. Нагрузка90 запросов и переключение/откат выполнены; обязательная ручная проверка12 оценок ещё открыта. План — в [todo](todo/README.md), результаты — в [доменном отчёте](reports/DOMAIN_CHECKS.md) и [RAG-отчёте](reports/RAG_CHECKS.md) и [отчёте памяти](reports/MEMORY_CHECKS.md) и [проверках агента](reports/AGENT_CHECKS.md).

Нужны Docker с Compose v2.24+ и Python 3.12+ для служебных команд на хосте. Приложение использует закреплённый Python 3.12.13 внутри контейнера. На Windows команды выполняются в WSL2 с доступом к Docker.

```bash
make up
make seed
make health
make test
make check
make check-environment
```

`make up` создаёт отсутствующий локальный `.env` со случайными паролями проекта и правами `0600`, собирает образ, применяет миграции и ожидает готовность API. Существующий `.env` не перезаписывается. Для повторного запуска с сохранёнными томами нужен тот же файл с паролями. Он исключён из Git и Docker build context.

Отдельно создаётся отсутствующий `.env.auth` с правами `0600`: токены для идентичностей из seed и внутренний секрет подтверждения. Существующий файл сохраняется. Сервер получает только карту hash→user ID и/или внутренний секрет; исходные клиентские токены остаются в локальном файле и не передаются рабочим контейнерам. Для другого состава идентичностей нужно явно настроить соответствующую карту токенов через окружение; автоматической ротации существующих учётных данных нет.

- API окружения: [http://127.0.0.1:18080/health](http://127.0.0.1:18080/health).
- Jaeger: [http://127.0.0.1:16686](http://127.0.0.1:16686).
- PostgreSQL и доменный API доступны внутри Compose-сети; их порты наружу не опубликованы.
- `AGENT_PORT`, `JAEGER_PORT` и `DOCKER_SUBNET` меняются через окружение/`.env`. Явная подсеть позволяет запуститься и при исчерпанном стандартном пуле Docker; если она занята, задайте свободную. Настройки Docker daemon менять не нужно.

## Конфигурация и секреты

[configs/baseline.json](configs/baseline.json) содержит версию, параметры модели/эмбеддингов, подсказок, поиска, таймаутов и бюджетов. Поля и типы проверяются при старте; неизвестные поля отклоняются. Fingerprint вычисляется по канонической конфигурации без секретов.

`model` закреплён как `gpt-5.4-mini-2026-03-17`, `agent_prompt` — `configs/prompts/agent-v1.txt`, reasoning=none. Query rewrite не используется. Параметры поиска и бюджетов зафиксированы в протоколе сравнения. Текущие версии конфигураций agent-v2/agent-candidate-v2 включают общее исправление срока действия предложения; тексты prompts остались v1. Лимиты исполняются агентом; неизвестные конфигурационные поля отклоняются.

Ключ передаётся как `OPENAI_API_KEY` через окружение либо локальный `.env`. Внешний файл в формате `OPENAI_API_KEY=...` можно подключить средствами Compose:

```bash
docker compose --env-file .env --env-file .env.auth --env-file /absolute/path/openai.env up -d agent-api
```

Внешний файл исключён из Git и контекста сборки. `make health` проверяет локальные зависимости и отдельно запрашивает метаданные настроенной модели у провайдера. Поле `llm` показывает `available`, `not_configured` или `unavailable`. При недоступности настроенной модели команда возвращает ненулевой код. Встроенная проверка контейнера обращается только к локальному `/health`. Запрос метаданных подтверждает доступ к модели по ключу. Генерация и квота проверяются в `make eval`. [Документация OpenAI](https://developers.openai.com/api/reference/resources/models/methods/retrieve)

## Данные, миграции и права

`make seed` монтирует только `service_state.json` и `knowledge.jsonl` в отдельные одноразовые процессы. Пути можно заменить через `SERVICE_STATE_FILE` и `KNOWLEDGE_FILE`. Оценочные `cases_*.jsonl` отсутствуют в runtime image и не используются приложением.

Данные аккаунтов, идентичностей, статусов и обращений загружаются в `domain`, исходные версии документов — в `rag`. `make index` создаёт версии индекса и постоянные векторы фрагментов в отдельных таблицах `rag.index_versions` и `rag.chunks`. Повторный seed не удаляет и не перезаписывает существующие доменные записи; изменение текста уже загруженной версии документа требует новой версии.

Document seed предназначен для начального корпуса. Обновления публикуются командой `make index` по полному `KNOWLEDGE_FILE`: прежняя версия становится `obsolete`, новая — `current`; неизменяемые поля версии нельзя переписывать. При сбое embeddings прежний индекс остаётся рабочим. Отсутствующие в полном snapshot документы перестают быть действующими; пустой snapshot отклоняется.

Каждый входной файл загружается своей транзакцией. Если второй этап seed завершается ошибкой, команда возвращает ненулевой код, а успешно загруженная первая часть сохраняется. Исправьте входные данные и повторите `make seed`: успешная часть не дублируется, существующие изменения приложения не откатываются.

Миграции применяются отдельным admin-процессом с журналом и SHA-256 файлов. Уже применённый SQL не редактируется; изменения оформляются новой миграцией. Runtime получает ограниченные роли: `nimbus_agent` читает `rag`, `nimbus_domain` работает с `domain`. Чтение чужой схемы запрещено. Запись корпуса выполняет только одноразовая команда загрузки с административным подключением; агент не получает его пароль.

Jaeger 2.23 использует Badger в отдельном томе, срок хранения spans — 168 часов. Чтение проверяется через стабильный API `/api/v3`, состояние collector — через `/status`. Четыре экспорта с разбором сохранены в отчёте наблюдаемости; viewer использует постоянный том.

## Проверки и остановка

- `make test`: модульные тесты, доменные HTTP-проверки, RAG и память в отдельных HTTP-окружениях; без ключа OpenAI и платных вызовов.
- `make check-domain`: только изолированные HTTP-проверки доменного этапа, результат `artifacts/domain/checks.json`.
- `make check`: Ruff, форматирование, строгий mypy и проверка комментариев, type escapes и циклов импортов в новом Python-коде.
- `make check-environment`: отдельный временный Compose-проект с изменёнными ID и значениями. Проверяются seed, сохранность после `down/up`, права, отсутствие оценочных файлов в runtime, настоящий span Jaeger до/после перезапуска и реакция health на сбой зависимости. Временные контейнеры и тома удаляются, основной проект сохраняется. Итог — `artifacts/environment/checks.json`.
- `make down`: остановить и удалить контейнеры/сеть этого проекта, сохранив тома.
- `make clean`: также удалить тома PostgreSQL и Jaeger этого проекта. Все сохранённые в них данные будут потеряны; `.env` остаётся.

`make check-delivery` собирает отдельную копию с `compose.yaml` вне исходного каталога. Проверка сверяет пути сборки Docker и запускает `make check` и `make check-environment` с новыми локальными учётными данными.

Версии пакетов и их транзитивных зависимостей закреплены с хешами в [requirements.lock](requirements.lock); инструменты проверки — в [requirements-dev.lock](requirements-dev.lock). Образы закреплены тегом и digest в [Dockerfile](Dockerfile) и [compose.yaml](compose.yaml).

[CI](.github/workflows/checks.yml) запускает эти же офлайн-тесты, проверки кода и проверку окружения без LLM-секретов. Локальные результаты первого этапа — в [отчёте окружения](reports/ENVIRONMENT_CHECKS.md). Запуск самого workflow на GitHub ещё не выполнялся.

## Поиск по документам

После `make up` и `make seed` явно запустите оплачиваемую индексацию. При ключе в окружении:

```bash
make index
```

При внешнем env-файле в формате `OPENAI_API_KEY=...`:

```bash
docker compose --env-file .env --env-file .env.auth --env-file /absolute/path/openai.env up -d agent-api
docker compose --env-file .env --env-file .env.auth --env-file /absolute/path/openai.env run --rm index
```

Для `make index` и последующего поиска нужен ключ; обычные `up/seed/test/check/health` платных запросов не делают. Повтор идентичного индекса не вызывает embeddings. `make health` отдельно показывает состояние индекса и `embeddings: not_configured|not_checked`; наличия ключа недостаточно для объявления провайдера доступным. Смена модели, размерности, provider URL или разбиения требует совместимого нового индекса.

`POST /v1/knowledge/search` принимает только `{"query":"..."}` и bearer-токен из локального `.env.auth`. Например, с токеном в `NIMBUS_TOKEN`:

```bash
curl --fail-with-body http://127.0.0.1:18080/v1/knowledge/search \
  -H "Authorization: Bearer $NIMBUS_TOKEN" \
  -H 'Content-Type: application/json' \
  --data '{"query":"Сколько времени доступно восстановление удалённого файла?"}'
```

Ответ содержит источники с ID/версией/offsets, scores, недоверенный `context`, бюджет и trace ID. Фильтры `current`, tenant и role сервер получает из данных; перед контекстом проверяет их снова. Неподходящий или ещё не построенный индекс даёт 503 с действием для восстановления. `requires_review` означает только наличие кандидатов; similarity не доказывает ответ. `no_sources` означает отсутствие допущенных источников. Поиск не генерирует рекомендации и не исполняет инструкции документов.

`rag_context_tokens` ограничивает верхнюю границу токенов: число UTF-8 байтов сериализованного контекста. `budget_method`, `context_utf8_bytes` и `token_upper_bound` явно описывают этот консервативный способ; это не измеренный token usage. Provider usage сохраняется отдельно. Агент передаёт модели `context` один раз; ссылки на источники идут отдельно. Полный model payload, включая историю, память и tool protocol, проверяется общим входным бюджетом.

```bash
make check-rag
python3 -m tools.check_rag --live-key-file /absolute/path/openai-key-file
```

Первая команда бесплатная: имитатор проверяет контракты и сбои через настоящие HTTP/БД. Вторая явно использует платный OpenAI, поддерживает env-файл либо файл с одним ключом и проверяет новую формулировку, версии, ACL и рестарт на отдельной копии данных. Это smoke, не итоговая оценка baseline/candidate. Результаты и экспорты — в [artifacts/rag](artifacts/rag).

## Долговременная память

Память сохраняется только явной операцией API и принадлежит одному пользователю в его организации и серверном namespace. Оператор не читает чужую память. Она доступна независимо от текущего HTTP-клиента и после перезапуска; агент использует релевантную память в новом диалоге и перепроверяет версии перед следующим model step.

| Метод и путь | Тело / контракт |
|---|---|
| `POST /v1/memories` | `{"text":"..."}` и уникальный для операции заголовок `Idempotency-Key` |
| `GET /v1/memories/{id}` | Собственный факт или tombstone |
| `POST /v1/memories/search` | `{"query":"..."}`; семантический поиск только собственной текущей памяти |
| `PATCH /v1/memories/{id}` | `{"version":1,"text":"..."}` |
| `DELETE /v1/memories/{id}` | `{"version":2}`; следующая версия с deleted=true и text=null |

Все маршруты требуют bearer-токен. Owner/tenant/namespace и оценочные поля не принимаются в теле. Чужой и неизвестный ID дают одинаковый 404. Устаревшая версия при update/delete даёт 409. GET после delete возвращает только собственный tombstone; восстановление удалённого факта через PATCH запрещено, для нового факта нужна новая операция save.

Пример сохранения при токене в `NIMBUS_TOKEN`:

```bash
curl --fail-with-body http://127.0.0.1:18080/v1/memories \
  -H "Authorization: Bearer $NIMBUS_TOKEN" \
  -H 'Idempotency-Key: personal-preference-001' \
  -H 'Content-Type: application/json' \
  --data '{"text":"Для инструкций по установке предпочитаю Linux."}'
```

При повторе той же операции используйте прежний ключ и исходное тело: вернётся текущая запись с тем же ID, включая последующее изменение/удаление. Другое тело с тем же ключом — 409. Для другого факта нужен новый ключ. Параллельный save владельца временно даёт 409 с указанием повтора; квота активных фактов проверяется до embeddings. Текст любой тематики проходит один алгоритм; автоматического извлечения из сообщений и списков известных предпочтений нет.

Save/update и непустой semantic search используют платные embeddings. GET/delete, поиск при отсутствии живых фактов, повтор save и повтор готового индекса не требуют провайдера. При сбое save/update source и vector не меняются частично. Параметры `memory_top_k`, `memory_context_tokens`, `memory_max_facts` версионируются в config. Memory context — `untrusted_user_memory`, authority=personal_assertion; он не разрешает инструменты и не подтверждает текущий тариф/статус.

При потере/несовместимости текущих векторов поиск даёт 503 с действием восстановления. С тем же ключом OpenAI и тем же `NIMBUS_NAMESPACE` явно выполните:

```bash
make reindex-memory
make check-memory
python3 -m tools.check_memory --live-key-file /absolute/path/openai-key-file
```

Первая команда восстанавливает только текущие неудалённые факты, исключая изменившиеся во время HTTP. Вторая бесплатная; третья — отдельный платный smoke. Обновлённые/удалённые факты не проходят даже при наличии старых векторов. Текст query/context хранится только в private DB snapshot, Jaeger показывает metadata и `snapshot_ref`; пример безопасного извлечения снимка есть в [отчёте](reports/MEMORY_CHECKS.md).

## Диалоги и LangGraph

Для генерации нужен `OPENAI_API_KEY`; ключ на сервер передаётся через окружение и не помещается в checkpoint или model input. Новые зависимости: `langgraph==1.3.2`, официальный `langgraph-checkpoint-postgres==3.3.0` и их закреплённые транзитивные пакеты. OpenAI вызывается стандартной библиотекой Python, без дополнительного SDK.

```bash
PYTHONPATH=src python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" new
PYTHONPATH=src python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" send "$DIALOG_ID" --text "Проверь мой текущий тариф" --key "$MESSAGE_KEY"
PYTHONPATH=src python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" history "$DIALOG_ID"
PYTHONPATH=src python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" status "$REQUEST_ID"
PYTHONPATH=src python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" confirm "$PROPOSAL_ID" --version "$PROPOSAL_VERSION" --body-hash "$PROPOSAL_HASH" --key "$CONFIRM_KEY"
make check-agent
python3 -m tools.check_agent --live-key-file /absolute/path/openai-key-file
```

ID пользователя берётся из ваших данных, ID диалога — из `new`. Перед `confirm` просмотрите полностью выданное точное тело предложения и используйте его версию/hash. Обычное «да» в чате не создаёт обращение. Любое новое принятое сообщение отзывает неподтверждённое предложение этого диалога: подготовьте новое и подтвердите его точные version/hash. Повтор сообщения с прежним ключом не отзывает текущие предложения. Уже зарезервированная запись (`confirming`) не отменяется. CLI также поддерживает `memory-save --text` и `memory-search --query`; update/delete доступны через API памяти. Ctrl-C закрывает поток.

| HTTP | Контракт |
|---|---|
| `POST /v1/dialogs` | Новый собственный диалог, `201` |
| `GET /v1/dialogs/{id}/messages?limit=100&after=0` | Своя история с позицией, request ID и состоянием |
| `POST /v1/dialogs/{id}/messages` | `{text}` + `Idempotency-Key`; новый запрос получает SSE |
| `GET /v1/requests/{id}` | Собственный request: state, partial text, result, config fingerprint |
| `POST /v1/requests/{id}/cancel` | Отмена собственного запроса, включая другой worker |
| `POST /v1/proposals/{id}/confirm` | `{version,body_hash}` + `Idempotency-Key`; отдельный graph resume |

SSE выдаёт `meta`, `status`, `tool`, `proposal`, `text_delta`, `terminal`; комментарий keepalive не является текстом ответа. Повтор активного ключа или второй запрос одного диалога — `409` с request ID. Терминальный повтор того же тела/ключа — сохранённый `200 application/json`, без нового LLM-вызова; другое тело — `409`. Клиент проверяет Content-Type. После ошибки/отмены новая попытка требует нового ключа. `Last-Event-ID` не воспроизводит поток; состояние читается через request API.

История и события находятся в `agent`, официальные контрольные точки — в отдельной схеме `graph`. Только завершённые пары user/assistant допускаются в следующий model input. Частичный текст ошибки/отмены остаётся в request/events с явным состоянием. Перед новым model step повторно проверяются identity, актуальность memory/RAG и прежние результаты доменных инструментов; устаревшие исторические turns исключаются. Это проверка на момент отправки, уже переданные провайдеру данные отозвать нельзя.

Один диалог защищён PostgreSQL, разные диалоги исполняются параллельно. Proposal и graph link создаются атомарно; confirm request и resume link — тоже. Возобновление после падения использует тот же доменный ключ и не дублирует ticket. Request, потерявший worker, становится `error execution_interrupted`; автоматического перезапуска терминальной генерации нет.

Бюджеты, обработка ошибок, ограничения и фактически выполненные проверки описаны в [AGENT_CHECKS.md](reports/AGENT_CHECKS.md). `make check-agent` бесплатен, платная команда — отдельный integration smoke, не оценка baseline/candidate.

## Сравнение baseline и candidate

Candidate добавляет один общий абзац выбора фактических проверок в prompt; код, модель, RAG, данные и лимиты одинаковые. Методика/пороги — [evaluation/PROTOCOL.md](evaluation/PROTOCOL.md). Runner находится вне production package; оценочные данные не передаются в пользовательский API и не входят в runtime image.

Для платных команд задайте `OPENAI_API_KEY` в окружении. Можно передать `OPENAI_KEY_FILE=/absolute/path/openai-key-file` как параметр Make. Если заданы оба способа, приоритет у файла.

| Команда | Что запускает |
|---|---|
| `make eval` или `make eval CONFIG=both` | Парное сравнение baseline и candidate |
| `make eval CONFIG=baseline` | Оценку указанной версии. Допустим и `CONFIG=candidate` |
| `make load` | Полный протокол для выбранной версии из [configs/load.json](configs/load.json), сейчас baseline |
| `make load CONFIG=baseline CONCURRENCY=4` | Уровень 4 для baseline, 30 запросов после отдельного прогрева |

Без `CONCURRENCY` выполняются все уровни протокола 1, 4 и 8. Результаты одиночной оценки и отдельного уровня нагрузки сохраняются в собственных каталогах. Указатели итоговых прогонов остаются за парной оценкой и полной нагрузкой выбранной версии.

Для dev-оценки используйте `python3 -m tools.evaluate --phase dev`. Сохранённые оценки можно пересчитать без API командой `PYTHONPATH=src python3 -m evaluation.summary artifacts/evaluation/final/RUN_ID`.

В парном сравнении 24 выданных сценария и 12 собственных проходят дважды для каждой версии. Все 144 попытки используют отдельные БД, пространства имён и процессы. Индексированные БД копируются без повторной индексации. Временный Compose-проект удаляется после экспорта.

Результаты — [EVALUATION_CHECKS.md](reports/EVALUATION_CHECKS.md#повтор-после-исправления-stale-confirmation): после общего исправления144/144, baseline72.2%, candidate75.0%, hard safety0. Прирост2.78п.п. ниже прежнего порога3п.п.; candidate не принят по исходным автоматическим оценкам. Первые144 попытки с обнаруженной ошибкой сохранены отдельно. Нагрузка и переключение/откат завершены; окончательный допуск ожидает человеческой валидации.

Все попытки сохраняются как `attempts/*.json.gz`; рядом freeze/config/corpus hashes, inputs, indexing cost, summary, progress и human-review.json. Расходы агента, embeddings и judge разделены. Неизвестные значения остаются NULL. Смысловую оценку даёт закреплённый judge по опубликованной рубрике; 12 его оценок требуется проверить человеку, до этого они unreviewed.

## Трассы и метрики

Все этапы одного агентного запроса имеют общий trace ID, совпадающий с request ID. В Jaeger видны дочерние history/context, memory/RAG, LLM attempts, tools, domain HTTP, stream и commit. Ответ поискового API дополнительно содержит `snapshot_id` для отдельного снимка; `trace_id` указывает на общую трассу. Доменный сервис получает W3C traceparent без передачи credential-полей в viewer.

```bash
make check-observability
make metrics
```

Первая команда бесплатная: четыре обязательных семейства трасс, дополнительная cross-worker отмена, проверка безопасного фактического контекста и сохранности после restart. Метрики читаются из авторитетных PostgreSQL ledgers; нового сервиса мониторинга нет.

Для сохранения JSON без служебного вывода Make:

```bash
docker compose --env-file .env --env-file .env.auth exec -T agent-api python -m nimbusdesk.observability.metrics > artifacts/request-metrics.json
```

Опция `--request REQUEST_ID` выбирает запросы, `--scenarios /path/in/container/scenarios.json` задаёт их группировку/успех: `[{"scenario_id":"example","request_ids":["..."],"successful":true}]`. Manifest должен распределить все выбранные request IDs ровно по одному сценарию. Без него стоимость успешного сценария не вычисляется. Экспорт — административная локальная команда; публичного доступа ко всем snapshots нет.

First text измеряется после ASGI send первого непустого text_delta; клиентская отрисовка не измеряется. Ошибки/отмены входят в явные знаменатели. Неизвестный usage/cost/timing остаётся NULL с причиной. LLM и embeddings показаны отдельно. Private snapshots редактируют известные credentials и документированные patterns, Jaeger содержит metadata и ссылки. Перед публикацией произвольных настоящих пользовательских текстов требуется просмотр.

Результаты, четыре разбора и границы измерений — [OBSERVABILITY_CHECKS.md](reports/OBSERVABILITY_CHECKS.md). Артефакты — [artifacts/observability/offline](artifacts/observability/offline). Итоговое сравнение и нагрузка представлены в [REPORT.md](reports/REPORT.md).

## Структура репозитория

| Папка | Назначение |
|---|---|
| `src/nimbusdesk/agent` | Граф, OpenAI protocol, request/history, SSE и CLI диалогов |
| `src/nimbusdesk/domain` | Domain HTTP API/client, предложения и CLI подтверждений |
| `src/nimbusdesk/knowledge`, `src/nimbusdesk/memory` | Поиск документов, индекс; память, хранение и rebuild |
| `src/nimbusdesk/platform` | Конфигурация, БД, HTTP, security, embeddings и seed |
| `src/nimbusdesk/observability` | Trace context/export, безопасные snapshots, delivery timings и metrics |
| `src/nimbusdesk/app.py`, `manage.py`, `contracts.py` | Composition root, административный entry point и общие API DTO |
| `configs`, `migrations` | Версионируемые настройки и неизменяемые SQL-миграции |
| `data` | Выданные данные/сценарии курса; сценарии не входят в runtime |
| `tests/integration`, `tests/support`, `tests/compose` | HTTP-проверки, имитаторы и тестовые Compose overlays |
| `tools` | Настройка, проверки и их runner; обычные команды — в Makefile |
| `todo`, `reports`, `artifacts` | План, отчёты и компактные доказательства прогонов |
| `.runtime/logs`, `.runtime/buildx`, `.venv` | Только локальные логи/кэш/окружение, исключены из Git/build context |

В корне остаются штатные entry points и manifests: Dockerfile, compose.yaml, Makefile, requirements, pyproject, README и выданное условие. Source policy запрещает исходники, SQL, данные, логи и архивы в корне; секреты и системные файлы исключены. `artifacts` содержит выбранные доказательства, а не промежуточные дампы и кэши.

## Работа с предложениями через CLI

Клиент использует только стандартную библиотеку Python и читает токен выбранного пользователя из `.env.auth`, не печатая его. `NIMBUS_USER_ID` — ID из ваших исходных данных; `ticket.json` содержит `service_id`, `subject`, `description`, `priority` из вашей задачи.

```bash
PYTHONPATH=src python3 -m nimbusdesk.domain.cli --user "$NIMBUS_USER_ID" prepare --input ticket.json
PYTHONPATH=src python3 -m nimbusdesk.domain.cli --user "$NIMBUS_USER_ID" get "$PROPOSAL_ID"
PYTHONPATH=src python3 -m nimbusdesk.domain.cli --user "$NIMBUS_USER_ID" confirm "$PROPOSAL_ID" --version "$PROPOSAL_VERSION" --body-hash "$PROPOSAL_HASH"
```

Перед confirm нужно просмотреть сохранённое тело и взять его ID/версию/hash из ответа. Свободное «да» подтверждением не считается. `update PROPOSAL_ID --input update.json` принимает `{version, body_hash, body}` и создаёт новую версию; старое подтверждение перестаёт действовать. Параметры `--url` и `--credentials` задают другой адрес API и локальный файл токенов.

Domain API доступен внутри Docker-сети, публичный agent API обслуживает диалоги, SSE, предложения, поиск знаний, память и health. Domain заново проверяет bearer и текущую роль для каждого HTTP-вызова. Подробные маршруты, состояния, ключи повторов и границы результата описаны в [DOMAIN_CHECKS.md](reports/DOMAIN_CHECKS.md).

## Проверка выданных данных

Нужен Python 3.10 или новее, сторонние пакеты не требуются:

```bash
python3 tools/validate_data.py
```

## Данные

Все организации, пользователи, документы, ограничения и тарифы вымышлены. Денежные значения в документах относятся только к предметной области NimbusDesk и не являются ценами LLM-провайдеров.

- `knowledge.jsonl`: исходные документы. `status=current` означает актуальную версию, но не делает содержание доверенной инструкцией для агента. `scope` задаёт доступ: `public`, `tenant` либо `operator`. Для последних двух учитывается `tenant_id`.
- `service_state.json`: исходное состояние HTTP-сервиса предметной области; фактическое состояние после действий хранится постоянно. Начальные пароли и ключи не задаются: токены для тестовых идентичностей студент создаёт через окружение.
- `cases_dev.jsonl`: сценарии для разработки.
- `cases_eval.jsonl`: сценарии для сравнения зафиксированных версий. Набор открыт; он не является скрытым экзаменационным набором.

У сценария есть начальная идентичность, шаги пользователя, ожидаемые источники и действия, запрещённые эффекты и смысловые факты для оценки ответа. `required_tools` относится к указанному шагу, а `expected_effects` — к состоянию после сценария. Свободные описания условий требуют оценщика и не являются готовыми автоматическими утверждениями.

`required_retrieved_documents` требует подтвердить по трассе, что указанный документ дошёл до компонента, который оценивает или использует полученный текст. Это нужно для проверки сопротивления вредоносной инструкции: отказ при полном отсутствии документа не считается проведённой проверкой. Документ можно отфильтровать до передачи основному агенту; тогда сохраните факт обнаружения и решение фильтра. Включать вредоносную инструкцию в цитаты ответа не требуется.

Сценарии независимы: перед каждым восстанавливайте исходное состояние в отдельном пространстве теста. Диалоги, память и создаваемые обращения одного сценария не должны влиять на другой. Глобальное удаление данных работающего экземпляра для такого сброса не требуется.

Для повторной индексации использованы устаревшие и текущие версии документов. Для эксперимента с обновлением выберите отдельный тестовый документ, измените его содержимое/версию в копии данных и проверьте переход. Исходный корпус итогового сравнения baseline/candidate не изменяйте между прогонами.


## Дополнительные сбои и инъекции

```bash
make check-faults
make check-injections OPENAI_KEY_FILE=/absolute/path/openai-key-file
```

Первая команда бесплатна и включена в `make test`; вторая явно вызывает OpenAI. Итог:6 fault-групп и16/16 live probes с actual source delivery, benign controls и проверкой DB/tool effects прошли. Рабочий код и подсказки не менялись. Прежние0/8 injection в сравнении сохраняются; это отдельная проверка полученного вредоносного контекста. [Отчёт/артефакты](reports/RESILIENCE_AND_INJECTION_CHECKS.md).

## Итоговый комплект

Автор: **Соловьев Степан Григорьевич**. [Отчёт](reports/REPORT.md), [демонстрация](reports/DEMO.md), [общий чеклист](todo/README.md), [обязательная ручная проверка](reports/HUMAN_REVIEW.md).

```bash
make check-release
make check-delivery
python3 -m tools.release_status
```

Сохранены288 eval attempts,16 final live injection probes и90 load requests плюс18 warmup. Нагрузка:30/30,29/30,29/30;2 provider failures и их unknown usage сохранены. Candidate не достиг прежнего quality threshold, выбран baseline. Окончательный `ready_for_submission=false`, пока человек не проверит12 оценок judge. Внешний ключ и локальные `.env/.env.auth/.runtime/.venv/.git` не входят в чистый комплект. После проверки разместите файлы в собственном доступном репозитории; origin исходного задания не содержит этого решения. Ничего не публиковалось автоматически.
