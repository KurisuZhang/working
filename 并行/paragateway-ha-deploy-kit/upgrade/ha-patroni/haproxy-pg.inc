# ═══ pg-primary（由 paragateway-ha-upgrade 追加）═══
# 经 Patroni REST(8008) 健康检查，只把流量发给 leader：
#   leader 上 GET /master → 200；replica 上 → 503。
listen pg-primary
    bind 0.0.0.0:__PG_FRONT_PORT__
    mode tcp
    option tcplog
    option httpchk GET /master
    http-check expect status 200
    default-server inter 2s fall 3 rise 2
    server node1 __NODE1_IP__:5432 check port 8008
    server node2 __NODE2_IP__:5432 check port 8008

# ═══ redis-primary（自动路由到当前 role:master 的 Redis）═══
listen redis-primary
    bind 0.0.0.0:6380
    mode tcp
    option tcplog
    option tcp-check
    tcp-check connect
    tcp-check send "AUTH ${REDIS_PASSWORD}\r\n"
    tcp-check expect string +OK
    tcp-check send "INFO replication\r\n"
    tcp-check expect string role:master
    tcp-check send "QUIT\r\n"
    tcp-check expect string +OK
    default-server inter 2s fall 2 rise 2
    server node1 __NODE1_IP__:6379 check
    server node2 __NODE2_IP__:6379 check
