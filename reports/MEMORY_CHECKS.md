# Долговременная память: CRUD, поиск, изоляция и восстановление

Этот отчёт сохраняет результаты соответствующего этапа. Последующая интеграция диалогов, OpenAI и LangGraph описана в [AGENT_CHECKS.md](AGENT_CHECKS.md).

Проверено 11 декабря 2026 года, Docker Linux/arm64 на macOS. Реализована пользовательская память через API; диалоги, история, LangGraph, генерация ответов и SSE ещё не реализованы. Новых производственных зависимостей нет.

## Контракт

| Операция | Вход | Результат |
|---|---|---|
| `POST /v1/memories` | `{text}` + `Idempotency-Key` | Новый ID/version=1; replay возвращает текущую запись |
| `GET /v1/memories/{id}` | Собственный ID | Текущий факт либо tombstone без текста |
| `POST /v1/memories/search` | `{query}` | Релевантные текущие факты, bounded context, pipeline/trace IDs |
| `PATCH /v1/memories/{id}` | `{version,text}` | Следующая версия по CAS |
| `DELETE /v1/memories/{id}` | `{version}` | Следующая версия, deleted=true, text=null |

Bearer → текущая identity через domain API. Все чтения и записи ограничены server namespace, user ID и tenant ID; роль operator не расширяет права. Owner/tenant/namespace и оценочные поля из body отвергаются. Чужой и неизвестный ID дают одинаковый 404. Устаревший update/delete — 409; PATCH удалённого факта запрещён.

Сохранение повторяется с прежним ключом и исходным телом. Иное тело с тем же ключом конфликтует до embeddings. После изменения или удаления replay не откатывает состояние. Лимит активных фактов и owner-scoped session lock не позволяют конкурентным save превысить квоту или повторить платный запрос той же операции. Guard работает с autocommit, сетевой транзакции нет. Текст любой тематики проходит один алгоритм; известные предпочтения/планы/IDs в runtime не зашиты.

## Источник истины и векторный индекс

`agent.memory_facts` хранит текущий текст/hash, владельца, namespace, стабильный ID, version и deleted. Старый plaintext при update не сохраняется отдельной историей фактов; delete убирает текст из текущей записи. `agent.memory_vectors` хранит версию/hash/model-pipeline и vector без копии текста. Текущие права берутся из HTTP identity, а не из вектора или персонального утверждения.

Save/update получают embedding до короткой транзакции; source и vector фиксируются вместе. Update/delete используют ожидаемую версию. При конкурентных update ровно один результат становится текущим; другой получает 409. Проигравшая попытка update может израсходовать embedding — usage не скрывается. Delete не обращается к провайдеру.

Поиск использует exact cosine pgvector только среди owner/tenant/namespace, текущей версии/hash и NOT deleted. После ranking факты снова проверяются по источнику перед контекстом. Отстающий/повторно вставленный старый vector не проходит. Отсутствие нужного текущего vector обнаруживается до query embedding: 503 с действием `reindex-memory`; исходный факт при этом доступен владельцу через GET. Пустая живая память возвращает пустой контекст без платного вызова.

`make reindex-memory` восстанавливает только текущие неудалённые факты в том же namespace и настроенном pipeline. После внешнего вызова условная INSERT SELECT повторно проверяет version/hash/deleted; изменившийся факт пропускается, stale vectors очищаются. Нет переключаемого глобального snapshot, который мог бы оживить старую память. Ошибка embeddings не очищает существующие данные; повтор без отсутствующих векторов не вызывает API. Случай delete во время rebuild проверен с реально приостановленным HTTP-провайдером.

## Контекст и приватность

Memory context помечен `untrusted_user_memory`, authority=`personal_assertion`. Сохранённое утверждение не меняет доменный API и не выдаёт полномочия. Проверка того, как будущая LLM разрешает противоречие памяти и текущего API, ещё впереди.

Отбор ограничен отдельными `memory_top_k` и `memory_context_tokens`. Последнее — консервативная верхняя граница по UTF-8 байтам полного JSON envelope, включая метаданные, а не measured token usage. Целый факт либо пропуск по бюджету; общий бюджет с историей будет добавлен с диалогами. Результат содержит ID/версии выбранных фактов и является снимком на момент последнего recheck. Уже отправленные данные нельзя отозвать; перед новым использованием сохранённого контекста будущему агенту нужна повторная проверка.

Полный query/context находится в частной `agent.memory_retrieval_events` по trace ID с namespace/user/tenant. Jaeger получает только metadata: IDs, версии, scores, фильтры, бюджет, число recheck exclusions и `snapshot_ref`; текста фактов/запроса, bearer и ключа провайдера там нет. Пример административной выборки private snapshot:

```sql
SELECT payload
FROM agent.memory_retrieval_events
WHERE trace_id = 'TRACE_ID'
  AND namespace = 'SERVER_NAMESPACE'
  AND user_id = 'OWNER_USER_ID'
  AND tenant_id = 'OWNER_TENANT_ID';
```

Это аудит доверенного владельца окружения, не публичный SQL-инструмент агента. Предыдущие snapshots не являются источником будущей памяти. Публичные доказательства этого этапа содержат только синтетические предпочтения и случайные идентичности.

## Проверки

| Проверка | Результат |
|---|---|
| `make test` | 26 unit + 13 domain HTTP + 8 RAG HTTP + 9 memory HTTP |
| `make check-memory` / offline runner | 9/9, настоящий HTTP/PostgreSQL с имитатором embeddings |
| `python3 -m tools.check_memory --live-key-file /absolute/path/key-file` | 7/7 с OpenAI, 2 pause/outage-теста явно skipped |
| `make check` | Ruff/format для 40 Python-файлов, strict mypy для 20 runtime-файлов, source/layout policy |
| `make check-environment` | 9 проверок среды и сохранности после down/up |
| Основное окружение | Миграция 005 применена, RAG индекс сохранён, пустой rebuild памяти не сделал платных вызовов |

Проверены аутентификация/неизвестные поля, owner/operator/другая организация, два server namespace, save replay/body mismatch/quota/tombstone, update/delete CAS, stale vectors после update/delete, восстановление из источника, отсутствие лишнего embedding при replay/rebuild, сбой провайдера, одновременные update, save во время save, delete во время update/rebuild и metadata-only Jaeger. Контрольные данные имеют новые IDs и тексты/числа; приложение не получает metadata оценщика.

PostgreSQL, agent/domain, второй namespace-agent и Jaeger действительно перезапускались. Новый HTTP-клиент после этого получил прежний актуальный факт и tombstone, а search вернул только живую память. Настоящих диалогов пока нет: междиалоговое применение моделью и история не считаются проверенными. Временные Compose-проекты, контейнеры, сети и тома удалены с проверкой.

Имитатор генерирует общие детерминированные vectors и проверяет только контракты. В live smoke новая формулировка про целевую ОС выбрала нужное предпочтение среди нескольких фактов; это небольшая проверка семантики, не итоговая оценка baseline/candidate. Результаты имитатора не смешиваются с качеством OpenAI.

## Расходы и доказательства

Общий ledger различает `memory_index` и `memory_query`; у попыток есть operation ID, модель/размерность, outcome, duration, provider usage и оценка стоимости с источником/датой. Неизвестный usage после отказа остаётся NULL. Финальный live-прогон: **23 embedding-вызова, 384 input tokens, оценка $0.00000768**, unknown usage=0, генераций LLM=0. Ставка и дата находятся в конфигурации и результате; это оценка сохранённого прогона, не счёт провайдера.

- [Offline result](../artifacts/memory/offline/checks.json), [context](../artifacts/memory/offline/retrieval.json), [Jaeger trace](../artifacts/memory/offline/trace.json).
- [OpenAI result](../artifacts/memory/live/checks.json), [context](../artifacts/memory/live/retrieval.json), [Jaeger trace](../artifacts/memory/live/trace.json).
- [Финальный аудит](../artifacts/memory/audit.json): 0 утечек учётных данных, права локальных секретных файлов 0600, корректные ссылки, отсутствие временных контейнеров/сетей/томов, здоровое основное окружение и прежний RAG index ID.
- [API и команды](../README.md), [пункты todo](../todo/05-memory.md), [решения ADR](../todo/01-architecture-adr.md).

## Порядок в репозитории и границы

Тестовые Compose overlays перенесены в `tests/compose`, имитаторы — в `tests/support`; все ссылки/команды обновлены и реальные domain/RAG регрессии прошли. Логи находятся в исключённой `.runtime/logs`, production-код — в `src`, миграции — в `migrations`, настройки — в `configs`, отчёты и выбранные доказательства — в `reports`/`artifacts`. Source policy не допускает исходники, SQL, данные, логи и архивы в корне. Системные файлы и секреты исключены из Git/build context. Выданные условие/данные/валидатор/сценарии и существующие учётные данные сохранены.

M2–M6 выполнены; M7/M8 частичны в части memory context и сохранности фактов. M1/M9/M10, история, применение памяти LLM, SSE/отмена, полная классификация причин исключения каждой записи и итоговый эксперимент остаются открытыми. Linux/amd64, Windows/WSL2 и GitHub Actions отдельно ещё не проверялись.
