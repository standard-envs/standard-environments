"""Render captured logs as terminal-styled HTML and an asciicast v2 replay."""

import html
import json
import re

PY = re.compile(
    r"/c/Users/Froredion/Documents/GitHub/general-environments/\.venv/Scripts/python\.exe"
)
WS = re.compile(
    r"/?C:/Users/Froredion/Documents/GitHub/general-environments/"
    r"|/c/Users/Froredion/Documents/GitHub/general-environments/"
)


def clean(t):
    """Strip workspace paths, the python path and the database URL from a log."""
    t = PY.sub("python", t)
    t = WS.sub("", t)
    t = re.sub(r"GE_API_DATABASE_URL=\S+", "", t)
    return t


def page(title, text, out):
    """Write one captured log as a terminal-styled HTML page."""
    lines = []
    for line in clean(text).splitlines():
        e = html.escape(line)
        if e.startswith("$ "):
            e = f'<span class="p">{e}</span>'
        elif (
            e.startswith(("[2", "[3", "[4", "[5"))
            or "FAILED" in e
            or "REFUSES" in e
            or "ERROR" in e
        ):
            e = f'<span class="b">{e}</span>'
        elif e.startswith("[20"):
            e = f'<span class="g">{e}</span>'
        lines.append(e)
    with open(out, "w", encoding="utf-8") as f:
        f.write(
            f"""<html><body style="margin:0;background:#1e1e2e">
<div style="background:#313244;color:#cdd6f4;font:13px Segoe UI;padding:6px 14px">"""
            f"""{html.escape(title)}</div>
<pre style="margin:0;padding:12px 16px;color:#cdd6f4;"""
            """font:13px/1.35 Consolas,monospace;"""
            f"""width:1180px;white-space:pre-wrap">{chr(10).join(lines)}</pre>
<style>.p{{color:#a6e3a1;font-weight:bold}}.b{{color:#f9e2af}}"""
            """.g{color:#89dceb}</style></body></html>"""
        )


def cast(text, out, title):
    """Write one captured log as an asciicast v2 replay file."""
    t = 0.0
    ev = []
    for line in clean(text).splitlines():
        t += 1.2 if line.startswith("$ ") else 0.06
        ev.append([round(t, 2), "o", line + "\r\n"])
    with open(out, "w", encoding="utf-8") as f:
        f.write(
            json.dumps({"version": 2, "width": 130, "height": 40, "title": title})
            + "\n"
        )
        for e in ev:
            f.write(json.dumps(e) + "\n")


with open("roundtrip.log", encoding="utf-8") as f:
    rt = f.read()
page(
    "Alembic scratch revision: upgrade / verify / gate / check / downgrade"
    " (captured output)",
    rt,
    "term-migration.html",
)
cast(
    rt,
    "migration-roundtrip.cast",
    "Scratch Alembic revision against local ge_test_rampup_apipath"
    " (replay of captured output)",
)
with open("create_job_refusals.log", encoding="utf-8") as f:
    refusals = f.read()
page(
    "POST /jobs refusals (real ge_api app, local DB; harbor placeholders)",
    refusals,
    "term-refusals.html",
)
with open("create_job_happy_path.log", encoding="utf-8") as f:
    happy = f.read()
page(
    "POST /jobs happy path, replay, read-back, 402, lane 409"
    " (real ge_api app, local DB)",
    happy,
    "term-happy.html",
)
