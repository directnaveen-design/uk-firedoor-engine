import asyncio

import pytest

import main
from app.security.pii_scrubber import scrub, scrub_text, before_send, before_breadcrumb
from app.ops.telegram_bot import valid_webhook_secret, owner_chat_allowed, rate_limit_allowed, writes_enabled
from app.ops.ai_advisor import build_advisor_context, deterministic_answer


def test_recursive_pii_scrubber_redacts_uk_pii_and_secrets():
    raw = {
        "message": "jane@example.co.uk SW1A 1AA +44 7700 900123 07123 456789",
        "nested": [
            "https://storage.example.test/file?token=secret-value&sig=private",
            "sb_secret_abcdefghijklmnop nvapi-abcdefghijklmnop AIza12345678901234567890 sk-abcdefghijklmnop",
            "Bearer abcdefghijklmnop eyJabcdefgh.eyJabcdefgh.signature bot123456:ABC_def-123",
        ],
    }
    safe = scrub(raw)
    rendered = repr(safe)
    for value in ("jane@example.co.uk", "SW1A 1AA", "+44 7700 900123", "07123 456789",
                  "secret-value", "private", "sb_secret_", "nvapi-abcdefghijklmnop", "AIza123", "sk-abcdefghijklmnop",
                  "abcdefghijklmnop", "eyJabcdefgh", "bot123456:"):
        assert value not in rendered
    assert "[REDACTED_EMAIL]" in rendered
    assert "[REDACTED_POSTCODE]" in rendered
    assert "[REDACTED_PHONE]" in rendered
    assert "[REDACTED_QUERY]" in rendered
    assert "[REDACTED_SECRET]" in rendered


def test_sentry_callbacks_scrub_recursively_and_fail_closed():
    event = {"message": "Contact a@example.com at SW1A 1AA",
             "extra": {"url": "https://example.test/?key=secret"}}
    safe = before_send(event, {})
    assert "a@example.com" not in repr(safe)
    assert "SW1A 1AA" not in repr(safe)
    assert "secret" not in repr(safe)
    assert before_breadcrumb({"message": "a@example.com"}, {}) is None


def test_deepseek_startup_fail_fast_and_runtime_call_hard_disabled(monkeypatch):
    monkeypatch.setattr(main, "DEEPSEEK_ENABLED", True)
    with pytest.raises(RuntimeError, match="DEEPSEEK_ENABLED must be false in production"):
        main.validate_runtime_config()
    monkeypatch.setattr(main, "DEEPSEEK_ENABLED", False)
    monkeypatch.setattr(main, "DEEPSEEK_API_KEYS", ["should-never-load"])
    assert main._deepseek_is_allowed(None) is False
    with pytest.raises(RuntimeError, match="DeepSeek is disabled"):
        asyncio.run(main.call_deepseek_json(object(), "sanitised text"))


def test_telegram_auth_allowlist_rate_limit_and_write_lock(monkeypatch):
    assert valid_webhook_secret("s" * 40, "s" * 40)
    assert not valid_webhook_secret("wrong", "s" * 40)
    assert owner_chat_allowed("12345", "12345")
    assert not owner_chat_allowed("99999", "12345")
    assert rate_limit_allowed("test-chat", limit=2, now=100.0)
    assert rate_limit_allowed("test-chat", limit=2, now=101.0)
    assert not rate_limit_allowed("test-chat", limit=2, now=102.0)
    monkeypatch.setenv("TELEGRAM_WRITE_ACTIONS_ENABLED", "false")
    assert writes_enabled() is False
    monkeypatch.setenv("TELEGRAM_WRITE_ACTIONS_ENABLED", "true")
    assert writes_enabled() is True


def test_ai_advisor_reports_missing_metrics_instead_of_guessing():
    context = build_advisor_context({"active_jobs": 4})
    assert context["active_jobs"] == 4
    assert context["credit_drift_count"] == "UNAVAILABLE"
    answer = deterministic_answer("What is the current drift?", {"active_jobs": 4})
    assert "active_jobs: 4" in answer
    assert "credit_drift_count" in answer
    assert "UNAVAILABLE" not in answer

@pytest.mark.parametrize("model", ["openrouter/free", "openrouter/auto", "deepseek/deepseek-chat"])
def test_openrouter_ops_cannot_bypass_deepseek_provider_lock(monkeypatch, model):
    monkeypatch.setattr(main, "OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(main, "OPENROUTER_OPS_MODEL", model)
    with pytest.raises(RuntimeError, match="not provider-pinned"):
        asyncio.run(main._ops_openrouter_triage(object(), "redacted operations summary"))


def test_real_sentry_init_is_compatible_with_pinned_sdk_and_privacy():
    import sentry_sdk
    from sentry_sdk.consts import DEFAULT_OPTIONS
    from sentry_sdk.transport import Transport

    class NoopTransport(Transport):
        def capture_envelope(self, envelope):
            return None

    # The pinned SDK 3.0.2 option registry is the compatibility contract.
    assert "send_default_pii" not in DEFAULT_OPTIONS
    assert "server_name" in DEFAULT_OPTIONS
    assert "data_collection" in DEFAULT_OPTIONS
    assert "before_send" in DEFAULT_OPTIONS
    assert "before_breadcrumb" in DEFAULT_OPTIONS

    # SDK 3.0.2 init() returns None; inspect the real initialized client.
    main.init_sentry_sdk(
        dsn="https://public@example.ingest.sentry.io/1",
        transport=NoopTransport,
    )
    client = sentry_sdk.get_client()
    options = client.options

    assert options["server_name"] is None
    assert options["data_collection"]["user_info"] is False
    assert options["data_collection"]["http_bodies"] == []
    assert options["before_send"] is main.pii_before_send
    assert options["before_breadcrumb"] is main.pii_before_breadcrumb
    assert isinstance(client.transport, NoopTransport)
    assert set(options).issubset(DEFAULT_OPTIONS)
