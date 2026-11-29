#!/bin/bash
# Starts (or stops) the local PostgreSQL 16, MariaDB 10.11 and Oracle MySQL 8.0 test servers used by the integration tests.
# Usage: scripts/dbservers.sh start|stop|env
set -u
case "${1:-start}" in
start)
  mkdir -p /tmp/pgs && chown postgres /tmp/pgs
  pgrep -f "postgres -D /tmp/pgdata" >/dev/null || rm -f /tmp/pgdata/postmaster.pid
  pgrep -f "postgres -D /tmp/pgdata" >/dev/null || su postgres -s /bin/bash -c "/usr/lib/postgresql/16/bin/pg_ctl -D /tmp/pgdata -o '-p 55432 -k /tmp/pgs -c listen_addresses=127.0.0.1' -l /tmp/pg.log start" >/dev/null
  pgrep -x mariadbd >/dev/null || (mariadbd --user=mysql --port=53306 --bind-address=127.0.0.1 --socket=/tmp/maria.sock --datadir=/var/lib/mysql >/tmp/maria.log 2>&1 &)
  if ! pgrep -f "/opt/mysql8/root/usr/sbin/mysqld" >/dev/null; then
    mkdir -p /opt/mysql8/run && chown mysql /opt/mysql8/run /opt/mysql8/log
    (export LD_LIBRARY_PATH=/opt/mysql8/root/usr/lib/x86_64-linux-gnu; nohup setsid /opt/mysql8/root/usr/sbin/mysqld --no-defaults --user=mysql \
      --datadir=/opt/mysql8/data --basedir=/opt/mysql8/root/usr --lc-messages-dir=/opt/mysql8/root/usr/share/mysql --port=33306 \
      --bind-address=127.0.0.1 --socket=/opt/mysql8/run/mysqld.sock --mysqlx=OFF --secure-file-priv=NULL --log-error=/opt/mysql8/log/mysqld.err >/dev/null 2>&1 &)
  fi
  for i in $(seq 1 40); do
    python3 -c "import socket; [socket.create_connection(('127.0.0.1', p), 1) for p in (55432, 53306, 33306)]" 2>/dev/null && break
    sleep 1
  done
  ;;
stop)
  su postgres -s /bin/bash -c "/usr/lib/postgresql/16/bin/pg_ctl -D /tmp/pgdata stop -m fast" >/dev/null 2>&1
  pkill -x mariadbd; pkill -f /opt/mysql8/root/usr/sbin/mysqld
  ;;
env)
  echo "export DATAPILOT_TEST_PG=127.0.0.1:55432:dp_test:dp:dp_pass DATAPILOT_TEST_MYSQL=127.0.0.1:53306:dp_test:dp:dp_pass DATAPILOT_TEST_MYSQL8=127.0.0.1:33306:dp_test:dp:dp_pass"
  ;;
esac
