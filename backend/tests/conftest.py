"""Shared pytest fixtures for backend tests."""

import pytest


@pytest.fixture(autouse=True)
def _hermetic_reranker_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite hermetic w.r.t. the developer's .env.

    main.py runs ``load_dotenv()`` at import, so a real ``.env`` with
    ``GAR_RERANKER=embedding`` + a Voyage key would leak into the test process
    and make the default reranker hit the live embeddings API. Clear those vars
    for every test so the default is dependency-free BM25; tests that exercise
    embedding set the vars themselves. The GAR_MODEL_* / GAR_THOROUGH vars are
    cleared so the per-phase model policy resolves to its defaults under test.
    """
    for var in (
        "GAR_RERANKER",
        "GAR_EMBED_API_KEY",
        "VOYAGE_API_KEY",
        "GAR_EMBED_URL",
        "GAR_EMBED_MODEL",
        "GAR_DIRECTIONS_K",
        "GAR_DIRECTIONS_POOL",
        "GAR_MODEL_DERIVE",
        "GAR_MODEL_SEARCH",
        "GAR_MODEL_COMPOSE",
        "GAR_THOROUGH",
        "GAR_RUNS_TABLE",
        "GAR_STATE_BUCKET",
        "GAR_AUDIT_LOG_PATH",
        "GAR_AUDIT_BUCKET",
        "GAR_ANTHROPIC_SECRET_ARN",
        "GAR_EMBED_SECRET_ARN",
        "AWS_LAMBDA_FUNCTION_NAME",
        "GAR_LLM_PROVIDER",
        "GAR_COGNITO_ISSUER",
        "GAR_COGNITO_CLIENT_IDS",
        "GAR_COGNITO_SCOPE",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _hermetic_aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite off the developer's real AWS credentials.

    Building a boto3 client resolves credentials, so the ambient profile would
    leak in: an ``aws login`` profile fails outright without ``botocore[crt]``,
    and a working one would let an unmocked call reach the real account.
    """
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
