"""Render REPORT.md with its local vector diagrams using Markdown and Chrome."""

import base64
import re
from pathlib import Path

import markdown
from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
CSS = """
* { box-sizing: border-box; }
body { margin: 0; color: #183247; background: white; font: 10.2pt/1.37 "Segoe UI", Arial, sans-serif; }
h1, h2, h3 { color: #0e2940; break-after: avoid; line-height: 1.12; }
h1 { margin: 0 0 9pt; font-size: 34pt; letter-spacing: -.8pt; max-width: 510pt; }
h2 { border-left: 4pt solid #25807a; padding-left: 8pt; margin: 15pt 0 7pt; font-size: 17pt; }
h3 { margin: 11pt 0 5pt; font-size: 11pt; color: #245861; }
p { margin: 0 0 8pt; orphans: 3; widows: 3; }
.eyebrow { color: #246d69; font-weight: 700; font-size: 9pt; letter-spacing: 1.3pt; margin: 19pt 0 11pt; }
.subtitle { border-bottom: 2pt solid #d2e5e4; color: #3f6574; font-size: 16pt; padding-bottom: 15pt; }
.pagebreak { break-before: page; }
table { width: 100%; border-collapse: collapse; margin: 7pt 0 9pt; font-size: 9.1pt; line-height: 1.3; }
thead { display: table-header-group; }
tr { break-inside: avoid; }
th { background: #12374e; color: white; text-align: left; }
th, td { border: 1px solid #d2dfe5; padding: 5pt 6pt; vertical-align: top; }
tbody tr:nth-child(even) { background: #eff6f7; }
ol, ul { padding-left: 19pt; margin: 5pt 0 9pt; }
li { margin-bottom: 3pt; }
img { display: block; width: 100%; margin: 11pt 0 13pt; }
a { color: #176864; text-decoration: none; }
code { font: 8.8pt Consolas, monospace; color: #23535c; }
pre { break-inside: avoid; padding: 8pt 10pt; background: #edf4f6; white-space: pre-wrap; overflow-wrap: anywhere; }
"""
FOOTER = """
<div style="font:9px Arial;color:#456879;width:100%;margin:0 47px;border-top:1px solid #c5dcde;
padding-top:7px;display:flex;justify-content:space-between;">
<span>REAL-TIME MULTIMODAL VOICE AGENT | ENGINEERING REPORT</span>
<span><span class="pageNumber"></span> / <span class="totalPages"></span></span>
</div>
"""


def inline_diagram(match):
    diagram = (ROOT / match.group(1)).resolve()
    if not diagram.is_relative_to(ROOT / "docs"):
        raise ValueError("Report diagrams must be in docs.")
    encoded = base64.b64encode(diagram.read_bytes()).decode("ascii")
    return f'src="data:image/svg+xml;base64,{encoded}"'


def main():
    source = (ROOT / "REPORT.md").read_text(encoding="utf-8-sig")
    body = markdown.markdown(source, extensions=["tables", "fenced_code"])
    body = re.sub(r'src="(docs/[^"]+\.svg)"', inline_diagram, body)
    # A relative file link would otherwise point into the renderer's environment.
    body = re.sub(r'<a href="(?!https?://)[^"]+">', "<a>", body)
    html = (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        "<title>Real-Time Multimodal Voice Agent | Engineering Report</title>"
        f"<style>{CSS}</style><body>{body}</body></html>"
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.set_content(html, wait_until="load")
        page.pdf(
            path=str(ROOT / "REPORT.pdf"), format="A4", print_background=True,
            display_header_footer=True, header_template="<span></span>", footer_template=FOOTER,
            margin={"top": "15mm", "bottom": "17mm", "left": "15mm", "right": "15mm"},
            outline=True, tagged=True,
        )
        browser.close()


if __name__ == "__main__":
    main()
