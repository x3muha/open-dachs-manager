"""Real pixel regressions; Chromium runs an offline file fixture, never ODM."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

class RunningBandsCanvasTests(unittest.TestCase):
    def test_chromium_band_pixels(self):
        chromium = shutil.which("chromium") or shutil.which("chromium-browser")
        if not chromium:
            self.skipTest("Chromium required for real pixel gate; run separately before release")
        source = (ROOT / "src/open_dachs_manager/web/app.js").read_text()
        fixture = (ROOT / "tests/running_bands_canvas.js").read_text()
        html = '<meta charset="utf-8"><pre id="result">RUNNING</pre><script>'
        html += 'document.addEventListener=()=>{};window.fetch=()=>{throw Error("network forbidden")};'
        html += '</script><script>' + source + '</script><script>' + fixture + '</script>'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "canvas.html"
            path.write_text(html)
            result = subprocess.run([chromium, "--headless", "--no-sandbox", "--disable-gpu",
                "--dump-dom", "--virtual-time-budget=1000", path.as_uri()],
                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('<pre id="result">PASS ', result.stdout, result.stderr)
