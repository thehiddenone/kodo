#!/usr/bin/env bash
# Runs the tests of confined runs on Linux (test/test_confine_linux*.py) in Docker,
# on several distributions, as an ordinary user. See doc/COMMAND_SCREENING.md §5.3.
#
#   ./scripts/confine_linux_check.sh                 # all distributions
#   ./scripts/confine_linux_check.sh debian:12       # only the named images
#
# Each image runs three times:
#   1. without Docker's seccomp profile: bwrap works, but may not mount /proc,
#      so the confiner uses its fallback;
#   2. the same, and with /proc unmasked: the full set of options, as on a real host;
#   3. with Docker's defaults: bwrap cannot work, and the probe must say why.
#
# A container shares the kernel of the Docker host. It cannot show what the
# distribution's own kernel settings do, Ubuntu's AppArmor rule above all.
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$PATH:$HOME/.docker/bin"

if [ "$#" -gt 0 ]; then
    IMAGES=("$@")
else
    IMAGES=(ubuntu:22.04 ubuntu:24.04 debian:12 amazonlinux:2023 python:3.12)
fi

build() { # <base image> <tag>
    docker build -q --build-arg "BASE=$1" -t "$2" - >/dev/null <<'DOCKERFILE'
ARG BASE
FROM ghcr.io/astral-sh/uv:latest AS uv
FROM ${BASE}
COPY --from=uv /uv /usr/local/bin/uv
RUN if command -v apt-get >/dev/null; then \
        apt-get update -qq && \
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
            bubblewrap git ca-certificates >/dev/null; \
    else \
        dnf install -y -q bubblewrap git shadow-utils tar gzip; \
    fi
RUN useradd -m -u 1500 dev
USER dev
WORKDIR /home/dev
RUN uv python install 3.12 && uv venv -q -p 3.12 /home/dev/venv && \
    uv pip install -q -p /home/dev/venv/bin/python pytest pytest-asyncio psutil
DOCKERFILE
}

run() { # <tag> <docker options...> -- <command...>
    local tag="$1" options=()
    shift
    while [ "$1" != "--" ]; do
        options+=("$1")
        shift
    done
    shift
    docker run --rm --init --name "kodo-confine-check-$$" ${options[@]+"${options[@]}"} \
        -v "$PROJECT_ROOT:/kodo:ro" -w /kodo \
        -e PYTHONPATH=/kodo/src -e PYTHONDONTWRITEBYTECODE=1 -e KODO_CONFINE_REQUIRED=1 \
        "$tag" "$@"
}

# The suite's own options and conftest need every dependency of Kōdo.
PYTEST=(/home/dev/venv/bin/python -m pytest -q --noconftest -o addopts=
    -o asyncio_default_fixture_loop_scope=function -p no:cacheprovider
    test/test_confine_linux.py test/test_confine_linux_run.py)
OPEN=(--security-opt seccomp=unconfined --security-opt apparmor=unconfined)

PROBE='
import asyncio, pathlib, sys
from kodo.confine import LinuxConfiner
answer = asyncio.run(LinuxConfiner(pathlib.Path.home()).probe())
print(answer.reason or "confinement is available")
sys.exit(answer.available or "container" not in answer.reason)
'

failed=()
for image in "${IMAGES[@]}"; do
    tag="kodo-confine-check:$(printf '%s' "$image" | tr -c 'a-zA-Z0-9.' '-')"
    echo "=== $image: building"
    build "$image" "$tag"
    echo "=== $image: without a seccomp profile (inherited /proc)"
    run "$tag" "${OPEN[@]}" -- "${PYTEST[@]}" || failed+=("$image, inherited /proc")
    echo "=== $image: without a seccomp profile, /proc unmasked (all options)"
    run "$tag" "${OPEN[@]}" --security-opt systempaths=unconfined -- "${PYTEST[@]}" \
        || failed+=("$image, all options")
    echo "=== $image: Docker's defaults (must be reported as unavailable)"
    run "$tag" -- /home/dev/venv/bin/python -c "$PROBE" || failed+=("$image, defaults")
done

if [ "${#failed[@]}" -gt 0 ]; then
    printf 'FAILED: %s\n' "${failed[@]}"
    exit 1
fi
echo "All images passed."
