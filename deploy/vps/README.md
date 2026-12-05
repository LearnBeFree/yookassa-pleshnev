# Публичный стенд: домен + HTTPS

Проверено на сервере Debian 13 (1 CPU, 1 ГБ RAM + swap), Docker 29.

1. DNS-запись домена указывает на IP сервера; снаружи открыты 80 и 443.
2. На сервере, в каталоге клона:

   ```bash
   git clone <repo> /opt/<repo> && cd /opt/<repo>
   scp .env root@<ip>:/opt/<repo>/.env && chmod 600 /opt/<repo>/.env
   cp deploy/vps/docker-compose.override.yml docker-compose.override.yml  # рядом с корневым compose
   echo 'DEMO_DOMAIN=<домен>' >> .env
   docker compose up -d --build
   ```

3. Проверка:

   ```bash
   curl -fsS http://<ip>/health                 # служебный адрес по IP
   curl -fsS https://<домен>/health             # домен и сертификат
   curl -fsS https://<домен>/demo/ -o /dev/null
   ```

Если провайдер фильтрует 443 извне, ACME по HTTP-01 всё равно выпускает
сертификат (TLS-ALPN-01 отключён), но внешний клиент до HTTPS не достучится —
тогда стенд остаётся доступен по `http://<ip>/`.

Свежий сид ночной смены (данные синтетические):

```bash
set -a; . ./.env; set +a
curl -fsS -X POST "http://127.0.0.1/api/demo/reset?seed_night=true" \
  -H "X-Operator-Secret: $APP_OPERATOR_SECRET"
```
