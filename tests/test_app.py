import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class AppContractTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_patch = patch.object(
            app, "DATABASE", Path(self.temp_dir.name) / "test.sqlite3"
        )
        self.database_patch.start()
        app.initialize_db()

    def tearDown(self):
        self.database_patch.stop()
        self.temp_dir.cleanup()

    def test_require_user_uses_current_database_role(self):
        with app.DB_LOCK:
            db = app.connect_db()
            cursor = db.execute(
                "INSERT INTO users(email, name, password_hash, role, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("fan@example.test", "Fan", "unused", "fan", app.now_iso()),
            )
            db.commit()
            db.close()
        token = app.create_token(
            {"id": cursor.lastrowid, "name": "Fan", "email": "fan@example.test", "role": "admin"}
        )
        handler = object.__new__(app.Handler)
        handler.headers = {"Authorization": "Bearer " + token}

        user = app.require_user(handler)

        self.assertEqual(user["role"], "fan")

    def test_admin_signup_requires_bootstrap_token(self):
        handler = object.__new__(app.Handler)
        response = {}
        handler.send_json = lambda status, body: response.update(status=status, body=body)
        signup = {
            "email": "admin@example.test",
            "password": "secure-password",
            "name": "Admin",
        }
        with patch.object(app, "ADMIN_EMAIL", "admin@example.test"), patch.object(
            app, "ADMIN_BOOTSTRAP_TOKEN", "a" * 40
        ):
            with self.assertRaises(app.APIError) as error:
                handler.route_post("/api/auth/signup", signup)
            self.assertEqual(error.exception.status, 403)

            signup["adminBootstrapToken"] = "a" * 40
            handler.route_post("/api/auth/signup", signup)

        self.assertEqual(response["status"], 201)
        self.assertEqual(response["body"]["user"]["role"], "admin")

    def test_broadcast_does_not_hold_hub_lock_during_socket_send(self):
        class LockCheckingClient:
            closed = False

            def __init__(self):
                self.lock_was_available = False

            def send(self, payload):
                acquired = threading.Event()

                def try_acquire():
                    if app.HUB_LOCK.acquire(timeout=0.2):
                        acquired.set()
                        app.HUB_LOCK.release()

                thread = threading.Thread(target=try_acquire)
                thread.start()
                thread.join()
                self.lock_was_available = acquired.is_set()

        client = LockCheckingClient()
        with patch.object(app, "HUB", {"demo": [client]}):
            app.broadcast("demo", {"type": "ball", "seq": 1})

        self.assertTrue(client.lock_was_available)

    def test_boundary_answers_are_derived_from_recorded_balls(self):
        app.create_ball("demo", {"runs": 6, "extras": 0, "legal": True})
        app.create_ball("demo", {"runs": 4, "extras": 0, "legal": True})
        handler = object.__new__(app.Handler)

        with patch.object(app, "GEMINI_API_KEY", "configured"), patch.object(
            app, "ai_text", side_effect=AssertionError("Q&A must not use free-form model output")
        ):
            sixes = handler.answer_question("demo", "How many sixes?")
            fours = handler.answer_question("demo", "How many fours?")

        self.assertEqual(sixes, "There have been 1 six in innings 1.")
        self.assertEqual(fours, "There have been 1 four in innings 1.")

    def test_unsupported_statistics_are_not_answered_by_the_model(self):
        handler = object.__new__(app.Handler)
        with patch.object(app, "GEMINI_API_KEY", "configured"), patch.object(
            app, "ai_text", side_effect=AssertionError("Q&A must not use free-form model output")
        ):
            answer = handler.answer_question("demo", "How many centuries?")

        self.assertEqual(answer, "I can’t answer that from the available match data yet.")

    def test_limited_ball_history_returns_latest_balls_in_sequence_order(self):
        for runs in (1, 2, 3):
            app.create_ball("demo", {"runs": runs, "extras": 0, "legal": True})
        handler = object.__new__(app.Handler)
        response = {}
        handler.send_json = lambda status, body: response.update(status=status, body=body)

        handler.route_get("/api/matches/demo/balls", {"since": ["0"], "limit": ["2"]})

        self.assertEqual(response["status"], 200)
        self.assertEqual([ball["seq"] for ball in response["body"]["balls"]], [2, 3])


if __name__ == "__main__":
    unittest.main()
