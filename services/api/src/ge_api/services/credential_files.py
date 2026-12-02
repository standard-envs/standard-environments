"""Where the credentials import looks for each local sign-in, apart from the importer so
the test guard reads these paths without loading the database layer (STA-141)."""

from pathlib import Path

#: Where Claude Code's OAuth bundle lives when there is no keychain.
CLAUDE_CREDENTIALS_FILE = Path.home() / ".claude" / ".credentials.json"
#: The platform's own Codex login (ADR-0008); the laptop CLI's next refresh of
#: `~/.codex` would revoke an imported copy of that one.
CODEX_AUTH_FILE = Path.home() / ".codex-platform" / "auth.json"
#: The laptop CLI's own file, read for an API key only, which no refresh revokes.
CODEX_KEY_FILE = Path.home() / ".codex" / "auth.json"
