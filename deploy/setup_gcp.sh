#!/usr/bin/env bash
# One-time Google Cloud setup for Sales IQ. Safe to re-run.
#
#   PROJECT=your-project ./deploy/setup_gcp.sh
#
# Optional: REGION (default europe-west2), GITHUB_REPO (default shreyjindal-oss/SalesIQAi),
#           AR_REPO (default cloud-run).
#
# Creates:
#   - the APIs it needs
#   - a Datastore-mode database (its own "sales-iq" database if the project's default
#     database is Firestore Native, i.e. already used by another app)
#   - an Artifact Registry repository for the container image
#   - three service accounts with only the roles they need:
#       sales-iq-run        the Cloud Run service (Datastore + its secrets)
#       sales-iq-scheduler  Cloud Scheduler's identity (signs the OIDC token the app checks)
#       sales-iq-deployer   GitHub Actions (deploys, pushes images, updates schedules/secrets)
#   - Secret Manager secrets: CRAWL_TOKEN (generated here), SENDGRID_API_KEY,
#     GNEWS_API_KEY, COMPANIES_HOUSE_API_KEY (filled by GitHub Actions from repository secrets)
#   - keyless GitHub Actions sign-in (Workload Identity Federation) for GITHUB_REPO
# and prints the GitHub variables and secrets to set.
set -euo pipefail

: "${PROJECT:?set PROJECT=<gcp project id>}"
REGION="${REGION:-europe-west2}"
AR_REPO="${AR_REPO:-cloud-run}"
GITHUB_REPO="${GITHUB_REPO:-shreyjindal-oss/SalesIQAi}"
G="gcloud --project $PROJECT --quiet"
RUN_SA="sales-iq-run@$PROJECT.iam.gserviceaccount.com"
SCHED_SA="sales-iq-scheduler@$PROJECT.iam.gserviceaccount.com"
DEPLOY_SA="sales-iq-deployer@$PROJECT.iam.gserviceaccount.com"
SECRETS=(CRAWL_TOKEN SENDGRID_API_KEY GNEWS_API_KEY COMPANIES_HOUSE_API_KEY)

step() { printf '\n== %s\n' "$*"; }

step "Enabling APIs"
$G services enable run.googleapis.com artifactregistry.googleapis.com firestore.googleapis.com \
  datastore.googleapis.com cloudscheduler.googleapis.com secretmanager.googleapis.com \
  iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com cloudresourcemanager.googleapis.com

step "Datastore database"
DATASTORE_DATABASE=""
DB_TYPE="$($G firestore databases describe --database='(default)' --format='value(type)' 2>/dev/null || true)"
if [ -z "$DB_TYPE" ]; then
  $G firestore databases create --database='(default)' --location="$REGION" --type=datastore-mode
  echo "created (default) in Datastore mode"
elif [ "$DB_TYPE" = "DATASTORE_MODE" ]; then
  echo "(default) is already in Datastore mode"
else
  DATASTORE_DATABASE="sales-iq"
  echo "(default) is $DB_TYPE (another app uses it), so Sales IQ gets its own database: $DATASTORE_DATABASE"
  $G firestore databases describe --database="$DATASTORE_DATABASE" >/dev/null 2>&1 || \
    $G firestore databases create --database="$DATASTORE_DATABASE" --location="$REGION" --type=datastore-mode
fi

step "Artifact Registry"
$G artifacts repositories describe "$AR_REPO" --location="$REGION" >/dev/null 2>&1 || \
  $G artifacts repositories create "$AR_REPO" --location="$REGION" --repository-format=docker \
    --description="Sales IQ container images"

step "Service accounts"
make_sa() {
  $G iam service-accounts describe "$1@$PROJECT.iam.gserviceaccount.com" >/dev/null 2>&1 || \
    $G iam service-accounts create "$1" --display-name="$2"
}
make_sa sales-iq-run "Sales IQ Cloud Run service"
make_sa sales-iq-scheduler "Sales IQ Cloud Scheduler"
make_sa sales-iq-deployer "Sales IQ GitHub Actions deployer"

step "Roles"
bind_project() { $G projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$1" --role="$2" --condition=None >/dev/null; echo "  $2 -> $1"; }
bind_project "$RUN_SA" roles/datastore.user
bind_project "$DEPLOY_SA" roles/run.admin
bind_project "$DEPLOY_SA" roles/cloudscheduler.admin
$G artifacts repositories add-iam-policy-binding "$AR_REPO" --location="$REGION" \
  --member="serviceAccount:$DEPLOY_SA" --role=roles/artifactregistry.writer >/dev/null
# the deployer deploys the service as sales-iq-run and creates schedules that act as sales-iq-scheduler
for sa in "$RUN_SA" "$SCHED_SA"; do
  $G iam service-accounts add-iam-policy-binding "$sa" --member="serviceAccount:$DEPLOY_SA" \
    --role=roles/iam.serviceAccountUser >/dev/null
done

step "Secrets"
for s in "${SECRETS[@]}"; do
  $G secrets describe "$s" >/dev/null 2>&1 || $G secrets create "$s" --replication-policy=automatic
  $G secrets add-iam-policy-binding "$s" --member="serviceAccount:$RUN_SA" --role=roles/secretmanager.secretAccessor >/dev/null
  $G secrets add-iam-policy-binding "$s" --member="serviceAccount:$DEPLOY_SA" --role=roles/secretmanager.secretAccessor >/dev/null
  $G secrets add-iam-policy-binding "$s" --member="serviceAccount:$DEPLOY_SA" --role=roles/secretmanager.secretVersionAdder >/dev/null
  echo "  $s"
done
if ! $G secrets versions access latest --secret=CRAWL_TOKEN >/dev/null 2>&1; then
  openssl rand -hex 24 | tr -d '\n' | $G secrets versions add CRAWL_TOKEN --data-file=- >/dev/null
  echo "  CRAWL_TOKEN generated"
fi

WIF=""
if [ -n "$GITHUB_REPO" ]; then
  step "GitHub Actions sign-in (Workload Identity Federation) for $GITHUB_REPO"
  PNUM="$($G projects describe "$PROJECT" --format='value(projectNumber)')"
  $G iam workload-identity-pools describe github --location=global >/dev/null 2>&1 || \
    $G iam workload-identity-pools create github --location=global --display-name="GitHub Actions"
  $G iam workload-identity-pools providers describe github --location=global --workload-identity-pool=github >/dev/null 2>&1 || \
    $G iam workload-identity-pools providers create-oidc github --location=global --workload-identity-pool=github \
      --display-name="GitHub" --issuer-uri="https://token.actions.githubusercontent.com" \
      --attribute-mapping="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
      --attribute-condition="assertion.repository=='$GITHUB_REPO'"
  $G iam service-accounts add-iam-policy-binding "$DEPLOY_SA" --role=roles/iam.workloadIdentityUser \
    --member="principalSet://iam.googleapis.com/projects/$PNUM/locations/global/workloadIdentityPools/github/attribute.repository/$GITHUB_REPO" >/dev/null
  WIF="projects/$PNUM/locations/global/workloadIdentityPools/github/providers/github"
fi

cat <<EOF

Done. In GitHub ($GITHUB_REPO > Settings > Secrets and variables > Actions):

  Variables
    GCP_PROJECT          $PROJECT
    GCP_REGION           $REGION
    GCP_WIF_PROVIDER     ${WIF:-<not set: add a GCP_SA_KEY secret instead>}
    GCP_DEPLOY_SA        $DEPLOY_SA
    DATASTORE_DATABASE   ${DATASTORE_DATABASE:-<leave unset>}
    EMAIL_FROM           a SendGrid-verified sender, e.g. salesiq@thesqua.re
    EMAIL_TO             who gets the daily digest (comma-separated)
    ROSTER_SHEET_URL     Salesforce account roster (Google Sheet CSV export)
    EMAIL_MODE           changes-only or always (optional)

  Secrets
    SENDGRID_API_KEY     your SendGrid key
    GNEWS_API_KEY        gnews.io key
    COMPANIES_HOUSE_API_KEY   optional

Then push to main (or run the "Test and deploy" workflow) to deploy.
EOF
