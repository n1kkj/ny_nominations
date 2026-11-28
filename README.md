# Новогодние номинации

Участники присылают номинации в личном чате с Telegram-ботом. Администратор
управляет списком участников и голосованием через Django Admin. Сервисы
`admin` и `bot` используют одну SQLite в постоянном томе `database`.

## Настройка общего Xray на druk-backend

На сервере используется каталог `health-chack-bot`, локальная копия проекта
называется `health-check-bot`. Перед запуском подготовьте общую Docker-сеть
и примените [патч Compose](deploy/health-check-bot-xray.patch) в серверном
каталоге действующего бота. Ниже пути предполагают, что оба проекта лежат рядом.

```bash
docker network inspect telegram-proxy >/dev/null 2>&1 ||
  docker network create telegram-proxy

cd health-chack-bot
git apply --check ../ny_nominations/deploy/health-check-bot-xray.patch
git apply ../ny_nominations/deploy/health-check-bot-xray.patch
docker compose -f compose.yaml -f compose.xray.yaml config --quiet
docker compose -f compose.yaml -f compose.xray.yaml up -d
```

Патч подключает Xray к общей внешней сети с DNS-псевдонимом
`telegram-xray`. Действующий бот по-прежнему подключается через сеть
`default` к `http://xray:10809`. Порт Xray остаётся доступен внутри Docker.
В новом проекте к общей сети подключён только сервис `bot`. Его клиент
использует `http://telegram-xray:10809` для всех методов Telegram, включая
`getUpdates`.

## Настройка и запуск нового бота

1. Создайте отдельного бота через `@BotFather`.
2. В каталоге `ny_nominations` выполните `cp .env.example .env` и
   `chmod 600 .env`. Запишите токен в `TELEGRAM_BOT_TOKEN`, а в
   `DJANGO_SECRET_KEY` задайте случайный ключ. Его можно получить командой
   `python3 -c 'import secrets; print(secrets.token_urlsafe(64))'`.
3. Запустите Compose и создайте администратора. Сервис админки применяет
   миграции, после чего запускается бот.

   ```bash
   docker compose up -d --build --wait
   docker compose exec admin python manage.py createsuperuser
   docker compose exec bot python manage.py runbot --get-me
   ```

   Последняя команда выводит имя нового бота из ответа Telegram. Для проверки
   действующего бота выполните из каталога `health-chack-bot` следующую команду.

   ```bash
   docker compose -f compose.yaml -f compose.xray.yaml exec -T bot python - <<'PY'
   import os
   from bot import Telegram

   proxy = os.environ["TELEGRAM_PROXY_URL"]
   assert proxy == "http://xray:10809"
   telegram = Telegram(os.environ["TELEGRAM_BOT_TOKEN"], proxy)
   print(telegram.call("getMe")["username"])
   PY
   ```

4. Локально откройте `http://localhost:8002/admin/`. На сервере настройте
   [прямой доступ через HTTPS](#доступ-к-админке-через-https).
5. В разделе «Участники» добавьте имена и Telegram-теги. Теги можно вводить с
   `@` или без него, регистр не важен. Попросите участников отправить
   `/start` в личном чате с ботом.

## Доступ к админке через HTTPS

На `druk-backend` добавьте маршрут в существующий HTTPS-блок Nginx для
`91.107.127.150`, который обслуживает календарь. Добавьте в серверный `.env`
проекта следующие параметры.

```dotenv
DJANGO_ADMIN_PATH=nominations-admin
DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,91.107.127.150
DJANGO_BEHIND_HTTPS_PROXY=1
ADMIN_PORT=8002
```

Скопируйте содержимое [конфигурации маршрута](deploy/nominations-admin.nginx.conf)
в существующий блок `server` с `listen 443 ssl`. Оставьте текущий маршрут
календаря `location /` и его сертификат. Затем выполните из `ny_nominations`:

```bash
docker compose up -d --build admin
nginx -t && systemctl reload nginx
curl -fsS https://91.107.127.150/nominations-admin/login/ -o /dev/null
```

Откройте `https://91.107.127.150/nominations-admin/` в браузере.
Nginx принимает HTTPS и передаёт запрос локальному Gunicorn на порт 8002.
Настройка `DJANGO_BEHIND_HTTPS_PROXY=1` рассчитана на доверенный прокси,
который сам устанавливает `X-Forwarded-Proto`.

## Номинации и голосование

До запуска голосования команды `/start` и `/edit` показывают всех остальных
участников с их именами и Telegram-тегами. ✅ означает, что номинация уже
сохранена, ❌ — что её пока нет. Выберите участника, чтобы написать или
изменить однострочную номинацию длиной до 100 символов. После сохранения
бот снова покажет список с обновлёнными отметками.

После сбора откройте «Голосования» и нажмите «Запустить голосование».
Сбор номинаций завершится, а бот создаст по одному голосованию для каждого
получателя номинаций. В опросе допускается от 1 до 12 вариантов. Если у
кого-то больше 12 номинаций, админка покажет имя получателя и оставит сбор
открытым. Администратор может удалить лишние записи в разделе «Номинации»
перед повторным запуском. [Ограничения Telegram Bot API](https://core.telegram.org/bots/api#sendpoll)

Бот отправляет один личный неанонимный опрос за раз. Голосующий выбирает одну
номинацию. После сохранения выбора бот отправляет следующий опрос.
Участники голосуют только за других. Если участник ещё не отправил `/start`,
его очередь начнётся при регистрации чата. В карточке каждого голосования
показаны номинации и число голосов за каждую.

Чтобы провести голосование заново, войдите как суперпользователь, откройте
«Голосования», нажмите «Сбросить голосование» и подтвердите сброс. Старые
голоса и очереди опросов будут удалены, участники и тексты номинаций
сохранятся. Старые опросы могут остаться в Telegram. Ответы на них больше
не учитываются. Затем нажмите «Запустить голосование», чтобы разослать новые опросы.

Запускайте один экземпляр polling для этого токена. Статусы опросов доступны
в разделе «Доставки». После явного отказа Telegram (например, если участник
заблокировал бота) отправка возобновится после нового `/start`. Если Telegram
не подтвердил результат отправки, доставка остаётся в статусе «Отправка
требует проверки». Повторная отправка в этом случае может создать второй
опрос, поэтому очередь этого участника останется приостановленной.

Обычный `docker compose down` сохраняет данные. Команда `docker compose
down -v` удаляет том с базой.

## Проверка локально

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python manage.py test
```

Тесты передают обновления штатным обработчикам, запускают голосование через
Django Admin и подменяют ответы Telegram. Токен и Xray для них не требуются.
