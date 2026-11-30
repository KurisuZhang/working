#!/usr/bin/env python3
import os, re, sys

node_ip = sys.argv[1]
peer_ip = sys.argv[2]
is_bk = sys.argv[3] == "1"
pg_port = sys.argv[4]
remote_dir = sys.argv[5]
vip_ip = sys.argv[6] if len(sys.argv) > 6 else ""
lb_port = sys.argv[7] if len(sys.argv) > 7 else "8080"

# 0. Update .env PUBLIC_BASE_URL if Keepalived VIP is present
env_path = os.path.join(remote_dir, ".env")
if vip_ip and os.path.exists(env_path):
    orig_env = env_path + ".orig-pre-vip"
    env_txt = open(env_path, "r", encoding="utf-8").read()
    if not os.path.exists(orig_env):
        open(orig_env, "w", encoding="utf-8").write(env_txt)
        os.chmod(orig_env, 0o600)
    env_txt = re.sub(
        r"^PUBLIC_BASE_URL=http://[^:/\n]+(:[0-9]+)?",
        f"PUBLIC_BASE_URL=http://{vip_ip}:{lb_port}",
        env_txt,
        flags=re.M,
    )
    open(env_path, "w", encoding="utf-8").write(env_txt)
    os.chmod(env_path, 0o600)

# 1. Install patroni-redis-sync script + systemd unit
sync_sh = f"""#!/usr/bin/env bash
set -u
DIR="{remote_dir}"
PEER_IP="{peer_ip}"

while true; do
  RP=$(grep '^REDIS_PASSWORD=' "$DIR/.env" 2>/dev/null | cut -d= -f2-)
  if [ -n "$RP" ] && docker inspect -f '{{{{.State.Running}}}}' paragateway-redis 2>/dev/null | grep -q true; then
    code=$(curl -s -o /dev/null -w '%{{http_code}}' --max-time 2 http://127.0.0.1:8008/master 2>/dev/null || echo 000)
    info_out=$(docker exec paragateway-redis redis-cli -a "$RP" --no-auth-warning INFO replication 2>/dev/null | tr -d '\\r' || true)
    cur_role=$(printf '%s\\n' "$info_out" | awk -F: '/^role:/{{print $2}}')
    cur_master=$(printf '%s\\n' "$info_out" | awk -F: '/^master_host:/{{print $2}}')

    if [ "$code" = "200" ]; then
      if [ "$cur_role" != "master" ]; then
        logger -t patroni-redis-sync "Local Patroni is leader -> promoting Redis (REPLICAOF NO ONE)"
        docker exec paragateway-redis redis-cli -a "$RP" --no-auth-warning REPLICAOF NO ONE >/dev/null 2>&1 || true
      fi
    else
      if [ "$cur_role" != "slave" ] || [ "$cur_master" != "$PEER_IP" ]; then
        logger -t patroni-redis-sync "Local Patroni is not leader (http=$code) -> setting Redis REPLICAOF $PEER_IP 6379"
        docker exec paragateway-redis redis-cli -a "$RP" --no-auth-warning REPLICAOF "$PEER_IP" 6379 >/dev/null 2>&1 || true
      fi
    fi
  fi
  sleep 2
done
"""
sync_path = os.path.join(remote_dir, "conf/redis-ha-sync.sh")
open(sync_path, "w", encoding="utf-8").write(sync_sh)
os.chmod(sync_path, 0o755)

unit_content = f"""[Unit]
Description=Sync local Redis master/replica role with Patroni leader lock
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={sync_path}
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
"""
open("/etc/systemd/system/patroni-redis-sync.service", "w", encoding="utf-8").write(unit_content)

# 2. Update haproxy.cfg: /api/system-settings/branding probe + pg-primary(5433) + redis-primary(6380)
hp_path = os.path.join(remote_dir, "conf/haproxy/haproxy.cfg")
hp = open(hp_path, "r", encoding="utf-8").read()
hp = re.sub(r"\n*# ═══ pg-primary[\s\S]*$", "\n", hp)
hp = re.sub(r"\n*listen pg-primary[\s\S]*$", "\n", hp)
hp = re.sub(r"\n*# ═══ redis-primary[\s\S]*$", "\n", hp)
hp = re.sub(r"\n*listen redis-primary[\s\S]*$", "\n", hp)
hp = re.sub(r"option httpchk GET /[^\n]*", "option httpchk", hp)
hp = re.sub(
    r"http-check send meth GET uri /[^\s]* ver HTTP/1\.1 hdr Host localhost",
    "http-check send meth GET uri /api/system-settings/branding ver HTTP/1.1 hdr Host localhost",
    hp,
)
hp = re.sub(
    r"default-server inter 3s fall 3 rise 2 slowstart 30s",
    "default-server inter 2s fall 2 rise 2 slowstart 10s",
    hp,
)
inc = open("/tmp/haproxy-pg.inc", "r", encoding="utf-8").read()
open(hp_path, "w", encoding="utf-8").write(hp.rstrip() + "\n\n" + inc)
if os.path.exists("/tmp/haproxy-pg.inc"):
    os.remove("/tmp/haproxy-pg.inc")

# 3. Update docker-compose.yml
dc_path = os.path.join(remote_dir, "docker-compose.yml")
dc = open(dc_path, "r", encoding="utf-8").read()
redis_cmd = f'["redis-server","--appendonly","yes","--requirepass","${{REDIS_PASSWORD}}","--masterauth","${{REDIS_PASSWORD}}","--replica-read-only","yes","--replicaof","{peer_ip}","6379"]'
dc = re.sub(r'^(\s*command:\s*)\["redis-server".*\]\s*$', lambda m: m.group(1) + redis_cmd, dc, flags=re.M)
dc = re.sub(r"Host=[^;\s]+;Port=[0-9]+", f"Host={node_ip};Port={pg_port}", dc)
dc = re.sub(r"^(\s*PGHOST:\s*).*$", lambda m: m.group(1) + node_ip, dc, flags=re.M)
dc = re.sub(r"^(\s*PGPORT:\s*).*$", lambda m: m.group(1) + '"' + pg_port + '"', dc, flags=re.M)
redis_conn = f"{node_ip}:6380,password=${{REDIS_PASSWORD}},abortConnect=false,connectTimeout=1500,syncTimeout=1500"
dc = re.sub(r"^(\s*ConnectionStrings__Redis:\s*).*$", lambda m: m.group(1) + redis_conn, dc, flags=re.M)
dc = re.sub(
    r"(\r?\n\s+depends_on:\r?\n)\s+postgres:\r?\n\s+condition:\s*service_healthy\r?\n",
    lambda m: m.group(1),
    dc,
)

# If standby compose omitted haproxy service, inject it before networks:
if "\n  haproxy:\n" not in dc:
    hp_svc = f"""  haproxy:
    image: haproxy:3.2-alpine
    container_name: paragateway-haproxy
    restart: unless-stopped
    environment:
      REDIS_PASSWORD: ${{REDIS_PASSWORD}}
    logging: *default-logging
    ports:
      - "${{LB_BIND:-0.0.0.0}}:6380:6380"
      - "${{LB_BIND:-0.0.0.0}}:{pg_port}:{pg_port}"
      - "${{LB_BIND:-0.0.0.0}}:${{LB_PORT}}:8080"
      - "127.0.0.1:8404:8404"
    volumes:
      - ${{CONF_DIR}}/haproxy/haproxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro
    networks: [paragateway]

"""
    dc = dc.replace("\nnetworks:\n", "\n" + hp_svc + "networks:\n", 1)

lines = dc.splitlines(True)
has_env = False
in_hp = False
for ln in lines:
    if ln.startswith("  haproxy:"):
        in_hp = True
    elif in_hp and ln.startswith("  ") and not ln.startswith("    ") and ln.strip():
        in_hp = False
    if in_hp and ln.strip() == "environment:":
        has_env = True

out, in_hp, ins_env, ins_ports = [], False, False, False
has_6380, has_pg = (":6380:6380" in dc), (f":{pg_port}:{pg_port}" in dc)
for ln in lines:
    if ln.startswith("  haproxy:"):
        in_hp = True
    elif in_hp and ln.startswith("  ") and not ln.startswith("    ") and ln.strip():
        in_hp = False
    out.append(ln)
    if in_hp and not has_env and not ins_env and ln.strip().startswith("restart:"):
        out.append("    environment:\n      REDIS_PASSWORD: ${REDIS_PASSWORD}\n")
        ins_env = True
    if in_hp and not ins_ports and ln.strip() == "ports:":
        if not has_6380:
            out.append('      - "${LB_BIND:-0.0.0.0}:6380:6380"\n')
        if not has_pg:
            out.append(f'      - "${{LB_BIND:-0.0.0.0}}:{pg_port}:{pg_port}"\n')
        ins_ports = True
open(dc_path, "w", encoding="utf-8").write("".join(out))

# 4. Update Keepalived if installed
if os.path.exists("/etc/keepalived/keepalived.conf"):
    os.makedirs("/etc/keepalived/scripts", exist_ok=True)
    chk_path = "/etc/keepalived/scripts/check_web.sh"
    chk_sh = """#!/bin/bash
c1=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 0.5 --max-time 0.8 http://127.0.0.1:8080/api/system-settings/branding)
[ "$c1" = "200" ] || exit 1
c2=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 0.5 --max-time 0.8 http://127.0.0.1:8000/api/system-settings/branding)
[ "$c2" = "200" ] || exit 1
exit 0
"""
    open(chk_path, "w", encoding="utf-8").write(chk_sh)
    os.chmod(chk_path, 0o755)
    os.chown(chk_path, 0, 0)
    if is_bk:
        kp = open("/etc/keepalived/keepalived.conf", "r", encoding="utf-8").read()
        kp = re.sub(r"^(\s*priority\s+)70(\b.*)$", r"\g<1>90\2", kp, flags=re.M)
        open("/etc/keepalived/keepalived.conf", "w", encoding="utf-8").write(kp)
