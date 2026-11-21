# Развёртывание «Гармонии» на одном VPS

Схема рассчитана на Linux с systemd, Python 3.12+, Node.js 24+, системным PostgreSQL и Caddy. Caddy первым принимает интернет-трафик. Веб-приложение, Telegram-бот и воркер работают отдельными службами под пользователем `harmony`.

## 1. Подготовьте сервер

1. Установите Caddy, PostgreSQL с `btree_gist` (пакет `postgresql-contrib` в Debian/Ubuntu), клиентские утилиты PostgreSQL, Python с venv, Node.js с npm, Git, curl и flock. Для удалённых бэкапов дополнительно установите rclone.
2. Направьте DNS домена на VPS. Откройте TCP 80 и 443, сохраните доступ по SSH со своих адресов. PostgreSQL оставьте на loopback или Unix-сокете, порт 5432 закройте снаружи. Uvicorn слушает `127.0.0.1:8010`.
3. Создайте сервисного пользователя и установите исходники. Команды с `sudo` выполняет оператор, которому доступен репозиторий.

```sh
sudo useradd --system --user-group --home-dir /var/lib/harmony --shell /usr/sbin/nologin harmony
sudo install -d -m 0755 /opt/harmony
sudo install -d -m 0700 -o harmony -g harmony /var/lib/harmony
sudo install -d -m 0700 /etc/harmony
sudo install -d -m 0755 -o "$(id -u)" -g "$(id -g)" /opt/harmony/current /opt/harmony/venv
git clone --branch гармония https://github.com/FoigelVladimir/ULTIMATIVE3000.git /opt/harmony/current
cd /opt/harmony/current
python3 -m venv /opt/harmony/venv
/opt/harmony/venv/bin/python -m pip install -r garmonia_demo/requirements.txt -r garmonia_demo/core/requirements.txt
npm ci --prefix garmonia_demo
sudo install -m 0600 deploy/harmony.env.example /etc/harmony/harmony.env
sudoedit /etc/harmony/harmony.env
sudo install -m 0644 deploy/harmony-*.service deploy/harmony-*.timer /etc/systemd/system/
sudo systemctl daemon-reload
```

В файле окружения задайте DSN PostgreSQL, публичный HTTPS origin, секрет CSRF, отдельный пароль администратора, токен бота, чат администратора, реальные реквизиты и ссылки на документы. Для watchdog укажите отдельный Telegram-бот и технический чат, в который бот может писать. DSN храните в файле с правами `0600`; спецсимволы пароля в URI кодируйте. Для примера ниже SQL-роль называется `harmony`, база — `harmony`.

Установите конфиг Caddy. В drop-in передайте только домен. В первом блоке Caddyfile выключены HTTP-журналы с деталями запроса; секция сайта не включает access-лог. Uvicorn доверяет forwarded-заголовкам от локального Caddy.

```sh
sudo install -m 0644 deploy/Caddyfile /etc/caddy/Caddyfile
sudo systemctl edit caddy
```

```ini
[Service]
Environment=HARMONY_DOMAIN=booking.example.ru
```

```sh
sudo -u caddy env HARMONY_DOMAIN=booking.example.ru caddy validate --config /etc/caddy/Caddyfile
```

## 2. Запустите чистую БД и службы

```sh
sudo -u postgres createuser --pwprompt harmony
sudo -u postgres createdb --owner=harmony harmony
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -d harmony -c 'CREATE EXTENSION IF NOT EXISTS btree_gist'
sudo systemctl start harmony-migrate.service
sudo systemd-run --wait --collect --unit=harmony-provision \
  --uid=harmony --gid=harmony --working-directory=/opt/harmony/current \
  --property=EnvironmentFile=/etc/harmony/harmony.env \
  /opt/harmony/venv/bin/python -m garmonia_demo.harmony.provision
sudo systemctl enable --now harmony-web.service harmony-bot.service harmony-worker.service
sudo systemctl enable --now harmony-backup.timer harmony-healthcheck.timer
sudo systemctl enable caddy
sudo systemctl restart caddy
curl --fail --silent --show-error http://127.0.0.1:8010/healthz
```

Убедитесь, что `status` равен `ok`. Откройте HTTPS-админку, проверьте вход и выход, затем пройдите заявку с вымышленными контактами. Команда provision создаёт настройки тенанта; сиды гостей находятся в отдельном стенде `harmony_preview`. Локальный `flock` не позволяет двум запускам через bot unit использовать один poller lock. На других хостах с тем же токеном poller нужно остановить отдельно.

## 3. Обновите релиз

Зафиксируйте текущий Git-коммит и создайте бэкап. На время обновления остановите таймер watchdog и три службы. Обновите ветку, зависимости и примените миграции одним вызовом выделенного юнита. При ошибке миграции оставьте службы остановленными до разбора.

```sh
cd /opt/harmony/current
git rev-parse HEAD
sudo systemctl start harmony-backup.service
sudo systemctl stop harmony-healthcheck.timer harmony-bot.service harmony-worker.service harmony-web.service
git pull --ff-only origin гармония
/opt/harmony/venv/bin/python -m pip install -r garmonia_demo/requirements.txt -r garmonia_demo/core/requirements.txt
npm ci --prefix garmonia_demo
sudo install -m 0644 deploy/harmony-*.service deploy/harmony-*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start harmony-migrate.service
sudo systemctl start harmony-web.service harmony-bot.service harmony-worker.service
sudo systemctl start harmony-healthcheck.timer
```

Повторите HTTPS-проверку и проверьте журналы трёх служб. При откате сверяйте совместимость предыдущего релиза с уже применёнными миграциями. При необходимости восстанавливайте комплект в отдельную базу и переключайте службы после проверки.

## 4. Проверьте копии, восстановление и алерты

- Бэкап запускается в 03:30 по часовому поясу сервера. Каждый комплект содержит транзакционный дамп PostgreSQL и согласованную копию SQLite. Источники копируются последовательно. Для комплекта на один момент времени остановите пишущие службы на время бэкапа. Локальный срок хранения по умолчанию 14 дней. Для rclone задайте `HARMONY_BACKUP_REMOTE` и настройте профиль пользователя `harmony`. У удалённого хранилища настройте собственную ротацию и права доступа.
- Пробное восстановление проводите из доверенной копии в новую пустую БД. Утилита просит повторить имя БД. Она не удаляет старые таблицы и выполняет `pg_restore` одной транзакцией. Для боевого восстановления запускайте утилиту с подключением под SQL-ролью приложения, чтобы восстановленные объекты принадлежали ей. Для проверки SQLite используйте отдельную копию файла. Для переключения рабочей SQLite остановите бот, отложите старую БД вместе с её WAL/SHM и поставьте копию по новому пути с владельцем `harmony` и правами `0600`.

```sh
sudo systemctl start harmony-backup.service
sudo -u postgres createdb harmony_restore
# Передайте postgres доступ к копии в защищённом временном каталоге.
sudo -u postgres /opt/harmony/current/deploy/restore.sh /path/to/postgres.dump harmony_restore
```

- Watchdog проверяет состояние служб и JSON из `/healthz` каждые две минуты. Для пробы выполните `sudo systemctl stop harmony-worker` и дождитесь сообщения об аварии. После `sudo systemctl start harmony-worker` дождитесь сообщения о восстановлении. Повтор того же сбоя подавляется после успешной отправки. Для оповещения о недоступности самого VPS нужен мониторинг вне сервера.

## 5. Экстренно смените пароль CRM

Остановите веб, чтобы старый пароль больше не выдавал сессии. Измените `B2B_ADMIN_PASSWORD` в `/etc/harmony/harmony.env`, отзовите сессии выбранного тенанта и запустите веб. Старые cookies после этого не дают доступа.

```sh
sudo systemctl stop harmony-web
sudoedit /etc/harmony/harmony.env
sudo systemd-run --wait --collect --unit=harmony-revoke-sessions \
  --uid=harmony --gid=harmony --working-directory=/opt/harmony/current \
  --property=EnvironmentFile=/etc/harmony/harmony.env \
  /opt/harmony/venv/bin/python -m garmonia_demo.harmony.revoke_sessions
sudo systemctl start harmony-web
```

## 6. Переключитесь со старого бота

Перед первым боевым запуском остановите прежний poller и остальные каналы, которые принимают записи на те же ресурсы. Сверьте подтверждённые и ожидающие заявки, отдельно интервалы бани и коттеджа в совместных визитах. При импорте сначала выполните проверку без `--apply`; для совместных записей сверьте ночи коттеджа вручную. Затем запустите одного бота и проверьте полный сценарий от `/start` до уведомления о подтверждении.
