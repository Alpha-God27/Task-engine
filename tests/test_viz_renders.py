"""The Mermaid we emit must actually RENDER, not just look right.

Two separate failures led to this file:

1. `stateDiagram-v2` has no dashed edges. `A -.-> B` is a parse error, so any
   diagram containing a timer or child-event edge showed "Syntax error in text"
   and drew nothing. Every generated page with a timer was broken.
2. Mermaid's own `parse()` in Node is not trustworthy: it accepted
   "!!! this is not mermaid !!!" as valid. So a syntax check through `parse()`
   proves nothing.

Therefore this test renders the real HTML in a real browser (Puppeteer) and
asserts an `<svg>` appeared with no syntax error. It is opt-in because it needs
Node and downloads Chromium:

    BROWSER_TEST=1 pytest tests/test_viz_renders.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DIAGRAMS = ROOT / "docs" / "diagrams"

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("BROWSER_TEST") != "1",
        reason="needs Node + Chromium; set BROWSER_TEST=1",
    ),
]


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    return node


@pytest.fixture(scope="module")
def puppeteer_script(tmp_path_factory):
    """A Puppeteer script that renders each page and reports what it saw."""
    target = tmp_path_factory.mktemp("browser") / "check.mjs"
    target.write_text(
        _SCRIPT, encoding="utf-8"
    )
    return target


_SCRIPT = """
import fs from "fs";
import path from "path";
import { createRequire } from "module";
const require = createRequire(import.meta.url);
const puppeteer = require("puppeteer");

const dir = process.argv[2];
const files = fs.readdirSync(dir).filter(f => f.endsWith(".html") && f !== "index.html").sort();
const browser = await puppeteer.launch({ args: ["--no-sandbox"] });
const out = {};
for (const file of files) {
  const page = await browser.newPage();
  await page.goto("file://" + path.join(dir, file).replace(/\\\\/g, "/"),
                  { waitUntil: "networkidle0", timeout: 30000 });
  await new Promise(r => setTimeout(r, 1200));
  out[file] = await page.evaluate(() => {
    const host = document.querySelector(".mermaid");
    const text = document.body.innerText || "";
    const bg = getComputedStyle(document.body).backgroundColor;
    return {
      svg: !!(host && host.querySelector("svg")),
      syntaxError: text.includes("Syntax error") || text.includes("error in text"),
      bodyBackground: bg,
    };
  });
  await page.close();
}
await browser.close();
console.log(JSON.stringify(out));
"""


def _check(node: str, script: Path, directory: Path) -> dict:
    env = {**os.environ, "NODE_PATH": os.environ.get("NODE_PATH", "")}
    result = subprocess.run(
        [node, str(script), str(directory)],
        capture_output=True, text=True, timeout=600, env=env, cwd=str(script.parent),
    )
    if result.returncode != 0:
        pytest.skip(f"puppeteer unavailable in this environment: {result.stderr[-300:]}")
    return json.loads(result.stdout)


class TestPagesRender:
    def test_every_committed_page_draws_a_diagram(self, puppeteer_script):
        problems = {
            name: state for name, state in
            _check(_node(), puppeteer_script, DIAGRAMS).items()
            if not state["svg"] or state["syntaxError"]
        }
        assert problems == {}, (
            "these pages did not render; regenerate with "
            f"`uv run python docs/diagrams/generate.py`:\n{problems}"
        )

    def test_every_page_is_light_even_on_a_dark_mode_machine(self, puppeteer_script):
        """The page must not follow the OS theme (it did once, and went black)."""
        states = _check(_node(), puppeteer_script, DIAGRAMS)
        dark = {
            name: state["bodyBackground"] for name, state in states.items()
            if state["bodyBackground"] != "rgb(255, 255, 255)"
        }
        assert dark == {}, f"these pages are not white: {dark}"


class TestTheSyntaxItself:
    def test_no_dashed_edges_are_emitted(self):
        """The root cause: `-.->` is invalid in stateDiagram-v2.

        Checked at the source level too, because it is cheap and does not need a
        browser — a `-.->` anywhere in the output is a bug by definition.
        """
        for path in DIAGRAMS.glob("*.mmd"):
            text = path.read_text(encoding="utf-8")
            assert "-.->" not in text, (
                f"{path.name} contains '-.->', which Mermaid's stateDiagram-v2 "
                f"rejects outright; use a solid arrow with a [timer]/[child] label"
            )

    def test_timer_and_child_edges_are_still_distinguishable(self):
        """The information must not be LOST, only moved into the label."""
        text = (DIAGRAMS / "Application.mmd").read_text(encoding="utf-8")
        assert "[timer] P14D / expire_screening" in text
        assert "[child] interview / evaluate_interview_results" in text
