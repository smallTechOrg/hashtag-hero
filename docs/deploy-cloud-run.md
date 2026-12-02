# Running #hero on Cloud Run (files on GCS, database on Cloud SQL)

Everything the pipeline produces - Street View frames, satellite crops, stitched panoramas, the frozen ground and
wall photos, the exported street models - is written under `HERO_DATA_DIR`. On Cloud Run that directory is a
**GCS bucket mounted as a volume** (`/data`), so images are fetched once and kept; the admin, the runs (fetch /
fusion / regenerate) and the game all run in the cloud, nothing depends on your laptop. The SQLite file cannot live
on a bucket (no file locks), so the database is **Cloud SQL for PostgreSQL**; the code is database-agnostic
(SQLAlchemy + Alembic) and the container applies migrations at start.

## One-time setup

```bash
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com sqladmin.googleapis.com secretmanager.googleapis.com
gcloud storage buckets create gs://MY-HERO-DATA --location=asia-south1
gcloud sql instances create hero --database-version=POSTGRES_16 --tier=db-g1-small --region=asia-south1
gcloud sql databases create hero --instance=hero
gcloud sql users create hero --instance=hero --password='CHOOSE-A-PASSWORD'
```

## CI/CD

`.github/workflows/deploy-cloudrun.yml` builds the image, pushes it to Artifact Registry and deploys to Cloud Run
(project `ai-agent-boilerplate0`, `us-central1`) on every push to `main` or the v0.1 feature branch, or by hand from
the Actions tab. Auth is keyless (Workload Identity Federation, provider `hero-github`, service account
`smalltech-deployer`). The service runs as its own account `hero-run` (Terraform in smallTechOrg/infra,
`product_hero.tf`: log and metric writing, object read/write on the data bucket, read access to hero's secrets).
The app's secrets live in Secret Manager and the deploy mounts them as environment variables (no plain values):
`hero-admin-password` -> `HERO_ADMIN_PASSWORD`, `hero-database-url` -> `HERO_DATABASE_URL`, `hero-google-maps-key` ->
`HERO_GOOGLE_MAPS_API_KEY`. To change one, add a version to the secret and deploy again. Since 2026-12-02 production calls
Claude through router0 and has no Anthropic keys (`HERO_ANTHROPIC_*` were removed). To deploy from a shell instead, run
`PROJECT=... REGION=us-central1 BUCKET=... ./deploy/cloudrun.sh`.

## LLM provider: router0 only

Every hero LLM call goes through router0. `deploy/cloudrun.sh` mounts the newest version of the Secret Manager secret
`hero-router0-api-key` as `HERO_LLM_API_KEY` and sets `HERO_LLM_BASE_URL` / `HERO_LLM_MODEL` (from the workflow); it stops
if that secret has no enabled newest version. The workflow's health check expects `llm=router0`. There is no direct
Anthropic path any more (removed 2026-12-02, with the `anthropic` SDK).

To rotate the key: add a new version (from a `chmod 600` file you delete afterwards:
`gcloud secrets versions add hero-router0-api-key --project ai-agent-boilerplate0 --data-file=FILE`), then run the deploy
workflow (`gh workflow run deploy-cloudrun.yml --ref feature/hero-20261029-1915-v0.1`).

The service runs single instance that scales to zero (`--min-instances 0 --max-instances 1`) on request-based billing (`--cpu-throttling`, no startup CPU boost via `--no-cpu-boost`), so CPU is only allocated while a request is being served; the fusion
runs are in-process background tasks, so keep an admin request open for their duration (or move them to a job); the request timeout is one hour for the long
admin calls. The game itself is static files plus small JSON, served by the same container.

## Moving your local data up

```bash
gcloud storage rsync -r data gs://MY-HERO-DATA --exclude 'hero.*\.db.*'
```

then re-run `Regenerate` for each street once (the exports and panoramas are content-addressed, so already-baked
files are reused). The SQLite rows are not copied: run the legacy import or re-fetch on the cloud (the Google
imagery cache in the bucket makes re-fetching free).
