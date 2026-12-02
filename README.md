> Автообновление при запуске и каждые 5 минут: [automatic-sync.md](docs/automatic-sync.md).

> Сверка по предоставленному XML, отдельные цены/предзаказ и оставшиеся SKU: [seller-xml.md](docs/seller-xml.md).

# Kaspi Stock — архив как основа

Приложение и app.db из kaspibot.zip — основа. Сохранены товары, aliases,
движения, поступления, товары в пути, Kaspi-заказы, импорт, отчёты, парсер и чат.
Функции менеджера добавлены в архив: **одна база, один каталог, один остаток**.

- [Исправление реальной синхронизации Kaspi](docs/kaspi-live-sync.md)
- [Запуск с данными и Docker](docs/integration.md)
- [Карта соответствия ЛЗ1–12](docs/course/README.md)
- [Финмодель команды2человека](docs/course/finance/README.md)
- [Монте-Карло на реальных GitHub issues](docs/course/lz6/README.md)
- [ADR-002: архив как основа](docs/adr/ADR-002-archive-first.md)

В локальном комплекте есть сохранённая app.db. В GitHub, CI и Docker image
данные магазина и API-ключи не публикуются. При скачивании кода скопировать
архивную app.db рядом с app.py перед init-db.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
$env:KSM_SECRET_KEY = (.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))")
.\.venv\Scripts\python.exe -m flask --app app:create_app init-db
.\.venv\Scripts\python.exe -m flask --app app:create_app create-user --role admin admin
.\.venv\Scripts\python.exe -m flask --app app:create_app run
```

Вход: http://127.0.0.1:5000/management/login. Пароль задаётся вами.
Основные страницы архивные, новые функции — в меню «Каталог и пороги»,
«Архив товаров», «Сводка склада», «Журнал», «Сотрудники».
ИИ и внешние API необязательны; платных подписок для запуска нет.

Проверки: python -m unittest discover -s tests -v; ruff check .
Браузер: python -m playwright install chromium; python tools/ui_smoke.py.
Расчёты: pip install -r requirements-dev.txt; python tools/finance.py;
python tools/forecast.py; python tools/evaluate_assistant.py.
Исторические документы сохранены; актуальные оговорки — в docs/course.

Рабочий режим отделяет подтверждённые данные API от архивных остатков и расчётов.
Для физического склада нужна отдельная выгрузка кабинета; он не угадывается из истории заказов.

## ЛЗ 13 и ЛЗ 14

- [ЛЗ 13 — PM-ассистент и проверка отчёта](lz13/README.md)
- [ЛЗ 14 — портфель, дашборд и план внедрения](lz14/README.md)
- [Единый Word-отчёт только по ЛЗ 14](lz14/LZ14-Kaspi-Store-Manager.docx)

## Каталог, фото и помощник

XML-каталог поддерживает поиск, выбор города и страницы по 50 товаров.
Одинаковые цены отображаются один раз, разные — диапазоном. Полный список
цен по каждому городу доступен в раскрываемом блоке во всех видах каталога.

XML и API заказов могут не содержать изображений. Фото не подбираются по названию
или похожему SKU. Администратор может открыть карточку товара → «Добавить или
заменить фото», загрузить PNG/JPEG/WebP до 2 МБ. Привязка проверяет точный SKU;
изменение фото записывается в журнал. Остатки и цены при этом не меняются.
Файлы хранятся в `data/product-photos` рядом с базой и доступны через приложение
после входа. При переносе или резервном копировании сохраняйте этот каталог
вместе с базой: SQLite backup содержит ссылки, а сами файлы нужно копировать отдельно.
Массовый импорт проверенных фотографий по SKU остаётся в дополнительных
инструментах каталога. Автоматический сбор из кабинета требует действующей сессии.

В помощнике работают локальные команды «Найди товар SKU-000» и
«Покажи товары без фото». Они возвращают до 8 карточек и общее число совпадений.
Названия и SKU не отправляются Gemini этим инструментом. Ответы поддерживают
списки, выделение, код и таблицы; HTML из ответа не исполняется.

Проверка в браузере: `python tools/ui_catalog_smoke.py --output-dir data/ui-check --channel chrome`
(для Chromium опустите `--channel`; установка: `python -m playwright install chromium`).
