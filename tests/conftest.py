"""Test setup: in-memory sqlite, test encryption key, no network."""
import base64
import os

# Must be set before src.app is imported (it builds the app at import time).
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["FLASK_ENV"] = "testing"
os.environ["REDIS_URL"] = "redis://127.0.0.1:1"  # unreachable -> in-memory fallback

import pytest
from cryptography.fernet import Fernet

# ENCRYPTION_KEY is base64-decoded once more by DataEncryption, so wrap a valid Fernet key.
os.environ["ENCRYPTION_KEY"] = base64.urlsafe_b64encode(Fernet.generate_key()).decode()

import src.app as app_module  # noqa: E402
from src.models.database import db, User  # noqa: E402
from src.services.task_service import TaskService  # noqa: E402


@pytest.fixture
def app(monkeypatch):
    flask_app = app_module.app
    # Network-free services: no calendar sync, no WhatsApp.
    monkeypatch.setattr(app_module, "task_service", TaskService())
    monkeypatch.setattr(app_module, "whatsapp_service", None)
    with flask_app.app_context():
        db.create_all()
        yield flask_app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def user(app):
    u = User()
    u.phone_number = "972500000001"
    db.session.add(u)
    db.session.commit()
    return u


@pytest.fixture
def task_service(app):
    return app_module.task_service
