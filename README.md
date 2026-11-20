# Гармония — запись на баню и коттедж

Действующий сценарий записи начинается с `/start` и использует один HTML-виджет Telegram. На заполнение защищённой веб-формы гость получает 10-минутный холд. Для совместного визита баня и коттедж резервируются в одной транзакции.

Имя и телефон доступны в защищённой мини-CRM. Администратор ведёт расписание и карточки клиентов, создаёт ручные записи, подтверждает, отклоняет и переносит брони. Рабочее расписание хранится в PostgreSQL. SQLite хранит технические сессии виджета. Google Sheets и внешняя CRM не подключаются к рабочему контуру.

## Запуск и проверка

- [Развёртывание PostgreSQL, HTTPS-формы, Telegram-бота и мини-CRM](garmonia_demo/harmony/README.md)
- [Код виджета](garmonia_demo/widget/) и [локальный стенд с мини-CRM](garmonia_demo/harmony/README.md#локальная-демонстрация)
- [Стендовый приёмник подписанных вебхуков](garmonia_demo/tools/webhook_receiver.py)
- [Спецификации и сверка тарифов](garmonia_demo/docs/README.md)

```sh
python -m pip install -r garmonia_demo/requirements-dev.txt -r garmonia_demo/core/requirements.txt
npm ci --prefix garmonia_demo
python -m garmonia_demo.build_widget
B2B_TEST_DATABASE_URL=postgresql://localhost/harmony_test python -m pytest -q
```
