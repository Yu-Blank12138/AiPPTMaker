#!/bin/sh
set -eu

# 项目账号只拥有业务数据库，管理账号保留在服务器上。
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_password PG_APP_PASSWORD
CREATE ROLE aippt LOGIN PASSWORD :'app_password';
ALTER DATABASE aippt OWNER TO aippt;
SQL
