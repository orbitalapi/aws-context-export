"""Strip account details from a snapshot or a recording, so it can be shared or kept as a test fixture.

- every 12-digit AWS account id found in an ARN, a catalogue id or a Glue database id becomes ``111122223333``
  (AWS's documentation placeholder), wherever it appears, plain or URL-encoded;
- IAM role and assumed-role names become ``redacted-role``; email addresses become ``someone@example.com``;
- nothing else changes, so node ids stay consistent across a snapshot and its fixtures, and a redacted recording
  still replays (the requests are redacted the same way as the answers).
"""
from __future__ import annotations

import json
import re

PLACEHOLDER = "111122223333"
ARN_ACCOUNT = re.compile(r"arn(?::|%3A|%253A)aws[a-z-]*(?::|%3A|%253A)[a-z0-9-]+(?::|%3A|%253A)[a-z0-9-]*"
                         r"(?::|%3A|%253A)(\d{12})(?=:|%3A|%253A|/|%2F)", re.I)
CATALOG_ID = re.compile(r'"(?:catalogId|CatalogId|OwnerId|glueDatabase)"\s*:\s*"(\d{12})"')
GLUE_DB_NODE = re.compile(r"glueDatabase:(\d{12}):")
ROLE = re.compile(r"((?:role|assumed-role)(?:/|%2F|%252F))([A-Za-z0-9+=,.@_\-]+)((?:/|%2F|%252F)[A-Za-z0-9+=,.@_\-]+)?")
EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def find_accounts(text: str) -> set[str]:
    found = set(ARN_ACCOUNT.findall(text)) | set(CATALOG_ID.findall(text)) | set(GLUE_DB_NODE.findall(text))
    return {a for a in found if a != PLACEHOLDER}


def redact_text(text: str, accounts: set[str] | None = None) -> str:
    accounts = (accounts or set()) | find_accounts(text)
    for a in sorted(accounts, key=len, reverse=True):
        text = re.sub(rf"(?<![0-9.]){a}(?![0-9])", PLACEHOLDER, text)  # whole ids only, never digits of a number
    text = ROLE.sub(lambda m: m.group(1) + "redacted-role" + ("/redacted" if m.group(3) else ""), text)
    text = EMAIL.sub("someone@example.com", text)
    return text


def redact(obj, accounts: set[str] | None = None):
    """A redacted deep copy of any JSON-able object."""
    return json.loads(redact_text(json.dumps(obj, default=str), accounts))
