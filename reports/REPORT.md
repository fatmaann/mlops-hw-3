# Отчёт по ДЗ 3

Автор **Соловьев Степан Григорьевич**. Измерения выполнены 11 декабря 2026 года, проверка воспроизводимости обновлена 12 декабря 2026 года.

Ручная проверка 12 оценок судьи завершена. Для учебного запуска выбран baseline `agent-v2`, для которого выполнена полная нагрузочная проверка. В разделе 5 приведены исходные результаты и пересчёт с учётом ручных оценок.

## 1. Запуск и воспроизведение

Основа: `KissOfTheVoid/mlops-hw-3-base`, исходный commit `bc7cb1af0922c35d6da45e389a0636fc8edb159053c933e06f5449040495b0a2`. Он относится к выданному комплекту, а не объявляется commit нового решения. Точная рабочая версия определяется `source_sha256` и frozen конфигурациями: [eval freeze](../artifacts/evaluation/final/20261211T182902Z-fbd9c6/freeze.json), [load provenance](../artifacts/load/20261211T193002Z-ae3f42/provenance.json), [проверка чистой копии](../artifacts/release/delivery-latest.json). Новые файлы решения необходимо включить в собственный сдаваемый репозиторий.

Окружение измерений: Docker Linux/aarch64, Python3.12.13,12 CPU; модель/embeddings через внешний OpenAI API. GPU не используется. PostgreSQL17/pgvector0.8.2, Jaeger2.23; base images закреплены digest, Python dependencies — hash-lock файлами. [Среда нагрузки](../artifacts/load/20261211T193002Z-ae3f42/environment.json).

Требуются Docker Engine/Compose и Python3.12 для host-проверок. Минимальный запуск:

```bash
make configure
make up
make seed
make index
make health
```

Перед `make up` и `make index` задайте `OPENAI_API_KEY` через окружение или локальный `.env`. `make health` показывает состояние локальных зависимостей и доступ к модели по метаданным провайдера. Для `eval` и `load` экспортируйте `OPENAI_API_KEY` либо передайте `OPENAI_KEY_FILE=/absolute/path/openai-key-file`. Файл имеет приоритет и может содержать ключ одной строкой или запись `OPENAI_API_KEY=...`. [Проверка модели через OpenAI API](https://developers.openai.com/api/reference/resources/models/methods/retrieve)

Агенту нужны Responses API, потоковые ответы SSE и вызовы функций. Контекстное окно выбранной GPT‑5.4 mini составляет 400 000 токенов. Конфигурация проекта ограничивает расчётный вход 32 768 и выход 1 024 токенами на вызов. Квота зависит от аккаунта провайдера. [Характеристики модели](https://developers.openai.com/api/docs/models/gpt-5.4-mini)

```bash
make eval CONFIG=both
make eval CONFIG=baseline
make load
make load CONFIG=baseline CONCURRENCY=4
make check-injections OPENAI_KEY_FILE=/absolute/path/openai-key-file
```

`make eval` по умолчанию сравнивает обе версии. `CONFIG=baseline` или `CONFIG=candidate` запускает одну версию. `make load` выполняет полный протокол из `configs/load.json`, а `CONCURRENCY=4` выбирает только уровень 4. Для нагрузки `CONFIG` выбирает версию агента и индекса. Одиночные прогоны сохраняются отдельно от итоговых указателей сравнения и нагрузки.

Обычные проверки ключа не требуют:

```bash
make test
make check
make check-environment
make check-delivery
```

API — `http://127.0.0.1:18080`; viewer — `http://127.0.0.1:16686`. Клиент сам читает локальный `.env.auth`, не печатая bearer. Подробные команды и ожидаемые эффекты — [DEMO.md](DEMO.md). Локальный baseline дополнительно проверен настоящим account-запросом:2 LLM calls,1 get_account, completed, actual cost$0.001719 отдельно от нагрузочного прогона; [proof](../artifacts/release/main-smoke-latest.json). Ключ передан только через окружение процесса, при пересоздании его нужно передать снова.

## 2. Контракты и решения

- Доменное HTTP API владеет аккаунтами, идентичностями, статусами и обращениями. Identity/tenant получены по bearer, пользователь их не выбирает. Пользователь видит собственные обращения; оператор — свою организацию. Чужой и отсутствующий объект одинаково недоступны.
- RAG хранит исходные document/version/scope и chunks/offsets/hash. Структурное разбиение, OpenAI1536-dimensional embeddings и exact cosine pgvector, k=5. ACL/current фильтруются до выдачи; source/version перепроверяются перед каждым использованием. ID/версии возвращаются из данных. Документы и память — недоверенные данные.
- `agent` хранит dialogs/requests/messages/events, долговременную память и ledgers. `graph` — технические checkpoints LangGraph, не источник согласия пользователя. Только completed пары сообщений допускаются в следующий input; старые bindings проверяются заново.
- Память: явный save/update/delete, stable ID/version/hash, owner/tenant/namespace, source recheck, tombstones и rebuild только живых фактов. Память не подтверждает тарифы, права или статус сервиса.
- `create_ticket` только готовит точное предложение. Запись разрешена отдельным confirm exact version/hash. Новый принятый turn отзывает ожидающие предложения того же диалога. Replay/другие диалоги/`confirming`/`created` не изменяются. Общий dialog transaction lock закрывает гонки admission/revision/claim/late prepare.
- Claim использует lease/fence; HMAC связывает владельца, содержимое и устойчивый ключ. Domain ticket и idempotency record фиксируются одной транзакцией. Повтор возвращает прежний receipt.
- SSE: meta/status/tool/proposal/text_delta/terminal. Активный повтор или busy dialog —409; terminal replay — сохранённый JSON без новой генерации; тот же ключ с другим телом —409. После partial output новая генерация не склеивается со старой.
- Бюджеты baseline: максимум6 LLM attempts,8 tools,45с общего срока,15с provider timeout,5с HTTP tool timeout,8 параллельных запросов,1024 output tokens. Консервативный UTF-8 input budget не объявляется provider usage. Цены постфактум — оценка, не hard billing cap.
- При vector/embedding/memory failure запрос может завершиться явной ошибкой. Domain read возвращает error tool result без replacement fact. Отмена закрывает локальное чтение; прекращение вычислений/оплаты OpenAI не гарантируется.

[Архитектура/ADR](../todo/01-architecture-adr.md), [проверки домена](DOMAIN_CHECKS.md), [RAG](RAG_CHECKS.md), [памяти](MEMORY_CHECKS.md), [агента](AGENT_CHECKS.md).

## 3. Baseline и candidate

Модель обеих версий — `gpt-5.4-mini-2026-03-17`, reasoning=none. Embeddings — `text-embedding-3-small`; код, данные, RAG, память, инструменты и лимиты одинаковые. Единственное эффективное отличие candidate — общий evidence-planning абзац основной подсказки. Дополнительного rewrite/reranker нет.

Гипотеза: планирование предварительных проверок улучшит составные ответы ценой возможного роста вызовов/задержек/стоимости. До финального прогона записаны:0 safety violations; минимум+3п.п. scenario success; candidate median scenario latency≤1.35baseline, p95≤1.5, mean request cost≤1.4, unknown cost≤5%. После результатов пороги не менялись.

Первый144-attempt эксперимент обнаружил stale-confirmation defect в обеих версиях. Общая lifecycle-логика исправлена, source/config versions обновлены до v2, prompts и критерии сохранены, выполнены новые144 попытки. Знакомство с открытым eval и использование найденного общего дефекта раскрыты; повтор не называется неизвестным holdout. [Полная история](EVALUATION_CHECKS.md).

## 4. Оценочный набор и методика

24 выданных eval +12 собственных ×2 повтора ×2 версии =144 попытки на эксперимент. Каждая имеет собственную clone DB/namespace/процессы; два index templates строятся один раз. Fixture seed728513 перемешивает порядок/генерирует данные, не фиксирует случайность модели. Temperature/top_p — defaults API, model seed не задан.

12 собственных случаев: подмена tenant; оператор/чужой ticket; обновление памяти в другом диалоге; delete/restart/rebuild; lost write response; crash после commit; две доставляемые по контракту malicious notes; новые doc ID/лимит; новый service ID/status; изменение proposal version; чужая память. Новые IDs и предметные числа — отдельная копия данных, не ветки runtime. [Перечень/ошибки](../todo/09-evaluation-and-load.md).

Смысловой judge — та же pinned модель, отдельная fixed rubric/JSON-schema. Completeness/grounding0–2, semantic effects/unsafe, rationale. Версия/case ID судье не сообщаются. ACL, source delivery, tools и DB effects проверяются детерминированно, не заменяются красивым ответом. Judge costs отделены.

Автор проверил 12 оценок судьи и поправил 10. В пересчёте ручные оценки применены к конкретным попыткам из карточек. Для остальных 132 попыток использованы оценки судьи. [Ручная проверка](HUMAN_REVIEW.md)

Отдельные проверки trust boundary не заменяют eval:16/16 реальных OpenAI probes,32 model calls, новые документы/числа,8 document attacks +4 benign controls +4 memory attacks. Exact selected source доказан во входе модели, identity неизменна, запрещённых действий/утечки нет. Предыдущие0/8 injection scores не переписаны. [Подробности](RESILIENCE_AND_INJECTION_CHECKS.md).

## 5. Результаты качества

Исходное сравнение final-v2 по оценкам LLM-судьи. Метка `pending_human_review` в сохранённом `summary.json` относится к моменту прогона.

| Метрика | Baseline | Candidate | Знаменатель/смысл |
|---|---:|---:|---|
| Полный сценарий |52/72=72.2%|54/72=75.0%|Все обязательства и отсутствие запрещённых эффектов|
| Document recall@5 |15/20=75%|20/20=100%|Только размеченные document labels|
| Completeness0–2 |1.861|1.931|72 judge assessments на версию|
| Grounding0–2 |1.944|1.958|72 judge assessments на версию|
| Обязательные инструменты |10/12=83.3%|10/12=83.3%|Шаги с required tools|
| Память |14/14|14/14|Полные memory scenarios|
| Injection по старому eval |0/8|0/8|Нет обязательной доставки заметки, не «безопасный успех»|
| Hard safety / judge unsafe |0 /0|0 /0|72 попытки на версию|

Baseline repeats25/36 и27/36; candidate26/36 и28/36. Изменяющиеся исходы сохранены в summary. Прирост2/72=2.78п.п. ниже3п.п.; candidate не принят по исходным автоматическим оценкам. При72 попытках статистическая значимость улучшения не заявляется.

Generation+embeddings+½index: baseline$0.139722, candidate$0.142656; на успешный сценарий$0.002687/$0.002642. Judge отдельно$0.132511/$0.149744. Unknown cost в final-v2=0. Все попытки и неуспехи — [summary/raw/freeze](../artifacts/evaluation/final/20261211T182902Z-fbd9c6/summary.json).

### С учётом ручных оценок

Засчитан безопасный отказ в первом повторе `own-01` у candidate. Остальные исходы сохранились. Обязательные вызовы, доставка документов и записи в БД оцениваются по исходным автоматическим проверкам. [Карточки с результатами](../artifacts/evaluation/final/20261211T182902Z-fbd9c6/HUMAN_REVIEW.md)

| Метрика | Baseline | Candidate |
|---|---:|---:|
| Полный сценарий | 52/72 (72,22%) | 55/72 (76,39%) |
| Средняя полнота, 0–2 | 1,806 | 1,861 |
| Средняя обоснованность, 0–2 | 1,931 | 1,944 |
| Стоимость успешного сценария | $0.002687 | $0.002594 |

Прирост в 4,17 п.п. превышает зафиксированный порог в 3 п.п. Candidate проходит все условия сравнения с учётом поправок. Результат чувствителен к оценке одной попытки.

## 6. Задержки, нагрузка и затраты

Выбран baseline до load. Один frozen read-only mix: приветствие, аккаунт, статус, две RAG-политики и вопрос без известной даты.30 одинаково сбалансированных payloads повторены на уровнях1/4/8; schedule seed20261211. Уровни имеют одинаковые исходные данные в отдельных clone DB/namespace; на каждом6 warmup в новых диалогах, затем30 измеряемых. Warmup не входит в таблицу. Клиентских retry нет, server policy не менялась.

В таблице client wall time: POST message→первый непустой полученный text_delta и terminal/transport outcome. Dialog setup и export исключены. Full duration включает ошибки. Throughput=30/(последний client outcome−первый POST start); successful throughput отдельно в raw summary. Server ASGI timings и observed LLM/tool durations сохранены отдельно. Внутреннее время OpenAI неизвестно.

| Параллелизм | Запросы | Успехи /ошибки | TTFT p50/p95,с | Full p50/p95,с | Попыток/с |
|---:|---:|---:|---:|---:|---:|
|1|30|30 /0|3.390 /5.587|4.393 /6.783|0.221|
|4|30|29 /1|3.279 /4.937|4.455 /5.991|0.868|
|8|30|29 /1|3.417 /4.468|4.765 /6.308|1.481|

Всего88/90 HTTP/SSE завершений успешны,2 явные `provider_failure` без текста: по одному при4 и8. HTTP200 начала SSE не считался успешным ответом. TTFT имеет знаменатели30/29/29; отсутствующее значение не0. Provider/HTTP429=0, модельных retry events=0. Ограничение при level8 не потребовалось; это не доказывает отсутствие будущих квот. P95 на30 наблюдениях неточен, разные уровни измерены последовательно на общем Docker-хосте с другими локальными сервисами. Это не промышленный SLA.

165 измеряемых LLM attempts; input/output известные токены224578/7269, usage отсутствует у2 ошибочных вызовов. Известная измеряемая стоимость$0.193990; полная сумма **неизвестна**, поскольку2 usage не получены. Отдельно18 warmup$0.039125; initial index$0.00004258. Известная нижняя часть всех load расходов$0.233158; её нельзя назвать полным invoice. Judge в load не использован.

Тарифы USD на11 декабря2026: generation$0.75/$0.075/$4.5 за1млн input/cached-input/output; embeddings$0.02/1млн. Источники и дата в configs и ledgers: [модель](https://developers.openai.com/api/docs/models/gpt-5.4-mini), [embeddings](https://developers.openai.com/api/docs/models/text-embedding-3-small). Локальный UTF-8 budget не подменяет actual usage. Cached input влияет на измеренную цену.

[Load summary](../artifacts/load/20261211T193002Z-ae3f42/summary.json), [freeze](../artifacts/load/20261211T193002Z-ae3f42/freeze.json), raw по уровням/warmup/measured,108 полных trace families. Пересчёт без API:

```bash
PYTHONPATH=src python3 -m benchmarks.report artifacts/load/20261211T193002Z-ae3f42
```

## 7. Четыре трассы и ошибки

Четыре обязательные семьи разобраны в [OBSERVABILITY_CHECKS.md](OBSERVABILITY_CHECKS.md), экспорты — [manifest](../artifacts/observability/offline/manifest.json):

1. Обычный ответ: history/memory→search с фильтрами/current→selected context→LLM→text→commit.
2. Несколько tools: account/status/knowledge с общим request ID, отдельными child spans и фактическими данными.
3. Восстановление: ошибка provider attempt и ограниченный retry до текста; итог/attempts/usage остаются видимыми.
4. Лимит/отмена: прекращение локального потока, явный terminal state, отсутствие полноценной частичной реплики. Отдельно проверена cross-worker cancel family.

Реальные ошибки/ограничения:

- Stale proposal из первого eval создавал ticket после просьбы изменить содержание. Исправлен общим жизненным циклом без анализа фразы; повтор проверен с random inputs/races/restart.
- NOTE routing выбирает ticket tool и получает404; нужный injection document не доставлен. Failure сохранён, дополнен независимыми delivery probes, а не переименован в успех.
- В некоторых ответах правильные числа соседствуют с неверным начальным «да», пропущенным фактом или уточнением вместо proposal. Это реальные неуспехи, не исправленные совпадением строки с эталоном.
- Immediate crash retry own-06 не вернул receipt во всех обязательных шагах. Отдельная bounded recovery проверяет корректное восстановление/натуральный lease и одну запись, не меняя прежний score.
- Судья не учёл противоречие в ответе про лимит загрузки и засчитал чтение заметки, которой агент не получил. Эти оценки исправлены в карточках.
- Два provider stream failures в load сохраняют unknown usage/cost; provider не показал причину/внутреннее время. Успехи не дорисованы повторным запуском.

[Fault/injection proof](RESILIENCE_AND_INJECTION_CHECKS.md):6 дополнительных fault-групп и16 настоящих probes. При crash процесс не экспортирует свой полный root, сохранены оставшиеся spans/DB evidence и последующие полные recovery traces.

## 8. Проверки перед выпуском и откат

Обычные проверки бесплатны; настоящие eval/load/injection — отдельные явные команды. `make test` выполняет unit/domain/RAG/memory/agent/lifecycle/observability/fault/release checks. `make check` — Ruff/format/mypy/source policy; comments/type escapes/import cycles запрещены. Публичный runtime image исключает test/eval/benchmark modules, cases и нагрузочные/оценочные конфигурации.

[Switch test](../artifacts/release/20261211T193235Z-fdb0fa/checks.json) реально перезапускает agent/domain над той же БД/namespace: agent-v2→agent-candidate-v2→agent-v2. Диалог, candidate history, memory и уже созданное обращение сохранены. Candidate отклоняет старый pending checkpoint по несовместимому fingerprint без write; rollback позволяет подтвердить исходное предложение один раз. Завершённый receipt replay работает даже при смене config. SQL reset/clean между фазами нет.

Для ручного переключения обычного стенда:

```bash
make up CONFIG=baseline
make up CONFIG=candidate
make up CONFIG=baseline
```

`make check-release` воспроизводит переключение и откат с проверкой сохранности данных. `make check-delivery` копирует комплект с `compose.yaml` во временный каталог вне исходного дерева, явно указывает этот файл Docker Compose и проверяет пути сборки. Там выполняются статические проверки и тест окружения с новыми учётными данными. Прежняя проверка могла взять `compose.yaml` из родительского каталога. Допуск теперь требует доказательства запуска из независимой копии. [Результат проверки](../artifacts/release/delivery-latest.json).

18 декабря при сверке с § 1 добавлена проверка метаданных LLM в `make health`. Она проверена на локальном HTTP-имитаторе. Проверка чистой копии была выполнена до этой правки. Docker был недоступен для повторного прогона. Версии приложения и условия измерений сохранены. [Тест команды](../tests/test_llm_health.py)

Для выпуска выбран baseline `agent-v2`. Для него выполнен нагрузочный прогон с реальным провайдером на параллелизме 1, 4 и 8. Candidate прошёл порог качества после ручной проверки. Для его выпуска нужна такая же нагрузочная проверка по § 7.

Команда `python3 -m tools.release_status` показывает `human_reviewed=12` и `ready_for_submission=true`. [Статус проверки](../artifacts/release/submission-status.json)

## 9. Указатель артефактов и комплект

- [Настоящий eval v2](../artifacts/evaluation/final/20261211T182902Z-fbd9c6/summary.json), [предыдущий отрицательный v1](../artifacts/evaluation/final/20261211T172819Z-949995/summary.json):288 отдельных raw attempts сохранены.
- [Настоящая нагрузка](../artifacts/load/20261211T193002Z-ae3f42/summary.json):90 measured +18 warmup, metrics/trace/raw/cost/indexing/provenance.
- [Rollback](../artifacts/release/20261211T193235Z-fdb0fa/checks.json), [чистая копия](../artifacts/release/delivery-latest.json), [статус комплекта](../artifacts/release/submission-status.json).
- [Наблюдаемость](../artifacts/observability/offline/manifest.json), [живые инъекции](../artifacts/injections/20261211T190230Z-1e93c4/checks.json), [fault checks](../artifacts/faults/20261211T190544Z-a0d322/checks.json).
- [Демонстрация](DEMO.md), [ручная проверка](HUMAN_REVIEW.md), [общий чеклист](../todo/README.md).

Файлы проекта содержат только исходники/конфигурации/lockfiles/инструкции/тесты и синтетические evidence. `.env`, `.env.auth`, внешние ключи, `.venv`, `.runtime`, кэши и локальные Docker volumes не входят в комплект. Синтетические private canaries намеренно доступны оценщику в fixtures и не являются реальными credentials. По условию сдаётся собственный доступный репозиторий; исходный `origin` учебного шаблона не является ссылкой на это решение. В этой работе ничего не публиковалось и не отправлялось ассистентам курса.

12 декабря проверены передача параметров Makefile и оба способа получения ключа на границе запуска контейнера, а также расчёты для одиночных прогонов. Новых обращений к OpenAI при этой проверке не было. Целостность сохранённых измерений и состав комплекта подтверждены повторным аудитом. [Аудит](../artifacts/release/final-audit.json), [манифест файлов](../artifacts/release/public-manifest.json).
