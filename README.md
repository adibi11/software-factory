# Local Software Factory

The scheduler turns open GitHub issues labeled `agent-ready` into validated draft pull requests. A trusted operator configures the repositories, editable paths, tool images and validation commands. The default invocation is an offline configuration preview.

## Install on a Mac mini

Use a dedicated, logged-in macOS account, Python 3.11 or later, Git, GitHub CLI and a current Docker Desktop with Linux containers and isolated bridge gateway mode. Keep Docker running and allow file sharing for the factory checkout and state directory. Linux and WSL2 can use the same Python entry point with a local Docker Engine. Store the state directory on a local POSIX filesystem.

```sh
brew install python git gh
brew install --cask docker
# Start Docker Desktop and wait for its engine to be ready.
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
cp config/config.example.yaml config/config.yaml
python -m unittest discover -s tests -v
software-factory --config config/config.yaml --dry-run
```

Run these commands from the factory checkout. Install the editable package as the service user. The public example uses placeholder images, repository and check commands. Dry-run loads the instructions and configuration without accessing GitHub, starting workers or writing state.

## Credentials and runtime images

Authenticate the host with `gh auth login --hostname github.com --git-protocol https --web` and check `gh auth status`. For unattended use, verify the login is available to the same user under launchd. The factory supplies the GitHub CLI credential helper to its private Git subprocesses. Use a dedicated account or fine-grained token limited to selected repositories, with issue read, contents write and pull request write access. Only trusted maintainers should be able to apply the approval label. [GitHub CLI authentication](https://cli.github.com/manual/gh_auth_login)

The agent uses Codex CLI inside a Linux image. Select a tested CLI version that supports `exec --json --ephemeral --skip-git-repo-check` and custom Responses API providers. Build the image using a concrete version, for example from a matching local CLI installation.

```sh
docker build -f Dockerfile.agent --build-arg CODEX_VERSION="$(codex --version | awk '{print $NF}')" -t local/factory-codex:1 .
docker pull python:3.13-alpine
```

Authentication is automatic. A nonempty `OPENAI_API_KEY` in the service environment takes priority. Otherwise the factory uses the active login from the service user's `CODEX_HOME` (default `~/.codex`). Both modes run the same containerized `codex exec`. A rejected API key surfaces an error under the selected account.

For session fallback, install the host Codex CLI and run `codex login status` as the user that will run the scheduler. An existing ChatGPT login is sufficient. If signed out, run `codex login` interactively once. The adapter supports the Codex JSON credential file and the direct macOS Keychain store. Managed, ephemeral and other keyring backends are outside this adapter's scope. The host asks `codex app-server` to refresh a session approaching expiry before a job. Choose a model available through the selected account. [Codex authentication](https://developers.openai.com/codex/auth/)

Only the trusted relay receives the selected API key or the active session's access token and account ID. The host retains the refresh token and credential store. Docker administrators can inspect relay credentials. The task container has its own temporary home.

Prebuild each product's Linux test image with its toolchain, locked dependencies, required executables and scripts. Keep images free of credentials and production configuration. The checkout is mounted at `/work`, so install dependencies outside that mount or copy them in during a configured check. Each command gets a fresh container, sharing the candidate directory and the disposable database for that attempt. Pin trusted images by digest in deployment configuration. The bundled relay uses the `python:3.13-alpine` tag.

## Add a product

Add an entry under `repositories` in the private YAML. Use the canonical GitHub `owner/name`, a narrow `allowed_paths` list, a `test_image` and ordered, named validation argument arrays. Patterns follow Python `fnmatchcase`, where `*` spans directory separators. List actual build, lint, unit and integration commands for the product. Keep these commands in operator-owned configuration. A checked-in script can run several dependent steps. The agent reads product instructions from the checkout. The issue body supplies acceptance criteria and references. Referenced links are passed as text.

For database products set `postgres_image: postgres:16-alpine`, then add the product's migration, RLS, targeted failure and concurrency commands to `validation`. Each validation attempt starts an empty PostgreSQL instance with loopback-only networking. Checks receive a disposable `DATABASE_URL`. Migration checks may use its administrator account. Policy tests must switch to a non-owner application role and assert both permitted and denied operations. Build the test image with application drivers and migration tools. Configure the product to use this URL. Worker count, poll interval, model, reasoning effort, per-command timeout and maximum **additional** correction attempts are configurable.

## Execution and recovery

1. A single scheduler holds an exclusive state-directory lock. Discovery paginates GitHub issues and inserts unique normalized repository/number pairs into SQLite. A synchronized queue feeds a bounded worker pool. Claims are conditional database updates.
2. The worker rechecks approval, fetches the current remote default branch into a task-private bare repository, then creates a linked worktree and a new branch. The service needs no local product checkout. Codex receives the four factory instruction files and issue context on stdin.
3. Codex runs in a non-root, capability-dropped container. It can edit the worktree and read its private Git metadata. Its internal network connects to the per-task inference relay. Validation uses a fresh checkout of the **staged candidate**, including new files and excluding ignored build artifacts. Each failed check can trigger a bounded correction with captured diagnostics.
4. The host checks paths, file modes, diff whitespace, binary content and common credential signatures. It rechecks approval before push and before opening the draft. The push requires a previously absent remote branch. A successful draft links the issue, summarizes implementation and lists checks. The factory records the PR URL, then removes the successful worktree. It never merges.
5. SIGINT or SIGTERM stops admission, cancels active subprocess groups and cleans up task containers. Queued work survives. After an abrupt stop, startup removes labeled Docker resources for interrupted tasks and marks those tasks blocked for inspection. A task that might already have pushed or created a PR requires reconciliation. A blocked issue stays blocked across polls.

Private task files live under `STATE/tasks/owner/repository/number/`. Review `execution.log`, the preserved worktree and bare repository, the remote task branch and any draft before taking further action. SQLite records terminal errors or PR URLs.

```sh
sqlite3 ~/.local/state/software-factory/tasks.sqlite \
  'SELECT repo,number,state,detail FROM tasks ORDER BY updated DESC;'
```

Resolve an ambiguous publication manually. After resolving the cause of a blocked task, submit a new approved issue referencing the old one for a fresh execution. Keep the old task for audit. A renamed or transferred repository requires operator reconciliation because task identity uses its normalized full name.

## Continuous operation on macOS

Live processing requires both `live_enabled: true` and `--live`. **Enable these only after explicit approval.** A foreground single-poll run is `software-factory --config config/config.yaml --live --once`. Omitting `--once` polls every 15 seconds by default. Configure one state directory per installation and one installation per repository set.

For a logged-in Mac mini, save the following as a private executable wrapper, e.g. `/Users/yourname/bin/run-factory`. Replace the absolute paths and ensure the host Codex CLI is on this wrapper's PATH for session fallback. To supply an optional API key, use Keychain Access to create a generic password with service `software-factory-openai` and account matching your macOS user. Leave this entry absent to use the existing Codex login. Set `CODEX_HOME` in the wrapper if your login uses a custom location.

```sh
#!/bin/sh
set -eu
umask 077
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
if [ -z "${OPENAI_API_KEY:-}" ]; then
  if OPENAI_API_KEY=$(/usr/bin/security find-generic-password -a "$(/usr/bin/id -un)" -s software-factory-openai -w 2>/dev/null); then
    export OPENAI_API_KEY
  else
    status=$?
    [ "$status" -eq 44 ] || exit "$status"
    unset OPENAI_API_KEY
  fi
fi
exec /Users/yourname/software-factory/.venv/bin/software-factory \
  --config /Users/yourname/software-factory/config/config.yaml --live
```

After approval, save the following as `~/Library/LaunchAgents/local.software-factory.plist`. Replace `yourname` throughout. Set the wrapper mode to 700. Create the two log files privately before loading the service.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>local.software-factory</string>
  <key>ProgramArguments</key><array><string>/Users/yourname/bin/run-factory</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>/Users/yourname/Library/Logs/software-factory.out.log</string>
  <key>StandardErrorPath</key><string>/Users/yourname/Library/Logs/software-factory.err.log</string>
</dict></plist>
```

```sh
umask 077
touch ~/Library/Logs/software-factory.{out,err}.log
chmod 700 ~/bin/run-factory
plutil -lint ~/Library/LaunchAgents/local.software-factory.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/local.software-factory.plist
launchctl print "gui/$(id -u)/local.software-factory"
# Stop and unload
launchctl bootout "gui/$(id -u)/local.software-factory"
```

Keep the machine awake, the user session active and the engine accessible. A LaunchAgent runs within the logged-in user's session. [Apple service management](https://developer.apple.com/documentation/servicemanagement)

## Verification and limits

The offline suite uses actual Git fetches, worktrees, staging, commits, pushes, subprocesses and SQLite. GitHub replies, the model executable and Docker invocations are simulated. The tests exercise duplicate discovery, concurrent claims, recovery, latest-base checkout, prompt assembly, bounded repairs, revoked approval, path/content review, draft publication and uncertain responses. A live Docker Desktop, PostgreSQL, Codex and GitHub acceptance run on the deployment Mac is still required before unattended use.

The approval label authorizes potentially expensive code execution. Treat Docker, trusted images, the host account, the four instruction files and private YAML as part of the trusted computing base. Keep production services and secrets out of all mounts, images and repository history. Run validated Docker networking on a dedicated host. Candidate commands get no external network route. The agent can send repository content or consume inference budget through its relay. Model output, including draft summaries, needs human review. [Docker internal networking](https://docs.docker.com/reference/cli/docker/network/create/)

The file allowlist and secret signatures are deliberately conservative and incomplete. Binary changes, changed symlinks, submodules and CI workflow edits require manual handling. Repository tests can be weakened by a patch. Review changes to tests alongside implementation. Approval checks and remote writes span separate API calls, so label removal can race publication. GitHub.com, a single local scheduler, and source trees supported by ordinary Git checkout are the MVP scope.

Task history, logs, local Git objects and failed worktrees accumulate and may contain sensitive source or diagnostics. Restrict the state directory to the service account, monitor disk space, rotate logs and archive reconciled tasks. A failed infrastructure cleanup may leave containers or networks carrying the `factory.task` label. Inspect them with Docker before resuming that task. Filesystem and database size depend on the configured workload.
