# Деплой rate-bot web на корпоративный Linux-сервер (без Docker)

Целевая схема: приложение живёт на внутреннем сервере компании, Битрикс24
(коробка) открывает его как внешнее размещение, алерты аномалий ходят в чат
портала через входящий webhook. Доступ к api.ati.su — исходящий HTTPS.

## 0. Что проверить на сервере

```bash
python3 --version        # нужен 3.10+ (код совместим и с 3.9, рекомендован 3.11/3.12)
curl -sI https://api.ati.su | head -1   # исходящий доступ к ATI должен быть
```

Порт (по умолчанию **8050**) должен быть доступен серверу Битрикс24
(обычно это та же внутренняя сеть — открывать в интернет НЕ нужно).

## 1. Установка приложения

```bash
# пользователь-владелец (если ещё нет) и каталог
sudo useradd --system --create-home --home-dir /opt/ratebot ratebot 2>/dev/null || true
sudo mkdir -p /opt/ratebot && sudo chown ratebot:ratebot /opt/ratebot

# код: клон из приватного репозитория (ключ деплоя) или scp с рабочей машины
sudo -u ratebot git clone git@github.com:mrmrwin/analytics_dashboard.git /opt/ratebot
# альтернатива без git на сервере:
#   rsync -av ~/Documents/rate-bot/ user@server:/opt/ratebot/ --exclude .venv --exclude .git

cd /opt/ratebot
sudo -u ratebot python3 -m venv .venv
sudo -u ratebot .venv/bin/pip install -r requirements.txt
```

## 2. Конфигурация и данные

```bash
sudo -u ratebot cp .env.example .env
sudo -u ratebot nano .env
```

Минимум в `.env`:
- `ATI_SU_ACCESS_TOKEN` — токен фирмы с ati.su (тот же, что был у Telegram-бота);
- `B24_ALLOWED_USERS` — id пользователей портала через запятую. **Пусто =
  приложение открыто всем в интранете.** Рекомендуется заполнить после того,
  как проверите, какой параметр передаёт ваш портал (см. п.5).
- `B24_WEBHOOK_URL`, `B24_ALERT_CHAT_ID` — для ежедневных алертов аномалий
  (см. п.5); без них алерты только пишутся в лог;
- `PORT` — порт (по умолчанию 8050).

База с историей (кэши, заказы 1С, отчёты, ручные АТИ) переносится с прежней
машины **одним файлом**:

```bash
sudo -u ratebot mkdir -p /opt/ratebot/data
scp user@mac:~/Documents/rate-bot/data/ratebot.sqlite3 /tmp/
sudo mv /tmp/ratebot.sqlite3 /opt/ratebot/data/ && sudo chown ratebot:ratebot /opt/ratebot/data/ratebot.sqlite3
```

⚠ База содержит реальные отгрузки 1С — это чувствительные данные: не
публикуйте её и настройте регулярный бэкап (п.7).

## 3. systemd

```bash
sudo cp deploy/ratebot-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ratebot-web
sudo systemctl status ratebot-web        # должно быть active (running)
journalctl -u ratebot-web -f             # логи
```

Проверка: `curl -s http://localhost:8050/api/health` → `{"ok":true,...}`.

## 4. Сеть (файрвол)

Открыть 8050 **только** на адрес сервера Битрикс24:

```bash
# ufw:
sudo ufw allow from <IP_сервера_битрикс24> to any port 8050 proto tcp
# или firewalld:
sudo firewall-cmd --add-rich-rule='rule family=ipv4 source address=<IP_сервера_битрикс24>/32 port port=8050 protocol=tcp accept' --permanent && sudo firewall-cmd --reload
```

## 5. Настройка стороны Битрикс24 (администратор портала)

1. **Размещение приложения.** В администрировании портала: *Приложения →
   Добавить → Другое приложение* (название «Эталонные ставки», URL
   `http://<сервер>:8050/`). Точный путь меню зависит от версии коробки.
   После добавления приложение появится в левом меню портала.
2. **Проверка user_id.** Откройте приложение из меню портала и посмотрите
   адрес: коробочный портал передаёт пользователю параметры в URL (например
   `?user_id=42&PLACEMENT_ID=...`). Запишите id своих пользователей — их и
   внесите в `B24_ALLOWED_USERS` в `.env`, затем `sudo systemctl restart
   ratebot-web`. Если параметр не передаётся — оставьте `B24_ALLOWED_USERS`
   пустым (доступ в интранете).
3. **Webhook для алертов.** Создайте *входящий webhook* с правами на
   мессенджер (имя модуля «Входящий webhook» / для облака: *Площадка
   разработчика → Входящий webhook*). URL вида `https://портал/rest/<id>/`
   → в `.env`: `B24_WEBHOOK_URL=https://портал/rest/<id>`.
4. **Чат для алертов.** Создайте чат (или используйте существующий) с
   аналитиками; откройте его — в адресе строка вида `/chat/42` → число 42 →
   `B24_ALERT_CHAT_ID=42` в `.env`.
5. **Проверка доставки алертов:**

```bash
curl -s -X POST "https://портал/rest/<id>/im.notify.json" \
  -d "DIALOG_ID=chat42" -d "MESSAGE=тест алерта из rate-bot"
```

   Сообщение должно появиться в чате. После этого ежедневная проверка
   аномалий (09:00 МСК) будет присылать находки туда же.

## 6. Обновление версии

```bash
cd /opt/ratebot
sudo -u ratebot git pull
sudo -u ratebot .venv/bin/pip install -r requirements.txt
sudo systemctl restart ratebot-web
```

## 7. Бэкап базы

```bash
# /etc/cron.daily/ratebot-backup (пример, ретенция 14 дней)
#!/bin/sh
BACKUP=/opt/ratebot/data/backups
mkdir -p "$BACKUP"
sqlite3 /opt/ratebot/data/ratebot.sqlite3 ".backup '$BACKUP/ratebot-$(date +%F).sqlite3'"
find "$BACKUP" -name "ratebot-*.sqlite3" -mtime +14 -delete
```

(или простой `cp` в момент покоя — приложение держит базу в WAL-режиме,
`sqlite3 .backup` надёжнее).