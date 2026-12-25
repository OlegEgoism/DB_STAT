#!/bin/bash
# Проверка собранного образа: docker_smoke.sh <образ>. Создаёт и удаляет только свои контейнер и том.
set -euo pipefail
IMAGE=$1
NAME="db-stat-smoke-$$"
cleanup() {
  docker logs "$NAME" 2>&1 | tail -n 40 || true
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker volume rm "$NAME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

wait_healthy() {
  for _ in $(seq 60); do
    [ "$(docker inspect -f '{{.State.Health.Status}}' "$NAME")" = healthy ] && return 0
    sleep 1
  done
  echo "Контейнер не стал исправным" >&2
  return 1
}

docker run -d --name "$NAME" -v "$NAME:/app/data" --health-interval 2s -p 127.0.0.1::8000 \
  -e SECRET_KEY=smoke-only-not-a-secret-0123456789-abcdefghijklmnopqrstuv -e DB_CONNECTION_ENCRYPTION_KEY=smoke-only \
  -e INITIAL_ADMIN_PASSWORD=smoke-only-password "$IMAGE" >/dev/null
wait_healthy
curl -fsS "http://$(docker port "$NAME" 8000 | head -n 1)/login/" | grep identifierInput >/dev/null
docker exec "$NAME" sh -c 'cat /proc/[0-9]*/status' | grep -c '^Name:.*gunicorn' >/dev/null
docker exec -u appuser "$NAME" python manage.py backup_db /app/data/copy.sqlite3
docker restart -t 40 "$NAME" >/dev/null
wait_healthy
docker exec -u appuser "$NAME" python manage.py shell -c "from db_statistics.models import DBUser; assert DBUser.objects.get().check_password('smoke-only-password')"
echo "Образ исправен"
