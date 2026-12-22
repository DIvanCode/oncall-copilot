# On-call Copilot

On-call Copilot — гипотеза причины по открытому алерту. Сервис принимает webhook от Alertmanager,
собирает факты из Prometheus и GitLab, спрашивает **локальную** модель, проверяет ответ по схеме
и публикует карточку со ссылками на факты. Дежурный подтверждает или отклоняет гипотезу; его решение
хранится отдельно и не меняет исходный ответ модели.

Паспорт проекта — в папке [docs](docs/README.md), требования — в
[docs/analysis.md](docs/analysis.md) и [docs/description.md](docs/description.md).
Журнал работы, замеры модели и следующие шаги — в [docs/progress.md](docs/progress.md).

## Что работает

Всё ниже проверено на стенде с настоящей локальной моделью `qwen2.5:3b-instruct`.

| Цепочка | Результат |
|---|---|
| Webhook Alertmanager → сбор фактов → модель → карточка (HTML и JSON), без нажатия кнопок | READY за 1.3–1.8 с от приёма до публикации |
| Доставка алерта генератор → Prometheus → Alertmanager → webhook | сценарии `memory` и `runner` |
| Защита от дублей: 10 одновременных одинаковых уведомлений → одна карточка, один вызов модели | повторные уведомления Alertmanager карточек не добавляют |
| Три исхода READY / INSUFFICIENT / ERROR, факты сохраняются всегда | все три показаны |
| Источники: `replay` (примеры `dev/`) и `live` (настоящий HTTP, тайм-аут 5 с на запрос) | сбой источника виден в карточке, факты остальных остаются |
| Решение дежурного и перезапуск сервиса | решение и карточки переживают перезапуск |
| 62 автотеста на PostgreSQL и SQLite | зелёные |

Известные ограничения:

- На отладочном примере `d03` (сбой зависимости по таймаутам банка) модель отвечает «недостаточно данных»
  вместо гипотезы. Это безопасный промах; работа над точностью по указанию отложена.
- GitLab на стенде — имитация REST API (`stand/gitlab-mock`); на показе GitLab отвечает примером
  из `dev/` (`GITLAB_MODE=replay`). Настоящий учебный GitLab не проверялся.

## Запуск с нуля (стенд в Docker)

Нужны Docker Desktop и Python 3.10+. Все порты публикуются только на `127.0.0.1`.

```bash
cd stand
cp .env.example .env          # при необходимости поменяйте модель или задайте токен GitLab
docker compose up -d --build  # db, prometheus, alertmanager, generator, gitlab-mock, copilot
docker compose ps             # copilot, db, prometheus, alertmanager — healthy
```

Миграции выполняются при старте контейнера (`alembic upgrade head`). Отдельная команда:
`docker compose exec copilot alembic upgrade head`.

Проверка: <http://127.0.0.1:8000/healthz> и список карточек на <http://127.0.0.1:8000/>.
`healthz` показывает режимы источников, состояние модели (`"loaded": true`) и готовность обработчика
(`"ready": true`).

Postgres стенда слушает `127.0.0.1:5433` (пользователь `oncall`, база `oncall`), потому что `5432`
на машине разработчика часто занят. Данные лежат в томе `oncall_pgdata`: обычный перезапуск
(`docker compose restart copilot`, `docker compose up -d`) их не трогает. **Не выполняйте**
`docker compose down -v` без нужды — это удалит карточки.

Остановить: `docker compose stop`. Сценарий стенда с воспроизводимой историей за час:
`python run.py --scenario memory --onset-min 20` (подробности — в [stand/README.md](stand/README.md)).

## Локальная модель

Сервис ждёт сервер Ollama на `OLLAMA_URL` (по умолчанию `http://host.docker.internal:11434`:
сервер запущен на хосте, контейнер достаёт его через этот адрес) и модель `OLLAMA_MODEL`.
Внешние провайдеры не используются, данные уходят только на локальный сервер.

### Машина разработчика (Windows, без прав администратора)

Ollama 0.40.25 стоит из официального standalone-архива в `D:\ollama` (SHA-256 сверен с релизом),
модели — в `D:\ollama\models`, то есть не на системном диске. Сервер слушает только `127.0.0.1:11434`
и в сеть не открыт.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File dev\ollama.ps1 start    # запустить сервер
powershell -NoProfile -ExecutionPolicy Bypass -File dev\ollama.ps1 status   # версия, адрес, модели в памяти
powershell -NoProfile -ExecutionPolicy Bypass -File dev\ollama.ps1 pull -Model qwen2.5:7b-instruct
powershell -NoProfile -ExecutionPolicy Bypass -File dev\ollama.ps1 stop
```

Сервер нужно запускать после каждой перезагрузки компьютера. Каталог задаётся переменной `OLLAMA_HOME`.

На другой ОС поставьте Ollama обычным способом и запустите `OLLAMA_HOST=127.0.0.1:11434 ollama serve`.

### Выбор модели

Обе модели скачаны; смена — одна переменная в `stand/.env` (`OLLAMA_MODEL`), код не меняется.

| | `qwen2.5:3b-instruct` (основная) | `qwen2.5:7b-instruct` (резервная) |
|---|---|---|
| Видеопамять под модель | 2.2 ГБ | 4.7 ГБ |
| Генерация | ~95 ток/с | ~47 ток/с |
| Ответ проходит схему JSON | 70 из 70 прогонов | 50 из 50 прогонов |
| Верный итог на отладочных входах | 6 из 7 | 5 из 7 |
| Откуда взялись цифры | 5 примеров `dev/` и 2 живые карточки, по 10 прогонов | то же |

7B быстрее ломается на «недостатке данных»: на `d05` приписывает сервису нагрузку CPU и памяти,
которой нет в фактах. 3B в этом случае корректно отказывается, поэтому выбрана основной.
Перепроверить модель: `python dev/model_check.py --model qwen2.5:7b-instruct --runs 10`.

### Что попадает в запрос

Тип алерта, сервис, время начала, статусы источников и нормализованные факты — событиями и
метриками-причинами первыми. Не попадают payload webhook, атрибуты и аннотации алерта, fingerprint,
путь файла примера, режим источника и секреты; это проверяется перехватом тела запроса в
`tests/test_model.py`. Модель возвращает класс кодом (`pipeline`, `dependency`, `resources`, `config`),
сервис однозначно превращает его в класс карточки. Сырой ответ хранится в базе отдельно и нигде не показывается.

### Первая загрузка

Диски `D:`, `E:`, `F:` на машине разработчика — разделы одного HDD. Пока файл модели в дисковом кэше,
загрузка занимает около 3 с; после перезагрузки компьютера первое чтение с диска идёт больше минуты.
Поэтому прогрев при старте сервиса ждёт до `MODEL_WARMUP_TIMEOUT_S=300`, а обработчик не берёт алерты,
пока модель не загружена. Демо-скрипты сами ждут готовности.

## Тесты

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements-dev.txt   # Linux: .venv/bin/pip
.venv/Scripts/python -m pytest tests            # SQLite во временном файле, Docker не нужен

# настоящий PostgreSQL: транзакции, UNIQUE, FOR UPDATE SKIP LOCKED
docker exec oncall-db-1 psql -U oncall -d oncall -c "CREATE DATABASE oncall_test"
TEST_DATABASE_URL=postgresql+psycopg://oncall:oncall@127.0.0.1:5433/oncall_test .venv/Scripts/python -m pytest tests
```

62 теста: отбор элементов webhook и дедупликация, конкуренция, три исхода, 11 вариантов сбоя модели,
интервалы и лимит событий, сбой и пустой ответ источника, изоляция запроса к модели, коды классов,
прогрев модели, решение дежурного, перезапуск, HTTP-клиенты Prometheus и GitLab (включая настоящий
тайм-аут по TCP).

## Показы: как запустить и что увидеть

Перед показом: стенд запущен, Ollama запущен (`dev\ollama.ps1 status`), `python dev/demo.py status`
показывает «модель загружена». Каждая команда перезапускает сервис с нужным режимом; база и карточки
сохраняются. Время в выводе — от приёма webhook до публикации карточки.

| Команда | Что увидеть в браузере |
|---|---|
| `python dev/demo.py live --scenario memory --onset-min 20` | **Главный показ.** Генератор имитирует утечку памяти `payment`, правило Prometheus срабатывает, Alertmanager доставляет webhook. Карточка: факты Prometheus за 15 и 60 минут с окнами, статус источников, гипотеза «ресурсы» со ссылками на факты памяти, «Ожидает решения». |
| `python dev/demo.py live --scenario runner --onset-min 10 --alertname DeployFailed` | То же для `DeployFailed`: упавший pipeline, гипотеза «pipeline» со ссылкой на событие GitLab. |
| `python dev/demo.py ready` | Пример `d01` без стенда: десять одинаковых уведомлений → одна карточка READY с гипотезой. |
| `python dev/demo.py insufficient` | Пример `d05`: только рост 5xx. Карточка показывает факты, «Недостаточно данных», чего не хватает и что проверить; гипотезы и кнопок нет. |
| `python dev/demo.py error` | Модель отключена: карточка ERROR за ~0.1 с, факты сохранены, пояснение причины. |
| `python dev/demo.py repeat` | Десять одновременных уведомлений дают одну карточку; девять повторов учтены в её шапке. |
| `python dev/demo.py source-failure` | GitLab без токена: «Недоступен» с причиной в таблице источников и в ограничениях, факты Prometheus на месте. |
| `python dev/demo.py decision` | Гипотеза последней карточки READY подтверждается и отклоняется; класс, текст и итог не меняются, время решения сохраняется. |
| `python dev/demo.py restart` | После перезапуска контейнера все карточки читаются по прежним URL. |
| `python dev/demo.py status` | Режимы источников, состояние модели, последние карточки. |
| `python dev/demo.py tests` | Прогон pytest. |

Повторные уведомления Alertmanager приходят каждые 30 секунд, пока алерт активен: в шапке карточки
растёт счётчик повторов, новых карточек нет.

GitLab на показе отвечает примером из `dev/`, подобранным под сценарий (`memory`, `cpu`, `disk` → `d01`,
`bank` → `d03`, `runner` → `d02`, `helm` → `d04`). Чтобы задействовать имитацию GitLab API по настоящему
HTTP, добавьте `--gitlab live` к команде `live` и задайте `GITLAB_TOKEN` в `stand/.env` (подойдёт любое
непустое значение).

Скрипт комплекта тоже работает: `python dev/smoke.py --base http://127.0.0.1:8000 --expect READY`.

## Запуск без Docker

```bash
alembic upgrade head          # использует DATABASE_URL; по умолчанию postgres на 127.0.0.1:5433
python -m app                 # http://127.0.0.1:8000, HOST/PORT — переменные окружения
```

На Windows сервис сам выбирает `SelectorEventLoop`: асинхронный psycopg не работает с `ProactorEventLoop`.

## API

| Метод и путь | Назначение |
|---|---|
| `POST /webhooks/alertmanager` | уведомление; каждый элемент `alerts` разбирается отдельно; ответ `{"items": [...], "skipped": [...]}` |
| `GET /alerts/{id}` | карточка HTML; обновляется сама, пока идёт анализ |
| `GET /api/alerts/{id}` | JSON: `id, status, alert, reference_at, received_at, published_at, elapsed_ms, facts, sources, hypothesis, explanation, missing, next_step, limitations, model, decision` |
| `GET /api/alerts` | последние 50 карточек |
| `POST /api/alerts/{id}/decision` | `{"decision": "confirmed" \| "rejected"}`; 409, если гипотеза не опубликована |
| `GET /healthz` | база, режимы источников, состояние модели и обработчика |

Состояния анализа: `RECEIVED → COLLECTING → GENERATING → READY | INSUFFICIENT | ERROR`.
Для `READY` объект `hypothesis` содержит `class` (`pipeline`, `зависимость`, `ресурсы`, `конфиг`), `text`
и `fact_ids`; в остальных итогах он `null`. `elapsed_ms` — время от приёма (`received_at`) до публикации.

## Режимы источников и окна

| Переменная | Значения | По умолчанию |
|---|---|---|
| `PROMETHEUS_MODE`, `GITLAB_MODE`, `LOKI_MODE` | `replay` (пример из `dev/`), `live` (HTTP), `off` | `replay`, `replay`, `off` |
| `REPLAY_FILE` | файл примера для режима replay | `dev/d01.json` |
| `PROMETHEUS_URL`, `PROMETHEUS_JOB` | адрес API и метка `job` сервиса | `http://127.0.0.1:9090`, `payment` |
| `GITLAB_URL`, `GITLAB_PROJECT`, `GITLAB_TOKEN` | адрес, проект для `payment`, read-only токен | —, `payment`, пусто |
| `OLLAMA_URL`, `OLLAMA_MODEL` | сервер и модель | `http://127.0.0.1:11434`, `qwen2.5:3b-instruct` |
| `SOURCE_TIMEOUT_S`, `MODEL_TIMEOUT_S`, `MODEL_WARMUP_TIMEOUT_S` | тайм-ауты источника, анализа, прогрева | 5, 30, 300 |
| `MODEL_NUM_CTX`, `MODEL_KEEP_ALIVE` | контекст модели и время удержания в памяти | 4096, `1h` |

Переключение на настоящий GitLab — только переменные `GITLAB_URL`, `GITLAB_PROJECT`, `GITLAB_TOKEN`
(токен с правами `read_api`) и `GITLAB_MODE=live`; бизнес-логика не меняется. Клиент читает
`pipelines`, `deployments`, `jobs` и `trace` упавших заданий.

Режим виден на каждой карточке и в `healthz`. Окна метрик — 15 и 60 минут до `T`; `T` — время начала
срабатывания (`startsAt`, как согласовано в analysis.md §9), сохраняется один раз при приёме.
События GitLab берутся за `[T−60 минут, T]`, сортируются по убыванию времени, остаются не более пяти.

Данные считаются честно: при нулевом трафике доли не придумываются, а если наблюдений меньше окна,
в ограничениях видно, например, «окно 60m покрыто наблюдениями только на 2 из 60 минут».
Loki не подключён (`Не подключён` в статусе источника).

Полный список переменных — в [.env.example](.env.example) и [stand/.env.example](stand/.env.example).

## Состав

```
app/
  main.py            FastAPI: webhook, карточки, решение, healthz
  webhook.py         разбор уведомлений и атомарная регистрация без дублей
  worker.py          обработчик: захват записи, прогрев модели, восстановление после перезапуска
  pipeline.py        сбор → сохранение фактов → один вызов модели → проверка → публикация
  collectors/        источники: replay, Prometheus (live), GitLab (live)
  facts.py           единый формат фактов, нумерация F1…Fn, ограничения анализа
  llm/               клиент Ollama, запрос по белому списку, проверка ответа
  templates/, static/  карточка и список
migrations/          Alembic
dev/                 примеры d01…d05, smoke.py, demo.py (показы), model_check.py, ollama.ps1
stand/               compose-стенд: Prometheus, Alertmanager, генератор payment, имитация GitLab
tests/               pytest
docs/                требования и журнал прогресса
```

Контрольные случаи и эталонные метки сервису недоступны: в образ копируются только `app/` и `dev/`,
корень репозитория в контейнер не монтируется.

## Границы

- Один экземпляр обработчика: стартовое восстановление второго экземпляра затронет записи первого.
- Обработчик держит до `WORKER_CONCURRENCY=2` записей одновременно; локальная модель быстрее отвечает по одной.
- Порты привязаны к `127.0.0.1`, авторизации нет: портал только внутри закрытого контура (C-07).
