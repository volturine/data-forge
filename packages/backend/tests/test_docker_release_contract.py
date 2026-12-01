"""Contract tests for the Docker release topology and deployment standard."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / 'docker' / 'compose.yaml'
COMPOSE_E2E = ROOT / 'docker' / 'compose.e2e.yaml'
COMPOSE_DEV = ROOT / 'docker' / 'compose.dev.yaml'
PROD_ENV = ROOT / 'docker' / 'env' / 'prod.env'
DEV_ENV = ROOT / 'docker' / 'env' / 'dev.env'
DOCKERFILE = ROOT / 'docker' / 'Dockerfile'
JUSTFILE = ROOT / 'Justfile'
PUBLISH_WORKFLOW = ROOT / '.github' / 'workflows' / 'docker-publish.yml'
CI_WORKFLOW = ROOT / '.github' / 'workflows' / 'ci.yml'


def test_single_production_compose_has_no_build_directive() -> None:
    text = COMPOSE.read_text()
    assert 'build:' not in text
    for service in ('postgres', 'api', 'runtime', 'worker', 'scheduler'):
        assert f'{service}:' in text
    assert 'image: ${DF_API_IMAGE}' in text
    assert 'image: ${DF_SCHEDULER_IMAGE}' in text
    assert 'image: ${DF_RUNTIME_IMAGE}' in text
    assert 'image: ${DF_WORKER_IMAGE}' in text
    # Durable stores must come back after a daemon restart along with the app roles.
    for service, following in (('postgres', 'rustfs'), ('rustfs', 'api')):
        block = text.split(f'\n  {service}:\n', 1)[1].split(f'\n  {following}:\n', 1)[0]
        assert 'restart: unless-stopped' in block


def test_compose_wires_worker_data_plane_across_containers() -> None:
    text = COMPOSE.read_text()
    assert 'WORKER_DATA_PLANE_GRPC_TARGET: worker:50052' in text
    worker_service = text.split('\n  worker:\n', 1)[1].split('\n  scheduler:\n', 1)[0]
    assert 'WORKER_DATA_PLANE_GRPC_HOST: 0.0.0.0' in worker_service
    assert 'WORKER_DATA_PLANE_GRPC_PORT: "50052"' in worker_service


def test_e2e_api_keep_alive_outlasts_the_suite_budget() -> None:
    """Playwright reuses API sockets until the server closes them.

    Uvicorn's 5s idle close races that pool and the next POST reads ECONNRESET
    with no response. The e2e API must keep idle sockets for the whole suite.
    """
    env_text = (ROOT / 'docker' / 'env' / 'e2e.env').read_text()
    suite = re.search(r'^E2E_TIMEOUT_SECONDS=\$\{E2E_TIMEOUT_SECONDS:-(\d+)\}', env_text, re.MULTILINE)
    keep_alive = re.search(r'^UVICORN_TIMEOUT_KEEP_ALIVE=(\d+)\s*$', env_text, re.MULTILINE)
    assert suite is not None and keep_alive is not None
    assert int(keep_alive.group(1)) >= int(suite.group(1))
    api_service = COMPOSE_E2E.read_text().split('\n  api:\n', 1)[1].split('\n  runtime:\n', 1)[0]
    assert 'UVICORN_TIMEOUT_KEEP_ALIVE: ${UVICORN_TIMEOUT_KEEP_ALIVE}' in api_service
    assert 'OPENROUTER_API_KEY: ${E2E_OPENROUTER_API_KEY:-}' in api_service


def test_runtime_inherits_api_database_pool_settings_without_overrides() -> None:
    for compose in (COMPOSE, COMPOSE_E2E):
        text = compose.read_text()
        api_service = text.split('\n  api:\n', 1)[1].split('\n  runtime:\n', 1)[0]
        runtime_service = text.split('\n  runtime:\n', 1)[1].split('\n  worker:\n', 1)[0]

        assert 'environment: &api-env' in api_service
        assert 'DATABASE_POOL_SIZE:' in api_service
        assert 'DATABASE_MAX_OVERFLOW:' in api_service
        assert '<<: *api-env' in runtime_service
        assert 'DATABASE_POOL_SIZE:' not in runtime_service
        assert 'DATABASE_MAX_OVERFLOW:' not in runtime_service


def test_compose_services_define_relative_cpu_shares_without_changing_cpu_limits() -> None:
    expected = {
        'postgres': 2048,
        'api': 2048,
        'runtime': 2048,
        'worker': 2048,
        'scheduler': 1024,
        'rustfs': 512,
    }
    for compose in (COMPOSE, COMPOSE_E2E):
        text = compose.read_text()
        for service, shares in expected.items():
            service_match = re.search(rf'^  {re.escape(service)}:\n(.*?)(?=^  [\w-]+:\n|\Z)', text, re.MULTILINE | re.DOTALL)
            assert service_match is not None
            assert f'cpu_shares: {shares}' in service_match.group(1)

    prod_text = COMPOSE.read_text()
    assert 'cpus: ${DF_API_CPUS:-0}' in prod_text
    assert 'cpus: ${DF_RUNTIME_CPUS:-0}' in prod_text
    assert 'cpus: ${DF_WORKER_CPUS:-0}' in prod_text

    e2e_text = COMPOSE_E2E.read_text()
    fixture_match = re.search(r'^  openai-fixture:\n(.*?)(?=^  [\w-]+:\n|\Z)', e2e_text, re.MULTILINE | re.DOTALL)
    assert fixture_match is not None
    assert 'cpu_shares: 512' in fixture_match.group(1)

    dev_text = COMPOSE_DEV.read_text()
    frontend_match = re.search(r'^  frontend:\n(.*?)(?=^  [\w-]+:\n|\Z)', dev_text, re.MULTILINE | re.DOTALL)
    assert frontend_match is not None
    assert 'cpu_shares: 512' in frontend_match.group(1)


def test_prod_env_uses_published_images_and_placeholder_secrets() -> None:
    text = PROD_ENV.read_text()
    assert 'DF_API_IMAGE=ghcr.io/volturine/data-forge-api:' in text
    assert 'DF_SCHEDULER_IMAGE=ghcr.io/volturine/data-forge-scheduler:' in text
    assert 'DF_RUNTIME_IMAGE=ghcr.io/volturine/data-forge-runtime:' in text
    assert 'DF_WORKER_IMAGE=ghcr.io/volturine/data-forge-worker:' in text
    assert 'DF_COMPUTE_WORKER_IMAGE=ghcr.io/volturine/data-forge-compute-worker' in text
    assert 'replace-with-strong-password' in text
    assert 'replace-with-long-random-secret' in text
    assert 'replace-with-long-random-internal-runtime-token' in text


def test_prod_and_dev_stacks_do_not_collide() -> None:
    prod = PROD_ENV.read_text()
    dev = DEV_ENV.read_text()
    justfile = JUSTFILE.read_text()

    # Distinct compose project names.
    assert '-p dataforge-prod' in justfile
    assert '-p dataforge-dev' in justfile
    # The production project owns durable volumes; no recipe may delete them.
    assert not [line for line in justfile.splitlines() if '-p dataforge-prod' in line and 'down -v' in line]

    # Distinct per-stack engine networks driven by the env files.
    assert 'DF_COMPUTE_WORKER_DOCKER_NETWORK=dataforge-prod-compute-worker-runtime' in prod
    assert 'DF_COMPUTE_WORKER_DOCKER_NETWORK=dataforge-dev-compute-worker-runtime' in dev
    # And distinct from anything tests create (tests use ephemeral suffixes).
    assert 'dataforge-e2e' not in prod + dev

    # The production smoke stack must not bind the dev host port. It overrides
    # DF_API_PORT to a dedicated port instead of reusing the dev default 8000.
    assert 'DF_API_PORT="${DF_SMOKE_API_PORT:-8300}"' in justfile


def test_dockerfile_has_fixed_role_targets() -> None:
    text = DOCKERFILE.read_text()
    for target in ('AS api', 'AS scheduler', 'AS runtime', 'AS worker', 'AS compute-worker'):
        assert target in text
    assert 'HEALTHCHECK' in text
    assert 'org.opencontainers.image' in text


def test_dockerfile_runs_arch_independent_build_stages_on_buildplatform() -> None:
    """Protocol codegen and static frontend bundling must not run under QEMU."""
    text = DOCKERFILE.read_text()
    assert 'FROM --platform=$BUILDPLATFORM oven/bun:${BUN_VERSION} AS bun-runtime' in text
    assert 'FROM --platform=$BUILDPLATFORM ghcr.io/astral-sh/uv:${UV_VERSION} AS build-uv-runtime' in text
    assert 'FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv-runtime' in text
    assert 'FROM --platform=$BUILDPLATFORM python:${PYTHON_VERSION}-slim-trixie AS protocol-builder' in text
    assert 'FROM --platform=$BUILDPLATFORM node:26-slim AS frontend-builder' in text
    # Target-arch Python builders must keep using the target-platform uv binary.
    python_builder = text.split('AS python-builder\n', maxsplit=1)[1].split('\nFROM ', maxsplit=1)[0]
    assert 'COPY --from=uv-runtime /uv /usr/local/bin/uv' in python_builder


def test_image_publish_jobs_set_explicit_timeouts() -> None:
    ci_text = CI_WORKFLOW.read_text()
    ci_publish_job = ci_text.split('  publish-images:\n', maxsplit=1)[1].split('\n  publish-pr-images:', maxsplit=1)[0]
    ci_pr_job = ci_text.split('  publish-pr-images:\n', maxsplit=1)[1]
    for job in (ci_publish_job, ci_pr_job):
        assert 'timeout-minutes:' in job

    publish_text = PUBLISH_WORKFLOW.read_text()
    dev_job = publish_text.split('  dev:\n', maxsplit=1)[1].split('\n  publish:\n', maxsplit=1)[0]
    release_publish_job = publish_text.split('  publish:\n', maxsplit=1)[1].split('\n  release:\n', maxsplit=1)[0]
    for job in (dev_job, release_publish_job):
        assert 'timeout-minutes:' in job


def test_just_docker_prod_overrides_only_image_tags() -> None:
    text = JUSTFILE.read_text()
    assert 'docker-prod:' in text
    assert 'docker/compose.yaml' in text
    assert 'docker/env/prod.env' in text
    assert 'DF_API_IMAGE=' in text
    assert 'DF_SCHEDULER_IMAGE=' in text
    assert 'DF_RUNTIME_IMAGE=' in text
    assert 'DF_WORKER_IMAGE=' in text
    assert 'DF_COMPUTE_WORKER_IMAGE=' in text
    assert 'data-forge-api:' in text
    assert 'data-forge-scheduler:' in text
    assert 'data-forge-runtime:' in text
    assert 'data-forge-worker:' in text
    assert 'data-forge-compute-worker:' in text


def test_publish_workflow_is_multi_arch_and_tag_triggered() -> None:
    text = PUBLISH_WORKFLOW.read_text()
    assert '"v*"' in text or "'v*'" in text
    assert 'linux/amd64,linux/arm64' in text
    assert 'data-forge-api' in text
    assert 'data-forge-scheduler' in text
    assert 'data-forge-runtime' in text
    assert 'data-forge-compute-worker' in text
    assert 'ghcr.io' in text


def test_publish_workflow_publishes_dev_channel_images() -> None:
    """PRs and master feed the dev channel used by PR-preview deployments."""
    text = PUBLISH_WORKFLOW.read_text()
    assert 'pull_request' in text
    assert 'dev-pr-' in text
    assert 'dev-master' in text
    # Dev and preview tags must select native images on Apple Silicon too.
    dev_job = text.split('  dev:\n', maxsplit=1)[1].split('\n  publish:\n', maxsplit=1)[0]
    assert 'platforms: linux/amd64,linux/arm64' in dev_job
    assert 'docker/setup-qemu-action@v4' in dev_job
    assert "push: ${{ github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository }}" in dev_job

    ci_text = CI_WORKFLOW.read_text()
    ci_publish_job = ci_text.split('  publish-images:\n', maxsplit=1)[1].split('\n  publish-pr-images:', maxsplit=1)[0]
    ci_pr_job = ci_text.split('  publish-pr-images:\n', maxsplit=1)[1]
    for ci_job in (ci_publish_job, ci_pr_job):
        assert 'platforms: linux/amd64,linux/arm64' in ci_job
        assert 'docker/setup-qemu-action@v4' in ci_job
