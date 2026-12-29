#!/usr/bin/env bash
# DB와 업로드 문서의 벡터를 backups/에 저장하고 14일이 지난 백업을 지운다.
#
#   ./deploy/backup.sh
#
# 매일 새벽 4시에 실행하려면 crontab -e에 추가한다 (서버 시간은 UTC라 19시).
#   0 19 * * * $HOME/learnsphere-api/deploy/backup.sh >> $HOME/learnsphere-backup.log 2>&1
#
# React 문서 벡터는 저장하지 않는다. 바뀌지 않으며, 옮길 때 쓴 스냅샷으로 되돌릴 수 있다.
set -euo pipefail
umask 077  # 사용자 이메일과 대화가 들어 있으므로 본인만 읽게 한다

cd "$(dirname "$0")/.."
mkdir -p backups
stamp=$(date +%Y%m%d-%H%M%S)
trap 'rm -f backups/*.part' EXIT

# 도중에 실패한 파일이 정상 백업처럼 남지 않도록 다 받은 뒤 이름을 바꾼다.
docker compose -f docker-compose.prod.yml exec -T db \
  sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > backups/db.part
mv backups/db.part "backups/db-$stamp.dump"
echo "저장: backups/db-$stamp.dump"

# 업로드 문서는 원본을 보관하지 않아 벡터를 잃으면 다시 올려야 한다. 올린 적이 없으면 건너뛴다.
qdrant=$(docker compose -f docker-compose.prod.yml port qdrant 6333)
documents="http://$qdrant/collections/uploaded-docs-kure-v3"
if curl -fsS "$documents" > /dev/null 2>&1; then
  name=$(curl -fsS -X POST "$documents/snapshots" | sed -E 's/.*"name":"([^"]+)".*/\1/')
  curl -fsS -o backups/documents.part "$documents/snapshots/$name"
  curl -fsS -X DELETE "$documents/snapshots/$name" > /dev/null
  mv backups/documents.part "backups/documents-$stamp.snapshot"
  echo "저장: backups/documents-$stamp.snapshot"
fi

find backups -type f \( -name 'db-*.dump' -o -name 'documents-*.snapshot' \) -mtime +14 -delete
