# 파이프라인 이미지 — 서버에서는 호스트 cron 이 `docker compose run --rm pipeline <명령>` 으로 띄우고, 끝나면 내려간다.
# 상태(state.db) · CSV · 브랜드 조회표는 이미지에 넣지 않고 data 볼륨(/data)에 둔다.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Seoul

# 로그 시각을 한국 시간으로 찍기 위한 시간대 자료
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir .

ENV DATA_DIR=/data \
    BRAND_TABLES_DIR=/data/tables/brand

ENTRYPOINT ["pipeline"]
CMD ["status"]