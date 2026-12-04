"""Shared, cross-cutting building blocks.

Modules may depend on ``shared``; ``shared`` never imports domain modules.
"""

from __future__ import annotations

__all__ = ["database", "exceptions", "money", "observability", "security"]
