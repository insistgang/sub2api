#!/bin/sh
set -eu

repo_root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$repo_root"

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  printf 'docker compose logging test skipped: docker compose is unavailable\n'
  exit 0
fi

temporary_directory=$(mktemp -d "${TMPDIR:-/tmp}/sub2api-compose-logging.XXXXXX")
cleanup() {
  rm -rf "$temporary_directory"
}
trap cleanup EXIT HUP INT TERM

fake_env="$temporary_directory/test.env"
cat > "$fake_env" <<'EOF'
POSTGRES_PASSWORD=compose-test-password
DATABASE_HOST=database.example.invalid
DATABASE_PASSWORD=compose-test-password
REDIS_HOST=redis.example.invalid
EOF

for compose_file in \
  deploy/docker-compose.yml \
  deploy/docker-compose.local.yml \
  deploy/docker-compose.standalone.yml \
  deploy/docker-compose.dev.yml
do
  resolved_config="$temporary_directory/$(basename "$compose_file").json"
  docker compose --env-file "$fake_env" -f "$compose_file" config --format json > "$resolved_config"

  python3 - "$compose_file" "$resolved_config" <<'PY'
import json
import sys

compose_file, config_path = sys.argv[1:]
with open(config_path, encoding="utf-8") as config_file:
    services = json.load(config_file).get("services", {})

expected_services = {"sub2api"}
if compose_file.endswith(("docker-compose.yml", "docker-compose.local.yml", "docker-compose.dev.yml")):
    expected_services.update({"postgres", "redis"})

missing = expected_services - services.keys()
if missing:
    raise SystemExit(f"{compose_file} is missing expected services: {', '.join(sorted(missing))}")

for service_name in sorted(expected_services):
    service = services[service_name]
    logging = service.get("logging", {})
    options = logging.get("options", {})
    if logging.get("driver") != "json-file":
        raise SystemExit(f"{compose_file}: {service_name} must use the json-file logging driver")
    if options.get("max-size") != "10m":
        raise SystemExit(f"{compose_file}: {service_name} must set logging max-size to the string 10m")
    if options.get("max-file") != "3":
        raise SystemExit(f"{compose_file}: {service_name} must set logging max-file to the string 3")
PY
done

printf 'docker compose logging test passed\n'
