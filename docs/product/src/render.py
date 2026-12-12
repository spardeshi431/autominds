"""Render an HTML file to PDF with headless Chrome over CDP (Page.printToPDF).

usage: python render.py IN.html OUT.pdf [--toc]
--toc: after printing, read the PDF's named destinations, write the page number of every
       TOC target into <span class="pg" data-for="ID"> in IN.html, and print again.
"""
import asyncio
import base64
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websockets

PORT = 9344
HERE = Path(__file__).resolve().parent


def header_footer() -> tuple[str, str]:
    logo = base64.b64encode((HERE / "dark.png").read_bytes()).decode()
    base = ("font-family:Inter,'Helvetica Neue',Arial,sans-serif;font-size:7.5pt;color:#736A85;"
            "width:100%;margin:0 20mm;-webkit-print-color-adjust:exact;")
    header = (f'<div style="{base}display:flex;justify-content:space-between;align-items:center;'
              f'border-bottom:0.5pt solid #EBE9EF;padding-bottom:2mm;margin-top:7mm;">'
              f'<img src="data:image/png;base64,{logo}" style="height:5.5mm;">'
              f'<span>AutoMinds Product Guide</span></div>')
    footer = (f'<div style="{base}display:flex;justify-content:space-between;margin-bottom:7mm;">'
              f'<span>Coditas &middot; AIfwd Buildathon &middot; December 2026</span>'
              f'<span class="pageNumber"></span></div>')
    return header, footer


async def print_pdf(html: Path, out: Path, covers: Path | None = None) -> None:
    prof = tempfile.mkdtemp(prefix="cdp-pdf-")
    chrome = subprocess.Popen(
        ["google-chrome", "--headless=new", "--disable-gpu", "--no-sandbox",
         f"--remote-debugging-port={PORT}", f"--user-data-dir={prof}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        tabs = None
        for _ in range(100):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json"))
                break
            except Exception:
                time.sleep(0.2)
        ws_url = next(t for t in tabs if t["type"] == "page")["webSocketDebuggerUrl"]
        async with websockets.connect(ws_url, max_size=512 * 1024 * 1024) as ws:
            n = 0
            events = []

            async def call(method, **params):
                nonlocal n
                n += 1
                mid = n
                await ws.send(json.dumps({"id": mid, "method": method, "params": params}))
                while True:
                    msg = json.loads(await ws.recv())
                    if msg.get("id") == mid:
                        if "error" in msg:
                            raise RuntimeError(f"{method}: {msg['error']}")
                        return msg.get("result", {})
                    events.append(msg.get("method"))

            await call("Page.enable")
            await call("Page.navigate", url=html.resolve().as_uri())
            for _ in range(600):
                if "Page.loadEventFired" in events:
                    break
                await call("Runtime.evaluate", expression="1")
                await asyncio.sleep(0.1)
            ready = await call("Runtime.evaluate", awaitPromise=True, returnByValue=True, expression="""
              (async () => {
                await document.fonts.ready;
                const imgs = [...document.images];
                await Promise.all(imgs.map(i => i.complete ? null : new Promise(r => { i.onload = i.onerror = r; })));
                const bad = imgs.filter(i => !i.naturalWidth).map(i => i.src);
                const fonts = [...document.fonts].filter(f => f.status === 'loaded').map(f => f.family + ' ' + f.weight);
                return {images: imgs.length, broken: bad, fonts: [...new Set(fonts)]};
              })()""")
            print("ready:", json.dumps(ready["result"]["value"]))
            await asyncio.sleep(0.5)
            header, footer = header_footer()
            res = await call("Page.printToPDF", printBackground=True, paperWidth=8.27,
                             paperHeight=11.69, preferCSSPageSize=True, displayHeaderFooter=True,
                             headerTemplate=header, footerTemplate=footer,
                             marginTop=0.98, marginBottom=0.87, marginLeft=0.79, marginRight=0.79,
                             generateDocumentOutline=True, generateTaggedPDF=True)
            out.write_bytes(base64.b64decode(res["data"]))
            print(f"wrote {out} ({out.stat().st_size // 1024} KB)")
            if covers is not None:  # the first and last page again, without header and footer
                from pypdf import PdfReader
                last = len(PdfReader(str(out)).pages)
                res = await call("Page.printToPDF", printBackground=True, paperWidth=8.27,
                                 paperHeight=11.69, preferCSSPageSize=True,
                                 displayHeaderFooter=False, pageRanges=f"1,{last}")
                covers.write_bytes(base64.b64decode(res["data"]))
    finally:
        chrome.terminate()
        chrome.wait(timeout=10)


def splice_covers(full: Path, covers: Path) -> None:
    """Replace the first and last page of `full` by the header-free pages in `covers`."""
    from pypdf import PdfReader, PdfWriter
    cov = PdfReader(str(covers))
    w = PdfWriter(clone_from=str(full))
    n = len(w.pages)
    w.remove_page(n - 1)
    w.remove_page(0)
    w.insert_page(cov.pages[0], 0)
    w.add_page(cov.pages[1])
    w.add_metadata({"/Title": "AutoMinds Product Guide", "/Author": "Coditas",
                    "/Subject": "AutoMinds autonomous software factory: product guide"})
    tmp = full.with_suffix(".tmp.pdf")
    with open(tmp, "wb") as f:
        w.write(f)
    tmp.replace(full)


def dest_pages(pdf: Path) -> dict[str, int]:
    from pypdf import PdfReader
    r = PdfReader(str(pdf))
    out = {}
    for name, dest in r.named_destinations.items():
        try:
            out[str(name).lstrip("/")] = r.get_destination_page_number(dest) + 1
        except Exception:
            pass
    return out


def fill_toc(html: Path, pages: dict[str, int]) -> int:
    text = html.read_text(encoding="utf-8")
    count = 0

    def sub(m):
        nonlocal count
        pid = m.group(1)
        if pid in pages:
            count += 1
            return f'<span class="pg" data-for="{pid}">{pages[pid]}</span>'
        return m.group(0)

    new = re.sub(r'<span class="pg" data-for="([^"]+)">[^<]*</span>', sub, text)
    html.write_text(new, encoding="utf-8")
    return count


def main() -> None:
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    cov = HERE / "covers.pdf"
    asyncio.run(print_pdf(src, dst, cov))
    if "--toc" in sys.argv:
        for i in range(3):
            pages = dest_pages(dst)
            before = src.read_text(encoding="utf-8")
            n = fill_toc(src, pages)
            print(f"toc pass {i + 1}: {n} entries filled")
            if src.read_text(encoding="utf-8") == before:
                break
            asyncio.run(print_pdf(src, dst, cov))

    splice_covers(dst, cov)
    print("covers spliced")


if __name__ == "__main__":
    main()
