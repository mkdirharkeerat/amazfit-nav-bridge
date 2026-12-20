#!/usr/bin/env python3
"""Unit tests for amazfit-nav-bridge."""

import unittest

import nav_bridge


MAPS_PKG = "com.google.android.apps.maps"


class TestParsing(unittest.TestCase):
    def setUp(self) -> None:
        self.allowed = {MAPS_PKG}

    def test_distance_in_title_instruction_in_content(self) -> None:
        notif = {
            "packageName": MAPS_PKG,
            "ongoing": True,
            "title": "200 m",
            "content": "Turn left onto MG Road",
            "subText": "12 min · 4.5 km",
        }
        parsed = nav_bridge.parse_maps_notification(notif, self.allowed)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.maneuver, "left")
        self.assertEqual(parsed.distance_text, "200 m")
        self.assertAlmostEqual(parsed.distance_meters or 0, 200.0)
        self.assertEqual(parsed.instruction, "Turn left onto MG Road")
        self.assertEqual(parsed.eta_text, "12 min · 4.5 km")

    def test_instruction_in_title_distance_in_content(self) -> None:
        notif = {
            "packageName": MAPS_PKG,
            "ongoing": True,
            "title": "Turn right onto Anna Salai",
            "content": "150 m",
        }
        parsed = nav_bridge.parse_maps_notification(notif, self.allowed)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.maneuver, "right")
        self.assertEqual(parsed.distance_text, "150 m")
        self.assertEqual(parsed.instruction, "Turn right onto Anna Salai")

    def test_leading_in_distance_variant(self) -> None:
        notif = {
            "packageName": MAPS_PKG,
            "ongoing": True,
            "title": "In 0.3 mi, make a U-turn",
            "content": "8 min · 2.1 mi",
        }
        parsed = nav_bridge.parse_maps_notification(notif, self.allowed)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.maneuver, "u_turn")
        self.assertAlmostEqual(parsed.distance_meters or 0, 0.3 * 1609.344, places=1)
        self.assertEqual(parsed.instruction, "Make a U-turn")
        self.assertEqual(parsed.eta_text, "8 min · 2.1 mi")

    def test_title_with_inline_eta(self) -> None:
        notif = {
            "packageName": MAPS_PKG,
            "ongoing": True,
            "title": "450 m · 14 min · 5.2 km",
            "content": "At the roundabout, take the 2nd exit",
        }
        parsed = nav_bridge.parse_maps_notification(notif, self.allowed)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.maneuver, "roundabout")
        self.assertEqual(parsed.distance_text, "450 m")
        self.assertEqual(parsed.eta_text, "14 min · 5.2 km")

    def test_title_only_with_nbsp_and_slash_road_names(self) -> None:
        notif = {
            "packageName": MAPS_PKG,
            "group": "navigation_status_notification_group",
            "title": "5.4\u00a0km · Turn left onto North Hwy/National Hwy 16/Trunk Rd/Ring Rd",
            "content": "",
        }
        parsed = nav_bridge.parse_maps_notification(notif, self.allowed)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.maneuver, "left")
        self.assertEqual(parsed.distance_text, "5.4 km")
        self.assertAlmostEqual(parsed.distance_meters or 0, 5400.0)
        alert = nav_bridge.format_alert(parsed, dict(nav_bridge.DEFAULT_CONFIG), "nav_started")
        self.assertEqual(alert.title, "<< LEFT | 5.4 km")
        self.assertEqual(alert.content, "Turn left onto North Hwy")

    def test_ignores_non_nav_maps_notifications(self) -> None:
        for title in (
            "Rate your visit to Coffee Shop",
            "Share your photos of Marina Beach",
            "Your timeline is ready",
            "Traffic on your commute",
        ):
            notif = {
                "packageName": MAPS_PKG,
                "ongoing": False,
                "title": title,
                "content": "Tap to open",
            }
            self.assertIsNone(nav_bridge.parse_maps_notification(notif, self.allowed), title)

    def test_ignores_other_packages(self) -> None:
        notif = {
            "packageName": "com.whatsapp",
            "ongoing": False,
            "title": "200 m",
            "content": "Turn left onto MG Road",
        }
        self.assertIsNone(nav_bridge.parse_maps_notification(notif, self.allowed))


class TestAlertEngine(unittest.TestCase):
    def _make_nav(self, dist: float | None, text: str, maneuver: str = "left") -> nav_bridge.NavInstruction:
        dist_text = f"{int(dist)} m" if dist is not None else None
        return nav_bridge.NavInstruction(
            maneuver=maneuver,
            instruction=text,
            distance_text=dist_text,
            distance_meters=dist,
            eta_text="10 min · 3 km",
            maneuver_key=nav_bridge.normalize_maneuver_key(maneuver, text),
            raw_title=dist_text or text,
            raw_content=text,
        )

    def test_throttles_same_bucket_and_triggers_on_thresholds_and_turn_change(self) -> None:
        now = [0.0]
        cfg = dict(nav_bridge.DEFAULT_CONFIG)
        engine = nav_bridge.AlertEngine(cfg, clock=lambda: now[0])

        alert, clear = engine.process(self._make_nav(850, "Turn left onto MG Road"))
        self.assertIsNotNone(alert)
        self.assertFalse(clear)
        self.assertEqual(alert.reason, "nav_started")

        # Still inside 1000m bucket
        now[0] = 5.0
        alert, clear = engine.process(self._make_nav(720, "Turn left onto MG Road"))
        self.assertIsNone(alert)
        self.assertFalse(clear)

        # Crosses into 500m bucket before cooldown (8s)
        now[0] = 6.0
        alert, _ = engine.process(self._make_nav(480, "Turn left onto MG Road"))
        self.assertIsNone(alert)

        # Still in 500m bucket after cooldown -> fires!
        now[0] = 9.0
        alert, _ = engine.process(self._make_nav(460, "Turn left onto MG Road"))
        self.assertIsNotNone(alert)
        self.assertEqual(alert.reason, "threshold_500m")

        # Immediate trigger on maneuver change even within cooldown
        now[0] = 10.0
        alert, _ = engine.process(self._make_nav(300, "Turn right onto Anna Salai", maneuver="right"))
        self.assertIsNotNone(alert)
        self.assertEqual(alert.reason, "maneuver_changed")
        self.assertIn("RIGHT >>", alert.title)

    def test_periodic_distance_update_every_minute(self) -> None:
        now = [0.0]
        cfg = dict(nav_bridge.DEFAULT_CONFIG)
        cfg["periodic_update_seconds"] = 60
        engine = nav_bridge.AlertEngine(cfg, clock=lambda: now[0])

        alert, _ = engine.process(self._make_nav(5400, "Turn left onto North Hwy"))
        self.assertIsNotNone(alert)
        self.assertEqual(alert.reason, "nav_started")

        # 45s later, same maneuver and bucket (>1000m) -> skipped
        now[0] = 45.0
        alert, _ = engine.process(self._make_nav(5100, "Turn left onto North Hwy"))
        self.assertIsNone(alert)

        # 60s later -> fires periodic distance update
        now[0] = 60.0
        alert, _ = engine.process(self._make_nav(4800, "Turn left onto North Hwy"))
        self.assertIsNotNone(alert)
        self.assertEqual(alert.reason, "periodic_60s")
        self.assertEqual(alert.title, "<< LEFT | 4800 m")

        # 100s later (only 40s since last alert) -> skipped
        now[0] = 100.0
        alert, _ = engine.process(self._make_nav(4300, "Turn left onto North Hwy"))
        self.assertIsNone(alert)

        # 120s later -> fires next periodic update
        now[0] = 120.0
        alert, _ = engine.process(self._make_nav(4000, "Turn left onto North Hwy"))
        self.assertIsNotNone(alert)
        self.assertEqual(alert.reason, "periodic_60s")

    def test_clears_after_grace_polls(self) -> None:
        cfg = dict(nav_bridge.DEFAULT_CONFIG)
        cfg["end_grace_polls"] = 3
        engine = nav_bridge.AlertEngine(cfg, clock=lambda: 0.0)

        alert, clear = engine.process(self._make_nav(200, "Continue straight", maneuver="straight"))
        self.assertIsNotNone(alert)
        self.assertFalse(clear)

        self.assertEqual(engine.process(None), (None, False))
        self.assertEqual(engine.process(None), (None, False))
        self.assertEqual(engine.process(None), (None, True))


class TestNotificationPayload(unittest.TestCase):
    def test_combines_title_into_content_for_watch(self) -> None:
        captured: list[list[str]] = []
        cfg = dict(nav_bridge.DEFAULT_CONFIG)
        cfg["repost_for_buzz"] = False
        cfg["combine_title_into_content"] = True
        client = nav_bridge.TermuxClient(cfg)

        class _Proc:
            returncode = 0
            stderr = ""
            stdout = ""

        def fake_run(cmd, timeout=None):
            captured.append(cmd)
            return _Proc()

        client._run = fake_run  # type: ignore[method-assign]
        alert = nav_bridge.FormattedAlert(
            title="STATION | Khammam (KMT)",
            content="Telangana | PF 2 | Late 15 min",
            reason="station_arrived",
        )
        client.post_notification(alert)
        self.assertEqual(len(captured), 1)
        cmd = captured[0]
        content_idx = cmd.index("--content") + 1
        self.assertEqual(
            cmd[content_idx],
            "STATION | Khammam (KMT)\nTelangana | PF 2 | Late 15 min",
        )


if __name__ == "__main__":
    unittest.main()
