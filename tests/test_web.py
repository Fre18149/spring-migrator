"""Tests for the dashboard's non-HTTP logic (python3 -m unittest discover -s tests)."""
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import spring_migrate_web as web  # noqa: E402


class SchemaTest(unittest.TestCase):
    def test_schema_follows_cli(self):
        schema = web.option_schema()
        dests = {o["dest"]: o for o in schema["migrate"]}
        self.assertEqual(dests["target"]["kind"], "choice")
        self.assertIn("4.1", dests["target"]["choices"])
        self.assertEqual(dests["skip_tests"]["kind"], "flag")
        self.assertEqual(dests["internal_group"]["kind"], "list")
        self.assertEqual(dests["retries"]["kind"], "int")
        self.assertNotIn("report_dir", dests)       # set by the dashboard
        self.assertNotIn("interactive", dests)      # needs a terminal

    def test_argv(self):
        schema = web.option_schema()
        argv = web.build_argv("migrate", "/p", {"target": "3.5", "skip_tests": True, "dry_run": False, "retries": 2,
                                                "internal_group": ["com.acme", "org.corp"], "build_args": "-s s.xml"},
                              schema, Path("/r"), Path("/o"))
        a = argv[2:]
        self.assertEqual(a[:3], [str(web.TOOL), "migrate", "/p"])
        self.assertIn("--skip-tests", a)
        self.assertNotIn("--dry-run", a)
        self.assertEqual(a[a.index("--target") + 1], "3.5")
        self.assertNotIn("--retries", a)           # equals the default
        self.assertEqual([a[i + 1] for i, x in enumerate(a) if x == "--internal-group"], ["com.acme", "org.corp"])
        self.assertEqual(a[a.index("--build-args") + 1], "-s s.xml")
        self.assertEqual(a[-2:], ["--report-dir", "/r"])
        scan = web.build_argv("scan", "/p", {"json": False}, schema, Path("/r"), Path("/o/scan.md"))
        self.assertEqual(scan[-2:], ["--out", "/o/scan.md"])


class CatchupWebTest(unittest.TestCase):
    def test_catchup_argv_and_schema(self):
        schema = web.option_schema()
        dests = {o["dest"] for o in schema["catchup"]}
        self.assertTrue({"target", "skip_tests", "openjpa_missing_references"} <= dests)
        self.assertFalse(dests & web.CATCHUP_INTERNAL)                    # the dashboard passes these itself
        argv = web.build_argv("catchup", "/p", {"target": "3.5", "steps": "2,4", "openjpa_missing_references": ""},
                              schema, Path("/r"), Path("/o"))
        self.assertEqual(argv[3:], ["catchup", "/p", "--target", "3.5", "--steps", "2,4", "--yes", "--report-dir", "/r"])
        argv = web.build_argv("catchup", "/p", {}, schema, Path("/r"), Path("/o"))
        self.assertIn("open", argv)


class CopyTest(unittest.TestCase):
    def test_only_build_output_is_skipped(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "pom.xml").write_text("<project/>")
            for d in ("target", "src/main/frontend/build", "src/main/frontend/node_modules"):
                (root / d).mkdir(parents=True)
                (root / d / "x").write_text("x")
            out = root.parent / (root.name + "-copy")
            web.shutil.copytree(root, out, ignore=web.build_output_ignore)
            try:
                self.assertFalse((out / "target").exists())
                self.assertTrue((out / "src/main/frontend/build/x").exists())     # not a build output
                self.assertFalse((out / "src/main/frontend/node_modules").exists())
            finally:
                web.shutil.rmtree(out)


class TrackerTest(unittest.TestCase):
    def test_stages(self):
        t = web.StageTracker()
        for line in """[preflight] JDK 21
[baseline] build + tests on the ORIGINAL code
[baseline] OK
[deps] checking 2 parent/BOM/dependency reference(s)
[stage 1-boot-2.7-latest] Spring Boot 2.7.13 -> latest 2.7.x
[stage 1-boot-2.7-latest] build + tests
[stage 1-boot-2.7-latest] build OK
[stage 2-boot-3.5] Spring Boot 3.5
  legacy: pom.xml: something
  fixer: Dockerfile: something
[stage 2-boot-3.5] attempt 1 failed (exit 1); retrying in 30s
[stage 2-boot-3.5] build + tests
[stage 2-boot-3.5] BUILD/TESTS FAILED
[done] report: /r/MIGRATION_REPORT.md
[done] stopped at stage 2-boot-3.5. Automated changes are committed""".splitlines():
            t.feed(line)
        t.close("stopped")
        st = {s["key"]: s for s in t.steps}
        self.assertEqual([s["key"] for s in t.steps], ["preflight", "baseline", "deps", "1-boot-2.7-latest", "2-boot-3.5"])
        self.assertEqual(st["baseline"]["status"], "ok")
        self.assertEqual(st["1-boot-2.7-latest"]["status"], "ok")
        self.assertEqual(st["2-boot-3.5"]["status"], "failed")
        self.assertEqual(st["2-boot-3.5"]["changes"], 2)
        self.assertEqual(st["2-boot-3.5"]["title"], "Spring Boot 3.5")
        self.assertEqual(t.summary["stopped_at"], "2-boot-3.5")

    def test_error_marks_step(self):
        t = web.StageTracker()
        t.feed("[preflight] JDK 21")
        t.feed("error: Not a git repository.")
        self.assertEqual(t.steps[0]["status"], "failed")
        self.assertEqual(t.summary["error"], "Not a git repository.")


    def test_plan_current_step_and_progress(self):
        t = web.StageTracker()
        t.feed("[plan] 1-boot-2.7-latest: Spring Boot 2.7 -> latest | 1b-openjpa-hibernate: OpenJPA -> Hibernate | 2-boot-3.5: Boot 3.5")
        self.assertEqual(["1-boot-2.7-latest", "1b-openjpa-hibernate", "2-boot-3.5"], [x["key"] for x in t.plan])
        self.assertEqual("OpenJPA -> Hibernate", t.plan[1]["title"])
        self.assertEqual({"total": 3, "done": 0, "index": None, "percent": 0}, t.progress())
        t.feed("[stage 1-boot-2.7-latest] Spring Boot 2.7 -> latest")
        t.feed("  [#######.............] stage 1 of 3, 2 s since the start")
        t.feed("  > OpenRewrite (1-boot-2.7-latest) - log: /r/logs/1-boot-2.7-latest-rewrite.log")
        self.assertEqual("OpenRewrite (1-boot-2.7-latest)", t.phase["what"])
        self.assertEqual("1-boot-2.7-latest", t.phase["step"])
        self.assertEqual("/r/logs/1-boot-2.7-latest-rewrite.log", t.build_log)
        self.assertEqual({"total": 3, "done": 0, "index": 0, "percent": 17}, t.progress())
        self.assertEqual(0, t.steps[0]["changes"])                         # step and progress lines are no changes
        t.feed("[stage 1-boot-2.7-latest] build OK (60 s for the stage)")
        self.assertIsNone(t.phase)                                          # the step ended with its stage
        t.feed("[stage 1b-openjpa-hibernate] OpenJPA -> Hibernate")
        t.feed("  > OpenJPA -> Hibernate: code, mappings and configuration")
        self.assertNotIn("log", t.phase)
        self.assertEqual("/r/logs/1-boot-2.7-latest-rewrite.log", t.build_log)   # the last build's log stays
        self.assertEqual({"total": 3, "done": 1, "index": 1, "percent": 50}, t.progress())


class ServerTest(unittest.TestCase):
    """Runs the real HTTP server with a fake tool, to check queueing, streaming state and persistence."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.project = root / "proj"
        self.project.mkdir()
        (self.project / "pom.xml").write_text("<project/>")
        fake = root / "fake_tool.py"
        fake.write_text("import sys, time\nprint('[preflight] JDK 21', flush=True)\nprint('[stage 1-x] Step one', flush=True)\n"
                        "time.sleep(0.3)\nprint('[stage 1-x] build OK', flush=True)\nprint('[done] report: x', flush=True)\n")
        self.old_tool = web.TOOL
        web.TOOL = fake
        self.store = web.JobStore(root / "state", parallel=1)
        web.Handler.store, web.Handler.token = self.store, None
        self.srv = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        web.TOOL = self.old_tool
        self.tmp.cleanup()

    def call(self, path, body=None, headers=None):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", **(headers or {})})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def test_queue_runs_jobs_one_after_the_other(self):
        jobs = self.call("/api/jobs", {"command": "migrate", "projects": [str(self.project)] * 2, "options": {}, "copy": False})
        self.assertEqual(len(jobs), 2)
        deadline = time.time() + 20
        while time.time() < deadline:
            state = {j["id"]: j for j in self.call("/api/jobs")}
            self.assertLessEqual(sum(1 for j in state.values() if j["status"] == "running"), 1)
            if all(j["status"] == "succeeded" for j in state.values()):
                break
            time.sleep(0.1)
        detail = self.call(f"/api/jobs/{jobs[0]['id']}")
        self.assertEqual(detail["status"], "succeeded")
        self.assertEqual([s["status"] for s in detail["steps"]], ["ok", "ok"])
        self.assertIn("[stage 1-x] build OK", detail["lines"])
        # history survives a restart of the dashboard
        again = web.JobStore(self.store.root, parallel=1)
        self.assertEqual(again.jobs[jobs[0]["id"]].d["status"], "succeeded")

    def test_build_output_of_the_running_step(self):
        fake = Path(self.tmp.name) / "fake_build.py"
        fake.write_text("import sys, time\nfrom pathlib import Path\n"
                        "log = Path(sys.argv[sys.argv.index('--report-dir') + 1]) / 'logs' / '1-x-build.log'\n"
                        "log.parent.mkdir(parents=True, exist_ok=True)\nlog.write_text('[INFO] Building app 1\\n')\n"
                        "print('[plan] 1-x: Step one | 2-x: Step two', flush=True)\nprint('[stage 1-x] Step one', flush=True)\n"
                        "print(f'  > build + tests (1-x) - log: {log}', flush=True)\n"
                        "time.sleep(1.5)\nwith log.open('a') as f: f.write('Tests run: 3\\n')\ntime.sleep(1.5)\n"
                        "print('  > secret - log: /etc/passwd', flush=True)\ntime.sleep(1.5)\n"
                        "print('[stage 1-x] build OK', flush=True)\n")
        web.TOOL = fake
        job = self.call("/api/jobs", {"command": "migrate", "projects": [str(self.project)], "options": {}, "copy": False})[0]
        deadline, first = time.time() + 15, None
        while time.time() < deadline and not first:
            r = self.call(f"/api/jobs/{job['id']}/buildlog?offset=-1")
            first = r if r["path"] else None
            time.sleep(0.1)
        self.assertIsNotNone(first)
        self.assertEqual("[INFO] Building app 1\n", first["text"])
        j = self.call(f"/api/jobs/{job['id']}")
        self.assertEqual(["1-x", "2-x"], [x["key"] for x in j["plan"]])
        self.assertEqual("build + tests (1-x)", j["phase"]["what"])
        self.assertEqual(25, j["progress"]["percent"])
        while time.time() < deadline:
            r = self.call(f"/api/jobs/{job['id']}/buildlog?offset={first['offset']}&path={first['path']}")
            if r["text"]:
                break
            time.sleep(0.1)
        self.assertEqual("Tests run: 3\n", r["text"])                                    # only what was added
        while time.time() < deadline and self.call(f"/api/jobs/{job['id']}")["phase"]["what"] != "secret":
            time.sleep(0.1)
        self.assertIsNone(self.call(f"/api/jobs/{job['id']}/buildlog?offset=-1")["path"])   # not a file of the job

    def test_cross_origin_post_refused(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.call("/api/jobs", {"projects": [str(self.project)]}, {"Origin": "https://evil.example"})
        self.assertEqual(e.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
