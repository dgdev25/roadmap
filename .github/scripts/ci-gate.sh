#!/usr/bin/env bash
# Gate job for CI and Agent lifecycle ("CI result", "Agent lifecycle result").
#
# Fails when any other job of this run attempt failed, was cancelled or timed out, with one
# exception: on pull requests and pushes, a macOS job that GitHub never started ("The job was not
# acquired by Runner of type hosted even after multiple attempts") is reported as a warning instead.
# macOS runners are often short of capacity, so that says nothing about the change. A macOS job that
# started and failed still fails the gate. In scheduled and manual runs, which carry the full macOS
# matrix, every job counts. See docs/development.md.
#
# Needs GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT, GITHUB_EVENT_NAME (set by Actions),
# and a gh token with actions:read and checks:read.
set -euo pipefail

never_started() {
  local messages
  messages="$(gh api "repos/$GITHUB_REPOSITORY/check-runs/$1/annotations" --jq '.[].message')"
  [[ "$messages" == *"was not acquired by Runner"* ]]
}

jobs="$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID/attempts/$GITHUB_RUN_ATTEMPT/jobs?per_page=100" \
  --jq '.jobs[] | select(.conclusion == "failure" or .conclusion == "cancelled" or .conclusion == "timed_out")
        | [.id, .name, .conclusion] | @tsv')"

blocking=0
tolerated=0
while IFS=$'\t' read -r id name conclusion; do
  [[ -z "$id" ]] && continue
  if [[ ( "$GITHUB_EVENT_NAME" == pull_request || "$GITHUB_EVENT_NAME" == push ) && "$name" == *macos* ]] \
      && never_started "$id"; then
    echo "::warning title=macOS job never started::$name: GitHub assigned no runner, so it does not block this run. The nightly CI run covers the full macOS matrix; on a pull request, add the ci:macos-full label and re-run to try again here."
    tolerated=$((tolerated + 1))
  else
    echo "::error title=Job did not pass::$name: $conclusion"
    blocking=$((blocking + 1))
  fi
done <<< "$jobs"

echo "blocking: $blocking, macOS jobs that never started (tolerated): $tolerated"
(( blocking == 0 ))
