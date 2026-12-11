# SPDX-License-Identifier: Apache-2.0

import json
import subprocess
import sys

import pytest

pytestmark = pytest.mark.slow


@pytest.mark.parametrize(
    "prelude, marker",
    [
        ('print("hello from config", flush=True)', b"hello from config"),
        ('import os; os.system("echo hello from subprocess")', b"hello from subprocess"),
    ],
    ids=["print", "subprocess"],
)
def test_project_stdout_does_not_corrupt_rpc_stream(
    copy_to_temp_path, prelude: str, marker: bytes
) -> None:
    project = copy_to_temp_path("examples/sushi")[0]
    config = project / "config.py"
    config.write_text(prelude + "\n" + config.read_text())

    workspace = [{"uri": project.as_uri(), "name": "sushi"}]
    params = {"processId": None, "rootUri": None, "capabilities": {}, "workspaceFolders": workspace}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params})

    # The server handles initialize, then exits when stdin closes.
    result = subprocess.run(
        [sys.executable, "-m", "sqlmesh.lsp.main"],
        input=f"Content-Length: {len(body)}\r\n\r\n{body}".encode(),
        capture_output=True,
        timeout=60,
    )

    assert result.stdout.startswith(b"Content-Length:"), (
        result.stdout[:200],
        result.stderr[-2000:],
    )
    # The prelude must have run, and its output must reach stderr only.
    assert marker in result.stderr, result.stderr[-2000:]
    assert marker not in result.stdout, result.stdout[:2000]
