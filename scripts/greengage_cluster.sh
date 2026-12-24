#!/usr/bin/env bash
# Одноразовый кластер Greengage в Docker для интеграционных тестов.
#
#   scripts/greengage_cluster.sh up 6     # или 7: порт 127.0.0.1:15436 (15437)
#   scripts/greengage_cluster.sh down 6
#
# Пользователь gpadmin, база postgres, пароль — в PG_TEST_PASSWORD. Нужны Docker и около 5 ГБ на диске.
set -euo pipefail

action="${1:?up или down}"
version="${2:?6 или 7}"
case "$version" in
    6 | 7) ;;
    *) echo "Поддерживаются версии 6 и 7" >&2; exit 2 ;;
esac
name="db-stat-greengage$version"
port="${version}000"

if [ "$action" = "down" ]; then
    docker rm -f -v "$name"
    exit 0
fi

password="${PG_TEST_PASSWORD:?задайте PG_TEST_PASSWORD}"
docker run -d --name "$name" --hostname "$name" --shm-size 1g --sysctl "kernel.sem=500 1024000 200 4096" \
    -p "127.0.0.1:1543$version:$port" "ghcr.io/greengagedb/greengage/ggdb${version}_ubuntu:latest" \
    bash -c "ssh-keygen -A && mkdir -p /run/sshd && /usr/sbin/sshd && tail -f /dev/null"

docker exec -i "$name" bash -s <<'SETUP'
set -e
mkdir -p /usr/local/greengage-db-devel
tar xzf bin_gpdb/bin_gpdb.tar.gz -C /usr/local/greengage-db-devel
bash gpdb_src/concourse/scripts/setup_gpadmin_user.bash
chown -R gpadmin:gpadmin gpdb_src/gpAux/gpdemo
su - gpadmin -c "source /usr/local/greengage-db-devel/greengage_path.sh && cd $PWD/gpdb_src/gpAux/gpdemo && make cluster NUM_PRIMARY_MIRROR_PAIRS=3"
SETUP

# Пароль передаётся через stdin, чтобы не попасть в список процессов.
docker exec -i "$name" su - gpadmin -c "source /usr/local/greengage-db-devel/greengage_path.sh
psql -v ON_ERROR_STOP=1 -p $port -d postgres -qAt
echo 'host all all 0.0.0.0/0 md5' >> \"\$(psql -p $port -d postgres -qAtc 'show data_directory')/pg_hba.conf\"
psql -p $port -d postgres -qAtc 'select pg_reload_conf()'" <<< "ALTER ROLE gpadmin PASSWORD '${password//\'/\'\'}';"
echo "Greengage $version готов: 127.0.0.1:1543$version"
