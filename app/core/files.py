"""Safe handling of user-supplied document filenames."""

import re
from pathlib import Path

from app.config import RAW_DOCS_DIR

_SAFE_NAME = re.compile(r"\w[\w .()\-]{0,149}")


def safe_document_path(filename: str, base_dir: Path = RAW_DOCS_DIR) -> Path:
    """Return the path for a plain filename inside base_dir, or raise ValueError."""
    name = filename or ""
    if not _SAFE_NAME.fullmatch(name) or name.endswith((".", " ")):
        raise ValueError(
            "Invalid filename. Use letters, numbers, spaces, dots, dashes, underscores or brackets, with no folders."
        )
    target = (base_dir / name).resolve()
    if target.parent != base_dir.resolve():
        raise ValueError("Invalid filename.")
    return target
