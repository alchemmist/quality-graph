#!/usr/bin/env bash
set -euo pipefail
scripts=$(cd "$(dirname "$0")/../../packages/github/src/qg_github" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
export GITHUB_REPOSITORY=acme/demo GITHUB_REF_NAME=main GITHUB_REF=refs/heads/main
export GITHUB_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
export BASE=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
export GITHUB_RUN_ID=123 GITHUB_RUN_ATTEMPT=1 FLOW=release GRAPH=example GITHUB_EVENT_NAME=schedule
export GITHUB_OUTPUT=outputs GITHUB_STEP_SUMMARY=summary LEASE_TOKEN=test RESOLVER=https://example.com
export ARTIFACT=source-123-1
curl() {
  jq '{request:.,base_sha:env.BASE,reason:env.REASON}' request.json > state.json
  echo 200
}
gh() {
  case "$*" in
    */branches/main) jq -n '{protected:true,commit:{sha:env.GITHUB_SHA}}' ;;
    */compare/*) jq -n '{status:"ahead",base_commit:{sha:env.BASE},merge_base_commit:{sha:env.BASE}}' ;;
    */artifacts*) jq -n '{total_count:1,artifacts:[{expired:false,name:"source-123-1",id:1,digest:("sha256:" + ("a" * 64))}]}' ;;
    *) return 1 ;;
  esac
}
export -f gh curl
cat "$scripts/identity.sh.in" "$scripts/admit.sh.in" > admit.sh
cat "$scripts/identity.sh.in" "$scripts/verify.sh.in" > verify.sh
for reason in admitted quality-failed retry-exhausted busy; do
  REASON=$reason bash admit.sh
  test "$(jq -r .reason admission.json)" = "$reason"
done
BASE=$GITHUB_SHA REASON=unchanged bash admit.sh
if REASON=unchanged bash admit.sh; then exit 1; fi
if REASON=unknown bash admit.sh; then exit 1; fi
if BASE=bad REASON=busy bash admit.sh; then exit 1; fi
if ARTIFACT=source-123-2 bash verify.sh; then exit 1; fi
bash verify.sh
jq -e '.artifact.id == 1 and .head_sha == env.GITHUB_SHA and .base_sha == env.BASE' candidate.json
