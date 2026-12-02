"""Tests for the Win/Loss In-Game Overlay module and Flask endpoints."""

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as app_mod
import coach as coach_mod
import listener as listener_mod
import overlay as overlay_mod


def _make_isolated_env(tmpdir: Path):
    db_path = tmpdir / "test_overlay.db"
    cfg_path = tmpdir / "config.yaml"
    log_path = tmpdir / "listener.log"

    cfg_path.write_text(
        "app:\n  name: RL Tracker\n  port: 3010\nplayer:\n  name: MagnificoLV\n  friends: []\n",
        encoding="utf-8",
    )

    listener_mod.DB_PATH = db_path
    listener_mod.CONFIG_PATH = cfg_path
    listener_mod.LOG_PATH = log_path
    listener_mod._coach = coach_mod.CoachEngine(str(db_path))

    app_mod.DB_PATH = db_path
    app_mod.CONFIG_PATH = cfg_path
    app_mod.LOG_PATH = log_path
    app_mod.coach = coach_mod.CoachEngine(str(db_path))
    app_mod.app.config["TESTING"] = True
    app_mod.app.config["OVERLAY_HEADLESS"] = True
    app_mod.app.config.pop("overlay_manager", None)

    app_mod.init_db()
    return db_path, cfg_path


class TestOverlayConfigAndStats(unittest.TestCase):
    def test_normalize_overlay_config_defaults_and_clamping(self):
        cfg = overlay_mod.normalize_overlay_config(None)
        self.assertFalse(cfg["enabled"])
        self.assertTrue(cfg["locked"])
        self.assertEqual(cfg["scope"], "session")
        self.assertEqual(cfg["layout"], "standard")
        self.assertEqual(cfg["position"], "top-left")
        self.assertAlmostEqual(cfg["opacity"], 0.88)
        self.assertAlmostEqual(cfg["scale"], 1.0)

        custom = overlay_mod.normalize_overlay_config(
            {
                "enabled": "true",
                "locked": "0",
                "scope": "invalid_scope",
                "layout": "compact",
                "position": "nowhere",
                "opacity": 0.10,
                "scale": 4.5,
                "x": "123.7",
                "y": -15,
                "only_when_rl_running": 1,
                "show_recent": "false",
                "show_streak": "yes",
            }
        )
        self.assertTrue(custom["enabled"])
        self.assertFalse(custom["locked"])
        self.assertEqual(custom["scope"], "session")
        self.assertEqual(custom["layout"], "compact")
        self.assertEqual(custom["position"], "top-left")
        self.assertAlmostEqual(custom["opacity"], 0.40)
        self.assertAlmostEqual(custom["scale"], 1.60)
        self.assertEqual(custom["x"], 124)
        self.assertEqual(custom["y"], -15)
        self.assertTrue(custom["only_when_rl_running"])
        self.assertFalse(custom["show_recent"])
        self.assertTrue(custom["show_streak"])

    def test_fetch_overlay_stats_scopes_and_streaks(self):
        tmp = Path(tempfile.mkdtemp(prefix="rl_ov_test_"))
        try:
            db_path, _ = _make_isolated_env(tmp)
            # Empty DB / no active session
            empty_sess = overlay_mod.fetch_overlay_stats(db_path, "session")
            self.assertFalse(empty_sess["has_active_session"])
            self.assertEqual(empty_sess["wins"], 0)
            self.assertEqual(empty_sess["losses"], 0)
            self.assertEqual(empty_sess["winrate"], 0)

            now = datetime.now(timezone.utc)
            old_ts = (now - timedelta(days=3)).isoformat()
            today_ts_1 = (now - timedelta(minutes=20)).isoformat()
            today_ts_2 = (now - timedelta(minutes=10)).isoformat()
            today_ts_3 = (now - timedelta(minutes=5)).isoformat()

            conn = app_mod.get_db()
            # Completed session with 1 old win
            conn.execute(
                "INSERT INTO sessions (id, started_at, ended_at, status, mode) VALUES (1, ?, ?, 'completed', 'solo')",
                (old_ts, old_ts),
            )
            conn.execute(
                "INSERT INTO matches (session_id, played_at, user_score, opponent_score, result, mode, playlist) "
                "VALUES (1, ?, 3, 1, 'win', 'solo', 'Ranked 2v2')",
                (old_ts,),
            )
            # Active session with L, W, W
            conn.execute(
                "INSERT INTO sessions (id, started_at, status, mode) VALUES (2, ?, 'active', 'solo')",
                (today_ts_1,),
            )
            conn.execute(
                "INSERT INTO matches (session_id, played_at, user_score, opponent_score, result, mode, playlist) "
                "VALUES (2, ?, 1, 2, 'loss', 'solo', 'Ranked 2v2')",
                (today_ts_1,),
            )
            conn.execute(
                "INSERT INTO matches (session_id, played_at, user_score, opponent_score, result, mode, playlist) "
                "VALUES (2, ?, 4, 2, 'win', 'solo', 'Ranked 2v2')",
                (today_ts_2,),
            )
            conn.execute(
                "INSERT INTO matches (session_id, played_at, user_score, opponent_score, result, mode, playlist) "
                "VALUES (2, ?, 2, 0, 'win', 'solo', 'Ranked 2v2')",
                (today_ts_3,),
            )
            conn.commit()
            conn.close()

            sess = overlay_mod.fetch_overlay_stats(
                db_path,
                "session",
                {"connection_state": "connected", "rl_running": True, "in_match": True, "tracking_active": True, "playlist": "Ranked 2v2"},
            )
            self.assertTrue(sess["has_active_session"])
            self.assertEqual(sess["wins"], 2)
            self.assertEqual(sess["losses"], 1)
            self.assertEqual(sess["winrate"], 67)
            self.assertEqual(sess["streak_type"], "win")
            self.assertEqual(sess["streak_len"], 2)
            self.assertEqual(sess["recent"], ["loss", "win", "win"])
            self.assertTrue(sess["rl_running"])
            self.assertTrue(sess["in_match"])

            today = overlay_mod.fetch_overlay_stats(db_path, "today")
            self.assertEqual(today["wins"], 2)
            self.assertEqual(today["losses"], 1)

            overall = overlay_mod.fetch_overlay_stats(db_path, "overall")
            self.assertEqual(overall["wins"], 3)
            self.assertEqual(overall["losses"], 1)
            self.assertEqual(overall["winrate"], 75)
            self.assertEqual(overall["recent"], ["win", "loss", "win", "win"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_render_overlay_image_variants(self):
        empty_stats = {
            "scope": "session",
            "wins": 0,
            "losses": 0,
            "decided": 0,
            "winrate": 0,
            "streak_type": "none",
            "streak_len": 0,
            "recent": [],
            "connection_state": "disconnected",
            "in_match": False,
            "tracking_active": False,
            "playlist": "",
        }
        pop_stats = {
            "scope": "overall",
            "wins": 12,
            "losses": 5,
            "decided": 17,
            "winrate": 71,
            "streak_type": "win",
            "streak_len": 4,
            "recent": ["loss", "win", "win", "win", "win"],
            "connection_state": "connected",
            "in_match": True,
            "tracking_active": True,
            "playlist": "Ranked 2v2",
        }

        for layout in ("standard", "compact"):
            for locked in (True, False):
                for st in (empty_stats, pop_stats):
                    im = overlay_mod.render_overlay_image(
                        st, {"layout": layout, "locked": locked, "scale": 1.0, "opacity": 0.88}
                    )
                    self.assertEqual(im.mode, "RGBA")
                    self.assertGreater(im.size[0], 50)
                    self.assertGreater(im.size[1], 30)
                    alpha_extrema = im.getchannel("A").getextrema()
                    self.assertGreater(alpha_extrema[1], 200)


class TestOverlayFlaskEndpoints(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rl_ov_api_"))
        self.db_path, self.cfg_path = _make_isolated_env(self.tmp)
        self.client = app_mod.app.test_client()

    def tearDown(self):
        mgr = app_mod.app.config.pop("overlay_manager", None)
        if mgr is not None:
            mgr.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_overlay_api_control_state_data_and_html(self):
        # /overlay HTML
        page = self.client.get("/overlay")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"RL Tracker Overlay", page.data)
        page.close()

        # Initial state
        st = self.client.get("/api/overlay/state").get_json()
        self.assertFalse(st["config"]["enabled"])
        self.assertTrue(st["config"]["locked"])
        self.assertEqual(st["browser_url"], "http://localhost:3010/overlay")

        # Enable + unlock + switch layout/scope
        ctrl = self.client.post(
            "/api/overlay/control",
            json={"enabled": True, "locked": False, "scope": "overall", "layout": "compact", "opacity": 0.72},
        ).get_json()
        self.assertTrue(ctrl["config"]["enabled"])
        self.assertFalse(ctrl["config"]["locked"])
        self.assertEqual(ctrl["config"]["scope"], "overall")
        self.assertEqual(ctrl["config"]["layout"], "compact")
        self.assertAlmostEqual(ctrl["config"]["opacity"], 0.72)

        # Reset position
        rst = self.client.post("/api/overlay/control", json={"reset_position": True}).get_json()
        self.assertEqual(rst["config"]["position"], "top-left")
        self.assertEqual(rst["config"]["x"], 20)
        self.assertEqual(rst["config"]["y"], 20)

        # /api/overlay/data
        data = self.client.get("/api/overlay/data").get_json()
        self.assertEqual(data["scope"], "overall")
        self.assertEqual(data["wins"], 0)
        self.assertEqual(data["losses"], 0)
        self.assertIn("config", data)

        # /api/config persistence includes overlay
        cfg_get = self.client.get("/api/config").get_json()
        self.assertIn("overlay", cfg_get)
        self.assertTrue(cfg_get["overlay"]["enabled"])

        cfg_post = self.client.post(
            "/api/config",
            json={"name": "MagnificoLV", "overlay": {"enabled": False, "scope": "today"}},
        ).get_json()
        self.assertFalse(cfg_post["overlay"]["enabled"])
        self.assertEqual(cfg_post["overlay"]["scope"], "today")


if __name__ == "__main__":
    unittest.main()
