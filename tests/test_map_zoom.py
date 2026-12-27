"""Map wheel-zoom bounds regression tests.

Owner finding: scrolling zoom stopped early because view.scale was capped
at a hardcoded 2.4. The cap is now the named constant MAP_MAX_SCALE = 6
(bounded, not infinite), MAP_MIN_SCALE stays 0.55, and zoom remains driven
by the same view.scale used by project()/hit-testing/tooltips.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")


def const_value(name):
    m = re.search(r"var " + name + r"\s*=\s*([0-9.]+)\s*;", APP_JS)
    assert m, name + " not found"
    return float(m.group(1))


class TestMapZoomBounds(unittest.TestCase):
    def test_max_scale_is_six_and_bounded(self):
        mx = const_value("MAP_MAX_SCALE")
        self.assertEqual(mx, 6.0)
        self.assertLessEqual(mx, 8.0)  # never unbounded

    def test_min_scale_unchanged(self):
        self.assertEqual(const_value("MAP_MIN_SCALE"), 0.55)

    def test_wheel_uses_named_bounds(self):
        self.assertIn('addEventListener("wheel"', APP_JS)
        self.assertIn("Math.max(MAP_MIN_SCALE, Math.min(MAP_MAX_SCALE,", APP_JS)
        # the old hard stop is gone
        self.assertNotIn("Math.min(2.4,", APP_JS)
        self.assertNotIn("Math.max(0.55,", APP_JS)

    def test_zoom_feeds_projection_and_hits(self):
        # one view.scale drives both rendering and hit radii -> zoomed
        # nodes stay hoverable/clickable with working tooltips
        self.assertIn("* view.scale", APP_JS)            # project()
        self.assertIn("lastHits.push({x:q.x,y:q.y,r:Math.max(r,16)", APP_JS)
        self.assertIn("hitAt(", APP_JS)
        self.assertIn("showMapTip(", APP_JS)
        # drag rotation untouched alongside zoom
        self.assertIn("view.ry += dx*0.008", APP_JS)


if __name__ == "__main__":
    unittest.main()
