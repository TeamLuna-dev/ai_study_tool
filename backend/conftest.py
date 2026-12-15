"""
conftest.py
Keeps backend tests away from live services. pytest imports this
rootdir file before any test module, so everything here runs first.
Three layers, whatever credentials the computer has:

1. Environment: test values are assigned outright. load_dotenv()
   never replaces an existing variable, so .env can't undo them.
2. Firebase: a fake stands in for security.firebase_admin_config,
   which would otherwise connect as soon as it is imported. Using
   its db or bucket raises an error until a test patches it.
3. Network: Python socket and gRPC channel calls raise an error.

DEV_MODE defaults to false in production code (safe by default).
features/upload/auth.py reads it exactly once at first import, and
collection order can import that module (through a blueprint) before
a test file can set os.environ itself. So it is set here.
"""

import os
import socket
import sys
import types

import grpc
import grpc.aio

import security

# Plain assignment so shell and .env values never win
os.environ.update({
    "DEV_MODE": "true",
    "FIREBASE_STORAGE_BUCKET": "test-bucket.appspot.com",
    "FIREBASE_SERVICE_ACCOUNT_JSON": "",
    # Missing file makes Google's login lookup fail loudly
    "GOOGLE_APPLICATION_CREDENTIALS": "/nonexistent/test-credentials.json",
    "QDRANT_URL": "http://127.0.0.1:1",
    "OPEN_AI_EMBEDDINGS_KEY": "test-not-a-key",
    "ANTHROPIC_LUNA_KEY": "test-not-a-key",
    "UNSTRUCTURED_API_KEY": "test-not-a-key",
    "GOOGLE_VISION_API_KEY": "test-not-a-key",
    "QDRANT_API_KEY": "test-not-a-key",
    # Empty means "no queue"
    "TASKS_QUEUE": "",
    # "api" from .env would call a paid service
    "CHUNKING_STRATEGY": "character",
})


# Fails on first use so an unpatched call is obvious
class UnpatchedService:
    def __init__(self, serviceName):
        self._serviceName = serviceName

    def __getattr__(self, attrName):
        # mock.patch probes private names and expects this
        if attrName.startswith("_"):
            raise AttributeError(attrName)
        raise RuntimeError(
            f"Test touched {self._serviceName}.{attrName}; "
            f"patch {self._serviceName} in this test"
        )


# Installed up front so the real module never executes
fakeConfig = types.ModuleType("security.firebase_admin_config")
fakeConfig.db = UnpatchedService("db")
fakeConfig.bucket = UnpatchedService("bucket")
sys.modules[fakeConfig.__name__] = fakeConfig
security.firebase_admin_config = fakeConfig


def blockNetwork(*args, **kwargs):
    raise RuntimeError("Network is blocked in tests")


# Catches HTTP clients, which all go through Python sockets
socket.socket.connect = blockNetwork
socket.socket.connect_ex = blockNetwork
socket.getaddrinfo = blockNetwork

# gRPC (Firestore, Vision) bypasses Python sockets
grpc.secure_channel = blockNetwork
grpc.insecure_channel = blockNetwork
grpc.aio.secure_channel = blockNetwork
grpc.aio.insecure_channel = blockNetwork
