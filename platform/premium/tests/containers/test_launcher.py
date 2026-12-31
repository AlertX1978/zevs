"""Z-T5: the launcher in real containers, with no agent at all.

Most tests give the launcher shorter times (`FAST`); the class `RealTimes` uses the true ones.
"""

from __future__ import annotations

import time
import unittest

from tests.containers.harness import DockerTest, docker, needs_docker

FAST = {
    "PATIENCE_SECONDS": 12,
    "BOOT_PATIENCE_SECONDS": 24,
    "STOP_SECONDS": {"api": 6, "lab": 6, "tools": 6},
}


@needs_docker
class Choosing(DockerTest):
    def test_no_empty_and_unreadable_current_mean_free(self):
        self.stack.package("good")
        name = self.launcher(**FAST)
        self.stack.wait_runs(name, "free")
        for text in ("", "good\n", "good x\n", "../good 1\n", "good 1 2\n"):
            self.stack.put("/premium/run/current", text)
            time.sleep(1.5)
            self.assertEqual(self.stack.runs(name), "free", repr(text))
        self.stack.current("good", 7)
        self.stack.wait_runs(name, "good")
        self.stack.sh("chmod 000 /premium/run/current")  # the launcher is uid 10001
        self.stack.wait_runs(name, "free")
        self.assertEqual(self.stack.logs(name).count("start free"), 2)

    def test_the_package_code_runs_and_not_the_free_code(self):
        # traps 1 and 2: the working folder /srv holds a platform_api and a library of the same name
        self.stack.package("good")
        self.stack.current("good", 1)
        name = self.launcher(**FAST)
        self.stack.wait_runs(name, "good", 20)
        self.assertEqual(self.stack.health(name)["library"], "package")
        self.assertEqual(self.stack.mark(), "good")
        self.assertIsNone(self.stack.note())
        self.stack.current("free", 2)
        self.stack.wait_runs(name, "free")
        self.assertEqual(self.stack.health(name)["library"], "image")

    def test_greater_and_smaller_numbers_both_switch(self):
        self.stack.package("one")
        self.stack.package("two")
        self.stack.current("one", 50)
        name = self.launcher(**FAST)
        self.stack.wait_runs(name, "one")
        self.stack.current("two", 900)
        self.stack.wait_runs(name, "two")
        self.stack.current("one", 3)
        self.stack.wait_runs(name, "one")
        # a new number for the folder that runs stops nothing
        self.stack.current("one", 4)
        time.sleep(2)
        self.assertEqual(self.stack.logs(name).count("start "), 3)

    def test_a_package_that_does_not_fit_or_is_damaged_is_not_started(self):
        self.stack.package("old", version="1.0.0")
        self.stack.package("python", python="3.12")
        self.stack.package("damaged")
        self.stack.sh("echo '# changed' >> /premium/packages/damaged/api/platform_api/main.py")
        self.stack.package("library")
        self.stack.sh("echo '#' >> /premium/packages/library/site/common/zt_lib.py")
        self.stack.package("short")
        self.stack.sh("rm /premium/packages/short/api/platform_api/__init__.py")
        self.stack.package("nothing")
        self.stack.sh("rm /premium/packages/nothing/PACKAGE.json")
        name = self.launcher(**FAST)
        for number, folder in enumerate(
            ("old", "python", "damaged", "library", "short", "nothing", "absent"), 1
        ):
            self.stack.current(folder, number)
            self.stack.wait_log(name, f"{folder} is not started")
            self.assertEqual(self.stack.runs(name), "free", folder)
            time.sleep(0.5)
            if folder in ("old", "python"):  # made for another version: normal after an update
                self.assertIsNone(self.stack.note(), folder)
            else:  # damage or a missing file is told at once
                self.assertEqual(self.stack.note()["folder"], folder)
                self.assertEqual(self.stack.note()["number"], number)
        self.assertEqual(self.stack.logs(name).count("start "), 1)


@needs_docker
class GoingBack(DockerTest):
    def fails(self, folder: str, number: int = 1, **how) -> str:
        self.stack.package(folder)
        self.stack.behave(folder, **how)
        self.stack.current(folder, number)
        name = self.launcher(**FAST)
        self.stack.wait_log(name, "start free", 60)
        self.stack.wait_runs(name, "free")
        return name

    def assert_note(self, folder: str, number: int, lasting: bool = True) -> None:
        self.assertEqual(
            self.stack.note(),
            {"folder": folder, "number": number, "reason": "start_api", "lasting": lasting},
        )

    def test_ends_at_once_a_second_try_and_the_free_code(self):
        name = self.fails("ends", crash=True)
        self.assertEqual(self.stack.logs(name).count("start ends"), 2)
        self.assert_note("ends", 1)
        self.assertEqual(self.stack.mark(), "")
        time.sleep(3)
        self.assertEqual(self.stack.logs(name).count("start ends"), 2)

    def test_hangs_no_second_try(self):
        name = self.fails("hangs", hang=True)
        self.assertEqual(self.stack.logs(name).count("start hangs"), 1)
        self.assert_note("hangs", 1)
        waited = self.stack.seconds_between(name, "start hangs", "start free")
        self.assertTrue(12 <= waited < 25, waited)

    def test_answers_as_another_folder(self):
        self.fails("other", claim="free")
        self.assert_note("other", 1)

    def test_a_slow_start_inside_the_wait_stays(self):
        self.stack.package("slow")
        self.stack.behave("slow", start_after=6)
        self.stack.current("slow", 1)
        name = self.launcher(**FAST)
        self.stack.wait_runs(name, "slow", 30)
        self.assertIsNone(self.stack.note())

    def test_ends_after_each_good_start_the_third_end_goes_back(self):
        name = self.fails("falls", end_after=3)
        self.assertEqual(self.stack.logs(name).count("start falls"), 3)
        self.assertEqual(self.stack.logs(name).count("falls answers"), 3)
        self.assert_note("falls", 1)

    def test_two_memory_kills_stay_the_third_goes_back(self):
        self.stack.package("hungry")
        self.stack.behave("hungry", memory_after=3, memory_times=2)
        self.stack.current("hungry", 1)
        name = self.launcher(options=("--memory", "160m", "--memory-swap", "160m"), **FAST)
        self.stack.wait_log(name, "hungry answers", 60, count=2)
        self.stack.wait_log(name, "hungry ended ([-9])", 60, count=2)
        # the third start stays
        self.stack.wait_log(name, "hungry answers", 60, count=3)
        time.sleep(5)
        self.assertEqual(self.stack.runs(name), "hungry")
        self.assertIsNone(self.stack.note())

        # and a third kill inside the window turns Premium off
        self.stack.package("glutton")
        self.stack.behave("glutton", memory_after=3)
        self.stack.current("glutton", 2)
        self.stack.wait_log(name, "start free", 90)
        self.assertEqual(self.stack.logs(name).count("glutton ended ([-9])"), 3)
        self.assert_note("glutton", 2)

    def test_the_note_counts_after_a_restart_and_a_new_number_tries_again(self):
        name = self.fails("broken", crash=True)
        docker("restart", name)
        self.stack.wait_runs(name, "free")
        self.assertEqual(self.stack.logs(name).count("start broken"), 2)
        self.assertIn("did not start before (note)", self.stack.logs(name))
        self.stack.behave("broken")
        self.stack.current("broken", 2)
        self.stack.wait_runs(name, "broken")
        for _ in range(20):  # the launcher deletes the note at its next look
            if self.stack.note() is None:
                break
            time.sleep(0.3)
        self.assertIsNone(self.stack.note())

    def test_two_restarts_of_the_container_change_nothing(self):
        self.stack.package("good")
        self.stack.current("good", 1)
        name = self.launcher(**FAST)
        self.stack.wait_runs(name, "good")
        for _ in range(2):
            docker("restart", name)
            self.stack.wait_runs(name, "good")
        self.assertIsNone(self.stack.note())
        self.assertNotIn("ended", self.stack.logs(name))

    def test_slow_after_a_restart_gets_the_longer_wait(self):
        self.stack.package("good")
        self.stack.current("good", 1)
        name = self.launcher(**FAST)
        self.stack.wait_runs(name, "good")
        self.stack.behave("good", start_after=17)  # more than 12, less than 24
        docker("restart", name)
        self.stack.wait_runs(name, "good", 40)
        self.assertIsNone(self.stack.note())

    def test_too_slow_after_a_restart_counts_only_until_the_next_start(self):
        self.stack.package("good")
        self.stack.current("good", 1)
        name = self.launcher(**FAST)
        self.stack.wait_runs(name, "good")
        self.stack.behave("good", start_after=100)
        docker("restart", name)
        self.stack.wait_log(name, "start free", 60)
        self.stack.wait_runs(name, "free")
        self.assert_note("good", 1, lasting=False)
        self.stack.behave("good")
        time.sleep(3)
        self.assertEqual(self.stack.runs(name), "free")  # not tried again in this container
        docker("restart", name)
        self.stack.wait_runs(name, "good")
        self.assertIsNone(self.stack.note())
        self.assertEqual(self.stack.sh("cat /premium/run/current"), "good 1\n")

    def test_without_the_mark_a_restart_gets_the_usual_wait(self):
        self.stack.package("good")
        self.stack.behave("good", start_after=17)
        self.stack.current("good", 1)
        name = self.launcher(**FAST)
        self.stack.wait_log(name, "start free", 60)
        self.assert_note("good", 1)


@needs_docker
class FullInbox(DockerTest):
    small_inbox = True

    def test_the_note_cannot_be_written_and_the_way_back_still_works(self):
        self.stack.package("broken")
        self.stack.behave("broken", crash=True)
        self.stack.sh("dd if=/dev/zero of=/premium-inbox/fill bs=1024 count=200 2>/dev/null; true")
        self.stack.current("broken", 1)
        name = self.launcher(**FAST)
        self.stack.wait_log(name, "start free")
        self.stack.wait_runs(name, "free")
        time.sleep(4)
        self.assertEqual(self.stack.logs(name).count("start broken"), 2)
        self.assertIn("could not be written", self.stack.logs(name))
        self.assertIsNone(self.stack.note())


@needs_docker
class Stopping(DockerTest):
    def test_docker_stop_is_quick_and_leaves_no_note(self):
        self.stack.package("good")
        self.stack.current("good", 1)
        name = self.launcher(**FAST)
        self.stack.wait_runs(name, "good")
        start = time.monotonic()
        docker("stop", name)
        self.assertLess(time.monotonic() - start, 15)
        self.assertEqual(self.stack.inspect(name, "{{.State.ExitCode}}"), "0")
        self.assertIsNone(self.stack.note())

    def test_a_program_that_ignores_sigterm_is_killed_at_a_switch(self):
        self.stack.package("stubborn")
        self.stack.behave("stubborn", ignore_term=True)
        self.stack.current("stubborn", 1)
        name = self.launcher(**FAST)
        self.stack.wait_runs(name, "stubborn")
        self.stack.current("free", 2)
        self.stack.wait_runs(name, "free", 30)
        self.assertIn("did not stop in 6 s: killed", self.stack.logs(name))


@needs_docker
class LabAndTools(DockerTest):
    """They have no free code: they wait, and they write no note."""

    def lab_package(self, folder: str, how: str) -> None:
        app = (
            "async def app(scope, receive, send):\n"
            "    if scope['type'] == 'lifespan':\n"
            "        await receive(); await send({'type': 'lifespan.startup.complete'})\n"
            "        await receive(); return\n"
            "    await send({'type': 'http.response.start', 'status': 200, 'headers': []})\n"
            "    await send({'type': 'http.response.body', 'body': b'{}'})\n"
            f"def build_default():\n    {how}\n    return app\n"
        )
        root = self.stack.temp / f"lab-{folder}"
        from tests.containers.harness import make_package

        make_package(root, extra={"lab/kronoslab/__init__.py": "", "lab/kronoslab/app.py": app})
        self.stack.install(folder, root)

    def test_lab_waits_starts_and_waits_again(self):
        self.lab_package("good", "pass")
        self.lab_package("broken", "raise RuntimeError('invented')")
        name = self.launcher("lab", **FAST)
        time.sleep(3)
        self.assertNotIn("start ", self.stack.logs(name))
        self.stack.current("good", 1)
        self.stack.wait_log(name, "good answers")
        self.stack.current("broken", 2)
        self.stack.wait_log(name, "broken did not work")
        time.sleep(3)
        self.assertEqual(self.stack.logs(name).count("start broken"), 2)
        self.assertIsNone(self.stack.health(name, 8095, "/healthz"))
        self.stack.current("good", 3)
        self.stack.wait_log(name, "good answers", count=2)
        self.stack.current("free", 4)
        time.sleep(3)
        self.assertIsNone(self.stack.health(name, 8095, "/healthz"))

    def test_a_job_that_ignores_sigterm_ends_with_the_lab(self):
        app = (
            "import subprocess, sys\n"
            "JOB = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "time.sleep(600)  # training-job'\n"
            "async def app(scope, receive, send):\n"
            "    if scope['type'] == 'lifespan':\n"
            "        await receive(); await send({'type': 'lifespan.startup.complete'})\n"
            "        await receive(); return\n"
            "    await send({'type': 'http.response.start', 'status': 200, 'headers': []})\n"
            "    await send({'type': 'http.response.body', 'body': b'{}'})\n"
            "def build_default():\n"
            "    subprocess.Popen([sys.executable, '-c', JOB])\n"
            "    return app\n"
        )
        look = (
            "import glob\n"
            "found = [open(p, 'rb').read() for p in glob.glob('/proc/[0-9]*/cmdline')]\n"
            "print(sum(b'training-job' in c and b'glob' not in c for c in found))\n"
        )
        root = self.stack.temp / "lab-job"
        from tests.containers.harness import make_package

        make_package(root, extra={"lab/kronoslab/__init__.py": "", "lab/kronoslab/app.py": app})
        self.stack.install("good", root)
        self.stack.current("good", 1)
        name = self.launcher("lab", **FAST)
        self.stack.wait_log(name, "good answers")

        def jobs() -> int:
            return int(docker("exec", name, "python", "-c", look))

        self.assertEqual(jobs(), 1)
        self.stack.current("free", 2)
        end = time.monotonic() + 20
        while jobs() and time.monotonic() < end:
            time.sleep(0.5)
        self.assertEqual(jobs(), 0)

    def test_tools_bridge_finds_its_neighbour(self):
        # trap 3: with PYTHONSAFEPATH a script does not find the module beside it
        bridge = (
            "import http.server, os, sys\n"
            "import netrules\n"
            "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
            "size = len(os.environ['MCP_BRIDGE_TOKEN'])\n"
            # one write: both bridges use the same log, and print() would mix their lines
            "os.write(1, f'bridge {port} {netrules.NAME} {size}\\n'.encode())\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.send_header('Content-Length', '0')\n"
            "        self.end_headers()\n"
            "http.server.HTTPServer(('0.0.0.0', port), H).serve_forever()\n"
        )
        from tests.containers.harness import make_package

        root = self.stack.temp / "tools"
        make_package(
            root,
            extra={
                "tools/bridge/mcp_bridge.py": bridge,
                "tools/bridge/netrules.py": "NAME = 'netrules'\n",
                "tools/search/common/x.py": "",
                "tools/fetch/common/x.py": "",
            },
        )
        self.stack.install("good", root)
        self.stack.put("/premium/run/tools-token", "t" * 32)
        self.stack.current("good", 1)
        name = self.launcher("tools", **FAST)
        self.stack.wait_log(name, "good answers")
        self.stack.wait_log(name, "bridge 8765 netrules 32")
        self.stack.wait_log(name, "bridge 8766 netrules 32")


@needs_docker
class RealTimes(DockerTest):
    """The true values: 150 s, 240 s after a start of the container."""

    def test_hangs_about_150_seconds(self):
        self.stack.package("hangs")
        self.stack.behave("hangs", hang=True)
        self.stack.current("hangs", 1)
        name = self.launcher()
        self.stack.wait_log(name, "start free", 200)
        self.stack.wait_runs(name, "free")
        waited = self.stack.seconds_between(name, "start hangs", "start free")
        print(f"\nhanging package: free code after {waited:.1f} s")
        self.assertTrue(150 <= waited < 165, waited)

    def test_140_seconds_is_still_good_and_200_after_a_restart(self):
        self.stack.package("slow")
        self.stack.behave("slow", start_after=140)
        self.stack.current("slow", 1)
        name = self.launcher()
        took = self.stack.wait_runs(name, "slow", 170)
        print(f"\nslow start: good after {took:.1f} s")
        self.stack.behave("slow", start_after=200)
        docker("restart", name)
        took = self.stack.wait_runs(name, "slow", 235)
        print(f"slow start after a restart: good after {took:.1f} s")
        self.assertIsNone(self.stack.note())


if __name__ == "__main__":
    unittest.main()
