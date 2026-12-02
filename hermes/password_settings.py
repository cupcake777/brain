"""Persist changes to the browser password in the service's environment file."""

from __future__ import annotations

import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile


def save_login_password(sync_root: Path, password: str) -> None:
    configured_path = os.environ.get("HERMES_ENV_FILE")
    if configured_path:
        env_path = Path(configured_path)
    else:
        sync_parent = sync_root.resolve().parent
        candidates = (
            sync_parent / ".secrets" / "hermes-serve.env",
            Path.cwd().parent / ".secrets" / "hermes-serve.env",
            sync_parent / ".env",
        )
        env_path = next((path for path in candidates if path.is_file()), candidates[-1])
    env_path = env_path.resolve()

    # Keep a single EnvironmentFile assignment even for spaces or punctuation.
    # Double-quote escapes also make the value literal when read by a shell.
    value = password
    if not re.fullmatch(r"[a-zA-Z0-9_.@+-]+", value):
        value = '"' + re.sub(r'([\\"`$])', r'\\\1', value) + '"'
    contents = env_path.read_text(encoding="utf-8")
    contents, changed = re.subn(
        r"(?m)^([ \t]*HERMES_PASSWORD[ \t]*=)[^\n]*",
        lambda match: match[1] + value,
        contents,
    )
    if changed != 1:
        raise OSError("Expected one HERMES_PASSWORD assignment")

    temp_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=env_path.parent, delete=False) as temp:
            temp_path = Path(temp.name)
            temp.write(contents)
            temp.flush()
            os.fsync(temp.fileno())
        temp_path.replace(env_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
