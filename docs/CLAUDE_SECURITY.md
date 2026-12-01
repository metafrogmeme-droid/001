# Claude Security workflow

`.github/workflows/claude-security.yml` runs Anthropic's Claude Security
plugin on pull requests. It posts one comment review and fails the job on
any CRITICAL or HIGH finding (`fail_on: high`). Draft pull requests are not
scanned until they are marked ready for review. The job is skipped for
Dependabot on branches of this repository.

The action is
`anthropics/claude-plugins-official/plugins/claude-security`, pinned at
`d0d514288960e7a78e1a76e4a3ec694416458726` (v0.13.0). That action has a
proprietary licence and is referenced only; it is not copied or vendored
into this tree. Official docs:
https://github.com/anthropics/claude-plugins-official/blob/main/plugins/claude-security/CI.md

The workflow triggers on `pull_request` only, never `pull_request_target`.
Permissions are `actions: read`, `contents: read`, and
`pull-requests: write` (one comment; it never approves or requests
changes). Suggested patches and report artifacts are off.

## Before the job can run

1. GitHub Actions billing on this repository must be fixed first. While
   Actions is billing-locked, the workflow will not run even after this
   file lands on `main`.
2. The repository secret `ANTHROPIC_API_KEY` is Patrick's step. Add a key
   from its own Claude Console workspace, with a monthly spend limit. Do
   not reuse a key from another project. This repository is public: never
   put the key in the workflow file, a comment, or a pull request.

This workflow does not change branch protection. The job name
`claude-security` blocks a merge only once Patrick makes it a required
status check on `main`.
