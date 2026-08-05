import pytest


def test_encrypt_decrypt_round_trip():
    from app.learning.secrets import decrypt, encrypt

    ciphertext = encrypt("sk-abc123")
    assert ciphertext != "sk-abc123"
    assert decrypt(ciphertext) == "sk-abc123"


def test_decrypt_garbage_returns_none_instead_of_raising():
    from app.learning.secrets import decrypt

    assert decrypt("not-valid-fernet-ciphertext") is None


def test_set_and_get_provider_key_round_trip():
    from app.learning.secrets import get_decrypted_key, set_provider_key
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        assert get_decrypted_key(session, "groq") is None
        set_provider_key(session, "groq", "gk-live-key")
        assert get_decrypted_key(session, "groq") == "gk-live-key"


def test_empty_string_clears_a_previously_set_key():
    from app.learning.secrets import get_decrypted_key, set_provider_key
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        set_provider_key(session, "gemini", "gem-key")
        assert get_decrypted_key(session, "gemini") == "gem-key"
        set_provider_key(session, "gemini", "")
        assert get_decrypted_key(session, "gemini") is None


def test_setting_one_provider_leaves_others_untouched():
    from app.learning.secrets import configured_status, set_provider_key
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        set_provider_key(session, "openrouter", "or-key")
        status = configured_status(session)

    assert status["openrouter"]["configured"] is True
    assert status["groq"]["configured"] is False
    assert status["gemini"]["configured"] is False


def test_unknown_provider_raises_value_error():
    from app.learning.secrets import set_provider_key
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        with pytest.raises(ValueError):
            set_provider_key(session, "chatgpt", "key")


def test_set_provider_key_without_encryption_key_raises_secrets_error(monkeypatch):
    from app.learning.secrets import SecretsError, set_provider_key
    from app.persistence import db as db_module

    db_module.init_db()
    import app.config as config_module

    monkeypatch.setattr(config_module.settings, "secret_encryption_key", "")
    with db_module.get_session() as session:
        with pytest.raises(SecretsError):
            set_provider_key(session, "groq", "gk")
