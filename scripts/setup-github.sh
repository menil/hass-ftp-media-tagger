#!/usr/bin/env bash
# One-time GitHub setup for repository metadata, release/issue workflow permissions,
# and HACS / Home Assistant Marketplace requirements. Idempotent.
#
# Ensures:
#   1. GitHub Actions workflows are permitted to open pull requests (required by
#      release-please and issue automation).
#   2. Repository description, issues, and Marketplace/HACS topics are configured so
#      `hacs/action` repository validation passes.
#   3. Issue automation labels (`ready-to-implement` and `no-agent`) exist when
#      `.github/workflows/implement-issue.yml` is present.
#
# Run via `just setup-github`, or automatically once per clone via `.envrc` (`--auto`).
# Needs `gh` logged in as a repository admin. Set `SKIP_SETUP_GITHUB=1` to skip `--auto`.
set -euo pipefail

DEFAULT_DESCRIPTION="Vendor-agnostic Home Assistant custom integration that tags FTP camera uploads with smart detection events and pairs thumbnails."
REQUIRED_TOPICS="home-assistant,hacs,custom-integration,ip-camera,ftp"

auto=false
[[ "${1:-}" == "--auto" ]] && auto=true

say() { echo "setup-github: $*"; }
# Anything that only means "not now" is silent when run automatically.
skip() {
  if [[ "$auto" == false ]]; then say "$*"; fi
  exit 0
}

git rev-parse --git-dir > /dev/null 2>&1 || skip "this is not a git repository."

marker="$(git rev-parse --git-path setup-github-done)"
if [[ "$auto" == true ]]; then
  [[ -z "${SKIP_SETUP_GITHUB:-}" ]] || exit 0
  [[ ! -e "$marker" ]] || exit 0
fi

command -v gh > /dev/null 2>&1 || skip "gh is not installed."
gh auth token > /dev/null 2>&1 || skip "gh is not logged in (run: gh auth login)."
git remote get-url origin > /dev/null 2>&1 || skip "there is no origin remote yet."
repo="$(gh repo view --json nameWithOwner --jq .nameWithOwner 2> /dev/null)" \
  || skip "could not reach GitHub, or origin is not a GitHub repository."
admin="$(gh api "repos/$repo" --jq .permissions.admin 2> /dev/null)" \
  || skip "could not read the permissions on $repo."

if [[ "$admin" != true ]]; then
  # Not an admin: nothing here can work, so do not ask again on every entry.
  echo "no-admin" > "$marker"
  skip "you are not an admin of $repo, so it was not set up; an admin can run: just setup-github"
fi

# 1. Ensure Marketplace / HACS repository metadata (description, issues, topics).
existing_desc="$(gh repo view "$repo" --json description --jq .description 2> /dev/null || true)"
if [[ -z "$existing_desc" ]]; then
  gh repo edit "$repo" \
    --description "$DEFAULT_DESCRIPTION" \
    --enable-issues \
    --add-topic "$REQUIRED_TOPICS" > /dev/null
else
  gh repo edit "$repo" \
    --enable-issues \
    --add-topic "$REQUIRED_TOPICS" > /dev/null
fi

# 2. Keep the repository's default token permissions as they are; the PUT sets both fields.
current="$(gh api "repos/$repo/actions/permissions/workflow" --jq .default_workflow_permissions 2> /dev/null)" || current="read"
case "$current" in read | write) ;; *) current="read" ;; esac

gh api -X PUT "repos/$repo/actions/permissions/workflow" \
  -f default_workflow_permissions="$current" -F can_approve_pull_request_reviews=true > /dev/null

# 3. Ensure issue automation labels exist if the workflow is present.
if [[ -f .github/workflows/implement-issue.yml ]]; then
  gh label create ready-to-implement --color 0e8a16 --force \
    --description "Ask the agent to assess and implement this issue" > /dev/null
  gh label create no-agent --color 6e7781 --force \
    --description "Keep the agent off this issue" > /dev/null
fi

echo "done" > "$marker"
say "set up $repo: Marketplace metadata (description, topics, issues) and workflow PR permissions configured."
if [[ -f .github/workflows/implement-issue.yml ]]; then
  say "labels ready-to-implement and no-agent ensured. Optional for issue agent: gh secret set CLAUDE_CODE_OAUTH_TOKEN"
fi
