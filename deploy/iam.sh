#!/usr/bin/env bash
# Provision the least-privilege service account for the Cloud Run service.
set -euo pipefail

PROJECT_ID="${GCP_PROJECT_ID:-your-project-id}"
SA_NAME="gws-ssm-sa"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud iam service-accounts create "${SA_NAME}" \
  --project="${PROJECT_ID}" \
  --display-name="GWS SSM Agentic Service Account"

ROLES=(
  "roles/datastore.user"              # Firestore read/write
  "roles/bigquery.dataEditor"         # BigQuery audit log
  "roles/secretmanager.secretAccessor"# Secret Manager
  "roles/aiplatform.user"             # Vertex AI / Gemini
  "roles/documentai.apiUser"          # Document AI
  "roles/logging.logWriter"           # Cloud Logging
  "roles/cloudscheduler.jobRunner"    # Cloud Scheduler
)

for ROLE in "${ROLES[@]}"; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="${ROLE}"
done

echo "IAM configured for ${SA_EMAIL}"
