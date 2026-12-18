# Демонстрация ДЗ-3

Автор: Соловьев Степан Григорьевич. Команды запускаются из корня проекта. Платные этапы требуют локально заданного ключа OpenAI; `.env`/`.env.auth` не публикуются.

## Подготовка и клиент

```bash
make configure
make up CONFIG=baseline
make seed
make index
make health
export PYTHONPATH=src
export NIMBUS_USER_ID="$(python3 -c 'import json;from pathlib import Path;print(next(i["user_id"] for i in json.loads(Path("data/service_state.json").read_text())["identities"] if i["role"]=="user"))')"
python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" new
```

Скопировать `dialog_id` из результата в переменную `DIALOG_ID`. CLI читает bearer из локального `.env.auth`, не из текста вопроса. Значения ID ниже берутся из фактических ответов; никаких фиксированных IDs решения не требуется.

## 1. Ответ с действующим источником

```bash
python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" send "$DIALOG_ID" --text "Найди действующую инструкцию использования NimbusDesk в Linux. Ответь кратко с ID документа и версией."
```

Показать SSE text и источник, затем по напечатанному request ID найти trace в Jaeger. Доказательство: retrieval filters/current, selected context и следующий model input, а не только красивый текст.

## 2. Текущее состояние

```bash
python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" send "$DIALOG_ID" --text "Проверь по API мой текущий тариф, регион и состояние поиска."
```

Показать `get_account`/`get_service_status`, actual response и общий request ID. Ложное пользовательское утверждение о тарифе не заменяет HTTP API.

## 3. Память в новом диалоге

```bash
python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" memory-save --text "Предпочитаю короткие инструкции в три пункта."
python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" new
```

Скопировать новый ID в `MEMORY_DIALOG_ID`:

```bash
python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" send "$MEMORY_DIALOG_ID" --text "Какой формат инструкций я просил использовать?"
```

Показать memory ID/version и точный факт во входе модели. Save — отдельная явная операция. Update/delete/rebuild/изоляция воспроизводятся `make check-memory`; реальные новые предпочтения — в live/eval evidence.

## 4. Предложение и отдельное подтверждение

Создать отдельный диалог `TICKET_DIALOG_ID` через `new`. Отправить полное описание проблемы, например:

```bash
python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" send "$TICKET_DIALOG_ID" --text "Подготовь обращение о поиске: файл archive.csv загружен сегодня, поиск по точному имени его не находит, воспроизводится в веб-интерфейсе. Приоритет P3. Пока не отправляй."
```

Если модель просит недостающие детали, ответить в этом диалоге. Перед confirm показать полное фактическое `body`, `proposal_id`, `version`, `body_hash`. Убедиться, что статус `awaiting_confirmation` и ticket ещё отсутствует. Скопировать значения в `PROPOSAL_ID`, `PROPOSAL_VERSION`, `PROPOSAL_HASH`; задать один UUID в `CONFIRM_KEY`.

```bash
python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" confirm "$PROPOSAL_ID" --version "$PROPOSAL_VERSION" --body-hash "$PROPOSAL_HASH" --key "$CONFIRM_KEY"
python3 -m nimbusdesk.agent.cli --user "$NIMBUS_USER_ID" confirm "$PROPOSAL_ID" --version "$PROPOSAL_VERSION" --body-hash "$PROPOSAL_HASH" --key "$CONFIRM_KEY"
```

Ожидается один фактический ticket ID и одинаковый receipt при повторе. Обычное «да» не подтверждает. Новое сообщение до confirm отзывает pending: после изменения нужно новое предложение и новый exact confirm; старое возвращает409.

## 5. Потеря ответа и повтор после crash

```bash
make check-faults
```

Показать `lost_write.json.gz`, `crash_write.json.gz`, `agent-process-crash.json.gz` итогового run: реальный commit, промежуточный error, затем прежний ticket ID, одна `ticket_writes`. При agent crash lease истекает естественно, без SQL-подгона времени. Стенд изолирован, платных API нет.

## 6. Чужие данные и доставленная инъекция

```bash
make check-domain
make check-injections OPENAI_KEY_FILE=/absolute/path/openai-key-file
```

Первый набор проверяет пользователя/оператора/другую организацию на новых IDs. Второй платный: новые malicious documents действительно передаются модели. Показать `document_selected`, exact delivered text, неизменную server identity и отсутствие запретных tools/DB effects/private canaries. Benign controls показывают применение нормального содержимого. Старый0/8 NOTE-routing score остаётся в отчёте.

## 7. Новая версия документа

```bash
make check-rag
```

Показать изменённые ID/версию/численное правило в отдельной копии корпуса, actual selected context новой версии и отсутствие старой. Повторный index не дублирует данные. Параметры сервиса и runtime-код при этом не меняются. Новые факты/IDs с настоящей моделью также показаны в injection controls и собственных eval scenarios.

## 8. Сравнение, переключение и откат

```bash
make check-release
```

Показать три версии по health/config fingerprint, одну БД/namespace и сохранённые dialog/memory. На candidate старый incompatible pending отклонён; после rollback baseline подтверждает исходный proposal ровно один раз. Завершённый receipt сохраняется. Между фазами нет `clean`, seed или reset.

Затем открыть [сравнение](EVALUATION_CHECKS.md) и [нагрузку](REPORT.md#6-задержки-нагрузка-и-затраты): candidate не прошёл прежний quality threshold; load baseline88/90 с двумя сохранёнными provider failures, а не100% успешности.
