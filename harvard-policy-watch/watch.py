#!/usr/bin/env python3
"""Harvard policy page watcher.

Fetches every page in pages.yml, reduces it to readable text, compares it with
the last saved snapshot in snapshots/, and emails a before/after diff of
anything that changed. Snapshots are committed back to the repo by the GitHub
workflow, so git history doubles as a dated archive of every version.

Environment variables (set as GitHub Actions secrets):
  SMTP_USER       Gmail address that sends the alert
  SMTP_PASSWORD   16-character Gmail app password for that address
  ALERT_TO        where alerts go (comma-separate several addresses)
  SMTP_HOST/PORT  optional, default smtp.gmail.com / 465
  DRY_RUN=1       print the email instead of sending it
"""
from __future__ import annotations

import difflib
import hashlib
import html
import io
import json
import os
import re
import smtplib
import sys
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
SNAP_DIR = ROOT / "snapshots"
STATE_FILE = ROOT / "state.json"
FAIL_ALERT_AFTER = 3  # consecutive failed checks before a page is reported broken
UA = ("Mozilla/5.0 (compatible; HarvardPolicyWatch/1.0; "
      "personal change monitor; +https://github.com)")


# ---------------------------------------------------------------- fetching
def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:80] or hashlib.sha1(text.encode()).hexdigest()[:12]


def pdf_to_text(data: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    parts = []
    for i, page in enumerate(reader.pages, 1):
        parts.append(f"[page {i}]")
        parts.append(page.extract_text() or "")
    return "\n".join(parts)


def html_to_text(raw: str, selector: str | None) -> str:
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "form"]):
        tag.decompose()
    root = soup.select_one(selector) if selector else None
    if root is None:
        root = soup.body or soup
        for tag in root.find_all(["nav", "header", "footer"]):
            tag.decompose()
    # Put each block on its own line so diffs are readable.
    for br in root.find_all("br"):
        br.replace_with("\n")
    for block in root.find_all(["p", "li", "h1", "h2", "h3", "h4", "h5", "h6",
                                "tr", "div", "section", "dt", "dd", "blockquote"]):
        block.insert_before("\n")
        block.insert_after("\n")
    # Keep link targets: a swapped PDF link is often the real news.
    for a in root.find_all("a", href=True):
        href = a["href"]
        if href.lower().endswith(".pdf") or "/files/" in href:
            a.append(f" <{href}>")
    return root.get_text()


def normalize(text: str, ignore: list[str]) -> str:
    pats = [re.compile(p, re.I) for p in ignore]
    out = []
    for line in text.splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if not line or any(p.search(line) for p in pats):
            continue
        out.append(line)
    return "\n".join(out) + "\n"


def fetch(page: dict) -> str:
    r = requests.get(page["url"], headers={"User-Agent": UA}, timeout=60)
    r.raise_for_status()
    ctype = r.headers.get("content-type", "").lower()
    if "pdf" in ctype or page["url"].lower().split("?")[0].endswith(".pdf"):
        text = pdf_to_text(r.content)
    else:
        r.encoding = r.encoding or r.apparent_encoding
        text = html_to_text(r.text, page.get("selector"))
    text = normalize(text, page.get("ignore", []))
    if len(text.strip()) < 40:
        raise ValueError("page came back nearly empty (selector wrong, or site blocked the request?)")
    return text


# ---------------------------------------------------------------- email
def diff_html(old: str, new: str, context: int = 2, max_lines: int = 250) -> tuple[str, int, int]:
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(),
                                      lineterm="", n=context))[2:]
    added = sum(1 for l in lines if l.startswith("+"))
    removed = sum(1 for l in lines if l.startswith("-"))
    rows = []
    for l in lines[:max_lines]:
        esc = html.escape(l[1:] if l[:1] in "+- " else l)
        if l.startswith("@@"):
            rows.append('<div style="color:#888;margin-top:8px">&hellip;</div>')
        elif l.startswith("+"):
            rows.append(f'<div style="background:#e6ffec;color:#0a3d17">+ {esc}</div>')
        elif l.startswith("-"):
            rows.append(f'<div style="background:#ffebe9;color:#67060c;text-decoration:line-through">&minus; {esc}</div>')
        else:
            rows.append(f'<div style="color:#555">&nbsp;&nbsp;{esc}</div>')
    if len(lines) > max_lines:
        rows.append(f'<div style="color:#888">({len(lines) - max_lines} more diff lines; see the commit on GitHub)</div>')
    return "\n".join(rows), added, removed


def history_link(slug: str) -> str | None:
    server = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    branch = os.environ.get("GITHUB_REF_NAME", "main")
    if server and repo:
        return f"{server}/{repo}/commits/{branch}/snapshots/{slug}.txt"
    return None


def send(subject: str, body_html: str, body_text: str) -> None:
    if os.environ.get("DRY_RUN") or not (os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD")):
        if not os.environ.get("DRY_RUN"):
            print("::warning::SMTP_USER / SMTP_PASSWORD secrets not set - printing the alert instead of emailing it")
        print("=" * 70, "\nSUBJECT:", subject, "\n", body_text)
        return
    user = os.environ["SMTP_USER"]
    pwd = os.environ["SMTP_PASSWORD"]
    to = [a.strip() for a in os.environ.get("ALERT_TO", user).split(",") if a.strip()]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Harvard Policy Watch <{user}>"
    msg["To"] = ", ".join(to)
    msg.set_content(body_text)
    msg.add_alternative(body_html, subtype="html")
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, timeout=60) as s:
        s.login(user, pwd)
        s.send_message(msg)
    print(f"Sent: {subject} -> {to}")


def wrap(inner: str) -> str:
    return ('<div style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;'
            'font-size:14px;line-height:1.45;max-width:760px">' + inner + "</div>")


# ---------------------------------------------------------------- main
def main() -> int:
    cfg = yaml.safe_load((ROOT / "pages.yml").read_text())
    pages = cfg.get("pages", [])
    SNAP_DIR.mkdir(exist_ok=True)
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    changed, baselined, broken = [], [], []
    for page in pages:
        slug = page.get("slug") or slugify(page["name"])
        snap = SNAP_DIR / f"{slug}.txt"
        st = state.setdefault(slug, {"fails": 0})
        try:
            text = fetch(page)
        except Exception as e:  # noqa: BLE001
            st["fails"] = st.get("fails", 0) + 1
            st["last_error"] = f"{type(e).__name__}: {e}"[:300]
            print(f"[fail {st['fails']}] {page['name']}: {st['last_error']}")
            if st["fails"] == FAIL_ALERT_AFTER:
                broken.append((page, st["last_error"]))
            continue
        st["fails"] = 0
        st.pop("last_error", None)
        st["last_ok"] = now
        if not snap.exists():
            snap.write_text(text)
            baselined.append(page)
            print(f"[baseline] {page['name']}")
            continue
        old = snap.read_text()
        if old != text:
            snap.write_text(text)
            st["last_change"] = now
            changed.append((page, slug, old, text))
            print(f"[CHANGED] {page['name']}")
        else:
            print(f"[same] {page['name']}")

    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")

    # ---- change alert
    if changed:
        parts = [f"<p><b>{len(changed)} Harvard policy page(s) changed</b> (checked {now}).</p>"]
        text_parts = []
        for page, slug, old, new in changed:
            d, a, r = diff_html(old, new)
            hist = history_link(slug)
            links = f'<a href="{html.escape(page["url"])}">open page</a>'
            if hist:
                links += f' &middot; <a href="{hist}">full version history</a>'
            parts.append(
                f'<h3 style="margin:22px 0 4px">{html.escape(page["name"])}</h3>'
                f'<div style="color:#666;font-size:12px">+{a} / &minus;{r} lines &middot; {links}</div>'
                f'<div style="font-family:Menlo,Consolas,monospace;font-size:12.5px;'
                f'border:1px solid #ddd;border-radius:6px;padding:8px;margin-top:6px">{d}</div>')
            udiff = "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=2))
            text_parts.append(f"== {page['name']}\n{page['url']}\n{udiff[:6000]}\n")
        names = ", ".join(p["name"] for p, *_ in changed)
        subject = f"[Policy Watch] Changed: {names}"
        if len(subject) > 140:
            subject = f"[Policy Watch] {len(changed)} Harvard policy pages changed"
        send(subject, wrap("".join(parts)), "\n".join(text_parts))

    # ---- first run / newly added pages
    if baselined:
        items = "".join(f'<li><a href="{html.escape(p["url"])}">{html.escape(p["name"])}</a></li>'
                        for p in baselined)
        send(f"[Policy Watch] Now watching {len(baselined)} page(s)",
             wrap(f"<p>Saved a starting snapshot of these pages. You'll get an email "
                  f"whenever their text changes.</p><ul>{items}</ul>"),
             "Now watching:\n" + "\n".join(f"- {p['name']}: {p['url']}" for p in baselined))

    # ---- pages that keep failing
    if broken:
        items = "".join(f'<li><a href="{html.escape(p["url"])}">{html.escape(p["name"])}</a><br>'
                        f'<span style="color:#a00;font-size:12px">{html.escape(err)}</span></li>'
                        for p, err in broken)
        send(f"[Policy Watch] {len(broken)} page(s) can't be checked",
             wrap(f"<p>These failed {FAIL_ALERT_AFTER} checks in a row. The page may have "
                  f"moved (a moved page is a story too) or the URL in pages.yml needs fixing.</p>"
                  f"<ul>{items}</ul>"),
             "\n".join(f"- {p['name']}: {err}" for p, err in broken))

    return 0


if __name__ == "__main__":
    sys.exit(main())
