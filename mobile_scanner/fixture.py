"""Optional reset receipt interface for apps with a controlled QA backend."""

import json
import subprocess
from pathlib import Path


def reset_with_receipts(program, run_id, attempt, app, fixture_file, context):
    request = {
        "run_id": run_id,
        "attempt_id": attempt,
        "app_id": app,
        "fixture_path": str(fixture_file.resolve()),
        "fixture_sha256": context["fixture_sha256"],
    }
    try:
        proc = subprocess.run(
            [str(Path(program).resolve(strict=True))],
            input=json.dumps(request).encode(),
            capture_output=True,
            timeout=60,
        )
        if proc.returncode:
            raise ValueError("FIXTURE_RESET_FAILED")
        reply = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("FIXTURE_RESET_UNAVAILABLE") from exc
    expected = {
        "run_id": run_id,
        "attempt_id": attempt,
        "app_id": app,
        "app_seed_sha256": context["fixture_sha256"],
        "mock_seed_sha256": context["fixture_sha256"],
        "consent_state": context["consent_state"],
    }
    if not isinstance(reply, dict) or any(reply.get(k) != v for k, v in expected.items()):
        raise ValueError("INVALID_RESET_RECEIPTS")
    return {
        "attempt_id": attempt,
        "observed_context": context,
        "app_seed_sha256": reply["app_seed_sha256"],
        "mock_seed_sha256": reply["mock_seed_sha256"],
    }
