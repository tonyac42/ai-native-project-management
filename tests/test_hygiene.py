"""Repository hygiene: the private-value scan, its local denylist, required files and synthetic-only fixtures.

Every private-looking string is assembled at run time so this file never holds one itself.
"""

import ast
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check-no-private.sh"

REQUIRED = [
    "README.md", "LICENSE", "pyproject.toml", "Makefile", ".gitignore", ".env.example", "config.example.yaml",
    ".pre-commit-config.yaml", "scripts/check-no-private.sh", ".github/workflows/ci.yml",
    ".github/pull_request_template.md", "SECURITY.md", "CONTRIBUTING.md", "CLAUDE.md", "AGENTS.md",
]

# Each value is built from pieces: a server mount path, a private address, a tailnet name, a key header, token prefixes.
BAD = {
    "mount path": "/" + "mnt" + "/storage/pm",
    "private ip": ".".join(["192", "168", "1", "20"]),
    "ten net ip": ".".join(["10", "1", "2", "3"]),
    "tailnet range ip": ".".join(["100", "100", "5", "9"]),
    "tailnet name": "host." + "tail1234" + "." + "ts" + ".net",
    "key header": "-----BEGIN " + "RSA PRIVATE" + " KEY-----",
    "github token": "gh" + "p_" + "a1B2c3D4e5F6g7H8i9J0k1L2",
    "openai style token": "s" + "k-" + "abcdefghijklmnopqrstuvwx",
    "slack token": "xo" + "xb-" + "123456789",
    "aws key": "AK" + "IA" + "ABCDEFGHIJKLMNOP",
    "home path": "/" + "home" + "/someone/notes",
}


def sandbox(tmp_path) -> Path:
    """A throwaway git repository holding a copy of the scan script (so the real tree is never touched)."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "scripts" / "check-no-private.sh")
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "t")
    return repo


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def scan(repo, *flags):
    return subprocess.run(["sh", "scripts/check-no-private.sh", *flags], cwd=repo, capture_output=True, text=True)


def test_clean_tree_passes(tmp_path):
    repo = sandbox(tmp_path)
    (repo / "a.txt").write_text("nothing private here, see 192.0.2.7 and https://pm.example.invalid\n")
    git(repo, "add", "-A")
    r = scan(repo)
    assert r.returncode == 0, r.stdout


@pytest.mark.parametrize("name", sorted(BAD))
def test_scan_fails_on_private_value_and_passes_when_removed(tmp_path, name):
    repo = sandbox(tmp_path)
    f = repo / "notes.txt"
    f.write_text(f"value: {BAD[name]}\n")
    git(repo, "add", "-A")
    bad = scan(repo)
    assert bad.returncode == 1, f"{name} not caught"
    assert "notes.txt" in bad.stdout
    f.write_text("value: removed\n")
    git(repo, "add", "-A")
    assert scan(repo).returncode == 0


def test_scan_ignores_untracked_files(tmp_path):
    repo = sandbox(tmp_path)
    (repo / "scratch.txt").write_text(BAD["mount path"])
    assert scan(repo).returncode == 0


def test_denylist_is_honoured(tmp_path):
    repo = sandbox(tmp_path)
    word = "zq" + "plover" + "-host"
    (repo / "a.txt").write_text(f"connect to {word.upper()} now\n")
    git(repo, "add", "-A")
    assert scan(repo).returncode == 0  # no denylist yet
    (repo / ".private-denylist").write_text("\n" + word + "\n")
    r = scan(repo)
    assert r.returncode == 1 and "denylisted" in r.stdout
    (repo / "a.txt").write_text("connect now\n")
    git(repo, "add", "-A")
    assert scan(repo).returncode == 0


def test_denylist_file_is_gitignored():
    r = subprocess.run(["git", "check-ignore", "-q", ".private-denylist"], cwd=ROOT)
    assert r.returncode == 0


def test_history_scan_finds_removed_secret(tmp_path):
    repo = sandbox(tmp_path)
    f = repo / "a.txt"
    f.write_text(BAD["github token"] + "\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "add")
    f.write_text("clean\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "remove")
    assert scan(repo).returncode == 0  # the tree is clean
    r = scan(repo, "--history")
    assert r.returncode == 1 and "history" in r.stdout


def test_history_scan_honours_denylist(tmp_path):
    repo = sandbox(tmp_path)
    word = "zq" + "orchid" + "-name"
    (repo / "a.txt").write_text(word + "\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "add")
    (repo / "a.txt").write_text("clean\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "remove")
    (repo / ".private-denylist").write_text(word + "\n")
    assert scan(repo, "--history").returncode == 1


def test_real_tree_and_history_are_clean():
    r = subprocess.run(["sh", "scripts/check-no-private.sh", "--history"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


# ---------- required files ----------

@pytest.mark.parametrize("rel", REQUIRED)
def test_required_file_exists(rel):
    assert (ROOT / rel).is_file(), rel


def test_license_is_mit_with_owner():
    text = (ROOT / "LICENSE").read_text()
    assert text.startswith("MIT License") and "Copyright (c) 2026 Antonio Paul Coniglio" in text


def test_example_config_holds_placeholders_only():
    text = (ROOT / "config.example.yaml").read_text() + (ROOT / ".env.example").read_text()
    assert ".invalid" in text or "example" in text
    assert not re.search(r"(?i)(password|secret|token)\s*[:=]\s*[A-Za-z0-9]{16,}", text)


def test_ci_runs_the_scan_and_tests():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "check-no-private.sh" in ci and "pytest" in ci


# ---------- synthetic fixtures ----------

TLDS = "com|org|net|io|dev|app|me|co|ai|info|xyz|us|uk|de|fr|eu|ca|au|in|ru|cn|jp|tv|cc|cloud|local|lan|home"
DOMAIN = re.compile(rf"(?<![A-Za-z0-9_@-])((?:[a-z0-9-]+\.)+(?:{TLDS}))(?![A-Za-z0-9_-])", re.I)
RESERVED = re.compile(r"(^|\.)(example\.(com|org|net)|example|invalid|test|localhost)$", re.I)


def unreserved_domains(text: str) -> list[str]:
    """Domain-looking names in text that are not RFC 2606 reserved (example.com/org/net, .example, .invalid, .test, localhost)."""
    return sorted({m for m in DOMAIN.findall(text) if not RESERVED.search(m)})


def string_constants(path: Path) -> str:
    """All string literals in a Python file (so import paths like pm.app are not mistaken for domains)."""
    tree = ast.parse(path.read_text())
    return "\n".join(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str))


def test_domain_checker_itself():
    assert unreserved_domains("see pm.example.com and a.example.invalid and localhost") == []
    assert unreserved_domains("https://" + "my" + "site" + ".com/x") == ["mysite.com"]
    assert unreserved_domains("mail me@" + "corp" + ".io") == []  # e-mail local parts are ignored; domain after @ is not matched either


def fixture_files():
    out = [p for p in (ROOT / "src/pm/samples").rglob("*") if p.is_file()]
    out += [ROOT / "config.example.yaml", ROOT / ".env.example", *(ROOT / "config").glob("*.example.*")]
    out += [p for p in (ROOT / "modules").rglob("*") if p.is_file()]
    out += [p for p in (ROOT / "fixtures").rglob("*") if p.is_file()]
    out += [p for p in (ROOT / "tests").rglob("*") if p.is_file() and p.name != "test_hygiene.py" and "__pycache__" not in p.parts]
    return out


def test_fixtures_use_reserved_domains_only():
    bad = {}
    for p in fixture_files():
        text = string_constants(p) if p.suffix == ".py" else p.read_text(errors="ignore")
        found = unreserved_domains(text)
        if found:
            bad[str(p.relative_to(ROOT))] = found
    assert not bad, bad
