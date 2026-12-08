import os

import pytest
from pydantic import ValidationError

from app.config import Settings

PROD_OK = {
    "cbg_env": "prod",
    "cbg_license_signing_key": "a" * 64,  # 32 bytes as hex
    "cbg_license_key_id": "lic-2026-12",
    "cbg_kek": "b" * 64,
    "cbg_kek_id": "kek-2026-12",
    "cbg_jwt_secret_customer": "c" * 40,
    "cbg_staff_totp_key": "d" * 43,  # 32 bytes as unpadded base64url
    "cbg_stamp_authority_key": "e" * 64,
    "cbg_stamp_authority_key_id": "sa-2026-12",
    "cbg_jwt_secret_device": "f" * 40,
    "cbg_allowed_origins": "https://createbegreat.com, https://branch.createbegreat.com",
    "cbg_admin_origin": "https://admin.createbegreat.com",
    "cbg_admin_host": "admin.createbegreat.com",
    "cbg_mailer": "smtp",
    "cbg_smtp_host": "smtp.example.invalid",
}


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    """Settings must be judged on explicit input, not the runner's environment."""
    for key in list(os.environ):
        if key.startswith("CBG_") or key in ("DATABASE_URL", "MIGRATION_DATABASE_URL"):
            monkeypatch.delenv(key)


def make(**overrides) -> Settings:
    return Settings(_env_file=None, **{**PROD_OK, **overrides})


def test_dev_defaults_load():
    s = Settings(_env_file=None)
    assert s.cbg_env == "dev"
    assert (s.cbg_lease_ttl_days_default, s.cbg_past_due_grace_days, s.cbg_trial_days) == (14, 7, 14)


def test_prod_accepts_complete_config():
    s = make()
    assert s.allowed_origins == ["https://createbegreat.com", "https://branch.createbegreat.com"]


def test_prod_refuses_dev_default_secret():
    with pytest.raises(ValidationError, match="cbg_kek"):
        make(cbg_kek="dev-insecure-kek")


def test_prod_refuses_missing_secret():
    with pytest.raises(ValidationError, match="cbg_jwt_secret_customer"):
        make(cbg_jwt_secret_customer="")


def test_prod_refuses_duplicate_secrets():
    with pytest.raises(ValidationError, match="distinct"):
        make(cbg_staff_totp_key="a" * 64)


def test_prod_refuses_dev_key_ids_and_empty_origins():
    with pytest.raises(ValidationError, match="key ids"):
        make(cbg_kek_id="dev-1")
    with pytest.raises(ValidationError, match="cbg_allowed_origins"):
        make(cbg_allowed_origins="")


def test_test_hooks_only_in_test_env():
    assert Settings(_env_file=None, cbg_env="test").test_hooks_enabled
    assert not Settings(_env_file=None, cbg_env="dev").test_hooks_enabled
    assert not make().test_hooks_enabled


def test_prod_refuses_malformed_keys():
    with pytest.raises(ValidationError, match="32 bytes"):
        make(cbg_kek="not-a-32-byte-key-but-long-enough-anyway")
    with pytest.raises(ValidationError, match="at least 32"):
        make(cbg_jwt_secret_customer="short")


def test_prod_refuses_insecure_transport_and_dev_mailer():
    with pytest.raises(ValidationError, match="https"):
        make(cbg_allowed_origins="http://createbegreat.com")
    with pytest.raises(ValidationError, match="cbg_cookie_secure"):
        make(cbg_cookie_secure=False)
    with pytest.raises(ValidationError, match="cbg_mailer"):
        make(cbg_mailer="console")


def test_prod_forces_staff_mfa():
    assert make(cbg_staff_mfa_required=False).mfa_required
    assert not Settings(_env_file=None, cbg_staff_mfa_required=False).mfa_required


def test_key_decoding():
    s = make()
    assert s.license_signing_seed == bytes.fromhex("a" * 64)
    assert len(s.staff_totp_key_bytes) == 32
    dev = Settings(_env_file=None)
    assert len(dev.kek_bytes) == 32  # dev default stretched with SHA-256


def test_argon2_cost_lowered_only_in_test():
    assert Settings(_env_file=None, cbg_env="test").cbg_argon2_memory_kib == 1024
    assert Settings(_env_file=None).cbg_argon2_memory_kib == 64 * 1024
    assert make().cbg_argon2_memory_kib == 64 * 1024


def test_blank_env_lines_fall_back_to_dev_defaults_outside_prod():
    s = Settings(_env_file=None, cbg_jwt_secret_customer="", cbg_license_key_id=" ", cbg_kek="")
    assert s.cbg_jwt_secret_customer.startswith("dev-insecure-")
    assert s.cbg_license_key_id == "dev-1"
    assert len(s.kek_bytes) == 32


def test_prod_refuses_kid_the_lease_format_cannot_carry():
    with pytest.raises(ValidationError, match="embedded in signed tokens"):
        make(cbg_license_key_id="lic 2027/01")


def test_prod_refuses_blank_key_ids():
    with pytest.raises(ValidationError, match="key ids"):
        make(cbg_license_key_id="")


def test_prod_requires_phase02_secrets_distinct_and_valid():
    with pytest.raises(ValidationError, match="cbg_stamp_authority_key"):
        make(cbg_stamp_authority_key="dev-insecure-x")
    with pytest.raises(ValidationError, match="distinct"):
        make(cbg_jwt_secret_device="c" * 40)
    with pytest.raises(ValidationError, match="key ids"):
        make(cbg_stamp_authority_key_id="dev-1")
    with pytest.raises(ValidationError, match="s3"):
        make(cbg_blob_store="s3")


# Phase 03: AI settings in prod
def test_prod_ai_guard():
    prod = make
    assert prod().cbg_ai_enabled  # vLLM by URL, no key needed
    with pytest.raises(ValidationError, match="tests only"):
        prod(cbg_llm_provider="cassette")
    with pytest.raises(ValidationError, match="tests only"):
        prod(cbg_embed_provider="fake")
    with pytest.raises(ValidationError, match="cbg_llm_api_key"):
        prod(cbg_llm_provider="fireworks", cbg_llm_base_url="https://api.fireworks.ai/inference/v1")
    with pytest.raises(ValidationError, match="https"):
        prod(cbg_llm_provider="together", cbg_llm_base_url="http://api.together.xyz/v1", cbg_llm_api_key="k")
    assert prod(cbg_ai_enabled=False, cbg_llm_provider="cassette").cbg_ai_enabled is False
    with pytest.raises(ValidationError, match="cbg_llm_models"):
        prod(cbg_llm_models="cbg-standard=x|1|1|1")


FIREWORKS = "https://api.fireworks.ai/inference/v1"
REMOTE_EMBED = {"cbg_llm_provider": "fireworks", "cbg_llm_base_url": FIREWORKS, "cbg_llm_api_key": "fw-key",
                "cbg_embed_base_url": FIREWORKS, "cbg_embed_model": "accounts/fireworks/models/qwen3-embedding-8b",
                "cbg_embed_model_id": "qwen3-embed-8b@1024", "cbg_embed_send_dimensions": True,
                "cbg_embed_zdr_attested": True}


# D3-3 as amended 2026-12-08: a remote (https) embedder needs a key and a ZDR attestation; the local TEI does not
def test_prod_remote_embedder_guard():
    assert make(**REMOTE_EMBED).embed_is_remote
    with pytest.raises(ValidationError, match="cbg_embed_zdr_attested"):
        make(**{**REMOTE_EMBED, "cbg_embed_zdr_attested": False})
    local = make(cbg_embed_base_url="http://embedder:80/v1", cbg_embed_zdr_attested=False)
    assert not local.embed_is_remote and local.embed_api_key == ""
    other_host = {**REMOTE_EMBED, "cbg_embed_base_url": "https://api.together.xyz/v1"}
    with pytest.raises(ValidationError, match="cbg_embed_api_key"):
        make(**other_host)
    assert make(**other_host, cbg_embed_api_key="tg-key").embed_api_key == "tg-key"
    # AI off: the embedder is not used, so it is not judged
    assert make(**{**REMOTE_EMBED, "cbg_embed_zdr_attested": False}, cbg_ai_enabled=False).cbg_ai_enabled is False


def test_embed_api_key_falls_back_only_to_the_llm_host():
    def s(**kw) -> Settings:
        return Settings(_env_file=None, cbg_llm_base_url=FIREWORKS, cbg_llm_api_key="fw-key", **kw)

    assert s(cbg_embed_base_url=FIREWORKS).embed_api_key == "fw-key"
    assert s(cbg_embed_base_url=FIREWORKS, cbg_embed_api_key="own-key").embed_api_key == "own-key"
    assert s(cbg_embed_base_url="https://api.together.xyz/v1").embed_api_key == ""
    assert s(cbg_embed_base_url="http://api.fireworks.ai/inference/v1").embed_api_key == ""  # never over http
    assert s(cbg_embed_base_url="http://embedder:80/v1").embed_api_key == ""  # the internal TEI gets no key


# Phase 04: speech and image providers in prod
def test_prod_studio_guard():
    assert make().cbg_images_enabled is False  # images stay off until a ZDR provider is configured
    with pytest.raises(ValidationError, match="tests only"):
        make(cbg_tts_provider="fake")
    ok = {"cbg_images_enabled": True, "cbg_image_provider": "fireworks",
          "cbg_image_base_url": "https://api.fireworks.ai/inference/v1", "cbg_image_api_key": "fw-key",
          "cbg_image_zdr_attested": True}
    assert make(**ok).cbg_images_enabled
    with pytest.raises(ValidationError, match="zdr"):
        make(**{**ok, "cbg_image_zdr_attested": False})
    with pytest.raises(ValidationError, match="fireworks or together"):
        make(**{**ok, "cbg_image_provider": "fake"})
    with pytest.raises(ValidationError, match="https"):
        make(**{**ok, "cbg_image_base_url": "http://api.fireworks.ai/inference/v1"})
    with pytest.raises(ValidationError, match="cbg_image_models"):
        make(**{**ok, "cbg_image_models": "cbg-image=x"})
