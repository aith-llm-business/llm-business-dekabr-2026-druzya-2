# Checkpoint 4 — MVP and end-to-end evaluation

Команда «Друзья». Проект «Вектор» помогает менеджеру B2B-продаж проверить договорённости встречи по внутренним регламентам, подготовить черновик письма и перенести проверенные итоги и задачи в CRM после явного подтверждения.

## Что сдаём по требованиям Checkpoint 4

| Критерий | Материалы |
|---|---|
| Спецификация проекта (1 балл) | [Бизнес-задача, сценарии, граница ответственности и проверяемые условия приёмки](https://github.com/aith-llm-business/llm-business-dekabr-2026-druzya-2/blob/checkpoint-4/docs/checkpoint-4.md) |
| Работающий прототип (2 балла) | [Адрес MVP](https://9949715-ec95864.twc1.net/), [инструкция проверки и запуска](https://github.com/aith-llm-business/llm-business-dekabr-2026-druzya-2/blob/checkpoint-4/README.md), [облачная E2E-проверка](https://github.com/aith-llm-business/llm-business-dekabr-2026-druzya-2/blob/checkpoint-4/evaluation/checkpoint4_cloud_smoke.json) |
| Тестовый набор и метрика (1 балл) | [8 заранее размеченных сценариев E01–E08](https://github.com/aith-llm-business/llm-business-dekabr-2026-druzya-2/blob/checkpoint-4/evaluation/checkpoint4_cases.json), [код оценщика](https://github.com/aith-llm-business/llm-business-dekabr-2026-druzya-2/blob/checkpoint-4/vektor/evaluate_checkpoint4.py) |
| Прогон и анализ результатов (1 балл) | [Итоговый отчёт с эталонами, фактическим состоянием и ограничениями](https://github.com/aith-llm-business/llm-business-dekabr-2026-druzya-2/blob/checkpoint-4/docs/checkpoint-4-results.md), [полный live HTTP-прогон](https://github.com/aith-llm-business/llm-business-dekabr-2026-druzya-2/blob/checkpoint-4/evaluation/checkpoint4_http_live_20261231-230226.json) |

## Итог сквозной оценки

**Task Success Rate = 8 / 8 × 100% = 100% на основном live LLM + RAG-пайплайне.** Реальный HTTP, отдельная тестовая БД для каждого случая, 160/160 условий приёмки. В пяти сценариях сформированы LLM-письма, сохранены пять протоколов и шесть задач в CRM demo; в трёх пограничных случаях CRM осталась пустой. Проверены отсутствие записи без подтверждения, идемпотентность и сохранённое состояние после перезапуска.

| Проверка | Результат |
|---|---|
| Основной live HTTP E2E (31.12.2026) | **8/8, 100%; 160/160 условий** |
| [Локальный HTTP, резервный алгоритм](https://github.com/aith-llm-business/llm-business-dekabr-2026-druzya-2/blob/checkpoint-4/evaluation/checkpoint4_http_local_repeat.json) | Два независимых прогона по 8/8 |
| Первая live-попытка | 2/8: в 16 попытках не удалось получить ответ из-за сетевой недоступности; первичный отчёт сохранён |
| Повторная попытка с preflight | Заблокирована до измерения, 0 платных обращений, метрика не определена |
| Облачный сквозной сценарий (LLM + RAG → письмо → внешняя EspoCRM) | PASS: 1 Note и 2/2 Task фактически проверены в EspoCRM |
| Регрессия, включая HTTP и безопасную деградацию | 220/220 уникальных автоматизированных тестов; все 43 SHA-256 прошлых чекпоинтов совпали |

Все прогоны, включая ошибки, сохранены отдельно; результаты разных сред не усредняются. Каждый сценарий считается успешным только при выполнении всех условий эталона. Основной набор проверяет реальный LLM и изолированную CRM demo; облачный сценарий отдельно доказывает работу внешнего EspoCRM. 100% на восьми синтетических кейсах не означает промышленную надёжность на произвольных встречах.

## Как проверить MVP

https://9949715-ec95864.twc1.net/ — публичная страница входа и `/health` проверены 31.12.2026. Авторизованный сквозной сценарий выполнен на HTTPS-адресе того же VPS. Тестовые учётные данные ментора передаются через Disputa, не в PR.

Локально из корня репозитория (Python 3.14, без API-ключей и внешней CRM):

```powershell
python -B -X utf8 -m vektor.verify_manifest
python -B -X utf8 -m vektor.evaluate_checkpoint4 --transport http --output evaluation/checkpoint4_new_local.json
```

Повтор полной live-оценки из сетевого терминала с приватным `.env` и разрешённым бюджетом: `./deploy/run_checkpoint4_live.ps1 -EnvFile 'C:\path\to\.env' -BudgetUsd 3`. Новый отчёт имеет отдельное имя; предыдущие результаты не перезаписываются.

Письма не отправляются автоматически. Во внешней учебной CRM создан один тестовый пакет только после явного подтверждения; массовые проверки проводят запись и повтор в изолированной CRM demo.
