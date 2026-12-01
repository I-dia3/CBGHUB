"""Write the OpenAPI contract snapshot: ``python -m app.openapi_export [path]``.

The committed ``server/openapi.json`` is the v1 contract: pytest fails on
drift, and the web apps generate their TypeScript types from it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

DEFAULT = Path(__file__).resolve().parents[1] / "openapi.json"


def build_schema() -> dict[str, Any]:
    from app.config import Settings
    from app.main import create_app

    # Schema generation needs no DB connection; dev settings, so no test hooks.
    app = create_app(Settings(_env_file=None, cbg_env="dev"))
    return app.openapi()


def render(schema: dict[str, Any]) -> str:
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    out = Path(argv[1]) if len(argv) > 1 else DEFAULT
    out.write_text(render(build_schema()), encoding="utf-8", newline="\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
