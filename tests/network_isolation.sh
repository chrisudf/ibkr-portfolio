#!/usr/bin/env bash
# 用真实的 deploy/docker-compose.yml 起网络，检查谁能连到面板。
# 镜像换成 busybox 替身：这里只测网络，不测程序。需要 docker，CI 里跑。
set -euo pipefail
cd "$(dirname "$0")/.."
TMP="$(mktemp -d)"
export COMPOSE_PROJECT_NAME=isolation-test
cat > "$TMP/stub.yml" <<'Y'
services:
  app:
    build: !reset null
    image: busybox:1.36
    env_file: !reset []
    volumes: !reset []
    command: sh -c "mkdir -p /w && echo panel > /w/index.html && exec httpd -f -p 8000 -h /w"
  caddy:
    image: busybox:1.36
    ports: !reset []
    volumes: !reset []
    command: sleep 300
  public-site:            # 替别的项目挂在 web 上的公开网站
    image: busybox:1.36
    networks: [web]
    command: sh -c "mkdir -p /w && echo site > /w/index.html && exec httpd -f -p 8000 -h /w"
Y
dc() { docker compose -f deploy/docker-compose.yml -f "$TMP/stub.yml" "$@"; }
trap 'dc down -v --timeout 1 >/dev/null 2>&1 || true; rm -rf "$TMP"' EXIT
dc up -d --quiet-pull
get() { dc exec -T "$1" wget -q -T 3 -O - "http://$2:8000/" 2>/dev/null; }

for _ in $(seq 20); do
  if get caddy app && get caddy public-site; then ready=1; break; fi
  sleep 0.5
done
[ "${ready:-}" = 1 ] || { echo "FAIL: Caddy 连不到面板或公开网站"; exit 1; }

# 按名字和按 IP 都不许通
ip="$(docker inspect "$(dc ps -q app)" --format '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}')"
[ -n "${ip// /}" ] || { echo "FAIL: 取不到 app 的 IP"; exit 1; }
# 先证明 public-site 自己发得出请求，否则下面的"连不到"可能只是命令没跑起来
get public-site public-site || { echo "FAIL: public-site 发不出请求，检查无效"; exit 1; }
for target in app $ip; do
  if get public-site "$target"; then echo "FAIL: 公开网站能直接访问面板（$target）"; exit 1; fi
done
echo "ok: Caddy 能连面板，公开网站连不到（app $ip）"
