import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from app import main


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db_path = main.DB_PATH
        main.DB_PATH = str(Path(self.temp.name) / "inventory.db")
        main.init_db()
        self.client = TestClient(main.app)
        response = self.client.post("/api/auth/signup", json={"username": "test", "password": "password"})
        self.assertEqual(response.status_code, 200)

    def tearDown(self):
        self.client.close()
        main.DB_PATH = self.old_db_path
        self.temp.cleanup()

    def test_alert_timing_uses_defaults_and_saved_settings_not_environment(self):
        env = os.environ.copy()
        env.update(DB_PATH=main.DB_PATH, RESTOCK_LEAD_DAYS="99", EXPIRY_WARN_DAYS="88")
        command = [
            sys.executable, "-c",
            "from app.main import int_setting; "
            "print(int_setting('restock_lead_days'), int_setting('expiry_warn_days'))",
        ]
        self.assertEqual(subprocess.check_output(command, env=env, text=True).strip(), "14 30")
        response = self.client.put("/api/settings", json={"restock_lead_days": 7, "expiry_warn_days": 21})
        self.assertEqual(response.status_code, 200)
        config = self.client.get("/api/config").json()
        self.assertEqual((config["restock_lead_days"], config["expiry_warn_days"]), (7, 21))
        self.assertEqual(subprocess.check_output(command, env=env, text=True).strip(), "7 21")

    def test_edit_individual_expirations(self):
        product = self.client.post("/api/products", json={"name": "Milk", "category": "Fridge"}).json()["id"]
        response = self.client.post("/api/stock", json={
            "product_id": product, "quantity": 2, "expires_on": "2030-01-01",
        })
        self.assertEqual(response.status_code, 200)
        units = self.client.get(f"/api/products/{product}/units").json()
        first, second = units[0]["id"], units[1]["id"]
        with closing(main.db()) as c:
            c.execute("INSERT INTO notified VALUES (?,?)", (f"expiry:{first}", "2029-12-01"))
            c.commit()

        self.assertEqual(self.client.patch(f"/api/units/{first}", json={"expires_on": "2030-02-01"}).status_code, 200)
        units = self.client.get(f"/api/products/{product}/units").json()
        self.assertEqual([u["expires_on"] for u in units], ["2030-02-01", "2030-01-01"])
        self.assertEqual(self.client.get("/api/products").json()[0]["next_expiry"], "2030-01-01")
        with closing(main.db()) as c:
            self.assertIsNone(c.execute("SELECT 1 FROM notified WHERE key=?", (f"expiry:{first}",)).fetchone())
            c.execute("INSERT INTO notified VALUES (?,?)", (f"expiry:{first}", "2029-12-01"))
            c.commit()
        self.client.patch(f"/api/units/{first}", json={"expires_on": "2030-02-01"})
        with closing(main.db()) as c:
            self.assertIsNotNone(c.execute("SELECT 1 FROM notified WHERE key=?", (f"expiry:{first}",)).fetchone())

        self.assertEqual(self.client.patch(f"/api/units/{second}", json={"expires_on": None}).status_code, 200)
        self.assertEqual(self.client.get("/api/products").json()[0]["next_expiry"], "2030-02-01")
        self.assertEqual(self.client.patch(f"/api/units/{second}", json={"expires_on": "invalid"}).status_code, 422)
        self.assertEqual(self.client.patch(f"/api/units/{second}", json={}).status_code, 422)
        self.assertEqual(self.client.get("/api/products/9999/units").status_code, 404)
        self.client.post("/api/finish", json={"product_id": product})
        self.assertEqual(self.client.patch(f"/api/units/{first}", json={"expires_on": None}).status_code, 404)
        self.assertEqual(len(self.client.get(f"/api/products/{product}/units").json()), 1)

    def test_usage_and_restock_threshold(self):
        product = self.client.post("/api/products", json={"name": "Soap"}).json()["id"]
        with closing(main.db()) as c:
            c.executemany(
                "INSERT INTO units (product_id, added_on, opened_on, finished_on, discarded) VALUES (?,?,?,?,?)",
                [
                    (product, "2025-01-01", "2025-01-01", "2025-01-11", 0),
                    (product, "2025-01-01", None, "2025-01-31", 0),
                    (product, "2025-01-01", None, "2025-02-01", 1),
                    (product, "2025-02-01", "2025-02-01", None, 0),
                    (product, "2025-02-01", None, None, 0),
                ],
            )
            c.commit()
            before = main.product_stats(c, product, date(2025, 2, 16), 14)
            on = main.product_stats(c, product, date(2025, 2, 17), 14)
            self.assertEqual(before["avg_days_per_unit"], 15)
            self.assertEqual(before["units_finished"], 2)
            self.assertEqual(before["predicted_runout"], "2025-03-03")
            self.assertEqual(before["restock_on"], "2025-02-17")
            self.assertFalse(before["needs_restock"])
            self.assertTrue(on["needs_restock"])
            c.execute("UPDATE units SET finished_on='2025-02-18' WHERE finished_on IS NULL")
            self.assertTrue(main.product_stats(c, product, date(2025, 2, 18), 14)["needs_restock"])

    def test_registration_toggle(self):
        self.assertTrue(self.client.get("/api/config").json()["allow_registration"])
        self.assertTrue(self.client.get("/api/auth/status").json()["registration_open"])
        self.assertEqual(self.client.put("/api/settings", json={"allow_registration": False}).status_code, 200)
        self.assertFalse(self.client.get("/api/config").json()["allow_registration"])
        self.assertFalse(self.client.get("/api/auth/status").json()["registration_open"])
        with TestClient(main.app) as stranger:
            response = stranger.post("/api/auth/signup", json={"username": "intruder", "password": "password"})
            self.assertEqual(response.status_code, 403)
            self.assertIsNone(main.get_user("intruder"))
            # Existing accounts can still log in.
            self.assertEqual(stranger.post("/api/auth/login", json={"username": "test", "password": "password"}).status_code, 200)
        # Saving other settings leaves registration as it was.
        self.client.put("/api/settings", json={"restock_lead_days": 10})
        self.assertFalse(self.client.get("/api/config").json()["allow_registration"])
        # With no accounts at all, sign-up reopens so nobody is locked out of a fresh install.
        with closing(main.db()) as c:
            c.execute("DELETE FROM users")
            c.commit()
        self.assertTrue(main.registration_open())

    def test_out_of_stock_alert_repeats_after_restock(self):
        sent = []

        async def fake_push(title, message):
            sent.append(message)
            return True

        original_push, main.push = main.push, fake_push
        self.addCleanup(setattr, main, "push", original_push)
        product = self.client.post("/api/products", json={"name": "Rice"}).json()["id"]
        for _ in range(2):
            self.client.post("/api/stock", json={"product_id": product})
            self.client.post("/api/finish", json={"product_id": product})
            self.client.post("/api/check")
        self.assertEqual(sent, ["Rice: out of stock", "Rice: out of stock"])

    def test_login_lockout_is_per_user(self):
        main.failures.clear()
        self.addCleanup(main.failures.clear)
        self.client.post("/api/auth/signup", json={"username": "other", "password": "password"})
        for _ in range(main.USER_FAILURE_LIMIT):
            self.client.post("/api/auth/login", json={"username": "test", "password": "wrong-pass"})
        self.assertEqual(self.client.post("/api/auth/login", json={"username": "test", "password": "password"}).status_code, 429)
        # Someone else behind the same proxy IP can still log in.
        self.assertEqual(self.client.post("/api/auth/login", json={"username": "other", "password": "password"}).status_code, 200)

    def test_history_includes_old_units_with_recent_activity(self):
        product = self.client.post("/api/products", json={"name": "Old"}).json()["id"]
        with closing(main.db()) as c:
            c.execute("INSERT INTO units (product_id, added_on, finished_on) VALUES (?,?,?)",
                      (product, "2020-01-01", "2030-01-01"))
            old_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            c.executemany("INSERT INTO units (product_id, added_on) VALUES (?,?)", [(product, "2025-01-01")] * 250)
            c.commit()
        history = self.client.get("/api/history").json()
        self.assertEqual(len(history), 200)
        self.assertEqual(history[0]["id"], old_id)

    def test_home_screen_files_are_public_but_app_is_not(self):
        with TestClient(main.app) as anonymous:
            manifest = anonymous.get("/manifest.webmanifest")
            self.assertEqual(manifest.status_code, 200)
            self.assertEqual(manifest.headers["content-type"], "application/manifest+json")
            for icon in manifest.json()["icons"]:
                self.assertEqual(anonymous.get(icon["src"]).status_code, 200, icon["src"])
            self.assertEqual(anonymous.get("/static/icons/icon-180.png").status_code, 200)
            self.assertEqual(anonymous.get("/api/products").status_code, 401)
            self.assertEqual(anonymous.get("/static/index.html", follow_redirects=False).status_code, 307)
            self.assertEqual(anonymous.get("/static/icons/../index.html", follow_redirects=False).status_code, 307)


if __name__ == "__main__":
    unittest.main()
