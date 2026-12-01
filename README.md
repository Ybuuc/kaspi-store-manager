# Kaspi Store Manager

Учебное приложение на Flask 3.1 и SQLite без ORM. Интерфейс — на казахском,
документация — на русском. Python 3.10–3.13 проверяются матрицей CI.
Реальной интеграции с Kaspi пока нет.

## Возможности

Каталог, поиск по названию/SKU, категории, архив, история цен, приход/расход,
учебные заказы с позициями и списанием при выполнении, отчёты, CSV,
роли employee/admin и управление пользователями. Списки — по 50 записей.

## Запуск в PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install --require-hashes -r requirements.lock
$env:KSM_SECRET_KEY = (.\.venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(48))")
$env:KSM_HTTPS = "0"  # только для локального HTTP
.\.venv\Scripts\python -m flask --app app:create_app init-db
.\.venv\Scripts\python -m flask --app app:create_app create-user --role admin admin
.\.venv\Scripts\waitress-serve --listen=127.0.0.1:8000 --call app:create_app
```

Откройте http://127.0.0.1:8000. Пароль: 15–128 символов. Старые пароли
сохраняются. Новые логины: 1–64 ASCII буквы, цифры, `_`, `.`, `-`;
сравнение без учёта регистра. system зарезервирован.
На Linux/macOS используйте `.venv/bin/python`, `.venv/bin/waitress-serve`
и `export KSM_HTTPS=0`. Внешний доступ — через HTTPS и KSM_HTTPS=1.

## Переменные окружения

| Переменная | Значение |
| --- | --- |
| KSM_SECRET_KEY | Обязательный случайный секрет; сохраняйте между перезапусками. |
| KSM_DATABASE | Путь к SQLite; по умолчанию instance/kaspi-store-manager.sqlite3. |
| KSM_HTTPS | По умолчанию 1: Secure cookie и HSTS. 0 — только для локального HTTP. |

Приложение само не читает .env. Передавайте переменные через оболочку,
менеджер процессов или Docker --env-file. Не коммитьте ключи и базы.
Сессии хранятся на сервере в виде SHA-256 случайного sid, срок — 8 часов.
Выход отзывает текущую сессию, смена/сброс пароля и деактивация — все сессии.
Cookie подписана и содержит только идентификаторы, а не пароль.

Лимиты входа: 30 попыток/IP и 5 попыток/IP+логин за фиксированные 15 минут.
Ошибки входа имеют одинаковое сообщение и один вызов scrypt. Это сопоставимое
вычислительное время, а не гарантия абсолютно одинаковой сетевой задержки.
Новые ошибки не устанавливают глобальную блокировку аккаунта.
За reverse proxy настройте доверенный адрес на уровне WSGI-сервера;
X-Forwarded-For приложение напрямую не принимает. Иначе посетители за proxy
разделят один лимит IP. Публичному сервису нужны лимиты и на proxy.

## Обновление существующей БД

1. Остановите web-процессы и сделайте отдельную резервную копию.
2. Выполните `python -m flask --app app:create_app init-db` новой версией.
3. Проверьте пользователей, товары, журнал и `PRAGMA foreign_key_check`.
4. Запустите приложение.

Схема имеет PRAGMA user_version=2. init-db создаёт .before-v2-*.sqlite3
рядом с существующей БД и выполняет миграцию в транзакции. Повторный запуск
ничего не меняет. Более новая схема отклоняется. Дубликаты lower(username)
останавливают миграцию с ID конфликтов: владельцев проверяют и переименовывают
записи вручную, без автоматического объединения. SQLite lower() работает
только с ASCII; старые не-ASCII логины сохраняются, их нормализация — отдельная миграция.

ID и ссылки сохраняются. CHECK для role восстанавливается пересозданием users.
Аудит допускает события user/order, хранит JSON payload и исходные старые строки.
Неоднозначные старые edit с `|` не интерпретируются как цены; доступны в журнале.
UPDATE/DELETE журнала запрещены триггерами. Доступ к файлам ограничьте средствами
ОС: chmod на Windows не заменяет NTFS ACL. Откат требует восстановления копии
и совместимой старой версии кода. До init-db приложение возвращает 503.

## Числа и ограничения

Цена: 0.01–100000000.00 ₸, ASCII-цифры и точка, максимум два знака.
Научная запись, `_`, `+` и пробелы отклоняются. Перевод в тиыны — целочисленный.
Остаток/порог: 0–1000000. Название: 200 символов, SKU: 64, категория: 100.
Запрос: 64 KiB; поле multipart: 16 KiB; частей: 32.
Старые данные не обрезаются автоматически.

## Заказы и остатки

Новая форма /orders/new создаёт одну позицию; схема order_items поддерживает
несколько позиций. Цена фиксируется. При переходе Өңделуде → Орындалды
остатки, статус и аудит меняются в одной BEGIN IMMEDIATE транзакции.
Недостаток или архив товара даёт 409. Повторный запрос не списывает повторно.
Резервирования до выполнения нет.
Старые CLI-заказы без позиций остаются учебными суммами без списания:
восстановить товары по исторической сумме нельзя.

Приход/расход требует причину и использует stock=stock+delta с границами в SQL.
Абсолютная корректировка требует version из формы; устаревшая версия даёт 409.
Неизменившийся остаток не журналируется. CSV защищает формульные префиксы,
выводит цену в тенге, сохраняет текущие фильтры.

## Команды

```text
init-db
create-user USERNAME [--role employee|admin]
reset-password USERNAME
add-product NAME SKU PRICE STOCK
add-demo-order YYYY-MM-DD AMOUNT STATUS
backup-db EXISTING_DIRECTORY
```

Пароли запрашиваются скрыто. При потере пароля владелец сервера проверяет
личность сотрудника вне приложения и запускает reset-password. Публичного
сброса по email нет. Администратор создаёт employee в интерфейсе; повышение
роли — отдельное действие. Самодеактивация и снятие собственной роли запрещены.

## Маршруты

| Метод | Маршрут | Доступ |
| --- | --- | --- |
| GET/POST | /login | публичный, POST с CSRF |
| POST | /logout | CSRF, отзыв сессии |
| GET | / | перенаправление |
| GET | /products, /products/archive | сотрудник; q, category, page |
| GET | /products/export.csv | сотрудник; q, category, archived |
| GET/POST | /products/new | сотрудник |
| GET | /products/&lt;id&gt; | сотрудник |
| GET/POST | /products/&lt;id&gt;/edit, /price, /stock, /threshold | сотрудник |
| POST | /products/&lt;id&gt;/archive, /restore, /movement | сотрудник |
| GET | /products/&lt;id&gt;/price-history | администратор |
| GET | /orders | сотрудник; status, page |
| GET/POST | /orders/new | сотрудник |
| POST | /orders/&lt;id&gt;/status | сотрудник |
| GET/POST | /account/password | сотрудник |
| GET | /admin, /admin/audit | администратор |
| POST | /admin/users/new | администратор |
| POST | /admin/users/&lt;id&gt;/role, /active | администратор |
| GET | /reports/inventory, /reports/sales | администратор |

Все изменяющие web-запросы требуют CSRF. SQL использует параметры.
Ошибки локализованы; 5xx пишутся в logging с UTC timestamp и correlation ID.

## Docker

```sh
docker build -t ksm .
docker run --rm --env-file .env -v ksm-data:/data ksm python -m flask --app app:create_app init-db
docker run --rm -it --env-file .env -v ksm-data:/data ksm python -m flask --app app:create_app create-user --role admin admin
docker run --rm --env-file .env -v ksm-data:/data -p 127.0.0.1:8000:8000 ksm
```

В .env задайте KSM_SECRET_KEY и KSM_HTTPS. UID контейнера — 10001.
Для bind mount настройте права каталога. Waitress принимает HTTP за HTTPS proxy;
TLS настраивается отдельно. Flask development server — только для разработки.

## Проверки и релиз

```sh
python -m pip install --require-hashes -r requirements.lock -r requirements-ci.lock
python -m unittest discover -s tests -v
python -m coverage run --branch --source=app,migrations -m unittest discover -s tests -v
python -m coverage report --fail-under=70
python -m ruff check .
python tools/build_release.py
```

Порог 70% относится к app.py и migrations.py с учётом ветвлений.
Жёстких порогов времени в тестах нет. Релизный ZIP содержит разрешённые исходники,
manifest с хешами и внешнюю SHA-256 сумму. БД и секреты не включаются.
Сборка и повторная сборка из ZIP работают без Git. Идентификатор содержимого
вычисляется из файлов; commit может отсутствовать.
После обновления версий перегенерируйте хеши `python tools/update_lock_hashes.py`
и проверьте diff и матрицу CI. Хеши не заменяют аудит зависимостей.

## Следующие этапы

- [План интеграции Kaspi](docs/kaspi-integration.md).
- Восстановление пароля одноразовым токеном при наличии подтверждённого канала,
  MFA и повторная аутентификация администраторов.
- PostgreSQL при высокой конкуренции записи.
- Лицензия выбирается владельцем; LICENSE пока не добавлен.
- Сообщение об уязвимостях: [SECURITY.md](SECURITY.md).

Учебные материалы и исторические отчёты находятся в docs/ и lz13/.
