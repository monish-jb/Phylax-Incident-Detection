import os

# Provide a test-only JWT secret before backend modules import Settings()
os.environ.setdefault("SECRET_KEY", "pytest_only_ephemeral_secret_key_for_integration_suite")
