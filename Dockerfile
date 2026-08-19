# syntax=docker/dockerfile:1

# ============ 阶段 1：构建环境（编译依赖，构建完即丢弃）============
FROM python:3.12-slim AS builder

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# 若依赖需要编译（部分 wheels 缺失时的兜底），需要 gcc + python3-dev。
# 这些工具只存在于 builder 阶段，不会进入最终镜像。
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential python3-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /build
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# ============ 阶段 2：运行环境（精简）============
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    TZ=Asia/Shanghai

# 该工具需要对挂载的 NAS 共享目录做读写（移动/重命名文件）。
# 默认以 root 运行，避免挂载目录的 uid/gid 权限问题导致写入失败。
# 若你的共享目录限定了特定 uid/gid，可在 docker-compose 用 `user: "1000:1000"` 覆盖，
# 并确保该用户对挂载目录有读写权限。
USER root

# 安装 ffmpeg：提供 ffprobe，使所有视频格式（avi/mkv/webm/wmv/mov/mp4/…）都能读取录制时间。
# 读不到录制时间时程序自动回退到文件修改时间，不影响重命名。
# 安装 tzdata：让 TZ=Asia/Shanghai 真正生效（否则 python:3.12-slim 缺时区数据，本地时间回退 UTC）。
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY . .

# 常驻运行：内部按 SCAN_INTERVAL_HOURS 定时扫描，启动即执行一次
ENTRYPOINT ["python", "/app/main.py"]
