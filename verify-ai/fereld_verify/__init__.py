"""Release checks for AI assistants, without the rest of Fereld."""
from .ai_reliability import load_ai_suite, render_ai_verification_report, verify_ai_suite

__all__ = ["load_ai_suite", "render_ai_verification_report", "verify_ai_suite"]
__version__ = "1.12.0"
