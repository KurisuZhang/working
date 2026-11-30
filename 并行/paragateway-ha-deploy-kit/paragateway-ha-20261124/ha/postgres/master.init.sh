#!/bin/bash
# PostgreSQL 主库初始化：仅在该数据目录首次初始化时由官方镜像的 entrypoint 调用一次。
# 作用：创建复制专用账号。密码来自环境变量 REPLICATION_PASSWORD（由部署脚本随机生成，
# 两节点共用， Standby 用它连接主库做流复制）。
set -e

# 官方镜像此时以 postgres 用户运行本脚本，且已连到本地库
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
    DO \$\$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'replicator') THEN
            CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD '${REPLICATION_PASSWORD}';
        END IF;
    END
    \$\$;
EOSQL

echo "postgres master init: replication role ready"
