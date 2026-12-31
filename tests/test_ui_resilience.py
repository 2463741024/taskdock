import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class UiResilienceTests(unittest.TestCase):
    def test_resilience_unit_suite_passes(self):
        unit_test = ROOT / "tests" / "ui" / "test_resilience_unit.mjs"
        result = subprocess.run(
            ["node", "--test", str(unit_test)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if result.returncode != 0:
            self.fail(
                f"node --test failed ({result.returncode}):\n{result.stdout}\n{result.stderr}"
            )

    def test_frontend_resilience_hooks_and_isolation_markers_present(self):
        html = (ROOT / "project" / "templates" / "index.html").read_text(encoding="utf-8")
        static = ROOT / "project" / "static"
        js = (static / "app.js").read_text(encoding="utf-8")
        resilience_js = (ROOT / "project" / "static" / "resilience.js").read_text(encoding="utf-8")
        css = (ROOT / "project" / "static" / "app.css").read_text(encoding="utf-8")

        for dom_id in (
            'id="connection-banner"',
            'id="retry-connection"',
            'id="timeline-status"',
            'id="overview-scheduler-status"',
            'id="plugins-scheduler-status"',
            'id="overview-events-status"',
            'id="about-status"',
            'id="runtime-health"',
        ):
            self.assertIn(dom_id, html)

        self.assertIn('import(`./resilience.js${assetQuery}`)', js)
        for name in ("dashboard", "installations", "navigation", "plugins", "settings"):
            self.assertIn(f'import(`./console/{name}.js${{assetQuery}}`)', js)
        for path in (static / "console").glob("*.js"):
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("setInterval(", source, path.name)
            if path.stem in ("navigation", "plugins"):
                self.assertIn('import(`./metadata.js${assetQuery}`)', source)
        for partition in ("core", "timeline", "about", "scheduler-health"):
            self.assertRegex(js, rf'resilience\.registerPartition\(\{{\s*id: "{partition}"')
        self.assertIn("resilience.registerPartition", js)
        self.assertIn('"scheduler-health"', js)
        self.assertIn("critical: false", js)
        self.assertIn("renderSchedulerHealth", js)
        self.assertIn('window.addEventListener("online"', js)
        self.assertIn('document.addEventListener("visibilitychange"', js)
        self.assertNotIn("setInterval(", js)
        self.assertNotIn("setInterval(", resilience_js)
        self.assertIn(".connection-banner", css)
        self.assertIn(".section-degraded", css)
        self.assertIn(".scheduler-health", css)
