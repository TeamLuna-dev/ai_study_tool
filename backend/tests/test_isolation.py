"""
test_isolation.py
Proves the guards in the root conftest.py hold. Network checks match
the guard's own message, so an outside sandbox can't pass them.
"""

import os
import socket
import sys
from unittest.mock import patch

import google.auth
import grpc
import grpc.aio
import pytest
import requests
from dotenv import load_dotenv
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import DefaultCredentialsError
from google.cloud import firestore

from app import create_app

configName = "security.firebase_admin_config"
blockedMessage = "Network is blocked in tests"
testEnv = {
    "DEV_MODE": "true",
    "FIREBASE_STORAGE_BUCKET": "test-bucket.appspot.com",
    "FIREBASE_SERVICE_ACCOUNT_JSON": "",
    "GOOGLE_APPLICATION_CREDENTIALS": "/nonexistent/test-credentials.json",
    "QDRANT_URL": "http://127.0.0.1:1",
    "OPEN_AI_EMBEDDINGS_KEY": "test-not-a-key",
    "ANTHROPIC_LUNA_KEY": "test-not-a-key",
    "UNSTRUCTURED_API_KEY": "test-not-a-key",
    "GOOGLE_VISION_API_KEY": "test-not-a-key",
    "QDRANT_API_KEY": "test-not-a-key",
    "TASKS_QUEUE": "",
    # "api" from .env would call a paid service
    "CHUNKING_STRATEGY": "character",
}
localAddress = ("127.0.0.1", 1)
localTarget = "127.0.0.1:1"


# Socket methods need a real socket to be called on
def callSocket(methodName):
    with socket.socket() as testSocket:
        getattr(testSocket, methodName)(localAddress)


# Imports resolve to the stand-ins, not real clients
def test_import_gives_fakes():
    from security.firebase_admin_config import db, bucket

    assert type(db).__name__ == "UnpatchedService"
    assert type(bucket).__name__ == "UnpatchedService"


# Unpatched use must name what was touched
@pytest.mark.parametrize("serviceName, attrName", [
    ("db", "collection"),
    ("bucket", "blob"),
])
def test_using_fake_raises(serviceName, attrName):
    service = getattr(sys.modules[configName], serviceName)

    with pytest.raises(RuntimeError, match=f"{serviceName}.{attrName}; patch"):
        getattr(service, attrName)


# Existing tests patch db this way, so it must keep working
def test_fake_can_be_patched():
    with patch("features.progress.services.db") as mockDb:
        from features.progress import services

        assert services.db is mockDb


# The gcloud login must never be picked up
def test_default_credentials_fail():
    with pytest.raises(DefaultCredentialsError, match="test-credentials"):
        google.auth.default()


# A real client proves the gRPC layer is closed
def test_firestore_read_is_blocked():
    client = firestore.Client(
        project="test-project", credentials=AnonymousCredentials()
    )

    # No retries, so a missing guard fails instead of hanging
    with pytest.raises(RuntimeError, match=blockedMessage):
        client.collection("users").document("test").get(
            retry=None, timeout=5
        )


# Plain HTTP goes through the socket layer
def test_http_request_is_blocked():
    with pytest.raises(RuntimeError, match=blockedMessage):
        requests.get("http://example.com", timeout=1)


# One case per guard, so a missing one can't go unnoticed
@pytest.mark.parametrize("callGuarded", [
    pytest.param(lambda: callSocket("connect"), id="connect"),
    pytest.param(lambda: callSocket("connect_ex"), id="connect_ex"),
    pytest.param(
        lambda: socket.getaddrinfo(*localAddress), id="getaddrinfo"
    ),
    pytest.param(
        lambda: grpc.secure_channel(
            localTarget, grpc.ssl_channel_credentials()
        ),
        id="secure_channel",
    ),
    pytest.param(
        lambda: grpc.insecure_channel(localTarget), id="insecure_channel"
    ),
    pytest.param(
        lambda: grpc.aio.secure_channel(
            localTarget, grpc.ssl_channel_credentials()
        ),
        id="aio_secure_channel",
    ),
    pytest.param(
        lambda: grpc.aio.insecure_channel(localTarget),
        id="aio_insecure_channel",
    ),
])
def test_guarded_call_is_blocked(callGuarded):
    with pytest.raises(RuntimeError, match=blockedMessage):
        callGuarded()


# A developer's .env must not replace the test values
def test_env_file_cannot_override(tmp_path):
    envFile = tmp_path / ".env"
    envFile.write_text("".join(f"{name}=live-value\n" for name in testEnv))

    load_dotenv(envFile)

    assert {name: os.environ.get(name) for name in testEnv} == testEnv


# App startup must not swap the real module back in
def test_create_app_twice_keeps_fake():
    fakeConfig = sys.modules[configName]

    # Skip the real .env so it can't leak into other tests
    with patch("app.load_dotenv"):
        create_app()
        create_app()

    assert sys.modules[configName] is fakeConfig


# The fake has no source file, so a key file is irrelevant
def test_real_config_never_loads():
    import security

    loaded = security.firebase_admin_config

    assert loaded is sys.modules[configName]
    assert not hasattr(loaded, "__file__")
    assert not hasattr(loaded, "_resolve_credential")
