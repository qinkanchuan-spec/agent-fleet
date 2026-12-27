"""Drawer row-shrink + map performance regression tests (handover items 1-2).

Item 1: .agent-row inside the flex-column #drawerAgentList was being
compressed (height ~22 vs scrollHeight 73 for 23 agents). Rows must never
shrink; the container scrolls instead.

Item 2: draw() ran an unthrottled rAF loop even when hidden/off-screen/
drawer-open, used uncapped devicePixelRatio, recomputed trig per point,
re-projected inside the sort comparator, split() parent coords per frame,
and big orbs paid a 86px filter blur. Constraints pinned here:
DPR cap, ~30fps gate, visibility/IntersectionObserver/drawer pause,
single per-frame trig context, cached projections for sort+hits, numeric
parent fields, and no large filter-blur on orbs (glass kept).
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")


class TestDrawerRowsDoNotShrink(unittest.TestCase):
    def test_agent_row_never_shrinks(self):
        self.assertIn(".drawer-agent-list{display:flex;flex-direction:column;", CSS)
        m = re.search(r"\.agent-row\{([^}]*)\}", CSS)
        self.assertIsNotNone(m)
        self.assertIn("flex:0 0 auto", m.group(1))
        self.assertIn("flex-shrink:0", m.group(1))

    def test_list_scrolls_instead(self):
        m = re.search(r"\.drawer-agent-list\{([^}]*)\}", CSS)
        self.assertIsNotNone(m)
        self.assertIn("overflow-y:auto", m.group(1))
        self.assertIn("max-height:44vh", m.group(1))


class TestMapPerformanceGuards(unittest.TestCase):
    def test_dpr_capped(self):
        self.assertIn("Math.min(window.devicePixelRatio || 1, DPR_CAP)", APP_JS)
        m = re.search(r"DPR_CAP\s*=\s*\(window\.innerWidth[^;]+;", APP_JS)
        self.assertIsNotNone(m)
        self.assertIn("1.25", m.group(0))   # small screens
        self.assertIn("1.5", m.group(0))    # desktop cap
        # raw uncapped DPR no longer drives canvas sizing
        self.assertNotIn("var dpr = window.devicePixelRatio||1;", APP_JS)
        self.assertIn("var dpr = mapDpr();", APP_JS)

    def test_frame_throttle_30fps(self):
        self.assertIn("FRAME_MS = 1000/30", APP_JS)
        self.assertIn("ts - lastDrawAt < floor", APP_JS)
        self.assertIn("scheduleDrawGate", APP_JS)
        # draw() tail continues via the gate, not raw rAF(draw)
        self.assertNotIn("requestAnimationFrame(draw)", APP_JS)

    def test_pauses_when_hidden_offscreen_or_drawer_open(self):
        self.assertIn("function mapAnimPaused()", APP_JS)
        self.assertIn("document.hidden", APP_JS)
        self.assertIn("IntersectionObserver", APP_JS)
        self.assertIn("mapVisible", APP_JS)
        self.assertIn('dr.classList.contains("open")', APP_JS)
        self.assertIn('addEventListener("visibilitychange"', APP_JS)
        self.assertIn("resumeMapLoop()", APP_JS)

    def test_projection_trig_once_per_frame(self):
        self.assertIn("var projCtx = null;", APP_JS)
        self.assertIn("cx:Math.cos(view.rx)", APP_JS)
        self.assertIn("sy:Math.sin(view.ry)", APP_JS)
        # project() itself must not recompute trig per call
        i = APP_JS.index("function project(p, W, H)")
        body = APP_JS[i:i + 900]
        self.assertNotIn("Math.cos(view.rx)", body.split("projCtx = {")[0].split("function project(p, W, H){")[1]
                         if "projCtx = {" in body else body)
        self.assertIn("projCtx = null;", APP_JS)  # invalidated each draw

    def test_sort_uses_cached_projection(self):
        self.assertIn("s._px=q.x; s._py=q.y; s._pz=q.z; s._ps=q.s;", APP_JS)
        self.assertIn("return a._pz-b._pz;", APP_JS)
        self.assertNotIn(
            "return project(a,W,H).z-project(b,W,H).z;", APP_JS)

    def test_parent_coords_are_numeric(self):
        self.assertIn("px:nx, py:ny, pz:nz", APP_JS)
        self.assertNotIn('parent:nx+","+ny', APP_JS)
        self.assertNotIn('.parent.split(",")', APP_JS)
        self.assertNotIn("s.parent", APP_JS)

    def test_orbs_no_large_filter_blur(self):
        self.assertNotIn("filter:blur(86px)", CSS)
        self.assertNotIn("blur(86px)", CSS)
        # soft radial-gradient orbs retained (visual unchanged)
        self.assertIn(".orb{", CSS)
        self.assertIn("radial-gradient(circle at 38% 36%,#14b8a6", CSS)
        # glass material itself stays
        self.assertIn("backdrop-filter:blur(26px)", CSS)


if __name__ == "__main__":
    unittest.main()


class TestGlassSheenComposited(unittest.TestCase):
    """Formal-domain A/B: animating background-position on .glass forced a
    full backdrop-filter repaint per frame (~5.7fps; disabling the sheen
    alone -> ~16fps). The sweep must live on ::after via transform only,
    and .glass itself must carry no animation at all."""

    def test_glass_body_has_no_animation(self):
        m = re.search(r"\.glass\{([^}]*)\}", CSS)
        self.assertIsNotNone(m)
        body = m.group(1)
        self.assertNotIn("animation:", body)
        self.assertNotIn("background-position:", body)
        self.assertNotIn("glassSheen", body)

    def test_sheen_keyframes_use_transform_only(self):
        m = re.search(r"@keyframes glassSheen\{([^}]*)\}", CSS)
        self.assertIsNotNone(m)
        kf = m.group(1)
        self.assertIn("transform:translate3d(", kf)
        self.assertNotIn("background-position:", kf)

    def test_sheen_on_after_pseudo_with_will_change(self):
        m = re.search(r"\.glass::after\{([^}]*)\}", CSS)
        self.assertIsNotNone(m)
        body = m.group(1)
        self.assertIn("animation:glassSheen", body)
        self.assertIn("will-change:transform", body)
        self.assertIn("pointer-events:none", body)
        # ::after is the sweep band, not the grain anymore
        self.assertNotIn("feTurbulence", body)

    def test_grain_stays_static_on_before(self):
        m = re.search(r"\.glass::before\{([^}]*)\}", CSS)
        self.assertIsNotNone(m)
        self.assertIn("feTurbulence", m.group(1))
        self.assertNotIn("animation:", m.group(1))

    def test_reduced_segments_and_particles(self):
        js = APP_JS
        for old in ("drawRing3D(0, floorY, 0, 140, 0, 0, 64,", "drawRing3D(0, floorY, 0, 240, 0, 0, 72,",
                    "drawRing3D(0, floorY, 0, 340, 0, 0, 80,", "maxOrbit, 0.08, -0.05, 84,",
                    "hubSpin*0.4, 48,", "hubSpin*0.28, 48,", "p<120"):
            self.assertNotIn(old, js, old)
        for new in ("drawRing3D(0, floorY, 0, 140, 0, 0, 40,", "drawRing3D(0, floorY, 0, 240, 0, 0, 48,",
                    "drawRing3D(0, floorY, 0, 340, 0, 0, 56,", "maxOrbit, 0.08, -0.05, 56,",
                    "hubSpin*0.4, 32,", "particleCount"):
            self.assertIn(new, js, new)


class TestIdleAndSatelliteEconomy(unittest.TestCase):
    def test_idle_floor_and_interaction_window(self):
        self.assertIn("IDLE_FRAME_MS = 1000/12", APP_JS)
        self.assertIn("lastInteractAt", APP_JS)
        self.assertIn("performance.now() - lastInteractAt > 700", APP_JS)

    def test_satellites_skip_radial_gradient(self):
        # main nodes keep the volumetric gradient; satellites use flat fill
        self.assertIn("if (s.main){\n        var g = ctx.createRadialGradient", APP_JS)
        self.assertIn("ctx.fillStyle = col;", APP_JS)

    def test_tethers_reuse_main_projection(self):
        self.assertIn("mainProj[m.node]=q", APP_JS)
        self.assertIn("var a2 = mainProj[s.node]; if (!a2) return;", APP_JS)


class TestVersionedAssets(unittest.TestCase):
    def test_assets_carry_version_query(self):
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        for name in ("styles.css", "canonical.js", "source-state.js",
                     "load-generation.js"):
            self.assertIn(f"/assets/{name}?v=20261223-2114", html, name)
        # no unversioned asset references remain (stale-cache guard)
        for name in ("styles.css", "canonical.js", "source-state.js",
                     "load-generation.js"):
            self.assertNotIn(f'/assets/{name}"', html, name)


class TestVersionedAppCopy(unittest.TestCase):
    def test_app_copy_matches_source_hash(self):
        import hashlib
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("/assets/app-20261223-2114.js", html)
        self.assertNotIn("/assets/app.js?v=", html)
        src = (ROOT / "web" / "app.js").read_bytes()
        copy = (ROOT / "web" / "app-20261223-2114.js").read_bytes()
        self.assertEqual(hashlib.sha256(src).hexdigest(), hashlib.sha256(copy).hexdigest())
        self.assertEqual(len(copy), 230179)  # synced with web/app.js (versioned copy invariant)
