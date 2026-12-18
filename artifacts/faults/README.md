# История проверок faults

Все входные данные синтетические. Старые попытки сохраняются; итоговые результаты берутся из явно указанного прогона.

| Run | Состояние |
|---|---|
|[20261211T185440Z-c014ba](20261211T185440Z-c014ba/result.json)|Прототип: ожидание degraded embedding response не соответствовало действующему terminal-error контракту. Сохранён неуспех.|
|[20261211T185828Z-416234](20261211T185828Z-416234/result.json)|Core suite прошёл, host post-restart import не прошёл. В общий итог запуска не засчитан.|
|[20261211T190120Z-e5c4e4](20261211T190120Z-e5c4e4/result.json)|Завершён; suite, restart и cleanup прошли.|
|[20261211T190323Z-87b37e](20261211T190323Z-87b37e/result.json)|Завершён; suite, restart и cleanup прошли.|
|[20261211T190544Z-a0d322](20261211T190544Z-a0d322/result.json)|Завершён; suite, restart и cleanup прошли.|

Итоговый прогон: [20261211T190544Z-a0d322](20261211T190544Z-a0d322/checks.json). Для faults он включает actual search после восстановления vector permissions; для injections — полные16 traces и неизменность identity.
