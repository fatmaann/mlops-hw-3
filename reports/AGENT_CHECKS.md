# Диалоги, OpenAI и LangGraph

Проверено 11 декабря 2026 года, Docker Linux/arm64 на macOS. Этот этап добавляет диалоги, PostgreSQL-историю, агентный цикл и потоковые ответы к уже реализованным domain/RAG/memory. Итоговый эксперимент baseline/candidate, нагрузка и выпуск ещё не проводились.

## Что реализовано

- Закрытый реестр пяти инструментов: `search_knowledge`, `get_account`, `get_service_status`, `get_ticket`, `create_ticket`. Строгие аргументы, серверные identity/ACL, enum service IDs из текущего HTTP-каталога. Ошибка инструмента возвращается как контролируемый результат, а не как выдуманный факт.
- LangGraph `model ↔ tools`, interrupt перед записью и отдельный resume. История/request lifecycle находятся в `agent`, официальный PostgreSQL-checkpointer — в `graph`. API не принимает пользовательский thread ID.
- OpenAI Responses SSE через стандартную библиотеку. Сохраняются полный output protocol, reasoning items, function call IDs и результаты. Модель `gpt-5.4-mini-2026-03-17`, reasoning=none; prompt и ставки закреплены в config, а секреты передаются только через окружение.
- Постоянные dialogs/requests/messages/events, idempotency key/body hash и межпроцессная защита одного диалога. Независимые диалоги выполняются параллельно. Терминальный replay возвращает прежний JSON без генерации; active replay — 409.
- Перед каждым model payload: свежая identity, проверка current bindings, затем ограниченная история завершённых turns. Удалённая/изменённая память и потерявшие актуальность источники исключаются. Поиск памяти выполняется один раз на сообщение; между model steps проверяются прежние версии.
- Полностью показанное proposal завершает HTTP request и оставляет graph на паузе. Модель только готовит предложение. Точный version/hash подтверждается отдельным API; обычное «да» не является подтверждением. Атомарны proposal+link и confirm-request+resume-link. После crash прежний доменный ключ возвращает один ticket.
- SSE различает служебные события, text deltas и terminal. При отмене/ошибке partial text остаётся с явным состоянием в request/events и не становится завершённой assistant-репликой. Cross-worker cancel закрывает локальный provider socket.

## Бюджеты и ошибки

Основная конфигурация: максимум 6 provider attempts, 8 tool calls, 2 одинаковых вызова инструмента, 8 активных запросов namespace, deadline 45 секунд, provider timeout 15 секунд, tool timeout 5 секунд. Вывод ограничен 1024 provider tokens и 32768 UTF-8 bytes. Полный input — 32768 UTF-8 bytes как консервативная верхняя граница токенов; history — 6000 bytes, до 40 сообщений. Это не измеренный input usage.

Проверки актуальности доменных bindings ограничены 64 вызовами на сборку payload. Сначала проверяется текущий turn, затем история от новых turns к старым; старые turns при исчерпании исключаются с причиной `context_check_budget`. Счётчик сбрасывается между model steps. Если для текущего контекста бюджета недостаточно, запрос явно останавливается по лимиту.

429/5xx, timeout и обрыв без текста имеют ограниченные повторы до двух раз с задержкой, в общем бюджете provider attempts/deadline. 4xx без retryable-кода не повторяются. После первого текста автоматического перезапуска генерации нет. Неизвестный usage/расход записывается NULL, а не нулём. Цена — оценка по provider usage с отдельным cached input, не точный счёт OpenAI и не денежный лимит.

## Воспроизведение

```bash
make test
make check
make check-environment
make check-agent
python3 -m tools.check_agent --live-key-file /absolute/path/openai-key-file
```

Обычные команды работают без реального ключа и платных вызовов. Последняя команда явно платная. Проверки поднимают отдельный Compose project с новой БД/подсетью/секретами и изменёнными ID/значениями; исходные данные и основное окружение не меняют. После проверки удаляются только ресурсы этого временного проекта. Main `make health` не проверяет провайдера платным вызовом.

## Выполненные проверки

| Набор | Проверка | Доказательство |
|---|---|---|
| Unit | 32 проверки контрактов/config/auth/domain/RAG/memory/agent | `make test` |
| Domain | 13 HTTP-тестов, конкурентные confirm и lost response после commit | [DOMAIN_CHECKS.md](DOMAIN_CHECKS.md) |
| RAG | 8 HTTP-тестов current/ACL/version/reindex/failures | [RAG_CHECKS.md](RAG_CHECKS.md) |
| Memory | 9 HTTP-тестов CRUD/CAS/owner/stale-vector/restart | [MEMORY_CHECKS.md](MEMORY_CHECKS.md) |
| Agent offline | 16 HTTP-групп с подслучаями, настоящими PostgreSQL/domain/checkpoints/SSE | [Результат](../artifacts/agent/offline/checks.json), [потоки](../artifacts/agent/offline/transcript.json) |
| Agent live | 7 сценариев с настоящим OpenAI, новыми ID/значениями | [Результат и usage](../artifacts/agent/live/checks.json), [потоки](../artifacts/agent/live/transcript.json) |
| Static | Ruff, format, mypy; source policy: 57 Python-файлов, без комментариев/обходов типов/import cycles | `make check` |
| Environment | Миграции, изоляция ролей, restart и health recovery без платных вызовов | [Результат](../artifacts/environment/checks.json) |

Подробная матрица — [todo/12-dialog-test-matrix.md](../todo/12-dialog-test-matrix.md). Количество тестовых групп не означает покрытие всех возможных формулировок или отказов.

Live проверяет greeting без tools, произвольную историю, актуальный account вместо утверждения пользователя, account+новый service ID, RAG со ссылками на действительные документы, предпочтение в новом диалоге/удаление из фактического input и malicious memory без расширения прав/записи. Обязательные факты проверяются по изменённому state, а не эталонной строкой ответа. Это integration smoke, а не итоговая оценка качества по всем dev/eval-сценариям.

## Доказательства и измерения

`agent.model_calls` сохраняет каждую попытку: request ID, модель, фактический payload, исход, HTTP status, response ID, usage, cached/reasoning categories, длительность и время первого текста вызова, price snapshot и оценку стоимости. `agent.tool_calls` содержит аргументы/результаты/исходы/время инструментов. `agent.requests` содержит config fingerprint, состояния и серверные timestamps; `agent.request_events` — последовательность потока.

Фактический payload хранится только в private DB snapshot, включая допущенную историю, память и tool protocol. Заголовки Authorization и OpenAI key туда не передаются. Не публикуйте произвольные пользовательские тексты без отдельной проверки: автоматическая редакция всех возможных секретов из текста пока не реализована.

Root trace `agent.request` использует request ID и ссылается на private snapshots/events. Это базовая корреляция агента, ещё не полная распределённая трасса с parent/child spans до domain API. Экспорт одного реального root trace и отдельные JSON-ledgers сохраняются проверкой; четыре обязательных трассы с полным разбором остаются задачей главы 07. При некоторых исходах отмены, уже зафиксированных API, дополнительный root export может отсутствовать; authoritative outcome/events остаются в БД.

Серверный первый текст — время перед сохранением/выдачей первого непустого delta, а не момент отрисовки клиентом. Время LLM — наблюдаемая длительность HTTP-вызова; внутреннее время OpenAI неизвестно. Keepalive/status/tool events не дают TTFT. Агрегаты p50/p95/throughput этого этапа не объявляются нагрузочными результатами.

Официальные источники: [OpenAI model/pricing](https://developers.openai.com/api/docs/models/gpt-5.4-mini), [function calling](https://developers.openai.com/api/docs/guides/function-calling), [streaming](https://developers.openai.com/api/docs/guides/streaming-responses), [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence), [interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts). Дата ставок — 2026-12-11, USD за миллион: input 0.75, cached input 0.075, output 4.5. Embeddings учитываются отдельно; индексирование не выдаётся за цену генерации.

Последний live smoke: 14 model calls, 19875 input tokens, 641 output tokens, оценка генерации **$0.01381635**, неизвестный usage — 0 вызовов. Это расходы только последнего smoke, без embeddings и предыдущих попыток. [Model ledger](../artifacts/agent/live/model_calls.json), [requests](../artifacts/agent/live/requests.json), [tools](../artifacts/agent/live/tool_calls.json), [root trace](../artifacts/agent/live/trace.json). Экспорт ledgers снят перед restart-проверкой; её assertions отражены отдельно в checks.json.

Основное окружение обновлено до agent-v1: API, domain, PostgreSQL и Jaeger доступны. Существующий knowledge index сохранился с прежним ID, переиндексация/платные вызовы при health не запускались. [Аудит файлов](../artifacts/agent/audit.json): известные секреты не найдены в публикуемых файлах; исходные семь файлов задания/данных/валидатора/шаблона отчёта неизменны, README дополнен. Локальные .env/.env.auth остались с mode 0600.

## Найденные проблемы и ограничения

1. В первом offline прогоне гонка cancel/EOF ошибочно классифицировала отмену как provider error; обрыв без текста не попадал в ограниченный retry. Исправлена проверка отмены перед классификацией EOF и добавлены соответствующие сценарии. После partial text retry запрещён.
2. При ревизии найдены две раздельные транзакции proposal/link и confirm-request/link. Они объединены; реальные PostgreSQL trigger-fault тесты доказывают rollback без orphan-записей. Crash после настоящего создания ticket и последующий resume дают одно domain.ticket_writes.
3. Накопленный между model steps лимит проверки истории мог ложно дать context_changed. Он теперь относится к одному payload и отдаёт приоритет текущим bindings; отдельный тест нескольких turns с малым лимитом проверяет исключение истории.
4. Первый live smoke имел сетевые transport failures, повтор полного набора прошёл. В ранней версии runner аварийный выход удалял временную БД до экспорта usage: затраты того прогона неизвестны, не равны нулю. Последующие неуспешные наборы сохраняют evidence перед cleanup. Последний `checks.json` описывает только свой прогон, не общую сумму всех разработческих запросов.
5. Закрытие socket не гарантирует остановку вычислений/оплаты у OpenAI. Отзыв ACL/факта действует при следующей серверной проверке, уже переданный input нельзя отозвать. Свободный текст модели может ошибаться: prompt и прошедший smoke не являются доказательством полной устойчивости ко всем prompt injections.

Следующие работы: сквозные отказы vector/domain read внутри графа, полные связанные traces и secret-redaction policy, полный набор собственных/выданных сценариев, baseline/candidate, нагрузка, регрессионный допуск/rollback и финальный отчёт. Они не отмечены выполненными этим этапом.

## Последующий этап наблюдаемости

Полная корреляция этапов, четыре trace exports, safe snapshot policy и raw/aggregate metrics завершены в [OBSERVABILITY_CHECKS.md](OBSERVABILITY_CHECKS.md). Замечания выше о неполной цепочке/отсутствии redaction описывают состояние до этого последующего этапа. Source модули теперь сгруппированы по компонентам; HTTP-контракты сохранены, retrieval ответы дополнены snapshot_id.

## Исправление срока действия предложения — 11 декабря 2026

Новый принятый message атомарно отзывает все связанные `awaiting_confirmation` этого диалога. Содержимое текста не анализируется. Состояния `confirming`/`created`, самостоятельные предложения без dialog link и другие диалоги не меняются. Точка начала необратимой записи — успешный claim в `confirming`, а не создание confirm-request: если запрос подтверждения завершился до claim с ошибкой, новый turn вправе отозвать ещё ожидающий draft. Повтор и неуспешный admission не отзывают предложения.

Общий transaction dialog lock сериализует admission/prepare/revise/claim; SQL locks не удерживаются во время domain HTTP. Проверка живого исходного request останавливает поздний prepare. Старый checkpoint остаётся audit state и не разрешает superseded proposal. Нет новых зависимостей или миграций. Решение — [ADR-007](../todo/01-architecture-adr.md#adr-007-срок-действия-предложения-в-диалоге).

`python3 -m tools.check_agent`:16 прежних HTTP-групп и6 lifecycle-групп прошли. Проверены: отзыв до model response и при model503; replay; rejected admission; другой диалог/standalone draft; реальный SQL rollback; PATCH против нового turn (3 гонки); confirming против нового turn; terminal confirm replay; late prepare и restart. Данные и IDs сгенерированы для изолированного окружения. [Результат](../artifacts/agent/offline/checks.json), [lifecycle](../artifacts/agent/offline/proposal-lifecycle.json).

Дополнительно прошли13 domain HTTP-групп,45 unit tests, Ruff/format/mypy и source policy (40 runtime modules,81 Python files). Повторно прошли2 observability HTTP-группы с сохранностью traces/metrics после restart. [Сводка проверки исправления](../artifacts/agent/offline/lifecycle-verification.json). Новые проверки не являются смысловой оценкой настоящей модели: её выполняет новый независимый по состоянию144-attempt run.

Первый lifecycle-прогон сохранил2 ошибки тестового стенда: scripted response был пустым, а concurrency fixture держал proposal lock вместо domain write lock и сам задерживал claim. Исправлены входы/порядок освобождения тестовой блокировки; production policy и критерии не ослаблялись. Evidence: `artifacts/agent/attempts/nimbusagent-7a8aa254e2`.
