"""The `se` CLI package."""

__version__ = "0.2.4"

#: The command's names, newest first: messages say the first, `cli/pyproject.toml`
#: installs each, and a login is read under each name's folder and setting.
COMMAND_NAMES = ("se", "ge")
COMMAND = COMMAND_NAMES[0]
