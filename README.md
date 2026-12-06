# xingchiapi-client

Клиент xingchiapi.com: регистрация, check-in, ключи, локальная панель и пул
OpenAI-совместимых ключей. По умолчанию работает через один Camoufox с
изолированными `BrowserContext`; HTTP-режим остаётся явной опцией. Очередь и
чекпоинты хранятся в SQLite.

## Установка

Нужен Python 3.10+ (проверено на 3.12) и Node.js для UI-тестов.

```bat
py -3.12 -m pip install -r requirements-browser.txt
py -3.12 -X utf8 -m camoufox fetch
py -3.12 -m pip install -r requirements-tor.txt
```

`requirements-browser.txt` фиксирует `camoufox==0.5.9` и `playwright==1.62.0`.
Без установленного браузера импорт, панель и fake-тесты работают; browser-задание
завершается ошибкой `BROWSER_UNAVAILABLE`.

## Быстрый старт

```bat
py -3.12 -X utf8 xingchi_multi_cli.py dashboard
py -3.12 -X utf8 xingchi_multi_cli.py register --count 3 --mail tinyhost --workers 2
py -3.12 -X utf8 xingchi_multi_cli.py checkin
py -3.12 -X utf8 xingchi_multi_cli.py status
```

`--db ПУТЬ` задаёт SQLite-базу (по умолчанию `data/client.sqlite3`). Команды
`register`, `checkin`, `refresh` и `resume` запускают фоновый исполнитель и ждут
окончания прохода.

| Команда | Назначение |
|---|---|
| `register` | Регистрация: `--count`, `--mail tinyhost\|mailtm`, `--group`, `--key-name`, `--execution-mode browser\|http` |
| `checkin` | Check-in всех или выбранных `--email` |
| `refresh` | Обновление снимков аккаунтов |
| `status` | Локальный статус заданий; `--job JOBID` для одного |
| `resume` / `stop` | Продолжить / остановить задание по `--job` |
| `keys` | Ключи с маской; `--reveal` — полные |
| `dashboard` | Панель на `127.0.0.1:8765`, `--port`, `--no-browser` |
| `menu` | Меню для BAT-файлов |

Общие параметры заданий: `--workers` 1–8, `--interval` секунды, `--max-attempts`
1–10. `--max-attempts` не разрешает слепой повтор операции с неизвестным исходом.

BAT-файлы: `Shops.bat` (меню), `Register.bat`, `Checkin.bat`. Пароли и CAPTCHA
в них не запрашиваются.

## Браузерный режим

Один Camoufox и один owner event loop обслуживают до 8 изолированных контекстов.
Регистрация, вход и Turnstile проходят на реальной странице; check-in, баланс,
ключи, usage и модели читаются через тот же авторизованный контекст. HTTP-fallback
из browser-режима нет. Ручной `captcha_token` относится только к HTTP-режиму.

Неопределённый результат POST (`uncertain`) не повторяется вслепую: сохраняется
чекпоинт, следующий запуск сверяет состояние на сайте. `USER_NOT_ACTIVE`
(«Account has been disabled») удаляет аккаунт из локального реестра; CAPTCHA, 429 и
сетевые ошибки — нет.

## Панель

- Details: баланс, check-in, usage по аккаунту/ключу, лотерея и blind boxes.
- Ключи: маска по умолчанию, «Показать»/«Копировать» с явным reveal; при отказе
  clipboard показывается поле для ручного копирования.
- «Создать ключи»: 1–20 ключей, группа, лимит квоты, префикс имени.
- «По 1 ключу каждому»: вернуть существующий ключ или создать один.
- «Все ключи JSONL»: выгрузка всех ключей, одна строка на ключ.
- «Обновить сведения» читает локальный снимок, «Обновить с сайта» запускает refresh.

Массовые действия требуют CSRF, отдают `Cache-Control: no-store` и не сохраняют
полные ключи в SQLite/localStorage/логах. Ошибка одного аккаунта не прерывает
остальные.

## Ключи при автореге

`Provisioner` создаёт по одному ключу в каждой группе: основной — в `--group`
(по умолчанию `GPT公益`, имя `--key-name`, по умолчанию `1`), остальные — с
slug-суффиксом (`1-astra`). Все ключи лежат в `state.api_keys`.

Резюм идемпотентен: перед созданием сохраняется pending-маркер, подтверждённая
ошибка откатывает на `checked_in` с уже созданными ключами, потеря ответа
сверяется с сайтом по имени и группе. Повторное создание без подтверждения
запрещено.

`Astra-专属余额` создаётся для полноты набора, но **декоративна**: в пуле не
используется, генерация с ней не проверяется. Рабочая группа пула — `GPT公益`.

## Пул

`xingchi_pool.py` — локальный OpenAI-совместимый релей на `127.0.0.1:8799`:

- 10 слотов на аккаунт (сайт банит при >10), least-in-flight + round-robin;
- `/v1/models` и `/health` локальные, остальные `/v1/*` идут в upstream;
- `--chat-bridge` (по умолчанию включён) переводит Chat Completions в Responses,
  включая tools, usage и SSE;
- probe при старте отсеивает мёртвые ключи, `--require-tor` проверяет exit;
- failover для `/v1/chat/completions`: 401/403 отключают ключ, 429 даёт
  cooldown, 5xx/транспорт повторяются на другом аккаунте (`--retries`, по
  умолчанию 1); после первого SSE-чанка переключение невозможно;
- `--merge` (по умолчанию включён, `--no-merge` отключает) сворачивает старую
  историю `/v1/responses` в один блок, чтобы не упираться в лимит ходов
  провайдера (~105); `--claude-upstream` включает `/v1/messages`;
- экспорт CSV/JSONL, `--client-key` обязателен вне loopback.

```bat
py -3.12 -X utf8 xingchi_pool.py --db data/client.sqlite3 --group gpt ^
  --per-account 10 --proxy http://127.0.0.1:9410 --require-tor
```

Подробности и ограничения: [`README-pool.md`](README-pool.md).

## Tor

Сетевой транспорт направляется через локальный HTTP CONNECT-релей с одним
circuit Tor:

```bat
py -3.12 tools\tor_relay.py --tor-port 9100 --listen-port 9410 --pin xingchi-random
```

| Переменная | Значение |
|---|---|
| `XINGCHI_PROXY` | `http://127.0.0.1:9410` |
| `XINGCHI_TOR_PORT` | `9410` (строит тот же URL) |
| `XINGCHI_REQUIRE_TOR` | `1` — ошибка до сети, если прокси не задан |

Разрешён только loopback. Браузер, HTTP API и временная почта должны смотреть на
один релей, чтобы иметь общий exit-IP. `xingchi_tor.verify_exit()` сравнивает
exit с прямым и не печатает адреса.

## Секреты

- Ключи в CLI и панели по умолчанию маскированы; `keys --reveal` и reveal в панели
  показывают полный ключ только по явному запросу.
- SQLite, JSONL и старые `accounts.json` содержат пароли и ключи в открытом виде.
  Ограничьте доступ к `data/` и резервным копиям.
- В git не попадают: `data/`, `*.sqlite3`, ключи, `.env`, `.turnstile.txt`,
  `.authtoken.txt`. Примеры в `examples/` синтетические.

## Тесты

```bat
py -3.12 -B -X utf8 run_tests.py
node --test tests/dashboard_ui_test.cjs
```

Текущий прогон: **756 Python OK, 5 skipped; Node 60/60**. Пропуски — opt-in
Camoufox E2E и POSIX-проверки на Windows. Реальный E2E на synthetic loopback-сайте:

```bash
XINGCHI_BROWSER_E2E=1 py -3.12 -B -m pytest tests/test_browser_e2e.py -q
```

Синтетический preview панели без сети: `py -3.12 -B tests/dashboard_fixture.py`,
затем `http://127.0.0.1:8766`.

## Ограничения

- Browser-режим требует установленный Camoufox; HTTP-режим не смешивается с ним
  внутри задания.
- Failover работает только для `/v1/chat/completions` при включённом
  `--chat-bridge`; raw `/v1/responses` и другие пути идут без failover.
- В SSE retry невозможен после отправки 200-заголовков (они уходят до первого
  события); после этого ошибка завершает поток error-событием.
- `--require-tor` сравнивает exit с прямым IP и требует прямого DNS; в среде без
  прямого DNS он падает fail-closed, хотя upstream может идти через Tor.
- Живой прогон 100 параллельных: **100/100**, ровно по 10 запросов на аккаунт,
  p95 ~22 с, после снятия 30-секундного idle-timeout в Tor-релее. До этого
  фикса было 97/100 (3×502 на паузе upstream).
- Гарантий пропускной способности upstream нет: лимиты сайта и Tor могут менять
  фактическую параллельность.
- `Astra`-ключи не рабочие и в пуле не участвуют.
