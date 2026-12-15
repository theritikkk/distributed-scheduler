import pytest

from config import ConfigError, load_config


def _dev_env(**overrides: str) -> dict[str, str]:
    env = {
        "APP_ENV": "development",
        "WORKER_ID": "worker-test",
        "DATABASE_URL": "postgresql://scheduler:scheduler_secret@localhost:5432/scheduler",
        "RABBITMQ_URL": "amqp://scheduler:scheduler_secret@localhost:5672",
    }
    env.update(overrides)
    return env


def test_loads_development_defaults() -> None:
    config = load_config(_dev_env(METRICS_PORT="9101"))

    assert config.worker_id == "worker-test"
    assert config.metrics_port == 9101
    assert config.task_max_retries == 3
    assert config.retry_jitter_mode == "full"
    assert config.command_timeout_sec == 300
    assert config.max_output_bytes == 1_048_576
    assert config.worker_concurrency == 1
    assert config.execution_lease_sec == 60
    assert config.lease_heartbeat_sec == 20
    assert config.outbox_enabled is True
    assert config.rabbitmq_queue_type == "classic"


def test_uses_development_defaults_with_a_warning() -> None:
    with pytest.warns(UserWarning):
        config = load_config({"APP_ENV": "development"})

    assert config.worker_id == "worker-1"
    assert config.database_url.startswith("postgresql://")


def test_requires_urls_in_production() -> None:
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        load_config({"APP_ENV": "production"})


def test_requires_explicit_worker_id_in_production() -> None:
    with pytest.raises(ConfigError, match="WORKER_ID is required"):
        load_config(
            {
                "APP_ENV": "production",
                "DATABASE_URL": "postgresql://scheduler:secret@db:5432/scheduler",
                "RABBITMQ_URL": "amqp://scheduler:secret@rabbitmq:5672",
            }
        )


def test_accepts_valid_production_configuration() -> None:
    config = load_config(
        {
            "APP_ENV": "production",
            "WORKER_ID": "worker-1",
            "DATABASE_URL": "postgresql://scheduler:secret@db:5432/scheduler",
            "RABBITMQ_URL": "amqp://scheduler:secret@rabbitmq:5672",
        }
    )

    assert config.is_production is True
    assert config.worker_id == "worker-1"


def test_rejects_invalid_worker_values() -> None:
    with pytest.raises(ConfigError, match="integer"):
        load_config(_dev_env(WORKER_CONCURRENCY="many"))

    with pytest.raises(ConfigError, match="between"):
        load_config(_dev_env(WORKER_CONCURRENCY="0"))

    with pytest.raises(ConfigError, match="between"):
        load_config(_dev_env(WORKER_CONCURRENCY="9"))

    with pytest.raises(ConfigError, match="between"):
        load_config(_dev_env(MAX_OUTPUT_BYTES="10"))

    with pytest.raises(ConfigError, match="at most 128"):
        load_config(_dev_env(WORKER_ID="x" * 129))

    with pytest.raises(ConfigError, match="RETRY_JITTER_MODE"):
        load_config(_dev_env(RETRY_JITTER_MODE="sometimes"))


def test_rejects_heartbeat_not_shorter_than_lease() -> None:
    with pytest.raises(ConfigError, match="LEASE_HEARTBEAT_SEC"):
        load_config(
            _dev_env(
                EXECUTION_LEASE_SEC="10",
                LEASE_HEARTBEAT_SEC="10",
            )
        )


def test_disables_worker_outbox_for_direct_confirms_rollback() -> None:
    config = load_config(_dev_env(OUTBOX_ENABLED="false"))

    assert config.outbox_enabled is False


def test_rejects_invalid_outbox_boolean() -> None:
    with pytest.raises(ConfigError, match="true or false"):
        load_config(_dev_env(OUTBOX_ENABLED="sometimes"))


def test_quorum_mode_requires_outbox() -> None:
    config = load_config(_dev_env(RABBITMQ_QUEUE_TYPE="quorum"))
    assert config.rabbitmq_queue_type == "quorum"

    with pytest.raises(ConfigError, match="OUTBOX_ENABLED"):
        load_config(
            _dev_env(
                RABBITMQ_QUEUE_TYPE="quorum",
                OUTBOX_ENABLED="false",
            )
        )


def test_parses_command_allowlist() -> None:
    config = load_config(_dev_env(COMMAND_ALLOWLIST=" echo, /usr/bin/printf ,echo,, "))

    assert config.command_allowlist == ("echo", "/usr/bin/printf")
    assert load_config(_dev_env()).command_allowlist == ()


def test_rejects_allowlist_entries_with_whitespace() -> None:
    with pytest.raises(ConfigError, match="COMMAND_ALLOWLIST"):
        load_config(_dev_env(COMMAND_ALLOWLIST="echo,bad entry"))


def test_command_sandbox_defaults() -> None:
    config = load_config(_dev_env(COMMAND_TIMEOUT_SEC="120"))

    assert config.command_env_passthrough == ()
    assert config.command_cpu_sec == 120
    assert config.command_memory_mb == 0
    assert config.command_max_processes == 0
    assert config.command_max_file_mb == 64
    assert config.http_tasks_enabled is False
    assert config.http_allowed_hosts == ()
    assert config.http_allow_private is False


def test_parses_command_sandbox_settings() -> None:
    config = load_config(
        _dev_env(
            COMMAND_ENV_PASSTHROUGH="TEAM_TOKEN, HTTPS_PROXY",
            COMMAND_CPU_SEC="0",
            COMMAND_MEMORY_MB="512",
            COMMAND_MAX_PROCESSES="64",
            COMMAND_MAX_FILE_MB="0",
        )
    )

    assert config.command_env_passthrough == ("TEAM_TOKEN", "HTTPS_PROXY")
    assert config.command_cpu_sec == 0
    assert config.command_memory_mb == 512
    assert config.command_max_processes == 64
    assert config.command_max_file_mb == 0


@pytest.mark.parametrize("value", ["PATH", "SCHEDULER_EXECUTION_ID", "not-valid"])
def test_rejects_invalid_or_reserved_passthrough(value: str) -> None:
    with pytest.raises(ConfigError, match="COMMAND_ENV_PASSTHROUGH"):
        load_config(_dev_env(COMMAND_ENV_PASSTHROUGH=value))


def test_parses_http_task_settings() -> None:
    config = load_config(
        _dev_env(
            HTTP_TASKS_ENABLED="true",
            HTTP_TASK_ALLOWED_HOSTS="API.example.com, *.hooks.example.com",
            HTTP_TASK_ALLOW_PRIVATE="true",
            HTTP_TASK_SIGNING_SECRET="s" * 32,
        )
    )

    assert config.http_tasks_enabled is True
    assert config.http_allowed_hosts == ("api.example.com", "*.hooks.example.com")
    assert config.http_allow_private is True
    assert config.http_signing_secret == "s" * 32
    assert "s" * 32 not in repr(config)


@pytest.mark.parametrize("value", ["https://x.com", "a b", "x.*.com", "user@x.com"])
def test_rejects_invalid_allowed_hosts(value: str) -> None:
    with pytest.raises(ConfigError, match="HTTP_TASK_ALLOWED_HOSTS"):
        load_config(_dev_env(HTTP_TASK_ALLOWED_HOSTS=value))


def test_production_http_tasks_need_a_signing_secret() -> None:
    env = _dev_env(APP_ENV="production", HTTP_TASKS_ENABLED="true")
    with pytest.raises(ConfigError, match="HTTP_TASK_SIGNING_SECRET"):
        load_config(env)
    with pytest.raises(ConfigError, match="placeholder"):
        load_config(
            {**env, "HTTP_TASK_SIGNING_SECRET": "your_long_random_signing_secret_min_32_chars"}
        )
    config = load_config({**env, "HTTP_TASK_SIGNING_SECRET": "k" * 32})
    assert config.http_tasks_enabled is True


def test_command_isolation_settings() -> None:
    config = load_config(_dev_env())
    assert (config.command_isolation, config.command_network) == ("auto", "none")
    config = load_config(_dev_env(COMMAND_ISOLATION="Namespaces", COMMAND_NETWORK="host"))
    assert (config.command_isolation, config.command_network) == ("namespaces", "host")


@pytest.mark.parametrize("key, value", [("COMMAND_ISOLATION", "docker"), ("COMMAND_NETWORK", "bridge")])
def test_rejects_unknown_isolation_settings(key: str, value: str) -> None:
    with pytest.raises(ConfigError, match=key):
        load_config(_dev_env(**{key: value}))
