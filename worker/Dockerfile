FROM python:3.12-slim
WORKDIR /app

# bubblewrap runs each task command in its own namespaces (COMMAND_ISOLATION);
# prlimit (util-linux) applies the per-command resource limits.
RUN apt-get update \
    && apt-get install -y --no-install-recommends bubblewrap util-linux \
    && rm -rf /var/lib/apt/lists/*

# Task commands run as this unprivileged user, never as root.
RUN groupadd --system --gid 10001 scheduler \
    && useradd --system --uid 10001 --gid scheduler --no-create-home \
       --home-dir /tmp --shell /usr/sbin/nologin scheduler

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
USER scheduler:scheduler
CMD ["python", "main.py"]
