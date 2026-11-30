#!/usr/bin/env bash
# Create the Cloud Scheduler job that triggers the Opportunity Scanner every 15 minutes.
set -euo pipefail

PROJECT_ID="${GCP_PROJECT_ID:-your-project-id}"
REGION="${GCP_REGION:-us-central1}"
SERVICE_URL="${CLOUD_RUN_SERVICE_URL:-https://gws-ssm-agentic-xxxx-uc.a.run.app}"
SA_EMAIL="gws-ssm-sa@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud scheduler jobs create http gws-ssm-opportunity-scanner \
  --project="${PROJECT_ID}" \
  --location="${REGION}" \
  --schedule="*/15 * * * *" \
  --uri="${SERVICE_URL}/cases/scan" \
  --http-method=POST \
  --oidc-service-account-email="${SA_EMAIL}" \
  --oidc-token-audience="${SERVICE_URL}" \
  --message-body='{}' \
  --description="GWS SSM: scan for new renewal cases every 15 minutes"

echo "Scheduler job created."
