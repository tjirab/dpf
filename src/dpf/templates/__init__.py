"""Jinja2 template rendering helper for dpf providers."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined


@lru_cache(maxsize=1)
def _get_env() -> Environment:
    return Environment(
        loader=PackageLoader("dpf", "templates"),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )


def render_template(template_name: str, **context: Any) -> str:
    """Render a package template with strict undefined variable checking."""
    return _get_env().get_template(template_name).render(**context)
