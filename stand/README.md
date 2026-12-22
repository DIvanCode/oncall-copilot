# Стенд для On-call Copilot

Учебный стенд вокруг сервиса-копилота: синтетический сервис `payment` с метриками,
Prometheus, Alertmanager и имитация GitLab API. Сервис `copilot` входит в тот же compose
и поднимается вместе со стендом (`docker compose up -d --build`). Общий запуск и показы
описаны в [README репозитория](../README.md).

## Файлы

| Файл | Что это |
|---|---|
| `docker-compose.yml` | сервисы стенда: `db`, `prometheus`, `alertmanager`, `generator`, `gitlab-mock`, `copilot` (только объявлен) |
| `.env.example` | шаблон настроек, скопируйте в `.env` (не коммитить) |
| `run.py` | запуск/пересоздание стенда с выбранным сценарием и воспроизводимой историей метрик |
| `prometheus/prometheus.yml` | конфиг Prometheus (скрейп `generator:8080` каждые 2с) |
| `prometheus/rules.yml` | алерты `HighHttp5xx` и `DeployFailed` (label `service: payment`) |
| `alertmanager/alertmanager.yml` | маршрутизация алертов в webhook `http://copilot:8000/webhooks/alertmanager` |
| `generator/generator.py` | генератор метрик синтетического сервиса `payment` (stdlib) |
| `gitlab-mock/mock.py` | **имитация** GitLab REST API (не настоящий GitLab, stdlib) |

## Запуск

```bash
cd stand
python run.py --scenario memory --onset-min 20   # течёт память, авария 20 минут назад
python run.py --scenario runner --onset-min 10   # упал раннер на деплое
python run.py --scenario baseline                # чистое состояние
```

`run.py` останавливает `generator`/`prometheus`/`alertmanager`, удаляет их volume
(свежая воспроизводимая история за последний час; `oncall_pgdata` не трогается),
поднимает `db prometheus alertmanager generator gitlab-mock`, ждёт готовности
Prometheus и загрузки истории, печатает URLs и состояния алертов.
`--no-reset` — быстро сменить сценарий без сброса истории (перезапускает только
генератор; история повторно не отправляется).

- Prometheus: http://127.0.0.1:9090
- Alertmanager: http://127.0.0.1:9093
- Состояние генератора: http://127.0.0.1:8081/__control/state
- GitLab-имитация: http://127.0.0.1:8082/api/v4/projects/payment/pipelines
  (заголовок `PRIVATE-TOKEN` обязателен, подойдёт любое непустое значение)
- Postgres стенда: 127.0.0.1:5433 (oncall/oncall; на 5432 живёт нативный Postgres хоста)

## Сценарии

| Сценарий | Ожидаемый алерт | Что происходит |
|---|---|---|
| `baseline` | нет | штатная работа: 5xx 0.2%, p95 ~135мс |
| `memory` | `HighHttp5xx` | утечка памяти: 5xx 13%, p95 ~1250мс, OOM-киллы, память 65→99% лимита за 10 минут |
| `cpu` | `HighHttp5xx` | CPU 25→97% за 5 минут, 5xx 8%, p95 ~900мс |
| `disk` | `HighHttp5xx` | диск 45→99% за 15 минут, 5xx 6%, p95 ~700мс |
| `bank` | `HighHttp5xx` | таймауты банка 0.5→42% за 5 минут, 5xx 13%, p95 ~1250мс |
| `runner` | `DeployFailed` | упал CI-раннер: пайплайн failed, job `build` c `runner_system_failure` |
| `helm` | `DeployFailed` | деплой failed: helm-ошибка в логе `deploy-prod` (`payment.port` — строка вместо числа) |

Авария начинается `--onset-min` минут назад (или `FAULT_START_MIN_AGO`), история
метрик за последний час согласована со сценарием. Сценарий для живых сэмплов
можно переключить без пересоздания: `POST /__control/scenario?name=cpu&onset_min_ago=5`.

## Важно

`gitlab-mock` — это **имитация** GitLab REST API для стенда (минимальные
эндпоинты `/api/v4/...` с синтетическими данными по сценарию), а не настоящий
GitLab. Для реального GitLab укажите `GITLAB_URL` на настоящий инстанс в `.env`.
