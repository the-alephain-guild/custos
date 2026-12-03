#!/bin/sh
set -euC

custos_dir=$(CDPATH='' cd "$(dirname "$0")/../.." && pwd)
runtime=${PLAN43_CANDIDATE_RUNTIME:?fixed Custos runtime virtual environment required}
deps=${PLAN43_FIXTURE_TEST_DEPS:?Python 3.12 test dependencies required}
export PYTHONPATH="$custos_dir/src:$runtime/lib/python3.12/site-packages:$custos_dir:$deps"

if [ -n "${PLAN43_NATIVE_HANDOFF_STAGE:-}" ]; then
    exec "$runtime/bin/python" -B -m tests.integration.plan43_handoff_source_fixture \
        "$PLAN43_NATIVE_HANDOFF_STAGE" "${PLAN43_NATIVE_HANDOFF_DIRECTORY:?handoff directory required}"
fi

exec env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy \
    "$runtime/bin/python" -B -c '
import sys
from pathlib import Path
import custos
import nautilus_trader
import tests.integration.platform_process_fence_worker
import pytest

assert Path(nautilus_trader.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
assert Path(custos.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve() / "src")
raise SystemExit(pytest.main(sys.argv[2:]))
' "$custos_dir" -c "$custos_dir/pyproject.toml" -q -s \
    "$custos_dir/tests/integration/plan43_native_mode_fixture.py" \
    > "${PLAN43_NATIVE_FIXTURE_LOG:?new fixture log required}" 2>&1
