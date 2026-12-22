"""Quote-aware split of a shell line into its commands' original words."""

_SLASH = chr(92)
_TICK = chr(39)
_QUOTE = chr(34)
_PIPE = chr(124)
_SEMI = chr(59)
_NL = chr(10)


def command_words(line: str) -> list[list[str]] | None:
    """Each command's words as written, or None when a quote never closes.

    A backslash escapes inside double quotes and outside quotes, and is literal
    inside single quotes. A separator inside quotes stays part of its word.
    """
    words: list[list[str]] = [[]]
    buf = ""
    opened = ""
    i = 0
    while i < len(line):
        char = line[i]
        if opened:
            if opened == _QUOTE and char == _SLASH and i + 1 < len(line):
                buf += line[i + 1]
                i += 2
                continue
            if char == opened:
                opened = ""
            else:
                buf += char
        elif char == _SLASH and i + 1 < len(line):
            buf += line[i + 1]
            i += 2
            continue
        elif char in (_QUOTE, _TICK):
            opened = char
        elif char in (_PIPE, _SEMI, _NL) or line.startswith(("&&", "||"), i):
            if buf:
                words[-1].append(buf)
                buf = ""
            words.append([])
            i += 2 if line.startswith(("&&", "||"), i) else 1
            continue
        elif char.isspace():
            if buf:
                words[-1].append(buf)
                buf = ""
        else:
            buf += char
        i += 1
    if opened:
        return None
    if buf:
        words[-1].append(buf)
    return [group for group in words if group]
