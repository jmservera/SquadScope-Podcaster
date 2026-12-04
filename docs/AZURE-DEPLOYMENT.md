# Azure Deployment Prerequisites & Runbook

This document specifies the exact Azure setup required before deploying Podcaster, and the runbook to execute deployment.

For the configuration-preserving three-image/seven-workload CVE rollout, use
[Container image-only security release](container-cve-release.md). Do not run
full-stack reconciliation to replace images on the existing protected deployment.

> **Architecture:** Podcaster uses an **ACA-only** (Azure Container Apps) architecture
> as of PR #112. The Function App was removed. All resources deploy to **eastus2**
> (required for `gpt-4o-mini-tts` model availability). See `docs/architecture.md` for
> the full system design.

## Pre-Deployment Checklist

### Azure Subscription & Access

- [ ] **Azure subscription exists** and you have Contributor or equivalent role (plus `User Access Administrator` for role assignments during bootstrap).
- [ ] **Test access:** Run `az account list` to verify credentials are configured.
- [ ] **Target region:** `eastus2` (required for `gpt-4o-mini-tts` + ACA). Do not change unless you verify both ACA and the TTS model are available in the alternative region.

### Naming & Resource Constraints

- [ ] **Resource group name decided** (e.g., `squadscope-podcaster`).
  - Constraint: 1–90 characters; alphanumeric, underscore, hyphen allowed; globally unique within subscription.
  - If it doesn't exist, the deploy workflow creates it.

- [ ] **Storage Account name is globally unique, lowercase, alphanumeric only**.
  - The workflow derives a deterministic default from `AZURE_RESOURCE_GROUP` and `AZURE_SUBSCRIPTION_ID`.
  - Constraint: 3–24 characters; lowercase letters and digits only.
  - If the derived name conflicts globally, set `AZURE_STORAGE_ACCOUNT_NAME` as an override.

- [ ] **Avoid naming conflicts:** If any name is already in use in your subscription, choose a different name.

### Provisioned Resources

The Bicep template (`infra/main.bicep`) deploys:

| Resource | Purpose |
|----------|---------|
| Storage Account | Artifact staging (`podcaster-artifacts` container) + synthesis queue |
| Azure OpenAI (Cognitive Services) | TTS (`gpt-4o-mini-tts`, deployment `tts`) + chat (`gpt-4o-mini`, deployment `chat`) |
| Azure Container Registry (Basic) | Hosts synthesis + API container images. Managed identity pull (AcrPull). |
| Container Apps Environment | Hosts the API app and synthesis job |
| Container Apps App (HTTP ingress) | Thin `/api/generate` front door: validates, stages, enqueues (#131). Gated behind `deployApiApp`. |
| Container Apps Job (queue-triggered) | Full episode pipeline: script → TTS → ffmpeg stitch → validate → stage |
| User-assigned Managed Identity | Identity-only auth to Storage (Blob + Queue), Azure OpenAI, and ACR (no keys) |
| Log Analytics + Application Insights | Observability |

All resources are co-located in eastus2 to minimize latency.

### Video job timeout contract

The video editor ACA job keeps `replicaTimeout=5400` seconds, but application-owned
work has a hard 5100-second lifetime. The final five minutes are platform reserve,
not usable pipeline budget. Recorder defaults are 840 seconds for the ACA replica,
840 seconds for queue visibility, and 600 seconds for capture, all beneath the
editor's T+20 fan-in cutoff.

Do not increase these values to recover a slow episode. The application stops
fan-in at T+20, rendering at T+55, archive verification at T+60, provider
readback/evidence at T+82, and completes durable lease/queue disposition by T+85.
See `docs/scaleout-recorder-rfc.md` for the full stage table and recovery semantics.

### OIDC Federation Setup (GitHub ↔ Azure)

**Goal:** GitHub Actions authenticate to Azure via OIDC, not long-lived credentials.

#### Step 1: Create or Identify an App Registration

1. Go to **Azure Portal > Microsoft Entra ID > App registrations**.
2. **Option A:** Create a new app registration:
   - Click **+ New registration**.
   - **Name:** `Podcaster-GitHub-Actions` (or similar).
   - **Supported account types:** Accounts in this organizational directory only.
   - Click **Register**.
3. **Option B:** Use an existing app registration for GitHub Actions (if available).
4. **Note the Application ID** (also called "Client ID"):
   - Go to the app registration's **Overview** tab.
   - Copy the **Application (client) ID** → this is `AZURE_CLIENT_ID`.

#### Step 2: Add Federated Credentials

1. In the app registration, go to **Certificates & secrets > Federated credentials**.
2. Click **+ Add credential**.
3. **Scenario:** GitHub Actions deploying Azure resources.
4. Fill in:
   - **Organization:** `jmservera`
   - **Repository:** `SquadScope-Podcaster`
   - **Entity type:** `Environment`
   - **GitHub environment name:** `prod`
5. Click **Add**.
6. **Verify:** The credential appears in the list with a preview of the subject identifier `repo:jmservera/SquadScope-Podcaster:environment:prod`.

#### Step 3: Get Azure Subscription & Tenant IDs

1. Go to **Azure Portal > Subscriptions**.
2. Select the subscription where Podcaster will be deployed.
3. **Copy the Subscription ID** → this is `AZURE_SUBSCRIPTION_ID`.
4. Go to **Microsoft Entra ID > Overview**.
5. **Copy the Tenant ID** → this is `AZURE_TENANT_ID`.

#### Step 4: Grant the App Registration Azure Access

1. Go to **Azure Portal > Subscriptions > Your Subscription > Access control (IAM)**.
2. Click **+ Add > Add role assignment**.
3. **Role:** `Contributor` (or `Owner` if you need to create resource groups and manage all resources).
4. **Members > Select members:** Search for the app registration name (e.g., `Podcaster-GitHub-Actions`).
5. Click **Assign**.

The deployment also creates Azure role assignments for the synthesis job's user-assigned managed identity. The deploy identity therefore needs permission to write role assignments at the target scope during bootstrap (for example `Owner`, or `Contributor` plus `User Access Administrator`). After the first successful deployment, keep the scope as narrow as possible.

The deploy identity also receives `Storage Blob Data Contributor` on the Storage Account so it can upload artifacts during CI/CD if needed.

### GitHub Environment Configuration

#### Step 1: Add `prod` Environment Variables

The deploy workflow uses the GitHub environment named exactly `prod`. Go to **Settings > Environments > prod > Environment variables** and create:

```
AZURE_CLIENT_ID=<Application ID from step 1>
AZURE_TENANT_ID=<Tenant ID from step 3>
AZURE_SUBSCRIPTION_ID=<Subscription ID from step 3>
AZURE_RESOURCE_GROUP=squadscope-podcaster
```

**Important:** These are **environment variables**, not secrets. The workflow validates required values without echoing them; safe deployment metadata such as the region may appear in the job summary. `AZURE_LOCATION` is optional and defaults to `eastus2`, the region required by the deployed TTS model.

Optional override variable:

```text
AZURE_STORAGE_ACCOUNT_NAME=podcasterstgprod
```

If omitted, the workflow computes a safe deterministic default. Storage Account names are globally unique across Azure; a rare collision requires setting the override variable.

Spotify publishing variables (production runs in [video-only mode](video-only-mode.md)):

```text
SPOTIFY_PUBLISH_ENABLED=false          # synthesis job + API: audio episode off (skipped, not failed)
SPOTIFY_VIDEO_PUBLISH_MODE=live        # video job: take the separate video episode live
SPOTIFY_VIDEO_ALLOW_LIVE_PUBLISH=true  # video job: operator authorization for video go-live
```

The workflow reads `vars.SPOTIFY_PUBLISH_ENABLED` directly; there is no `SPOTIFY_PUBLISH_ENABLED_VAR` environment variable to configure.

#### Step 2: Add `prod` Environment Secrets

Go to **Settings > Environments > prod > Environment secrets** and optionally create:

```
PODCASTER_API_KEY=<randomly-generated-key-at-least-32-characters>
```

If `PODCASTER_API_KEY` is absent, the deploy workflow generates a 256-bit key with OpenSSL, masks it immediately, and passes it to the ACA environment without printing it. That generated value is not recoverable from logs; use `sync_squadscope=true` with `SQUADSCOPE_SYNC_TOKEN` during that deployment to push it to both required SquadScope secret scopes, or set your own `PODCASTER_API_KEY` secret before deploying when manual handoff/rotation is required (see [Rotating `PODCASTER_API_KEY`](#rotating-podcaster_api_key)).

**Manual generation:** Use a secure random generator:
```bash
# Option 1: OpenSSL
openssl rand -hex 32

# Option 2: Python
python3 -c "import secrets; print(secrets.token_hex(32))"

# Option 3: /dev/urandom
head -c 32 /dev/urandom | base64
```

**Optional secret** (only if syncing to SquadScope):

```
SQUADSCOPE_SYNC_TOKEN=<fine-grained-PAT-with-secrets-write-variables-write-and-environment-secret-access>
```

**How to create `SQUADSCOPE_SYNC_TOKEN`:**
1. Go to **GitHub > Settings > Developer settings > Personal access tokens > Fine-grained tokens**.
2. Click **Generate new token**.
3. **Token name:** `Podcaster-Sync-to-SquadScope`.
4. **Resource owner:** Select `jmservera`.
5. **Repository access:** Select `jmservera/SquadScope` (the caller repo).
6. **Permissions:**
   - **Secrets:** Read and write
   - **Variables:** Read and write
   - Environment/Environments access sufficient to update secrets on `podcaster-real-generation`.
7. Click **Generate token**.
8. **Copy the token** and paste into the Podcaster `prod` environment's `SQUADSCOPE_SYNC_TOKEN` secret.
9. **Store the token securely** (GitHub shows it only once).

### Pre-Flight Validation

Before running the deploy workflow, verify all prerequisites are in place:

```bash
# 1. Check Azure CLI is authenticated
az account show
# Should print your subscription details

# 2. Verify resource group name is available (or will be created)
az group exists --name squadscope-podcaster
# Returns: false (good, it will be created) or true (already exists, safe to reuse)

# 3. If using an override, verify Storage Account name is globally unique
az storage account check-name --name podcasterstgprod
# Should return nameAvailable: true

# 4. Verify GitHub prod environment variables are set (names only)
gh variable list --repo jmservera/SquadScope-Podcaster --env prod
# Should show AZURE_CLIENT_ID, AZURE_TENANT_ID, AZURE_SUBSCRIPTION_ID, and AZURE_RESOURCE_GROUP.
# AZURE_LOCATION is optional and defaults to eastus2.

# 5. Optionally verify GitHub prod environment secret names are set (values are never shown)
gh secret list --repo jmservera/SquadScope-Podcaster --env prod | grep PODCASTER_API_KEY
# If absent, deployment generates and masks a transient key.
```

---

## Deployment Runbook

### First Deployment (Initial Setup)

#### Step 1: Trigger the Deploy Workflow

```bash
gh workflow run deploy-azure.yml \
  -R jmservera/SquadScope-Podcaster \
  -f sync_squadscope=false \
  -f deploy_openai=true
```

**Or via GitHub UI:**
1. Go to **SquadScope-Podcaster > Actions > Deploy Azure**.
2. Click **Run workflow**.
3. **Inputs:**
   - `sync_squadscope`: Use `true` only when `SQUADSCOPE_SYNC_TOKEN` is configured and you want the API key pushed to SquadScope.
   - `deploy_openai`: `true` (default) — provisions the Azure OpenAI TTS + chat infrastructure.
   - `storage_public_network_access`: `Disabled` (default) preserves the current production posture. Use `Enabled` only for a fresh install that intentionally stays on public Storage and does **not** deploy private endpoint infrastructure.
4. Click **Run workflow**.

For a fresh non-private install that intentionally keeps Storage public, pass the explicit opt-in input:

```bash
gh workflow run deploy-azure.yml \
  -R jmservera/SquadScope-Podcaster \
  -f sync_squadscope=false \
  -f deploy_openai=true \
  -f deploy_vnet=false \
  -f storage_public_network_access=Enabled
```

The same `deploy_vnet` and `storage_public_network_access` inputs are also exposed on `release.yml` so image-promotion releases do not silently revert the selected Storage network posture.

#### Step 2: Monitor the Workflow Run

```bash
# Watch the workflow in real-time
gh run watch -R jmservera/SquadScope-Podcaster

# Or check the run log
gh run view -R jmservera/SquadScope-Podcaster --log
```

**Expected output:**
- ✓ Checkout code
- ✓ Build Bicep templates (validates syntax)
- ✓ Validate configuration (required variables present)
- ✓ Resolve deployment names and API key (API key value is masked)
- ✓ Azure login (OIDC federated identity)
- ✓ Ensure resource group exists
- ✓ Deploy infrastructure (Bicep)
  - Creates Storage Account, Azure OpenAI, Container Apps Environment + Job, Managed Identity, observability stack
  - Assigns managed identity roles (Storage Blob/Queue, Cognitive Services OpenAI User)
- ✓ Optionally sync values to SquadScope

#### Step 3: Verify the Deployment

```bash
# 1. Check that the Container Apps Job exists
az containerapp job show \
  --resource-group squadscope-podcaster \
  --name <synth-job-name> \
  --query "{name:name, provisioningState:properties.provisioningState}" \
  -o table

# 2. Check the Azure OpenAI endpoint is healthy
az cognitiveservices account show \
  --name <openai-account-name> \
  --resource-group squadscope-podcaster \
  --query "{endpoint:properties.endpoint, state:properties.provisioningState}" \
  -o table

# 3. Verify model deployments
az cognitiveservices account deployment list \
  --name <openai-account-name> \
  --resource-group squadscope-podcaster \
  --query "[].{name:name, model:properties.model.name}" \
  -o table
# Should show: tts (gpt-4o-mini-tts) and chat (gpt-4o-mini)
```

#### Step 4: Verify SquadScope Integration (Manual Setup)

If `SQUADSCOPE_SYNC_TOKEN` is not configured, manually set up SquadScope. Manual setup requires a stable API key that you generated and stored as the Podcaster `PODCASTER_API_KEY` secret before deploy; a workflow-generated key is intentionally not printed or recoverable.

1. In **SquadScope repository settings** (`jmservera/SquadScope`):
   - Go to **Settings > Secrets and variables > Variables**.
   - Create `PODCASTER_ENDPOINT` with the endpoint from step 3 output.
   - Create the repository secret `PODCASTER_API_KEY` (same value as Podcaster's secret) and also create the `PODCASTER_API_KEY` environment secret on environment `podcaster-real-generation` with the same value. Handoff workflows run in that environment, so its secret shadows the repository secret.

2. Verify SquadScope can read the values:
   ```bash
   gh variable get PODCASTER_ENDPOINT --repo jmservera/SquadScope
   gh secret list --repo jmservera/SquadScope | grep PODCASTER_API_KEY
   gh secret list --repo jmservera/SquadScope --env podcaster-real-generation | grep PODCASTER_API_KEY
   ```

3. Test from SquadScope CI:
   - Add a test workflow step or run manually:
   ```bash
   curl -X POST "${{ vars.PODCASTER_ENDPOINT }}" \
     -H 'content-type: application/json' \
     -H 'x-podcaster-api-key: ${{ secrets.PODCASTER_API_KEY }}' \
     -d '{"week":"2026-W23","article_url":"https://example.com"}'
   ```

#### Step 5: Discover values automatically (recommended)

Instead of looking up names by hand, use the helper to discover the deployed
resources at the resource-group level and emit ready-to-run `gh` commands with
the real resolved values:

```bash
# Defaults: resource group 'squadscope-podcaster',
# SquadScope repo 'jmservera/SquadScope', Podcaster repo 'jmservera/SquadScope-Podcaster'
scripts/get-podcaster-values.sh

# Or target a specific resource group / repos
scripts/get-podcaster-values.sh \
  --resource-group squadscope-podcaster \
  --squadscope-repo jmservera/SquadScope \
  --podcaster-repo jmservera/SquadScope-Podcaster

# Write the commands to a local (gitignored) file instead of stdout
scripts/get-podcaster-values.sh --out ./podcaster-secrets.local.sh
```

It discovers the synthesis Container Apps Job, the storage account, and the Azure OpenAI
account (endpoint + key for TTS generation). The Podcaster API key is read from
the `podcaster-api-key` ACA secret (synthesis job, falling back to the API app),
which requires listSecrets permission (e.g. Contributor) on those resources.
It then prints, for review before you run them:

```bash
gh variable set PODCASTER_ENDPOINT --repo jmservera/SquadScope --body '<generate-url>'
gh secret set   PODCASTER_API_KEY  --repo jmservera/SquadScope --body '<api-key>'
gh secret set   PODCASTER_API_KEY  --repo jmservera/SquadScope --env podcaster-real-generation --body '<api-key>'
gh variable set AZURE_OPENAI_ENDPOINT --repo jmservera/SquadScope-Podcaster --body '<endpoint>'
gh secret set   AZURE_OPENAI_API_KEY  --repo jmservera/SquadScope-Podcaster --body '<key>'
```

**Safety:** this is a local operator tool. It prints secret values to your
terminal only — it never writes them to a committed file, a CI log, or
`$GITHUB_OUTPUT`, and it refuses to run inside GitHub Actions (unless
`--force-ci` is passed). Requires `az` authenticated (`az login`) and `gh`
authenticated to run the emitted commands. If you use `--out`, the file is
created with owner-only permissions and contains real secrets — keep it out of
git and delete it when done.

### Subsequent Deployments (Infrastructure Updates)

#### Step 1: Update Bicep and Commit

```bash
cd /home/azureuser/source/SquadScope-Podcaster
# Make infrastructure changes to infra/main.bicep or infra/modules/
git add infra/
git commit -m "infra: update deployment" \
  -m "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>"
git push origin <feature-branch>
```

#### Step 2: Trigger Deploy (Manual)

The deploy workflow is triggered manually (workflow_dispatch):
- `gh workflow run deploy-azure.yml -R jmservera/SquadScope-Podcaster --ref main`

#### Step 3: Verify Deployment

Same as Step 3 from "First Deployment"; verify the ACA Job and OpenAI resources are healthy.

### Container Apps Job Deployment Design

Podcaster uses a **queue-triggered Azure Container Apps Job** as the sole compute resource. The synthesis container image (with ffmpeg baked in) is referenced by the Bicep template's `synthesisImage` parameter. The job:

1. Scales to zero when idle (no cost when no synthesis work is queued).
2. Is triggered by messages on the `synthesis-jobs` Storage Queue.
3. Authenticates to Azure OpenAI and Storage via its user-assigned managed identity (no keys).
4. Runs the full episode pipeline: script generation → TTS synthesis → ffmpeg audio assembly → validation → artifact staging.

The container image is published via the `synthesis-image-publish.yml` workflow.

### HTTP API App

The **API App** is a lightweight HTTP ingress ACA App that handles `POST /api/generate` requests. It validates, stages artifacts, enqueues synthesis messages, and returns the 202 contract response. Its image (built from `Containerfile.api`) is published via the `api-image-publish.yml` workflow. Both publish workflows are gated on the same operator approval (#129).

### Sync to SquadScope (Optional, After First Deploy)

If `SQUADSCOPE_SYNC_TOKEN` is configured, you can automate the sync:

```bash
gh workflow run deploy-azure.yml \
  -R jmservera/SquadScope-Podcaster \
  -f sync_squadscope=true
```

The workflow will:
1. Deploy Podcaster (if needed).
2. Sync `PODCASTER_ENDPOINT` variable plus `PODCASTER_API_KEY` repository and `podcaster-real-generation` environment secrets to SquadScope automatically. This works with either a preconfigured Podcaster secret or a key generated during the same deployment.

### Rotating `PODCASTER_API_KEY`

The key originates as the `PODCASTER_API_KEY` secret in the GitHub `prod`
environment. Each deploy passes it as the `@secure()` Bicep parameter
`podcasterApiKey`, which is stored as the ACA secret **`podcaster-api-key`** on
the API container app (`<baseName>-api`) and the synthesis job
(`<baseName>-synth`). Their `PODCASTER_API_KEY` env var only references it via
`secretRef`, so the value never appears in the container app/job env
definition. Never print the key; pipe it from a file or generator.

> ⚠️ Keep a stable `PODCASTER_API_KEY` secret configured in `prod`. If it is
> absent, **every** deploy (including a Release run) silently generates a new,
> unrecoverable key, which breaks SquadScope until it is re-synced.

1. **Update the GitHub secret** (without echoing the value):
   ```bash
   openssl rand -hex 32 | gh secret set PODCASTER_API_KEY \
     --repo jmservera/SquadScope-Podcaster --env prod
   ```
2. **Redeploy Podcaster** so the ACA secret is updated. Either:
   - run the **Release** workflow (`release.yml`) — builds images and deploys,
     but does **not** sync SquadScope (it does not pass `sync_squadscope`), so you must update both the SquadScope repository secret and the `podcaster-real-generation` environment secret manually afterward; or
   - run `deploy-azure.yml` with sync enabled, which deploys and re-syncs the
     SquadScope repository and environment secrets in the same run (requires `SQUADSCOPE_SYNC_TOKEN`):
     ```bash
     gh workflow run deploy-azure.yml -R jmservera/SquadScope-Podcaster \
       --ref main -f sync_squadscope=true
     ```
3. **Re-sync SquadScope** (`jmservera/SquadScope` repository secret and `podcaster-real-generation` environment secret `PODCASTER_API_KEY`)
   if step 2 did not: either run `deploy-azure.yml -f sync_squadscope=true`, or
   run `scripts/get-podcaster-values.sh` locally (it reads the value back from
   the `podcaster-api-key` ACA secret; needs listSecrets permission, e.g.
   Contributor) and execute both emitted `gh secret set PODCASTER_API_KEY` lines (repository and `--env podcaster-real-generation`).
4. **Make running replicas pick up the new value.** Jobs read secrets at each
   execution start. The API app resolves `secretRef` at replica start: a deploy
   that changes the image/template creates a new revision automatically; if only
   the secret value changed, restart the active revision:
   ```bash
   rev=$(az containerapp show -g squadscope-podcaster -n <baseName>-api \
     --query properties.latestRevisionName -o tsv)
   az containerapp revision restart -g squadscope-podcaster -n <baseName>-api --revision "$rev"
   ```
5. **Verify** without printing the key: confirm there is no plaintext value
   (`az containerapp show -g squadscope-podcaster -n <baseName>-api --query "properties.template.containers[0].env[?name=='PODCASTER_API_KEY']"`
   must show `secretRef: podcaster-api-key` and no `value`), and that a
   SquadScope → Podcaster call authenticates (no 401).

---

## Troubleshooting

### OIDC Login Fails

**Error:** `ERROR: AADSTS700016: Application ... is not authorized to use the requested scope.`

**Solution:**
1. Verify the federated credential is configured (Azure > App registration > Federated credentials).
2. Verify the app registration has `Contributor` role on the subscription.
3. Re-run the deploy workflow.

### Bicep Deployment Fails

**Error:** Model not available in region.

**Solution:**
1. `gpt-4o-mini-tts` (GlobalStandard) requires `eastus2`. Remove an incorrect `AZURE_LOCATION` override or set it to `eastus2`.
2. Check Azure OpenAI model availability: `az cognitiveservices account list-models --name <account> -g <rg>`.

**Error:** Role assignment conflict or insufficient permissions.

**Solution:**
1. Verify the deploy identity has role-assignment write permission for bootstrap.
2. Wait a few minutes for Azure RBAC propagation, then re-run the workflow.

### Container Apps Job Not Running

**Error:** Job executions show failures or never start.

**Solution:**
1. Check the job execution logs:
   ```bash
   az containerapp job execution list \
     --name <synth-job-name> \
     --resource-group squadscope-podcaster \
     --query "[0:3].{name:name, status:properties.status}" -o table
   ```
2. Check the container logs in Log Analytics or the Container Apps Environment logs.
3. Verify the managed identity has the required roles (Storage Blob/Queue + Cognitive Services OpenAI User).

### Endpoint Returns 401 Unauthorized

**Error:** `{"error": "Invalid API key"}`

**Solution:**
1. Verify the `x-podcaster-api-key` header matches the `PODCASTER_API_KEY` secret.
2. Verify the secret is correctly set in GitHub (not leaked or truncated).

### TTS Synthesis Fails

**Error:** Azure OpenAI returns 401 or 403.

**Solution:**
1. Verify the managed identity has `Cognitive Services OpenAI User` role on the OpenAI account.
2. Verify `disableLocalAuth: true` is set on the OpenAI account (managed identity auth only).
3. Check the TTS deployment is available: `az cognitiveservices account deployment list --name <account> -g <rg>`.

---

## Destroy Deployment (If Needed)

**Warning:** This is destructive and cannot be undone. Do not run on production.

```bash
az group delete \
  --name podcaster-prod \
  --yes \
  --no-wait
```

**Verify deletion:**
```bash
az group exists --name podcaster-prod
# Should return: false
```

---

## Production TTS Infrastructure (Azure OpenAI)

The production episode pipeline uses **Azure OpenAI** for the two-voice "Claracle"
episode (host A = `fable`, host B = `alloy`), per the provider decision recorded in #4.
These resources are defined in `infra/modules/openai.bicep` and always deployed by `infra/main.bicep`.

### Always deployed

The OpenAI account and model deployments are **always provisioned** in the ACA-only
architecture. The `deploy_openai` workflow input defaults to `true`. Both `tts`
(`gpt-4o-mini-tts`) and `chat` (`gpt-4o-mini`) deployments are created.

### What gets provisioned

| Resource | Purpose |
|----------|---------|
| `Microsoft.CognitiveServices/accounts` (kind `OpenAI`) | Azure OpenAI account with a custom subdomain for Entra ID auth |
| TTS model deployment (`tts`) | OpenAI TTS model that provides the `fable`/`alloy` voices |
| Chat model deployment (`chat`) | Writes the two-voice Claracle conversation script |
| Role assignment (`Cognitive Services OpenAI User`) | Grants the synthesis job's managed identity data-plane access |

The synthesis job receives `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_TTS_DEPLOYMENT`,
`AZURE_OPENAI_CHAT_DEPLOYMENT`, `AZURE_OPENAI_TTS_VOICE_HOST_A/B`, and
`AZURE_OPENAI_AUTH_MODE=managed_identity` as environment variables.

### Authentication & secrets

- **Managed identity only.** The account sets `disableLocalAuth: true`; the synthesis job
  authenticates with its user-assigned managed identity via the `Cognitive Services OpenAI User`
  role. **No account key is created, read, stored, logged, or emitted as a deployment output.**

### TTS stays blocked until editorial review

Provisioning this infrastructure does **not** enable publishable audio. Publication
remains blocked behind the human/editorial review gates (see `docs/editorial-standards.md`
and the review-gate workflow). Audio is produced for operator review only until a reviewer
records an approved decision.

---

## Cost Estimation

### Azure Resources (Monthly)

| Resource | Tier | Cost (Estimate) | Notes |
|----------|------|-----------------|-------|
| Container Apps Job | Consumption | ~$0–5 | Scale-to-zero; pay per execution (vCPU-seconds + memory) |
| Storage Account | Standard LRS | ~$5–10 | Depends on data stored (staging artifacts + queue) |
| Azure OpenAI | S0 (pay-per-use) | ~$1–5 | TTS: $15/1M chars; Chat: $0.15/$0.60 per 1M tokens |
| App Insights | Free tier | $0 | 1 GB/month included; overage $0.80/GB |
| Log Analytics | PerGB2018 | ~$5–15 | Depends on log volume (30-day retention) |
| Container Apps Environment | Consumption | ~$0 | No charge for idle environment |
| **Total (est.)** | | ~$15–40 | Assuming weekly episode cadence and <10 GB storage |

### Cost Optimization

- **Container Apps Job:** Scales to zero when no synthesis work is queued — no cost when idle.
- **Storage:** Lifecycle policy auto-expires job artifacts after 7 days.
- **OpenAI TTS:** ~$0.08 per episode at current script lengths (~5,000 chars).
- **App Insights:** Use sampling in production to reduce ingestion cost.
- **Logging:** 30-day retention is the default; reduce if archival is not needed.

---

## Security Best Practices

1. **Rotate API keys quarterly:** follow [Rotating `PODCASTER_API_KEY`](#rotating-podcaster_api_key) (update the `prod` secret, re-deploy, re-sync both SquadScope repository and `podcaster-real-generation` environment secrets).
2. **Monitor costs:** Check Azure Cost Management monthly to detect unexpected usage.
3. **Enable alerts:** Set up Application Insights alerts for 5xx errors, high latency, or auth failures.
4. **Audit logs:** Enable Azure Activity Log to track who deployed what and when.
5. **Never print secrets:** Confirm that workflow logs and outputs never contain `PODCASTER_API_KEY` or storage keys.

---

## Support & Escalation

- **Deployment issues:** Check `docs/SECURITY.md` for pre-flight validation and troubleshooting.
- **Security concerns:** Contact Hermes (Safety & Security).
- **Integration issues:** Contact Leela (Coordinator) and the SquadScope team.
- **Cost overruns:** Contact leadership for budget approval or optimization.
# Preserving an existing ACA subnet security group

The network module owns the inline subnet declaration, but an existing subnet
NSG may be managed outside this template. On redeployment supply its exact
current resource ID as `acaSubnetNetworkSecurityGroupId`. The module preserves
that binding without creating an NSG or changing rules. The same applies to the
private-endpoint subnet's `peSubnetNetworkSecurityGroupId`. Empty is appropriate
only when the subnet has no current NSG. The existing deploy workflow reads the
binding from the last `main` deployment's network identity and fails rather than
guessing an ambiguous existing network. Inspect the complete ARM what-if before
applying a production parameter repair; an NSG deletion is not normalization.

Distribution defaults now use bounded `-dist` / `-dsched` names (32 characters
maximum), retaining their existing overrides, module consumers and outputs.
Deployments with already-existing custom job names must continue supplying
those overrides. Existing production images, provider-mutation flags, private
networking and security policies are not changed by a naming repair.
