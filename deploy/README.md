# 서버 배포

EC2 한 대에 api(Java)와 같이 둔다. 파이프라인은 상시 켜 두지 않고, 호스트 cron이 필요할 때 컨테이너를 띄웠다가 내린다.

```
GitHub push → Actions(테스트 · 이미지 빌드) → GHCR → 서버 cron 이 매일 05:30 pull
서버 cron → docker compose run --rm pipeline collect (10분마다) / build (월 07시)
pipeline → /srv/nuti/data/csv/product_master_YYYYMMDD.csv → api 가 읽기 전용으로 읽음 (월 08시)
```

| 서버 경로 | 내용 |
| --- | --- |
| `/srv/nuti/pipeline/docker-compose.yml` | 이 폴더의 `docker-compose.yml` |
| `/srv/nuti/pipeline.env` | 인증키 (`pipeline.env.example` 참고, 레포에 올리지 않음) |
| `/srv/nuti/data/state.db` | 수집 상태 · 원본 · 분류표 · 묶음 |
| `/srv/nuti/data/csv/` | 만든 CSV — **api 가 `/data/csv` 로 읽기 전용으로 붙임** |
| `/srv/nuti/data/tables/brand/` | 데이터 팀 브랜드 조회표 (레포에 올리지 않음) |
| `/srv/nuti/logs/` | cron 로그 |

## 처음 한 번

### 1. 서버 시간대 · 스왑

```bash
sudo timedatectl set-timezone Asia/Seoul       # cron 시각을 한국 시간으로
sudo fallocate -l 2G /swapfile                 # 스왑 2GB 만들기 (build 가 메모리를 넘칠 때 받쳐 줌)
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab   # 재부팅해도 켜지게
free -m                                         # Swap 줄에 2047 정도가 보이면 됨
```

### 2. 폴더 · 설정 파일

```bash
sudo mkdir -p /srv/nuti/pipeline /srv/nuti/data/csv /srv/nuti/data/tables/brand /srv/nuti/logs
sudo chown -R $USER /srv/nuti                   # cron 을 돌릴 사용자에게
# 로컬에서 올리기 (로컬 PowerShell)
scp deploy/docker-compose.yml   <서버>:/srv/nuti/pipeline/docker-compose.yml
scp deploy/pipeline.env.example <서버>:/srv/nuti/pipeline.env
scp tables/brand/*              <서버>:/srv/nuti/data/tables/brand/
# 서버에서 키 채우기
nano /srv/nuti/pipeline.env
chmod 600 /srv/nuti/pipeline.env
```

### 3. 로컬에서 모은 state.db 옮기기 (처음 수집 사흘을 건너뜀)

로컬 수집을 멈춘 뒤(켜 둔 창에서 Ctrl+C) 로컬에서:

```powershell
python -c "import sqlite3; sqlite3.connect('data/state.db').execute('PRAGMA wal_checkpoint(TRUNCATE)')"   # 아직 파일에 안 쓴 내용을 state.db 로 합침
scp data/state.db <서버>:/srv/nuti/data/state.db
```

옮기지 않으면 서버가 처음부터 전부 받는다(사흘). 분류표(`seed categories`)도 state.db 안에 들어 있어서 다시 할 필요 없다.

### 4. 이미지 받기 · 확인

GHCR 이미지가 비공개면 먼저 로그인 (GitHub 토큰, 권한 `read:packages`):

```bash
echo <토큰> | docker login ghcr.io -u <GitHub 아이디> --password-stdin
docker compose -f /srv/nuti/pipeline/docker-compose.yml pull
docker compose -f /srv/nuti/pipeline/docker-compose.yml run --rm pipeline status   # API 별 회차 · build 가능 여부
```

### 5. cron 등록

```bash
crontab deploy/crontab      # 레포의 deploy/crontab 을 서버에 올려 두고 실행
crontab -l                   # 들어갔는지 확인
tail -f /srv/nuti/logs/collect.log   # 10분 안에 수집 로그가 찍히면 됨
```

### 6. api 쪽에 부탁할 것

api 컨테이너에 CSV 폴더를 **읽기 전용**으로 붙인다 (Java 기본 경로 `product-sync.inbox.dir=/data/csv`):

```yaml
    volumes:
      - /srv/nuti/data/csv:/data/csv:ro
```

## 평소에 쓰는 명령

```bash
C="docker compose -f /srv/nuti/pipeline/docker-compose.yml"
$C run --rm pipeline status                          # 수집 상황
$C run --rm pipeline build --dry-run                 # 시험 계산 (data/preview 에만 씀)
$C run --rm pipeline categorize export /data/review.csv   # 분류 검토 대기 목록 → /srv/nuti/data/review.csv
$C run --rm pipeline categorize import /data/review.csv   # 채운 파일 넣기
tail -n 50 /srv/nuti/logs/build.log                  # 지난 build 결과
```

## 바꾸고 싶을 때

| 바꿀 것 | 고칠 곳 |
| --- | --- |
| CSV 만드는 요일 · 시각 (Java 를 매일로 바꾸면) | `deploy/crontab` 의 build 줄 — 매일이면 `0,15,30,45 7 * * *` |
| 파이프라인 메모리 상한 | `deploy/docker-compose.yml` 의 `mem_limit` |
| CSV 보관 기간 | `deploy/crontab` 의 `-mtime +35` |