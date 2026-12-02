"""Central configuration loaded from environment / Secret Manager."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # GCP
    gcp_project_id: str
    gcp_region: str = "us-central1"
    vertex_ai_location: str = "us-central1"
    gemini_model: str = "gemini-2.0-flash-001"

    # Firestore
    firestore_database: str = "(default)"

    # BigQuery
    bq_dataset: str = "gws_ssm_audit"
    bq_audit_table: str = "renewal_events"

    # RAG
    bq_rag_table: str = "rag_chunks"
    embedding_model: str = "text-embedding-005"
    embedding_dimensions: int = 768
    rag_chunk_chars: int = 1500
    rag_chunk_overlap: int = 200
    rag_top_k: int = 4

    # Secret Manager secret names
    secret_vector_api_key: str = "gws-ssm-vector-api-key"
    secret_google_admin_sa: str = "gws-ssm-google-admin-sa"
    secret_oreo_api_key: str = "gws-ssm-oreo-api-key"
    secret_orders_reporting_api_key: str = "gws-ssm-orders-api-key"
    secret_skyvine_api_key: str = "gws-ssm-skyvine-api-key"
    secret_workspace_sa: str = "gws-ssm-workspace-sa"

    # Service base URLs
    vector_api_base_url: str = "https://vector.googleapis.com/v1"
    google_admin_api_base_url: str = "https://admin.googleapis.com/admin/directory/v1"
    oreo_api_base_url: str = "https://oreo-internal.corp.google.com/api/v2"
    orders_reporting_api_base_url: str = "https://cloud-orders-reporting.corp.google.com/api/v1"
    skyvine_api_base_url: str = "https://skyvine.corp.google.com/api/v1"

    # Workspace
    workspace_domain: str = "google.com"
    workspace_delegated_user: str = ""   # user Gmail/Drive act for (domain-wide delegation); Chat posts as the app
    chat_bot_name: str = "SSM Renewal Bot"

    # Operational
    renewal_scan_window_days: int = 90
    approval_nudge_hours: int = 24
    ocr_confidence_threshold: float = 0.85
    shadow_mode: bool = True
    auth_mode: str = "off"               # off | iap | google  (see gws_ssm/identity.py)
    auth_audience: str = ""              # IAP audience or the service URL
    analyst_allowed_domains: str = ""    # comma-separated; empty = any signed-in user
    analyst_allowed_emails: str = ""
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
