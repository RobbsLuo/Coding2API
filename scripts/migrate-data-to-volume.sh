#!/usr/bin/env bash
# 把宿主 ./data（bind mount）里的运行数据迁进 Docker named volume。
#
# 为什么需要：SQLite 放在 bind mount 的宿主目录上时，容器经 colima 的 virtiofs
# 共享文件系统访问它，flock/POSIX 锁、mmap、fsync 语义跨 VM 边界不成立，WAL 会
# 被写坏（2026-12-01 实测反复 `database disk image is malformed`，主库头被清零）。
# 改用 named volume（VM 本地 ext4）后锁语义可靠。
#
# 用法：
#   docker compose down          # 先停掉写者
#   scripts/migrate-data-to-volume.sh
#   docker compose up -d
#
# 幂等：volume 里已有非空库时跳过覆盖（不会拿宿主旧数据盖掉 volume 新数据）。
set -euo pipefail

cd "$(dirname "$0")/.."

DATA_VOLUME="${DATA_VOLUME:-coding2api-data}"
SRC_DIR="${SRC_DIR:-./data}"
DB_NAME="coding2api.sqlite3"

echo "== 定位 compose 实际挂载的 volume 名"
# compose 会给卷加项目前缀（`<project>_coding2api-data`），脚本自己 `docker volume
# create coding2api-data` 建出来的裸名卷 compose 不认——会另建一个空卷，应用在新卷上
# 重建库、凭证全丢（2026-12-01 实测）。所以必须以 compose 的实际挂载为准，绝不自己
# create。要求先 `docker compose create`（或 up 过一次）让卷存在。
COMPOSE_VOLUME=$(docker compose ps --format json 2>/dev/null | python3 -c '
import json,sys
names=set()
for line in sys.stdin:
    line=line.strip()
    if not line: continue
    try: names.add(json.loads(line).get("Name",""))
    except Exception: pass
print(";".join(sorted(names)))
') || COMPOSE_VOLUME=""
if [ -z "$COMPOSE_VOLUME" ]; then
  echo "!! 取不到 compose 卷名。请先跑过一次 docker compose up -d（哪怕失败），"
  echo "   让 compose 建出 ${PROJECT:-coding2api}_coding2api-data 卷，再重跑本脚本。"
  exit 1
fi
DATA_VOLUME="$COMPOSE_VOLUME"
echo "== 目标 volume（compose 实际挂载）: $DATA_VOLUME"
docker volume inspect "$DATA_VOLUME" >/dev/null 2>&1 || {
  echo "!! volume $DATA_VOLUME 不存在，compose 还没建过它。先 docker compose up -d 一次。"
  exit 1
}

# 用一个临时挂载了 volume 的容器做搬运（宿主无需 docker cp 到卷的额外步骤）。
MIGRATOR="coding2api-data-migrator"
docker rm -f "$MIGRATOR" >/dev/null 2>&1 || true

echo "== 检查 volume 里是否已有数据"
EXISTING=$(docker run --rm -v "$DATA_VOLUME:/mnt" alpine \
  sh -c "[ -f /mnt/$DB_NAME ] && stat -c%s /mnt/$DB_NAME || echo 0")
if [ "${EXISTING:-0}" -gt 4096 ]; then
  echo "   volume 里已有 ${EXISTING} 字节的库，跳过覆盖。"
  echo "   若确认要覆盖，请先 docker volume rm $DATA_VOLUME 再重跑。"
  docker rm -f "$MIGRATOR" >/dev/null 2>&1 || true
  exit 0
fi

echo "== 把 $SRC_DIR 拷进 volume（含 WAL/SHM/备份/模型快照）"
# 必须 chown 成应用运行用户（容器内 uid 1001）：应用启动会收紧数据文件权限，
# 属主不是自己时 `secure_file` 直接抛 PrivateAccessError 拒启（2026-12-01 实测）。
docker run --name "$MIGRATOR" -v "$DATA_VOLUME:/mnt" -v "$(pwd)/$SRC_DIR:/src:ro" alpine \
  sh -c 'cp -a /src/. /mnt/ && rm -f /mnt/'"$DB_NAME"'-wal /mnt/'"$DB_NAME"'-shm && \
         chown -R 1001:1001 /mnt && chmod 600 /mnt/'"$DB_NAME"' && \
         echo "   拷贝完成（属主已设为 1001，WAL/SHM 已清）" && ls -la /mnt | head'

docker rm -f "$MIGRATOR" >/dev/null

echo "== 校验 volume 内主库完整性"
docker run --rm -v "$DATA_VOLUME:/mnt" alpine sh -c '
  if command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 /mnt/'"$DB_NAME"' "pragma integrity_check;"
  else
    echo "(alpine 无 sqlite3，跳过；容器启动后应用侧会校验)"
  fi'

echo "== 完成。现在可以 docker compose up -d 启动服务。"