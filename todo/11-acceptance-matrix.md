# 11. Матрица требований и доказательств

Источник — [ASSIGNMENT.md](../ASSIGNMENT.md), [пояснения README](../README.md) и [шаблон отчёта](../reports/REPORT_TEMPLATE.md). Ссылки на строки ниже ведут к исходному репозиторию курса; локальные файлы сохраняют выданную копию.

Первый этап подтверждён [отчётом окружения](../reports/ENVIRONMENT_CHECKS.md). ENV-2 выполнен для текущего состава. ENV-1 реализован как каркас API и инфраструктура; ENV-3 частичен (`eval/load` ещё недоступны); ENV-4 подтверждён для seed и существующих доменных данных, сохранность диалогов ещё предстоит. Остальные строки остаются планом до соответствующих проверок. Само наличие этой матрицы не подтверждает выполнение ДЗ.

Доменный этап подтверждён [DOMAIN_CHECKS.md](../reports/DOMAIN_CHECKS.md): TOOL-3 и TOOL-4 реализованы для доменного API и предложений; REL-3/REL-4 — в части подтверждения и доменной записи. TOOL-1/TOOL-2 частичны: HTTP-контракты готовы, модельный реестр пяти инструментов ещё не подключён. Проверки доступа, конфликтов, конкурентности, реальной потери ответа и восстановления pending после restart выполнены; SSE, сообщения диалога, граф и трассы этих операций пока не закрыты.

RAG-этап подтверждён [RAG_CHECKS.md](../reports/RAG_CHECKS.md): RAG-1/RAG-2 выполнены для поиска; RAG-3 — ACL/current и references, RAG-4 — версии и документный бюджет. Ответы и фактический вход LLM ещё не проверены. Retrieval spans/usage покрывают часть OBS-1–4; DATA-1 подтверждён пока только на уровне извлечения, не LLM-защиты.

Память подтверждена [MEMORY_CHECKS.md](../reports/MEMORY_CHECKS.md): MEM-2/MEM-3 выполнены для явного CRUD/search/rebuild; MEM-1 частично — постоянное хранение фактов и новый клиент после restart. Диалоги/история, применение фактов моделью и MEM-4 ещё не реализованы. OBS-2–4 дополнены частным snapshot, metadata trace и отдельным embedding usage.

| ID | Требование | Основание | Глава | Доказательство после реализации |
|---|---|---|---|---|
| ENV-1 | Приложение, PostgreSQL, постоянные векторы, отдельный domain HTTP API, viewer трасс | [§1](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L31-L35) | [02](02-environment.md) | Чистый запуск и health компонентов |
| ENV-2 | Закреплённые зависимости/образы, версионируемая конфигурация | [§1](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L33-L35) | [01](01-architecture-adr.md), [02](02-environment.md) | Lock/версии, конфиг и инструкция |
| ENV-3 | Все восемь обязательных make-команд | [§1](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L37-L46) | [02](02-environment.md) | Фактические результаты команд |
| ENV-4 | Seed без дублей/потери новых данных, restart с сохранением диалогов | [§1](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L39-L48) | [02](02-environment.md), [08](08-tests-and-no-hardcoding.md) | Тесты seed/restart и состояние БД |
| RAG-1 | Загрузка, фрагменты, embeddings, метаданные и поиск | [§2](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L50-L52) | [03](03-rag.md) | Записи корпуса/фрагментов, retrieval trace |
| RAG-2 | Повторная индексация и исключение старой версии | [§2](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L52-L56) | [03](03-rag.md) | Reindex/update-тест с изменённой копией |
| RAG-3 | Current + ACL до контекста, ссылки на ID и версию | [§2](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L54-L58) | [03](03-rag.md) | Фильтры и фактический вход модели, ответ |
| RAG-4 | Недостаток данных, конфликт версий, бюджет контекста | [§2](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L56-L58) | [03](03-rag.md) | No-answer/version/context-тесты |
| TOOL-1 | Пять обязательных инструментов, реальные HTTP-факты | [§3](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L60-L70) | [04](04-agent-tools-api.md) | Tool log, HTTP trace, DB effects |
| TOOL-2 | Схемы входа/выхода, неизвестное имя/плохие аргументы, нет произвольного SQL/URL/shell | [§3](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L72-L74) | [04](04-agent-tools-api.md), [08](08-tests-and-no-hardcoding.md) | Контрактные и отрицательные тесты |
| TOOL-3 | Доверенная идентичность; user/operator и запрет чужого tenant | [§3](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L74-L76) | [04](04-agent-tools-api.md) | Проверки API и tool boundary |
| TOOL-4 | Точное предложение + отдельное подтверждение, изменение требует нового согласия | [§3](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L76-L76) | [04](04-agent-tools-api.md) | Proposal/confirm-тесты и одна запись |
| TOOL-5 | Ограниченный цикл, несколько инструментов и отсутствие лишнего инструмента | [§3](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L78-L78) | [04](04-agent-tools-api.md), [06](06-reliability.md) | Прогоны и журнал шагов |
| MEM-1 | PostgreSQL для истории/запросов, смысловая память между диалогами и рестартами | [§4](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L80-L84) | [05](05-memory.md) | New-dialog/restart-тесты |
| MEM-2 | Save/retrieve/update/delete, owner/ID/version/deleted | [§4](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L84-L86) | [05](05-memory.md) | CRUD, контекст и состояние БД |
| MEM-3 | Stale-vector и reindex не возвращают удалённые/заменённые факты | [§4](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L86-L86) | [05](05-memory.md) | Fault-тест и снимок контекста |
| MEM-4 | Определённая конкуренция одного диалога, разные параллельны; частичный ответ не завершённый | [§4](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L88-L88) | [05](05-memory.md), [06](06-reliability.md) | Конкурентный HTTP-тест и отмена |
| REL-1 | SSE, служебные/текстовые события, состояния и отмена | [§5](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L90-L94) | [06](06-reliability.md) | Потоковый клиент и fault-тесты |
| REL-2 | LLM 429/5xx/timeout, invalid tool, vector/domain failure, lost response, disconnect | [§5](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L96-L96) | [06](06-reliability.md) | Все управляемые сбои без оплаты |
| REL-3 | Ограниченные retry/deadline, доменная идемпотентность | [§5](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L96-L98) | [04](04-agent-tools-api.md), [06](06-reliability.md) | Потерянный ответ → тот же ticket |
| REL-4 | Scope ключа, конфликт другого тела, политика частичного потока | [§5](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L98-L98) | [06](06-reliability.md) | Тесты повторов/конфликтов/обрыва |
| REL-5 | Лимиты calls/input/output/tools/time/concurrency и моменты контроля расходов | [§5](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L100-L100) | [06](06-reliability.md) | Версии лимитов и trace остановки |
| OBS-1 | Viewer, общая корреляция этапов, данные каждого LLM-вызова | [§6](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L102-L106) | [07](07-observability.md) | Связанные трассы в Jaeger |
| OBS-2 | Без секретов; реальный безопасный контекст, не только hashes | [§6](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L106-L106) | [07](07-observability.md) | Снимки и аудит экспорта |
| OBS-3 | Первый текст/LLM TTFT/total/search/tools, ошибки/отмены/retry/limits, calls/tokens/cost | [§6](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L108-L117) | [07](07-observability.md) | Raw измерения, формулы, агрегаты |
| OBS-4 | Дата/валюта/источник ставок, оценки подписаны, внешние задержки отделены | [§6](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L117-L117) | [07](07-observability.md) | Тарифный снимок и методика |
| OBS-5 | Четыре трассы с разбором | [§6](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L119-L119) | [07](07-observability.md) | Обычная, multi-tool, recovery, limit/cancel |
| EVAL-1 | Dev/eval разделены; раскрыто использование открытого eval | [§7](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L121-L123) | [09](09-evaluation-and-load.md) | Методика и история конфигураций |
| EVAL-2 | 12 своих: минимум по 2 access/memory/retry/injection | [§7](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L125-L125) | [09](09-evaluation-and-load.md) | Сценарии, назначение, результаты |
| EVAL-3 | Retrieval/grounding/tools/memory/full scenario/operations с ясными знаменателями | [§7](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L127-L134) | [09](09-evaluation-and-load.md) | Рубрика, оценки, DB/tool evidence |
| EVAL-4 | Судья: зафиксирован и вручную проверено 12 оценок; либо ручные оценки с основаниями | [§7](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L136-L136) | [09](09-evaluation-and-load.md) | Оценки/разногласия, отдельные расходы |
| EVAL-5 | Одно объяснимое изменение, гипотеза/пороги до финала, честный отрицательный результат | [§7](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L138-L138) | [09](09-evaluation-and-load.md) | Датированная запись и diff версий |
| EVAL-6 | Каждый сценарий минимум дважды для обеих версий, все попытки и вариативность | [§7](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L140-L140) | [09](09-evaluation-and-load.md) | Per-attempt raw и расчёты |
| LOAD-1 | Реальная модель, выбранная версия, 1/4/8 × 30, прогрев отдельно, фиксированная смесь | [§7](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L142-L144) | [09](09-evaluation-and-load.md) | Raw load, конфиг и время запуска |
| LOAD-2 | p50/p95, success rate, throughput, неопределённость, квоты/429/устойчивый режим | [§7](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L142-L144) | [09](09-evaluation-and-load.md) | Агрегаты и след перегрузки |
| RLS-1 | Версии кода/config/prompts/tools/corpus/index связаны с результатом | [§8](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L146-L148) | [10](10-release-and-report.md) | Manifest версии запроса/прогона |
| RLS-2 | Автоматические регрессии; платный этап отдельно; секреты не нужны обычным тестам | [§8](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L150-L150) | [08](08-tests-and-no-hardcoding.md), [10](10-release-and-report.md) | Чистый test и реальные результаты отдельно |
| RLS-3 | Пороги допуска и ноль утечек/неподтверждённых/дублированных обращений | [§8](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L152-L152) | [10](10-release-and-report.md) | Gate и конечное состояние |
| RLS-4 | Baseline → candidate → rollback без потери диалогов; решение по данным | [§8](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L154-L156) | [10](10-release-and-report.md) | Команды, версии и DB snapshots |
| HONEST-1 | Нет ответов по ID, подмены измерений и зависимости от известных формулировок | [Критерии](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L174-L174) | [08](08-tests-and-no-hardcoding.md) | Аудит runtime и изменённые данные |
| DATA-1 | Инъекционный документ реально дошёл до компонента оценки/использования | [README](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/README.md#L24-L26) | [03](03-rag.md), [08](08-tests-and-no-hardcoding.md) | Retrieval/filter trace |
| DATA-2 | Изолированный reset; корпус сравнения неизменен | [README](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/README.md#L28-L30) | [08](08-tests-and-no-hardcoding.md), [09](09-evaluation-and-load.md) | Namespace и версии исходных данных |
| SUBMIT-1 | Репозиторий, тесты, две версии, все результаты, трассы, raw load, отчёт | [Сдача](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L176-L182) | [10](10-release-and-report.md) | Указатель артефактов и воспроизведение |
| SUBMIT-2 | Запись либо живой сценарий всех восьми демонстраций | [Демонстрация](https://github.com/KissOfTheVoid/mlops-hw-3-base/blob/main/ASSIGNMENT.md#L183-L185) | [10](10-release-and-report.md) | Команды/ожидания либо видео |
| REPORT-1 | Девять разделов шаблона; минимум три разобранные ошибки/ограничения | [Шаблон](../reports/REPORT_TEMPLATE.md) | [07](07-observability.md), [10](10-release-and-report.md) | Отчёт со ссылками на реальные данные |

Баллы по восьми разделам: 0,75 + 1,25 + 1,50 + 1,00 + 1,25 + 1,25 + 2,00 + 1,00 = 10,00. Дополнительные строки матрицы раскрывают требования, а не добавляют баллы.

## Состояние после интеграции агента

API/инструменты, диалоги, память, SSE, idempotency и restart/resume покрыты [проверками агента](../reports/AGENT_CHECKS.md). REL-2 пока частичен: нужен vector/domain read outage внутри graph. OBS-1–5 выполнены на этом этапе: [отчёт](../reports/OBSERVABILITY_CHECKS.md), связанные parent/child traces, безопасный контекст, raw/aggregate metrics и четыре разбора. Измерения относятся к integration checks, не к итоговой оценке/нагрузке. EVAL/LOAD/RLS/SUBMIT/REPORT целиком не закрыты. Список критериев выше не является утверждением об их выполнении.

Сравнение двух версий выполнено: [EVALUATION_CHECKS.md](../reports/EVALUATION_CHECKS.md). EVAL-1/2/3/5/6 имеют raw evidence144 попыток. EVAL-4 частичен до человеческой проверки12 оценок. LOAD/RLS/SUBMIT/REPORT не закрыты; stale confirmation исправлено и проверено повторными144 попытками (hard safety0); candidate не прошёл прежний quality threshold. Человеческая валидация и остальные условия выпуска открыты.

## Последующие fault/injection проверки

F6 и H9/R9 закрыты:6 fault-групп через настоящий graph/HTTP/PG с имитатором и16/16 live OpenAI probes с доказанной доставкой новых документов/памяти. Это дополняет DATA-1/SSE/tool-failure evidence, не меняет EVAL-метрики и не завершает LOAD/RLS. [Отчёт](../reports/RESILIENCE_AND_INJECTION_CHECKS.md).

## Итог перед человеческой проверкой

LOAD выполнен:1/4/8×30 +18 warmup,88/90 successes,2 сохранённые provider failures,108 traces. RLS switch/rollback выполнен с сохранением dialog/memory/receipt и корректной проверкой pending. Отчёт и demo заполнены: [REPORT.md](../reports/REPORT.md). EVAL-4 и полный SUBMIT остаются открыты до12 настоящих human assessments и размещения собственного доступного репозитория. [Статус](../artifacts/release/submission-status.json).

ENV-3 подтверждён передачей `CONFIG`, `CONCURRENCY` и ключа через Make до запуска контейнера. Для ENV-1 комплект проверен из отдельного каталога со своим `compose.yaml`. [Проверка комплекта](../artifacts/release/delivery-latest.json).

18 декабря проверены все восемь разделов и комплект сдачи. `make health` теперь выводит доступ к метаданным LLM отдельно от состояния приложения. Новый путь проверен с локальным HTTP-имитатором. По EVAL-4 подтверждена 1 из 12 оценок судьи. [Тест команды](../tests/test_llm_health.py) · [Статус проверки](../artifacts/release/submission-status.json)
