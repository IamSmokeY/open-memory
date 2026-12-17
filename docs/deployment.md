# Deployment

[Back to the README](../README.md)

## Firebase sign-in

Off by default: then the viewer, `/mcp` and stdio share one local memory.
To turn it on with Firebase Authentication (Google):

1. Firebase console → Authentication → Sign-in method → enable **Google**.
2. Project settings → Your apps → add a **Web** app and save its
   `firebaseConfig` as JSON. These values are public by design.
3. Set `OPEN_MEMORY_FIREBASE_CONFIG` to that JSON or its path.

Each person who signs in gets their own memory. Sessions last 30 days.

## Cloud Run and Firebase Hosting

One public address on Firebase Hosting serves the front end and forwards
`/api`, `/mcp`, `/health`, the sign-in paths and `/.well-known` to the server
on Cloud Run. Set `PROJECT_ID` to your Firebase and Google Cloud project ID
and `REGION` to `asia-southeast1`, the Cloud Run region the hosting rewrites
in `ops/firebase.json` point to; change `region` there to use another. Save the web app's
`firebaseConfig` from the previous section as `firebase-web.json` in the
repository root; Git ignores that file.
The hosting script prepares a temporary copy of `ops/firebase.json` and the viewer
with that project's Firebase auth domain and absolute preview URLs. It uses
the default Firebase domains. Run it from the repository root.

```bash
# once: an image repository, and a service account that can read only its own secrets
gcloud artifacts repositories create open-memory --project "$PROJECT_ID" \
  --repository-format docker --location "$REGION"
gcloud auth configure-docker "${REGION}-docker.pkg.dev"
gcloud iam service-accounts create open-memory-run --project "$PROJECT_ID"
printf '%s' 'postgresql://…' | gcloud secrets create database-url --project "$PROJECT_ID" --data-file=-
gcloud secrets add-iam-policy-binding database-url --project "$PROJECT_ID" \
  --member serviceAccount:open-memory-run@${PROJECT_ID}.iam.gserviceaccount.com --role roles/secretmanager.secretAccessor
# the same for openai-api-key, and for anthropic-api-key if you want summaries

# each release: build, push, deploy
IMG=${REGION}-docker.pkg.dev/${PROJECT_ID}/open-memory/open-memory:$(git rev-parse --short HEAD)
docker build --platform linux/amd64 -t $IMG . && docker push $IMG
gcloud run deploy open-memory --project "$PROJECT_ID" --image $IMG --region "$REGION" --allow-unauthenticated \
  --max-instances 1 --service-account open-memory-run@${PROJECT_ID}.iam.gserviceaccount.com \
  --set-secrets OPEN_MEMORY_DATABASE_URL=database-url:latest,OPENAI_API_KEY=openai-api-key:latest \
  --set-env-vars "^@^OPEN_MEMORY_PUBLIC_URL=https://${PROJECT_ID}.web.app@OPEN_MEMORY_FIREBASE_CONFIG=$(cat firebase-web.json)"
bash ops/deploy-hosting.sh "$PROJECT_ID"
# after turning embeddings on: give existing memories their vectors
OPENAI_API_KEY=… OPEN_MEMORY_DATABASE_URL=… uv run --project backend open-memory-backfill
# to turn summaries on: add ANTHROPIC_API_KEY=anthropic-api-key:latest to --set-secrets above
```

Run the image locally the same way: `docker build -t open-memory .` then
`docker run -p 127.0.0.1:8080:8080 -e OPEN_MEMORY_DATABASE_URL=… -e OPEN_MEMORY_FIREBASE_CONFIG=… open-memory`.
Without sign-in the server refuses to listen beyond the machine it runs on;
set `OPEN_MEMORY_ALLOW_OPEN=1` only if you mean to share an open memory. With
no Postgres URL the image keeps a SQLite memory in `/data` (mount a volume
there to keep it).

## Deploy from GitHub Actions

`.github/workflows/deploy.yml` runs the release steps above from the Actions
tab. It is manual: choose **Deploy → Run workflow**, enter a commit, tag or
branch, and it builds the image, updates the Cloud Run service and deploys
Hosting. Tick **dry_run** to build and check access without deploying. It
changes only the image, so the service keeps its secrets and settings.

Each deploy is listed on the repository's Deployments page. The image records
the commit it was built from: `/health` returns it as `version`, and the
viewer shows it at the bottom of the account menu.

It signs in with Workload Identity Federation, so no key is stored in GitHub.
Set these repository variables (Settings → Secrets and variables → Actions →
Variables):

| Variable | Value |
|---|---|
| `GCP_PROJECT_ID` | Your project ID |
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | `projects/NUMBER/locations/global/workloadIdentityPools/POOL/providers/PROVIDER` |
| `GCP_DEPLOY_SERVICE_ACCOUNT` | The deploy service account's email |

The deploy account needs `roles/run.developer` and
`roles/firebasehosting.admin` on the project, `roles/artifactregistry.writer`
on the image repository, and `roles/iam.serviceAccountUser` on the runtime
service account. Restrict the identity provider to your repository and its
`main` branch.

## Logs

The server emits structured JSON logs on Cloud Run. Tool-call events record
names, outcomes, timings, and result counts without memory contents or search
text, so they can back log-based metrics.

Local logs use plain text; set `OPEN_MEMORY_LOG_FORMAT=json` for JSON output.
