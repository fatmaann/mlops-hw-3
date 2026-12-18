# Трассы и метрики

Проверено 11 декабря 2026 года, Docker Linux/arm64 на macOS. Выполнен §6 задания и todo/07. Сравнение baseline/candidate, нагрузка и итоговый выпуск сюда не входят.

## Реализация

`observability/tracing.py` связывает этапы через stdlib contextvars и существующий OTLP/HTTP JSON exporter. Agent request ID совпадает с root trace ID; W3C traceparent передаётся в domain API. Дочерние spans: history/context, memory, knowledge search, каждый model attempt, tools, domain client/server, stream delivery и commit. Worker и monitor явно получают исходный context; cross-worker cancel commit относится к исходному request, а не теряется в отдельной трассе управляющего HTTP-запроса.

Jaeger получает metadata, source/memory IDs/версии и snapshot references. Фактический model input, history, memory и tool results хранятся в private PostgreSQL snapshots с общей redaction policy. Trace ID объединяет запрос, а snapshot_id различает отдельные поиски, включая несколько поисков в одной family.

Миграция 007 добавляет receive/emit/HTTP-finish timestamps, root span ID и embedding correlation. Первые шесть миграций не изменялись. Метрики вычисляются read-only из существующих ledgers, отдельной таблицы/платформы метрик и новых производственных зависимостей нет.

## Четыре требуемых примера

Это управляемые протокольные сценарии: LLM/embeddings имитированы, но HTTP API, PostgreSQL, domain API, LangGraph/checkpoints и Jaeger настоящие. Они проверяют поведение и наблюдаемость, не качество генерации реальной модели.

| Пример | Trace ID | Spans | Исход | Первый текст, мс | Доказательство |
|---|---|---:|---|---:|---|
| normal | `cb1da3ac4ec8bcc5ab54125abf7e17ba` | 43 | completed | 3365.56 | [экспорт](../artifacts/observability/offline/trace-normal.json) |
| multiple-tools | `87aaa18af4b1ea053a09f30118598ce7` | 46 | completed | 1371.12 | [экспорт](../artifacts/observability/offline/trace-multiple-tools.json) |
| recovery | `dec7b7a17999ef0a2c7d260986d35cad` | 26 | completed | 1054.95 | [экспорт](../artifacts/observability/offline/trace-recovery.json) |
| limit | `b8c5bf5637e7c7fc1d3ba2aafc95875c` | 23 | error | NULL | [экспорт](../artifacts/observability/offline/trace-limit.json) |

**normal**: Модель запросила search_knowledge; доступные текущие фрагменты попали в следующий фактический model input. Источники и context сохранены в private snapshot.

**multiple-tools**: Два schema-validated инструмента прочитали действительный account и допустимый service status через domain HTTP. Оба результата вернулись в model protocol.

**recovery**: Первая LLM-попытка получила управляемый 503 до текста. Выполнен один ограниченный retry; вторая попытка завершилась. У первой usage/цена неизвестны.

**limit**: Whitespace delta не дал пользовательский TTFT. Следующий текст превысил output byte budget; запрос error/output_budget, полного assistant turn нет. Provider мог наблюдать текст раньше отказа emit.

Дополнительно [cross-worker cancel trace](../artifacts/observability/offline/trace-cancel.json) подтверждает реальную отмену при открытом исходном SSE и наличие изменившего состояние commit в исходной trace family. Parent IDs всех обязательных экспортов принадлежат spans той же trace; в каждом присутствуют service.name агента и domain.

## Метрики и расходы

[Raw](../artifacts/observability/offline/raw.json), [агрегаты](../artifacts/observability/offline/metrics.json), [manifest](../artifacts/observability/offline/manifest.json), [версии source/prompts](../artifacts/observability/offline/versions.json).

В таблице выбранных четырёх сценариев: 4 terminal requests, 3 completed, 1 error/limit; error=25%, limit=25%, retried=25%, cancelled=0%. Эти доли описывают внесённые сбои данной проверки. Дополнительная отмена — отдельный сценарий вне этого manifest; она не выдаётся за нулевое число отмен во всём тестовом окружении.

- Первый пользовательский текст: HTTP receive → успешный ASGI send первого непустого text_delta. Status/tool/keepalive/whitespace не учитываются. Это серверная граница, клиентская отрисовка не измеряется.
- Полная длительность: receive → завершение ASGI stream до последующего экспорта telemetry. Worker execution и наблюдаемый LLM duration/TTFT показаны отдельно. Root trace может включать cleanup/экспорт сверх stream boundary.
- Search/tool duration: фактические stage spans и ledger durations. History/DB commit — собственные этапы; context span включает вложенные retrieval/domain операции. Длительности вложенных spans нельзя складывать как независимые интервалы.
- Для внешнего API LLM duration включает сеть, streaming и локальный протокол. Внутренние queue/compute провайдера неизвестны. Входные/выходные токены берутся из usage, UTF-8 budget не выдаётся за usage.
- NULL timing/usage/cost сохраняет причину. Median строится по наблюдаемым durations; исходные строки с пропусками не удаляются. Rates используют все terminal requests выбранного manifest, limit пересекается с error, retry — с разными исходами.
- Цена LLM и embeddings показана отдельно на request; known subtotal не заменяет неизвестный total. После 503 и остановки до terminal usage некоторые расходы неизвестны, поэтому общий total и стоимость успешного сценария здесь NULL. Формула при известных расходах: все расходы manifest / число успешных сценариев. При нуле успехов показатель также не определён.
- Index/rebuild и direct memory save имеют отдельные ledger operations; общие расходы не распределяются на dialog request скрыто. При итоговом eval их распределение предстоит определить явно. Judge/rewrite на этом этапе не вызываются.

Официальные ставки модели сохранены в каждом model ledger: USD, дата, URL, input/cached input/output. В offline fixture ставки и usage синтетические и не описывают реальный счёт провайдера. Последний отдельный real OpenAI smoke: 7 сценариев, 14 model calls, 19838 input и 586 output tokens, оценка генерации $0.01354110, unknown usage=0; без embeddings/предыдущих прогонов. [Live checks](../artifacts/agent/live/checks.json). Это не итоговая оценка dev/eval.

## Безопасность снимков

Одна функция удаляет известные environment secrets/current bearer, structured credential fields, Bearer/sk-подобные значения, password/api_key assignments, email и URL credentials. Explicit secret canary отсутствует в private model snapshots и exported raw/Jaeger, а полезный текст памяти/источников сохранён. Некорректная optional CLIENT_TOKENS map не ломает snapshot/export и не печатает исходное значение.

Политика имеет явные границы: произвольный немаркированный секрет нельзя гарантированно распознать автоматически. Пользовательские authoritative history/source records остаются данными владельца; redaction применяется к audit snapshots/export. Перед публикацией настоящих пользовательских материалов нужен просмотр. В сохранённых демонстрациях использованы вымышленные данные.

## Проверки и найденные дефекты

1. Первоначально RAG/memory/root были несвязанными spans. Общий context и W3C parent устранили разрыв; отдельный snapshot_id устранил конфликт повторных retrieval в одной family. Реальный SQL/HTTP тест ACL был обновлён на новый snapshot ID, предметные ожидания не ослаблены.
2. Monitor и внешний cancel первоначально могли фиксировать terminal commit в другом trace. Context переносится в monitor, root span ID сохранён для cross-worker cancel. HTTP/Jaeger проверка подтверждает changed=true/cancelled именно в исходной family.
3. Дополнительный await после ASGI send задерживал обработку disconnect, что обнаружил прежний тест агента. Запись delivery timestamps больше не добавляет эту async cancellation gap; исходный тест без ослабления прошёл повторно.
4. Каждый OTLP timeout мог расходовать deadline. Экспорт теперь ограничен 50 мс, после отказа процесс делает паузу 5 с. Тест с настоящим медленным локальным HTTP collector подтверждает, что пять операций сохраняют результат и не ждут пять timeout. Отказ экспорта логируется; успешная business operation не означает успешный trace export.

Пройдено: 38 unit, 13 domain HTTP, 8 RAG HTTP, 9 memory HTTP, 16 agent HTTP групп, 2 observability HTTP группы с четырьмя trace families и дополнительной отменой; отдельно 7 live OpenAI. Ruff/format, mypy (39 source modules), source policy (67 Python files), проверки окружения/чистой копии и настоящего restart прошли. После изменения await повторно проверен весь agent набор и observability; неповреждённые domain/RAG/memory повторно без причины не запускались.

## Воспроизведение и структура

```bash
make check-observability
make test
make check
make check-environment
make metrics
```

Первые четыре команды бесплатны и работают без OpenAI key. Test resources удаляются только у изолированного Compose project; основной проект и его тома сохраняются. PostgreSQL snapshots/raw metrics и Jaeger trace exports проверены после restart. [Checks](../artifacts/observability/offline/checks.json), [основное окружение](../artifacts/observability/main/checks.json).

`src/nimbusdesk` содержит component packages `agent`, `domain`, `knowledge`, `memory`, `platform`, `observability`. В корне пакета — app/manage entry points и общие contracts. Импорты/CLI обновлены, compatibility shims нет, schema graph/AgentState сохранены. Основное окружение использует тот же source/prompts hash, что и сохранённые trace proofs; прежний knowledge index сохранён, платных health-вызовов нет.

Спецификации реализации: [W3C Trace Context](https://www.w3.org/TR/trace-context/), [OTLP](https://opentelemetry.io/docs/specs/otlp/). HTTP-маршруты и права доступа сохранены; retrieval ответы дополнены snapshot_id.

Финальный [аудит файлов](../artifacts/observability/audit.json): известные секреты не найдены в 174 публикуемых файлах; исходные материалы неизменны, локальные env-файлы mode 0600, не осталось временных Docker-ресурсов. Из src/tests/tools убраны 60 сгенерированных bytecode-файлов; рабочие логи/кэши остаются в исключённых служебных папках.
