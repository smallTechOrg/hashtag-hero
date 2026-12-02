#!/usr/bin/env bash
# Deploy #hero to Cloud Run (request-based billing, scale to zero, no startup CPU boost). Files live on a GCS bucket
# mounted at /data; the database is reached over the VPC (private IP).
#   PROJECT=my-gcp-project REGION=us-central1 BUCKET=my-hero-data ./deploy/cloudrun.sh
# The service runs as its own account (RUNTIME_SA, default hero-run@PROJECT). Its secrets are Secret Manager secrets,
# mounted as environment variables (never passed as plain values): hero-admin-password -> HERO_ADMIN_PASSWORD,
# hero-database-url -> HERO_DATABASE_URL, hero-google-maps-key -> HERO_GOOGLE_MAPS_API_KEY. hero-run can read them
# (smallTechOrg/infra). To change one, add a version to the secret and deploy again.
# LLM provider: if the Secret Manager secret LLM_SECRET (default hero-router0-api-key) has an enabled newest version, it
# is mounted as HERO_LLM_API_KEY and, with HERO_LLM_BASE_URL and HERO_LLM_MODEL, hero calls router0 instead of
# Anthropic; the Anthropic variables are then optional. With no such version nothing is mounted and hero calls
# Anthropic directly (HERO_ANTHROPIC_* required). Adding a version takes effect on the next deploy.
# The database URL looks like  postgresql+psycopg://hero:PASSWORD@PRIVATE_IP:5432/hero
set -euo pipefail
: "${PROJECT:?set PROJECT}" "${REGION:=us-central1}" "${BUCKET:?set BUCKET (GCS bucket for /data)}"
APP_SECRETS="HERO_ADMIN_PASSWORD=hero-admin-password:latest,HERO_DATABASE_URL=hero-database-url:latest"
APP_SECRETS="${APP_SECRETS},HERO_GOOGLE_MAPS_API_KEY=hero-google-maps-key:latest"
SERVICE="${SERVICE:-hero}"
RUNTIME_SA="${RUNTIME_SA:-hero-run@${PROJECT}.iam.gserviceaccount.com}"
LLM_SECRET="${LLM_SECRET:-hero-router0-api-key}"
export HERO_LLM_BASE_URL="${HERO_LLM_BASE_URL:-https://api.router0.smalltech.in/v1}"
export HERO_LLM_MODEL="${HERO_LLM_MODEL:-claude-sonnet-5-5}"

# Newest version's state (empty when the secret has no versions). A permission or API error stops the deploy.
LLM_KEY_STATE="$(gcloud --project "$PROJECT" secrets versions list "$LLM_SECRET" --sort-by=~createTime --limit=1 \
  --format='value(state)' | tr '[:lower:]' '[:upper:]')"  # gcloud prints "enabled"; the API says ENABLED
if [ "$LLM_KEY_STATE" = "ENABLED" ]; then
  echo "LLM provider: router0 (${LLM_SECRET}:latest mounted as HERO_LLM_API_KEY)"
  SECRET_ARGS=(--set-secrets "${APP_SECRETS},HERO_LLM_API_KEY=${LLM_SECRET}:latest")
else
  echo "LLM provider: Anthropic (${LLM_SECRET} has no enabled newest version)"
  : "${HERO_ANTHROPIC_API_KEY:?required while ${LLM_SECRET} has no version}" \
    "${HERO_ANTHROPIC_WORKSPACE_ID:?required while ${LLM_SECRET} has no version}"
  SECRET_ARGS=(--set-secrets "${APP_SECRETS}")
fi
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/hero/hero:$(git rev-parse --short HEAD)"

gcloud --project "$PROJECT" artifacts repositories describe hero --location "$REGION" >/dev/null 2>&1 \
  || gcloud --project "$PROJECT" artifacts repositories create hero --repository-format docker --location "$REGION"
gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet
docker build -t "$IMAGE" .
docker push "$IMAGE"

# YAML env file (not --set-env-vars) so values containing commas or colons need no escaping.
ENV_FILE="$(mktemp)"; trap 'rm -f "$ENV_FILE"' EXIT
python3 - "$ENV_FILE" <<'PY'
import json, os, sys
keys = ["HERO_LLM_BASE_URL", "HERO_LLM_MODEL"]  # no secrets here: they are mounted from Secret Manager
env = {k: os.environ[k] for k in keys}
# Optional once router0 is in use: written only when set.
env.update({k: os.environ[k] for k in ["HERO_ANTHROPIC_API_KEY", "HERO_ANTHROPIC_WORKSPACE_ID"] if os.environ.get(k)})
env.update(HERO_DATA_DIR="/data", HERO_CLAUDE_BUDGET_USD=os.environ.get("HERO_CLAUDE_BUDGET_USD", "50"), HERO_LOG_LEVEL="INFO")
open(sys.argv[1], "w").write("\n".join(f"{k}: {json.dumps(v)}" for k, v in env.items()) + "\n")
PY

# One revision: plain variables from the file (replacing all earlier plain ones) plus exactly the secret references
# chosen above (--set-secrets replaces earlier references).
gcloud --project "$PROJECT" run deploy "$SERVICE" --region "$REGION" --image "$IMAGE" \
  --service-account "$RUNTIME_SA" \
  --allow-unauthenticated --execution-environment gen2 --cpu 2 --memory 4Gi --timeout 3600 \
  --min-instances 0 --max-instances 1 --cpu-throttling --no-cpu-boost --concurrency 40 \
  --network default --subnet default --vpc-egress private-ranges-only \
  --add-volume "name=data,type=cloud-storage,bucket=${BUCKET}" --add-volume-mount "volume=data,mount-path=/data" \
  --env-vars-file "$ENV_FILE" "${SECRET_ARGS[@]}"

# Older deploys pinned traffic to a named revision; make sure the latest one serves.
gcloud --project "$PROJECT" run services update-traffic "$SERVICE" --region "$REGION" --to-latest

gcloud --project "$PROJECT" run services describe "$SERVICE" --region "$REGION" --format 'value(status.url)'
