FROM python:3.12-slim

RUN pip install --no-cache-dir uv

WORKDIR /app

# Copy dependency manifests first for better layer caching.
COPY pyproject.toml uv.lock ./
# --frozen: fail the build rather than silently re-resolve if uv.lock is
# out of date — a production image should never pull dependency versions
# that nobody reviewed.
RUN uv sync --frozen --no-install-project

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./

RUN uv sync --frozen

ENV UV_PROJECT_ENVIRONMENT=/app/.venv
# 不写 .pyc 到 /app/app——那个目录在开发环境是宿主机 bind mount 进来的
# (docker-compose.yml),容器里的非 root 用户对宿主机文件的写权限不可控,
# 写缓存失败与其调试权限问题,不如干脆不写。
ENV PYTHONDONTWRITEBYTECODE=1

# 三个服务(backend/worker/migrate)共用这一个镜像,默认却是 root——容器
# 逃逸的后果从"拿到容器内权限"变成"拿到宿主机 root",这个差距值得为一个
# `useradd` 花几行。UID/GID 用 1000 是最常见的宿主机首个非特权用户号,
# 不是必须对齐,只是权限日志读起来更顺眼。
RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin app \
    && chown -R app:app /app
USER app

EXPOSE 8000

# python -c instead of curl/wget: keeps the image slim (no extra apt package)
# and exercises the same /health endpoint the frontend's status card polls.
HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=2)" || exit 1

CMD ["uv", "run", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
