import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tanda import config, ui  # noqa: E402
from tanda.runner import Runner  # noqa: E402
from tanda.store import Store  # noqa: E402


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.st = Store(os.path.join(self.dir, "q.db"))

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_claim_is_exclusive_and_ordered(self):
        a = self.st.add("TODO", "low", priority=7)
        b = self.st.add("TODO", "high", priority=1)
        self.assertEqual(self.st.claim(["TODO"], "WIP", "w1")["id"], b)
        self.assertEqual(self.st.claim(["TODO"], "WIP", "w2")["id"], a)
        self.assertIsNone(self.st.claim(["TODO"], "WIP", "w3"))

    def test_guards(self):
        self.st.add("TODO", "x", grp="org/repo", ref="1")
        with self.assertRaises(ValueError):
            self.st.add("TODO", "dup", grp="org/repo", ref="1")
        with self.assertRaises(ValueError):
            self.st.add("TODO", "frozen", grp="frozen-org/lib", ref="2", blocked=["frozen-org/"])
        self.st.add("TODO", "y", grp="org/repo", ref="2", group_cap=2)
        with self.assertRaises(ValueError):
            self.st.add("TODO", "z", grp="org/repo", ref="3", group_cap=2)

    def test_set_from_wrong_state_is_refused(self):
        i = self.st.add("TODO", "x")
        with self.assertRaises(ValueError):
            self.st.set(i, "DONE", allowed_from={"REVIEW"})
        self.st.set(i, "DONE", fields={"pr": "#9"})
        self.assertEqual(self.st.get(i)["fields"]["pr"], "#9")
        self.assertEqual([e["new"] for e in self.st.events(i)], ["TODO", "DONE"])


class RunTest(unittest.TestCase):
    def test_hello_example_drains(self):
        d = tempfile.mkdtemp()
        try:
            shutil.copytree(os.path.join(ROOT, "tanda", "examples", "hello"), d, dirs_exist_ok=True)
            os.environ["PYTHONPATH"] = ROOT
            cfg = config.load(os.path.join(d, "tanda.toml"))
            self.assertEqual(Runner(cfg, echo=lambda *_: None).run(), "drained")
            st = Store(cfg.db)
            self.assertEqual(len(st.items()), 5)
            self.assertEqual(st.count(["TODO", "FIX", "BUILDING", "BUILT", "REVIEW"]), 0)
            self.assertTrue(all(i["state"] in ("DONE", "DROPPED", "HOLD") for i in st.items()))
        finally:
            shutil.rmtree(d)

    def test_agent_without_verdict_goes_to_hold(self):
        d = tempfile.mkdtemp()
        try:
            with open(os.path.join(d, "tanda.toml"), "w") as f:
                f.write('[tanda]\npoll_seconds = 0.2\n[agents.mute]\ncmd = ["true"]\n'
                        '[roles.builder]\nagent = "mute"\nclaims = ["TODO"]\nworking = "WIP"\nverdicts = ["DONE"]\n')
            cfg = config.load(os.path.join(d, "tanda.toml"))
            i = Store(cfg.db).add("TODO", "x")
            Runner(cfg, echo=lambda *_: None).run()
            self.assertEqual(Store(cfg.db).get(i)["state"], "HOLD")
        finally:
            shutil.rmtree(d)

    def test_agent_cannot_give_another_roles_verdict(self):
        d = tempfile.mkdtemp()
        try:
            shutil.copytree(os.path.join(ROOT, "tanda", "examples", "hello"), d, dirs_exist_ok=True)
            cfg = config.load(os.path.join(d, "tanda.toml"))
            i = Store(cfg.db).add("TODO", "x")
            env = {**os.environ, "PYTHONPATH": ROOT, "TANDA_CONFIG": cfg.path, "TANDA_ROLE": "builder"}
            r = subprocess.run([sys.executable, "-m", "tanda", "set", str(i), "DONE"], env=env,
                               capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("can only set", r.stderr)
        finally:
            shutil.rmtree(d)


class DashboardTest(unittest.TestCase):
    """Any website open in the user's browser can send requests to 127.0.0.1; only the dashboard's own may work."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        shutil.copytree(os.path.join(ROOT, "tanda", "examples", "oss-contrib"), self.dir, dirs_exist_ok=True)
        self.cfg = config.load(os.path.join(self.dir, "tanda.toml"))
        self.st = Store(self.cfg.db)
        self.item = self.st.add("TRIAGE", "x")
        self.port = self.start("127.0.0.1")

    def tearDown(self):
        shutil.rmtree(self.dir)

    def start(self, host):
        srv = ui.make_server(self.cfg, host, 0)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def request(self, method, path, body=None, port=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=5)
        try:
            conn.request(method, path, None if body is None else json.dumps(body),
                         {k.replace("_", "-"): v for k, v in headers.items()})
            r = conn.getresponse()
            return r.status, r.read().decode()
        finally:
            conn.close()

    def test_dashboard_requests_work(self):
        move = {"id": self.item, "state": "TODO"}
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/api/state", Host=f"localhost:{self.port}")[0], 200)
        self.assertEqual(self.request("POST", "/api/set", move, Content_Type="application/json")[0], 200)
        self.assertEqual(self.st.get(self.item)["state"], "TODO")

    def test_post_that_is_not_json_is_refused(self):
        # Browsers send these types cross-site without asking the server first (no CORS preflight).
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "text/plain; a=application/json"):
            for path, body in (("/api/set", {"id": self.item, "state": "TODO"}), ("/api/add", {"title": "evil"}),
                               ("/api/stop", {})):
                with self.subTest(ctype=ctype, path=path):
                    self.assertEqual(self.request("POST", path, body, Content_Type=ctype)[0], 415)
        self.assertEqual([(i["title"], i["state"]) for i in self.st.items()], [("x", "TRIAGE")])
        self.assertIsNone(self.st.meta("stop"))

    def test_unknown_host_is_refused(self):
        # DNS rebinding: evil.example resolves to 127.0.0.1, so the browser treats the dashboard as same-origin.
        host = f"evil.example:{self.port}"
        for path in ("/", "/api/state", f"/api/item/{self.item}"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path, Host=host)[0], 403)
        code, _ = self.request("POST", "/api/set", {"id": self.item, "state": "TODO"}, Host=host,
                               Content_Type="application/json")
        self.assertEqual(code, 403)
        self.assertEqual(self.st.get(self.item)["state"], "TRIAGE")

    def test_binding_every_interface_accepts_any_host_name(self):
        # Really listen on loopback, so the test never opens a port to the network.
        with mock.patch.object(ui, "ThreadingHTTPServer", lambda _, h: ThreadingHTTPServer(("127.0.0.1", 0), h)):
            port = self.start("0.0.0.0")
        self.assertEqual(self.request("GET", "/api/state", port=port, Host=f"my-machine.lan:{port}")[0], 200)

    def test_unknown_state_is_refused(self):
        code, body = self.request("POST", "/api/set", {"id": self.item, "state": "NOPE"},
                                  Content_Type="application/json")
        self.assertEqual(code, 400)
        self.assertIn("READY", json.loads(body)["error"])
        self.assertEqual(self.st.get(self.item)["state"], "TRIAGE")


if __name__ == "__main__":
    unittest.main()
