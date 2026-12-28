"""MoniDoctor health checks, fail-closed SecretRedactor, and RAM bugreport bundles."""
from backend.diagnostics.collector import (
    build_github_issue_url,
    build_summary_markdown,
    collect_server_bundle,
    slice_log_text,
)
from backend.diagnostics.doctor import classify_error_category, run_moni_doctor
from backend.diagnostics.redactor import SecretRedactor, shannon_entropy
from backend.diagnostics.routes import diagnostics_router

__all__ = [
    "SecretRedactor",
    "build_github_issue_url",
    "build_summary_markdown",
    "classify_error_category",
    "collect_server_bundle",
    "diagnostics_router",
    "run_moni_doctor",
    "shannon_entropy",
    "slice_log_text",
]
