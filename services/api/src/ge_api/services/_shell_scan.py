"""Quote-aware scan of a shell line into commands."""


def scan_commands(line: str) -> list[tuple[str, list[str]]] | None:
    """Each command's program and words, or None when a quote never closes."""
    slash = chr(92)
    tick = chr(39)
    quote_mark = chr(34)
    pipe = chr(124)
    semi = chr(59)
    nl = chr(10)
    and_mark, or_mark = "&&", "||"
    separators = (pipe, semi, nl)
    masked: list[str] = []
    opened = ""
    i = 0
    while i < len(line):
        char = line[i]
        if opened:
            if char == slash and i + 1 < len(line):
                masked.append(" ")
                i += 2
                continue
            if char == opened:
                opened = ""
                masked.append(" ")
            else:
                masked.append(" " if char in separators else char)
        elif char in (quote_mark, tick):
            opened = char
            masked.append(" ")
        else:
            masked.append(char)
        i += 1
    if opened:
        return None
    text = "".join(masked)
    cuts = [
        n
        for n, ch in enumerate(text)
        if ch in separators
        or text.startswith(and_mark, n)
        or text.startswith(or_mark, n)
    ]
    segments: list[str] = []
    previous = 0
    for cut in cuts + [len(text)]:
        segments.append(text[previous:cut])
        step = 2 if text.startswith((and_mark, or_mark), cut) else 1
        previous = cut + step
    commands = []
    for segment in segments:
        words = segment.split()
        if words:
            name = words[0].strip(quote_mark + tick + "()").split("/")[-1]
            commands.append((name, words))
    return commands
