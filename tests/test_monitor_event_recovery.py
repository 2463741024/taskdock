import json
import tempfile
import unittest

from test_genshin_events import DEFAULTS, NOW, Store, event
from test_webpage_monitor import extract


class MonitorEventRecovery(unittest.TestCase):
    def test_omitted_list_item_end_tags_match_explicit_markup(self):
        for markup in ("<ul><li id=a>A</li><li>B</li></ul>", "<ul><li id=a>A<li>B</ul>"):
            self.assertEqual(extract(markup, "text/html", "css", "#a"), "A")
        nested = "<ul><li id=a>A<ul><li>B<li>C</ul><li>D</ul>"
        self.assertEqual(extract(nested, "text/html", "css", "#a"), "A B C")
        long_list = "<ul>" + "<li>x" * 105 + "</ul>"
        self.assertEqual(extract(long_list, "text/html", "css", "li").split(), ["x"] * 105)
        for markup in ("<table><tr><td id=a>A<td>B</table>", "<p id=a>A<p>B",
                       "<dl><dt id=a>A<dd>B</dl>", "<select><option id=a>A<option>B</select>",
                       "<html><head><title>T</title><body><p id=a>A</body>",
                       "<html><head><title>T</title><p id=a>A"):
            self.assertEqual(extract(markup, "text/html", "css", "#a"), "A")
        self.assertEqual(extract("<html><head><title>Hidden</title>Visible</html>",
                                 "text/html", "text", ""), "Visible")

    def test_checked_duplicate_does_not_erase_another_sources_reminders(self):
        web = event("post:1", source="web", kind="web", name="same", start=NOW+300, end=NOW+3900)
        game = event("ann:1", kind="web", name="same")
        for legacy in (False, True):
            with self.subTest(legacy=legacy), tempfile.TemporaryDirectory() as tmp:
                store = Store(tmp)
                store.save_settings({**DEFAULTS, "end_hours": 1})
                store.ingest("web", [web], NOW)
                store.ingest("game", [game], NOW + 1)
                if legacy:
                    # A pre-upgrade mixed-source row has dates but no provenance.
                    with store.connection() as db:
                        row = json.loads(db.execute("SELECT payload FROM event").fetchone()[0])
                        row.pop("timing_by_source", None)
                        db.execute("UPDATE event SET payload=?", (json.dumps(row),))
                store = Store(tmp)
                store.ingest("game", [game], NOW + 2)
                saved, = store.events()
                self.assertEqual((saved["start"], saved["end"], saved["verified_at"]),
                                 (web["start"], web["end"], NOW))
                store.reminders(NOW + 300)
                self.assertEqual({n["kind"] for n in store.notices()}, {"start", "end"})
                store.ingest("web", [{**web, "start": None, "end": None}], NOW + 301)
                self.assertIsNone(store.events()[0]["start"])
