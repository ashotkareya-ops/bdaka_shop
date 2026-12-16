from cryptography.fernet import Fernet

from config.settings import settings
from utils import partner_crypto


def test_partner_secret_roundtrip_with_current_cryptography(monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "api_secret_encryption_key", key)
    token = partner_crypto.encrypt_partner_secret("pk_live_secret")
    assert "pk_live_secret" not in token
    assert Fernet(key.encode()).decrypt(token.encode()).decode() == "pk_live_secret"
