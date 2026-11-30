"""Secret Manager helper — caches secrets for the process lifetime."""

from __future__ import annotations

import logging
from functools import lru_cache

from google.cloud import secretmanager

from gws_ssm.config import get_settings

logger = logging.getLogger(__name__)

_client: secretmanager.SecretManagerServiceAsyncClient | None = None


def _get_client() -> secretmanager.SecretManagerServiceAsyncClient:
    global _client
    if _client is None:
        _client = secretmanager.SecretManagerServiceAsyncClient()
    return _client


async def get_secret(secret_id: str, version: str = "latest") -> str:
    settings = get_settings()
    name = f"projects/{settings.gcp_project_id}/secrets/{secret_id}/versions/{version}"
    client = _get_client()
    response = await client.access_secret_version(request={"name": name})
    value = response.payload.data.decode("utf-8")
    logger.debug("Loaded secret %s", secret_id)
    return value
