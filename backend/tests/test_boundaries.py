"""Vendor SDKs are imported only in app.providers (CLAUDE.md Contract 5, RP-5).

Scans the source of every module under app/ except app/providers, so a new package is covered
the moment it is added. Indirect use (importing app.providers.llm) is allowed by design.
"""

import ast
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1] / "app"
PROVIDERS_DIR = APP_DIR / "providers"

# Top-level names (and dotted prefixes) of SDKs that only app.providers may import.
VENDOR_MODULES = (
    "groq",
    "langchain_groq",
    "langchain_google_genai",
    "langchain_ollama",
    "ollama",
    "google.genai",
    "ddgs",
    "tavily",
    "trafilatura",
    "fastembed",
)


def _is_vendor(module: str) -> bool:
    return any(module == v or module.startswith(f"{v}.") for v in VENDOR_MODULES)


def vendor_imports(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if _is_vendor(a.name)]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if _is_vendor(node.module):
                found.append(node.module)
            elif node.module == "google":
                found += [f"google.{a.name}" for a in node.names if _is_vendor(f"google.{a.name}")]
    return found


def _app_modules_outside_providers() -> list[Path]:
    return [p for p in APP_DIR.rglob("*.py") if PROVIDERS_DIR not in p.parents]


def test_vendor_sdks_only_in_providers() -> None:
    offenders = {
        str(path.relative_to(APP_DIR)): hits
        for path in _app_modules_outside_providers()
        if (hits := vendor_imports(path.read_text(encoding="utf-8")))
    }
    assert offenders == {}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import groq", ["groq"]),
        ("from langchain_groq import ChatGroq", ["langchain_groq"]),
        ("import google.genai as genai", ["google.genai"]),
        ("from google import genai", ["google.genai"]),
        ("from google.genai import types", ["google.genai"]),
        ("from app.providers.llm import get_llm", []),
        ("import langchain_core", []),
        ("from google.protobuf import message", []),
        ("from . import groq", []),
    ],
)
def test_vendor_import_detection(source: str, expected: list[str]) -> None:
    assert vendor_imports(source) == expected
