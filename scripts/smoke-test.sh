#!/usr/bin/env bash
# Runtime smoke tests for a built composer image.
#
#   Usage: scripts/smoke-test.sh <image-ref>
#
# Runs the actual image and fails (non-zero) if it is broken, so CI and the
# Release workflow can gate the Docker Hub push on it. Must be run from the repo
# root (reads ./release-manifest.json to assert the image reports the expected version).
set -euo pipefail

IMAGE="${1:?usage: smoke-test.sh <image-ref>}"
run() { docker run --rm "$IMAGE" "$@"; }

echo "==> Smoke-testing image: $IMAGE"

# 1. --version prints and matches the repo release manifest.
expected="$(python3 -c 'import json; print(json.load(open("release-manifest.json"))["version"])')"
actual="$(run --version | awk '{print $NF}' | tr -d '[:space:]')"
echo "    version: image='$actual' file='$expected'"
[ "$actual" = "$expected" ] || { echo "::error::image version '$actual' != release-manifest.json '$expected'"; exit 1; }

# 2. --help exposes the key CLI flags.
help="$(run --help)"
for flag in --down --purge --volumes --build --force --status-file; do
  echo "$help" | grep -q -- "$flag" || { echo "::error::--help is missing '$flag'"; exit 1; }
done
echo "$help" | grep -q -- "run " || { echo "::error::--help is missing the 'run' subcommand"; exit 1; }
echo "$help" | grep -q -- "restart " || { echo "::error::--help is missing the 'restart' subcommand"; exit 1; }
echo "$help" | grep -q -- "agent watch " || { echo "::error::--help is missing the 'agent watch' subcommand"; exit 1; }
for subcommand in run restart update pull stop check log; do
  run "$subcommand" --help >/dev/null || {
    echo "::error::'$subcommand --help' failed"
    exit 1
  }
done
for group_command in "update self" "self update" "agent check" "agent update" "agent restart" "agent off" "agent watch" "agent run" "agent enable" "executor run" "executor enable" "dlux check" "dlux update" "dlux rollback" "dlux channel" "relay list" "relay approve"; do
  read -r first second <<< "$group_command"
  run "$first" "$second" --help >/dev/null || {
    echo "::error::'$group_command --help' failed"
    exit 1
  }
done
run -r --help >/dev/null || { echo "::error::'-r --help' restart alias failed"; exit 1; }
echo "    help: all expected flags present"

# 3. Bundled tooling is present and runnable inside the image.
docker run --rm --entrypoint docker "$IMAGE" --version >/dev/null
docker run --rm --entrypoint docker "$IMAGE" compose version >/dev/null
echo "    tooling: docker, docker compose runnable"
docker run --rm --entrypoint python "$IMAGE" -c '
import importlib.util, sys
sys.exit("pip is installed in the image" if importlib.util.find_spec("pip") else 0)
'
echo "    tooling: no pip in the final image"

# 3a. Every module loads in this image. Many load only when a command needs them,
# so the help texts above would not notice one that is missing or broken.
docker run --rm --read-only --cap-drop ALL --entrypoint python "$IMAGE" -c '
import importlib, pkgutil
import composer

names = [m.name for m in pkgutil.walk_packages(composer.__path__, "composer.") if m.name != "composer.__main__"]
for name in names:
    importlib.import_module(name)
print(f"    modules: {len(names)} load")
' || { echo "::error::a module does not load inside the image"; exit 1; }

# 3b. The egress relay's sealed secrets work in this image: the shared fixture (sealed
# by DjangoLux's sender) opens with the fixture key, and a fresh agent key is created.
docker run --rm --entrypoint python \
  -v "$PWD/tests/fixtures:/fixtures:ro" "$IMAGE" -c '
import base64, json, tempfile
from pathlib import Path
from composer.relay import KeyStore

fixture = json.loads(Path("/fixtures/relay_sealed.json").read_text())
store = KeyStore(Path(tempfile.mkdtemp()) / "keys.json")
assert store.public_document()["key_id"] == store.current_id
store._keys = {fixture["key_id"]: base64.b64decode(fixture["private_key"])}
store.current_id = fixture["key_id"]
assert store.open(fixture["sealed"], fixture["operation_id"], fixture["op"]) == fixture["secret"]
' || { echo "::error::relay sealed-secret crypto failed inside the image"; exit 1; }
echo "    relay: sealed secrets open inside the image"

# 4. Runtime overrides and Compose config must work with a read-only project,
# read-only image filesystem, no Linux capabilities, and writable /tmp only.
docker run --rm --read-only --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --tmpfs /tmp \
  -v "$PWD/tests/fixtures:/workspace:ro" \
  -w /workspace \
  --entrypoint python "$IMAGE" -c '
from pathlib import Path
from composer.launcher import DockerComposeLauncher

launcher = DockerComposeLauncher()
launcher.services = ["web"]
launcher.active_compose_files = ["read-only-compose.yml"]
assert launcher.sync_runtime_compose_override(), launcher.last_runtime_diagnostic
override = launcher.compose_runtime_override
assert override is not None and override.parent == Path("/tmp")
assert override.exists()
ok, out, err = launcher.run_docker_compose(["config"])
assert ok, err or out
assert "COMPOSER_VERSION" in out
assert "/workspace/data" in out
launcher.remove_runtime_compose_override()
assert not override.exists()
'
echo "    runtime override: merged from /tmp with read-only project and zero capabilities"

# 5. A resident updater can consume wrapper-inherited secrets without opening
# the project file again; missing declared keys remain a hard failure.
docker run --rm \
  -e COMPOSER_INHERITED_SECRET_KEYS=POSTGRES_PASSWORD,OPTIONAL_EMPTY \
  -e POSTGRES_PASSWORD=smoke-secret \
  -e OPTIONAL_EMPTY= \
  --entrypoint python "$IMAGE" -c '
from composer.launcher import DockerComposeLauncher

launcher = DockerComposeLauncher()
launcher.active_compose_files = ["compose.yml"]
launcher.required_compose_vars = lambda: set()
launcher.plaintext_env_candidates = lambda: (_ for _ in ()).throw(
    AssertionError("resident updater reopened the project secrets file")
)
ok, error = launcher.resolve_secrets()
assert ok, error
assert launcher.secrets_source == "inherited launcher environment"
'
echo "    secrets: inherited resident environment accepted without project-file access"

# 6. Dedicated lifecycle commands must target only composer-agent. A candidate is
# newer than any published release, so `agent update` has nothing to pin and must
# leave the running container as it is: the pair moves only through its pin.
agent_compose="$PWD/tests/fixtures/agent-lifecycle-compose.yml"
agent_lifecycle() {
  docker run --rm \
    -e COMPOSER_INHERITED_SECRET_KEYS=SMOKE_VALUE \
    -e SMOKE_VALUE=smoke \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v "$PWD/tests/fixtures:/workspace:ro" \
    -w /workspace \
    "$IMAGE" "$@" -f agent-lifecycle-compose.yml
}
cleanup_agent_lifecycle() {
  docker compose -f "$agent_compose" down >/dev/null 2>&1 || true
}
trap cleanup_agent_lifecycle EXIT
docker compose -f "$agent_compose" up -d >/dev/null
before="$(docker compose -f "$agent_compose" ps -q composer-agent)"
agent_lifecycle agent update
after="$(docker compose -f "$agent_compose" ps -q composer-agent)"
[ -n "$before" ] && [ "$before" = "$after" ] || {
  echo "::error::agent update with nothing to pin replaced composer-agent ($before -> $after)"
  exit 1
}
agent_lifecycle agent restart
agent_lifecycle agent off
running="$(docker compose -f "$agent_compose" ps --status running --services)"
[ -z "$running" ] || { echo "::error::agent off left services running: $running"; exit 1; }
cleanup_agent_lifecycle
trap - EXIT
echo "    agent lifecycle: update, restart, and off target composer-agent only"

# 7. `./start.sh update self` through the real wrapper, without COMPOSER_SELF_IMAGE,
# which skips the pin step (how the 1.11.0b1 live proof missed that its launcher
# refused wrapper 7's `update self --pin`). A shim in front of docker serves this
# image as the channel tag and never pulls. Resolving the pin may need GitHub and
# the registry, so the run need not end in a pin, but the launcher must take the
# command: no usage line and no exit 2 from the pin step.
wrapper_project="$(mktemp -d "${TMPDIR:-/tmp}/composer-smoke-wrapper.XXXXXX")"
wrapper_shim="$(mktemp -d "${TMPDIR:-/tmp}/composer-smoke-shim.XXXXXX")"
cp start.sh "$wrapper_project/start.sh"
cat > "$wrapper_shim/docker" <<'SHIM'
#!/usr/bin/env bash
args=()
for arg in "$@"; do
  case "$arg" in
    debeski/composer:latest|debeski/composer:beta) args+=("$SMOKE_IMAGE") ;;
    *) args+=("$arg") ;;
  esac
done
[ "${args[0]}" = pull ] && exit 0
if [ "${args[0]}" = run ] && [[ " ${args[*]} " == *" update self --pin "* ]]; then
  status=0
  "$SMOKE_REAL_DOCKER" "${args[@]}" || status=$?
  echo "$status" > "$SMOKE_PIN_STATUS"
  exit "$status"
fi
exec "$SMOKE_REAL_DOCKER" "${args[@]}"
SHIM
chmod +x "$wrapper_shim/docker"
wrapper_status=0
wrapper_output="$(
  env -u COMPOSER_SELF_IMAGE \
    PATH="$wrapper_shim:$PATH" \
    SMOKE_IMAGE="$IMAGE" \
    SMOKE_REAL_DOCKER="$(command -v docker)" \
    SMOKE_PIN_STATUS="$wrapper_shim/pin-status" \
    bash "$wrapper_project/start.sh" update self 2>&1
)" || wrapper_status=$?
if echo "$wrapper_output" | grep -q "Usage: composer update self"; then
  echo "$wrapper_output"
  echo "::error::the launcher refused wrapper 7's 'update self --pin' with its usage line"
  exit 1
fi
[ -s "$wrapper_shim/pin-status" ] || {
  echo "$wrapper_output"
  echo "::error::'./start.sh update self' never ran the pin step (is the image-pin label missing?)"
  exit 1
}
pin_status="$(cat "$wrapper_shim/pin-status")"
[ "$pin_status" != 2 ] || {
  echo "$wrapper_output"
  echo "::error::'update self --pin' exited 2 (usage error)"
  exit 1
}
if [ "$wrapper_status" -eq 0 ]; then
  echo "    update self: the real wrapper path pins or keeps the deployer (exit 0)"
else
  echo "$wrapper_output" | tail -3
  echo "    update self: the launcher took 'update self --pin' (pin step exit $pin_status, no signed release reachable)"
fi

echo "==> All runtime smoke tests passed"
