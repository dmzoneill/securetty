#!/usr/bin/env bash
set -euo pipefail

# Super-linter runs in an Alpine (musl) container with Python 3.14 and does not install project
# dependencies, so pylint reports E0401 for third-party imports. Install the dispatcher's
# requirements plus PyYAML (imported lazily by workflows.py; optional in the dispatcher image),
# as musllinux wheels for that interpreter, into the runner temp directory that
# super-linter mounts as /github/home, and point PYTHONPATH there (same approach as
# dmzoneill/dmzoneill .github/workflows/main.yml "Install Python packages for pylint").
lint_deps="${RUNNER_TEMP:-/tmp}/_github_home/lint-deps"
if [[ -f dispatcher/requirements.txt ]]; then
	python3 -m pip install --disable-pip-version-check --quiet --target "$lint_deps" \
		--platform musllinux_1_2_x86_64 --platform musllinux_1_1_x86_64 \
		--python-version 3.14 --implementation cp --only-binary=:all: \
		-r dispatcher/requirements.txt pyyaml >&2
	if [[ -n "${GITHUB_ENV:-}" ]]; then
		echo "PYTHONPATH=/github/home/lint-deps" >>"$GITHUB_ENV"
	fi
fi

# Output exit code 0 for dispatch.yaml 'exit $(./checks.sh)'
echo "0"
