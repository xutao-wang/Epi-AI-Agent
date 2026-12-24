from __future__ import annotations

import pytest

from tools.execution_policy import validate_generated_code


def test_validate_generated_code_blocks_matplotlib_backend_override() -> None:
    result = validate_generated_code("import matplotlib\nmatplotlib.use('MacOSX')")
    assert result.failure_code == "POLICY_BLOCKED"
    violation, = result.violations
    assert violation.rule_id == "PY_RENDERER_OVERRIDE"
    assert violation.operation == "matplotlib.use"
    assert violation.line == 2 and violation.correction


@pytest.mark.parametrize(
    ("code", "operation", "rule"),
    [
        (
            "import requests as client\nclient.get('https://example.test')",
            "import requests", "PY_NETWORK_ACCESS",
        ),
        (
            "from urllib import request\nrequest.urlopen('https://example.test')",
            "from urllib import request", "PY_NETWORK_ACCESS",
        ),
        (
            "import multiprocessing as mp\nmp.Process()",
            "import multiprocessing", "PY_PROCESS_CONTROL",
        ),
        (
            "from importlib import import_module\nimport_module('socket')",
            "from importlib import import_module", "PY_DYNAMIC_EXECUTION",
        ),
    ],
)
def test_validate_generated_code_blocks_disallowed_import_roots(
    code: str,
    operation: str,
    rule: str,
) -> None:
    result = validate_generated_code(code)
    assert result.failure_code == "POLICY_BLOCKED"
    violation, = result.violations
    assert violation.rule_id == rule
    assert violation.operation == operation
    assert violation.line == 1 and violation.correction
