"""Security contract: what the documentation promises must be what the code does.

These checks exist because a documented protection (the API key on MCP) was never implemented and nothing failed.
They read the repository, need no database, and cover code that does not exist yet: a new app without the key, an
open CORS policy or a documented setting that nothing reads fails here. Routes and Compose: test_sec_auth.py.
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "behive"
SETTING = re.compile(r"\b(?:BEHIVE|HIVE)_[A-Z0-9_]*[A-Z0-9]\b")

# Settings of programs outside this package that the documentation mentions. Never add a security setting here.
NOT_OURS = {
    "BEHIVE_XAI_BRIDGE_ALLOWED_EFFORT",  # read by the external model bridge
}


def _calls(name):
    """(file:line, call node) of every call to ``name`` in the package."""
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                func = node.func
                called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                if called == name:
                    yield f"{path.relative_to(ROOT)}:{node.lineno}", node


def _documents():
    files = [ROOT / n for n in (".env.example", "README.md", "SECURITY.md", "llms.txt")]
    for folder in ("docs", "integrations"):
        files += sorted((ROOT / folder).rglob("*.md"))
    return [f for f in files if f.is_file()]


def test_every_app_of_the_package_checks_the_key_for_all_its_routes():
    apps = list(_calls("FastAPI"))
    assert len(apps) >= 2, "the API and the MCP server"
    for where, call in apps:
        keywords = {k.arg: ast.unparse(k.value) for k in call.keywords}
        assert "verify_auth" in keywords.get("dependencies", ""), f"{where}: FastAPI() without the key check"
        source = (ROOT / where.rsplit(":", 1)[0]).read_text(encoding="utf-8")
        assert "add_middleware(ApiKeyMiddleware)" in source, f"{where}: mounts and plain routes need ApiKeyMiddleware"


def test_no_server_framework_without_the_key_check():
    """The check is known for FastAPI apps only: another kind of server needs its own check and tests first."""
    other = [f"{where} {name}" for name in ("Starlette", "FastMCP", "HTTPServer", "ThreadingHTTPServer", "Flask")
             for where, _ in _calls(name)]
    assert not other, other


def test_no_app_hardcodes_an_open_cors_policy():
    for where, call in _calls("add_middleware"):
        for keyword in call.keywords:
            if keyword.arg in ("allow_origins", "allow_origin_regex"):
                assert "*" not in ast.unparse(keyword.value), f"{where}: {keyword.arg} is open in the code"


def test_every_documented_setting_is_read_somewhere():
    code = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in SRC.rglob("*.py"))
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    read = set(SETTING.findall(code)) | set(re.findall(r"\$\{((?:BEHIVE|HIVE)_[A-Z0-9_]+)", compose))
    unknown = {}
    for path in _documents():
        for name in set(SETTING.findall(path.read_text(encoding="utf-8"))) - read - NOT_OURS:
            unknown.setdefault(name, []).append(str(path.relative_to(ROOT)))
    assert not unknown, f"documented, but nothing reads them: {unknown}"


def test_security_md_names_exactly_the_open_paths():
    """Opening one more path takes a deliberate edit of SECURITY.md, not only of the code."""
    from behive.auth import OPEN_PATHS

    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    item = re.search(r"^- Open without the key:.*?(?=^- |^\s*$)", text, flags=re.M | re.S)
    assert item, "SECURITY.md needs the item '- Open without the key: ...'"
    documented = set(re.findall(r"`(?:GET )?(/[^`\s]*)`", item.group(0)))
    assert documented == set(OPEN_PATHS) - {"/docs/oauth2-redirect"}
