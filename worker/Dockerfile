FROM python:3.12-slim
WORKDIR /app

# Task commands run as this unprivileged user, never as root.
RUN groupadd --system --gid 10001 scheduler \
    && useradd --system --uid 10001 --gid scheduler --no-create-home \
       --home-dir /tmp --shell /usr/sbin/nologin scheduler

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
USER scheduler:scheduler
CMD ["python", "main.py"]
