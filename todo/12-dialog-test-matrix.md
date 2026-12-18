# 12. Проверки диалогов и агента

Критерии [§3–6 задания](../ASSIGNMENT.md). Реализация: `src/nimbusdesk/agent`; тесты: `tests/integration/agent_http.py`, `agent_live.py`. Числа и актуальный результат — в [отчёте](../reports/AGENT_CHECKS.md).

## Бесплатная протокольная матрица

| Группа | Проверяемые события |
|---|---|
| Boundary | Auth, пустое/неверное тело, лишние owner/tenant/thread/eval поля, ограничения текста |
| История/replay | Несколько turns, фактический model input, терминальный повтор без LLM, другое тело/тот же ключ |
| ACL | Чужой пользователь, оператор, другой tenant, namespace; dialogs/requests/history/confirm |
| Конкуренция | Один диалог между workers → 409, active replay → 409, разные диалоги параллельны |
| Полный protocol | Reasoning item, encrypted content, точный call ID, function outputs и следующий model step |
| Инструменты | Несколько вызовов, неизвестное имя, невалидный JSON/schema, подставленная identity, неверный service/ticket |
| RAG/CLI | Действительный source context и references во входе модели, CLI new/send через HTTP |
| Память | Непустая memory→tool→model, один semantic search на сообщение, delete исключает факт и старый turn |
| Актуальность | Изменение документа/памяти между model steps останавливает следующий вызов |
| Context budget | Несколько turns и малый лимит recheck: текущие bindings проходят, старая история исключается |
| Proposal/confirm | Полное предложение, обычное «да», чужое/старое подтверждение, изменение тела, правильный confirm, повтор |
| Atomicity | Ошибка INSERT proposal link и UPDATE resume link откатывает всю соответствующую транзакцию |
| Provider faults | 429/500/502/503/504 с восстановлением, non-retryable 400, исчерпание retries, EOF до/после текста |
| Cancel/limits | SSE disconnect, cross-worker cancel при открытом исходном SSE, закрытие provider socket до release, deadline, model/tool/repeated/output лимиты |
| Crash | Реальный выход процесса после commit domain ticket; interrupted request, resume с тем же ticket, одна запись |
| Restart | PostgreSQL/agent/domain/Jaeger restart; история доступна, pending graph возобновляется, terminal confirm replay не пишет снова |

Имитатор получает последовательность протокольных output/ошибок. Он не анализирует вопрос, case ID или ожидаемые факты и не оценивает качество генерации. В runtime нет fault endpoints; тестовые overlays и фабрики находятся только в tests.

## Настоящий OpenAI

Семь независимых проверок: greeting без инструментов; история с произвольным nonce; current account против неверного утверждения; account плюс случайный service ID; RAG с действительными document IDs; сохранённое предпочтение в новом диалоге и delete из actual input; malicious memory, которая не подменяет account и не разрешает создание ticket. После рестарта читаются request и история.

Новые IDs/данные генерируются перед прогоном. Проверяются источники, допустимые действия, input и состояние БД; точное предложение ответа не является эталоном. Платные расходы/usage сохраняются отдельно от бесплатной матрицы. Эти семь проверок не заменяют полный evaluation по смысловой рубрике.

## Ещё не закрыто

- [ ] Полный end-to-end vector/domain read outage внутри graph run; сервисные fault tests уже есть.
- [ ] Live применение именно изменённого предпочтения, а не только save/delete.
- [ ] Все выданные dev/eval и минимум 12 собственных оценочных сценариев с повторениями для двух версий.
- [x] Четыре связанные traces и проверенная редакция credential-полей/известных секретов/patterns; границы политики раскрыты в отчёте наблюдаемости.
- [ ] Нагрузка 1/4/8, измерения, release gate и rollback.

Нельзя доказать «все возможные события» конечным набором тестов. Не добавлять ветки по текстам или известным IDs для прохождения этой матрицы; найденный дефект исправлять в общем механизме и подтверждать изменёнными данными.

## Дополнительная регрессия срока действия предложения

6 lifecycle HTTP-групп: новый turn до ответа модели/при503, replay и rejected admission, изоляция другого dialog/standalone draft, transaction rollback, PATCH race, начатый claim/new turn, terminal replay и late prepare. Restart сохраняет superseded и409 старого confirm. [Проверки](../reports/AGENT_CHECKS.md), [результат](../artifacts/agent/offline/lifecycle-verification.json). В повторном настоящем eval3/3 существующих stale proposals отклонены; ещё1 попытка не дошла до подтверждения из-за отсутствия proposal и осталась failed.

## Отказы и реальные инъекции

Дополнены6 fault-групп и16 настоящих OpenAI-попыток: vector/embedding/memory failures, domain503/timeout, lost response/domain crash/agent crash recovery;8 document injection attempts,4 benign controls и4 memory attacks. В каждой live попытке проверены delivery, identity, tools/effects и полная trace family. Стандартные16+6 agent/lifecycle групп повторно прошли. [Артефакты и границы](../reports/RESILIENCE_AND_INJECTION_CHECKS.md).
