#!/bin/sh
# Runs once, when the PostgreSQL volume is first initialised. Creates one database and one
# login role per service, so each service can reach only its own data.
set -eu

create() {
    role="$1"; password="$2"; database="$3"
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
        -v role="$role" -v password="$password" -v database="$database" <<'SQL'
CREATE ROLE :"role" LOGIN PASSWORD :'password';
CREATE DATABASE :"database" OWNER :"role";
REVOKE ALL ON DATABASE :"database" FROM PUBLIC;
SQL
}

create auth_svc "$AUTH_DB_PASSWORD" auth
create users_svc "$USERS_DB_PASSWORD" users
create webhooks_svc "$WEBHOOKS_DB_PASSWORD" webhooks
