"""mvgen: compose Databricks metric views from shared dimension and measure definitions."""

from .core import MvgenError, Project, substitute
from .generate import GENERATED_MARKER, generate

__all__ = ["GENERATED_MARKER", "MvgenError", "Project", "generate", "substitute"]
__version__ = "0.1.0"
