"""Turn captured stdout (trace_*.out.txt) into a terminal-styled HTML page.

Text is verbatim; only colour added.
"""

import html
import re
import sys


def render(lines, title, replay=False):
    """Return the HTML page for the captured lines, with colour spans added."""
    out = []
    for ln in lines:
        e = html.escape(ln)
        e = re.sub(r"(==&gt; Phase\.\w+)", r'<b class="ph">\1</b>', e)
        e = re.sub(r"(DIES[^<]*)", r'<b class="bad">\1</b>', e)
        e = re.sub(
            r"(StaleRun|&#x27;stale&#x27;|job_bind -&gt; False)",
            r'<b class="warn">\1</b>',
            e,
        )
        e = re.sub(
            r"(released|require_run\(job, &#x27;run-A&#x27;\) -&gt; ok)",
            r'<b class="ok">\1</b>',
            e,
        )
        if ln.startswith("==="):
            e = f'<b class="hd">{e}</b>'
        out.append(f'<div class="l">{e or "&nbsp;"}</div>')
    return (
        "<!doctype html><meta charset=utf-8><style>\n"
        "body{margin:0;background:#0d1117;color:#c9d1d9;font:15px/1.35 "
        "Consolas,'Cascadia Mono',monospace}\n"
        ".bar{background:#161b22;padding:8px 14px;color:#8b949e;"
        "border-bottom:1px solid #30363d;position:sticky;top:0}\n"
        "pre,#t{margin:0;padding:12px 16px;white-space:pre}\n"
        ".l{white-space:pre-wrap;word-break:break-all} "
        ".ph{color:#58a6ff} .bad{color:#ff7b72} "
        ".warn{color:#d29922} .ok{color:#3fb950} "
        ".hd{color:#f0f6fc}\n"
        ".hl{background:#1f2a37}\n"
        f"</style><div class=bar>{html.escape(title)}</div>"
        f"<div id=t>{''.join(out)}</div>"
    )


if __name__ == "__main__":
    src, dst, title = sys.argv[1:4]
    with open(src, encoding="utf-8") as f:
        lines = f.read().splitlines()
    if len(sys.argv) > 4:  # keep only the named sections ("=== 2." etc.)
        keep, cur, sel = sys.argv[4].split(","), False, []
        for ln in lines:
            if ln.startswith("==="):
                cur = any(ln.startswith(f"=== {k}.") for k in keep)
            if cur:
                sel.append(ln)
        lines = sel
    with open(dst, "w", encoding="utf-8") as f:
        f.write(render(lines, title))
