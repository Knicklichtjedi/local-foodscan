"""Nothing personal and no database may be committed."""
import re
import subprocess

import pytest

pytestmark = pytest.mark.no_bls

FORBIDDEN_FILES = re.compile(
    r"(^|/)\.env$|\.(db|db-\w+|sqlite3?|zip|xlsx?|csv|parquet|gz|jpe?g|png|webp|heic|gguf|pem|key)$|^data/(?!\.gitkeep$)", re.I)
FORBIDDEN_TEXT = {
    "Tailscale key": re.compile(r"tskey-\w+-\w{6,}"),
    "real tailnet name": re.compile(r"\btail[0-9a-f]{4,}\.ts\.net|\b[a-z]+-[a-z]+\.ts\.net", re.I),
    "private IP address": re.compile(r"\b(?:192\.168|10\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}\b"),
    "e-mail address": re.compile(r"\b[\w.+-]+@[\w-]+\.(?:com|de|net|org|eu|io)\b", re.I),
    "home folder": re.compile(r"/home/(?!<)\w+|/Users/\w+"),
}


def tracked():
    result = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], capture_output=True, text=True)
    if result.returncode:
        pytest.skip("not a Git repository")
    return result.stdout.splitlines()


def test_no_private_or_database_files():
    assert [f for f in tracked() if FORBIDDEN_FILES.search(f)] == []


def test_no_private_text():
    found = []
    for file in tracked():
        try:
            text = open(file, encoding="utf-8").read()
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        found += [f"{file}: {what}" for what, pattern in FORBIDDEN_TEXT.items() if pattern.search(text)]
    assert found == []


@pytest.mark.parametrize("what, text", [
    ("Tailscale key", "tskey-" + "auth-abcdef123"), ("real tailnet name", "x.tail" + "ab12cd.ts.net"),
    ("private IP address", "192.168" + ".1.20"), ("e-mail address", "someone@" + "example.com"), ("home folder", "/home" + "/someone")])
def test_the_check_itself_works(what, text):
    assert FORBIDDEN_TEXT[what].search(text)
