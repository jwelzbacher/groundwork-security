#!/usr/bin/env bash
# Attach a Cloud Armor WAF policy in project groundwork-security.
#
# Firebase Hosting does not expose a WAF toggle. Google already applies a
# platform WAF to Hosting. A policy you control attaches only to a backend
# service on an Application Load Balancer. This script creates that policy
# and attaches it when a backend service already exists. It does not create
# a load balancer and it does not change DNS.
set -euo pipefail

PROJECT="${CLOUDSDK_CORE_PROJECT:-groundwork-security}"
POLICY="${WAF_POLICY_NAME:-groundwork-hosting-waf}"

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud is not installed." >&2
  exit 1
fi
if ! gcloud auth list --filter=status:ACTIVE --format='value(account)' | grep -q .; then
  echo "No active gcloud account. Authenticate before running this." >&2
  exit 1
fi

gcloud config set project "$PROJECT" >/dev/null
gcloud services enable compute.googleapis.com --project "$PROJECT"

if ! gcloud compute security-policies describe "$POLICY" --project "$PROJECT" >/dev/null 2>&1; then
  gcloud compute security-policies create "$POLICY" \
    --project "$PROJECT" \
    --description "Block scanners and aggressive crawlers in front of Groundwork"
fi

upsert_rule() {
  local priority="$1"
  shift
  if gcloud compute security-policies rules describe "$priority" \
      --security-policy "$POLICY" --project "$PROJECT" >/dev/null 2>&1; then
    gcloud compute security-policies rules update "$priority" \
      --security-policy "$POLICY" --project "$PROJECT" "$@"
  else
    gcloud compute security-policies rules create "$priority" \
      --security-policy "$POLICY" --project "$PROJECT" "$@"
  fi
}

upsert_rule 1000 \
  --description "OWASP scanner detection" \
  --expression "evaluatePreconfiguredExpr('scannerdetection-stable')" \
  --action deny-403

upsert_rule 1100 \
  --description "Known scanner and crawler user agents" \
  --expression "request.headers['user-agent'].matches('(?i)(sqlmap|nikto|nmap|masscan|zgrab|nuclei|dirbuster|gobuster|wpscan|ahrefs|semrush|mj12bot|dotbot|blexbot|petalbot|bytespider|gptbot|claudebot|ccbot|amazonbot)')" \
  --action deny-403

upsert_rule 1200 \
  --description "Per-IP rate limit" \
  --expression "true" \
  --action throttle \
  --rate-limit-threshold-count 120 \
  --rate-limit-threshold-interval-sec 60 \
  --conform-action allow \
  --exceed-action deny-429 \
  --enforce-on-key IP

echo "Policy ${POLICY} is present in ${PROJECT}."

mapfile -t backends < <(gcloud compute backend-services list --project "$PROJECT" --global \
  --format='value(name)')
if [[ ${#backends[@]} -eq 0 ]]; then
  echo "No global backend service to attach it to." >&2
  echo "Firebase Hosting has no Cloud Armor attachment point. Its platform WAF stays on, and this custom policy is not in the request path until an Application Load Balancer exists." >&2
  exit 2
fi

for name in "${backends[@]}"; do
  gcloud compute backend-services update "$name" \
    --project "$PROJECT" \
    --global \
    --security-policy "$POLICY"
  echo "Attached ${POLICY} to ${name}."
done
