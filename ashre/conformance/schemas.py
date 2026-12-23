"""The published JSON Schemas (``spec/schemas/*.schema.json``) for validating what a vendor sends.

Schemas are read from ``$ASHRE_SCHEMA_DIR`` or the repository's ``spec/schemas``; when neither exists
(e.g. an installed wheel) they are generated from ``ashre.protocol.models``, which is what the spec
files are exported from (``scripts/export_schemas.py``).
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from ..protocol import models

_REPO_SCHEMAS = Path(__file__).resolve().parents[2] / "spec" / "schemas"


def schema_dir() -> Path | None:
    """Where the published schema files live, if available."""
    env = os.environ.get("ASHRE_SCHEMA_DIR")
    for candidate in ([Path(env)] if env else []) + [_REPO_SCHEMAS]:
        if (candidate / "index.json").is_file():
            return candidate
    return None


class Schemas:
    """Loads schemas by model name and validates instances against them."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory if directory is not None else schema_dir()
        self.source = str(self.directory) if self.directory else "ashre.protocol.models"
        self._validators: dict[str, Draft202012Validator] = {}

    @lru_cache(maxsize=None)
    def schema(self, name: str) -> dict[str, Any]:
        """The full schema document for model ``name`` (e.g. ``"Quote"``)."""
        if self.directory is not None:
            path = self.directory / f"{name}.schema.json"
            if path.is_file():
                return json.loads(path.read_text(encoding="utf-8"))
        model = getattr(models, name)
        return model.model_json_schema()

    def tool_schema(self, name: str) -> dict[str, Any]:
        """The schema as ``tools/list`` must publish it: without ``$schema``, ``$id`` and ``x-ashre-*``."""
        return {k: v for k, v in self.schema(name).items()
                if k not in ("$schema", "$id") and not k.startswith("x-ashre-")}

    def errors(self, name: str, instance: Any, limit: int = 5) -> list[str]:
        """Validation problems of ``instance`` against model ``name`` (empty when valid)."""
        validator = self._validators.get(name)
        if validator is None:
            validator = self._validators[name] = Draft202012Validator(self.schema(name))
        out = []
        for err in validator.iter_errors(instance):
            where = "/".join(str(p) for p in err.absolute_path) or "$"
            out.append(f"{name} {where}: {err.message[:160]}")
            if len(out) >= limit:
                break
        return out
