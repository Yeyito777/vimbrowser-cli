from __future__ import annotations

import base64
import json
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
import unittest


PROJECT_DIR = Path(__file__).resolve().parents[1]
CLI = PROJECT_DIR / "bin" / "vimbrowser-cli"


class OneShotServer:
    """Minimal vimbrowser-ipc/1 server for non-mutating CLI tests."""

    def __init__(self, directory: Path, response: bytes) -> None:
        self.path = directory / "ipc.sock"
        self.response = response
        self.command = b""
        self.error: BaseException | None = None
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(self.path))
        self._listener.listen(1)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> OneShotServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self._listener.close()
        self._thread.join(timeout=1)
        if exc_type is None:
            if self._thread.is_alive():
                raise AssertionError("fake IPC server did not finish")
            if self.error is not None:
                raise self.error

    def _serve(self) -> None:
        try:
            connection, _ = self._listener.accept()
            with connection:
                while not self.command.endswith(b"\n"):
                    chunk = connection.recv(4096)
                    if not chunk:
                        break
                    self.command += chunk
                connection.sendall(self.response)
        except BaseException as exc:  # Surface background failures in the test.
            self.error = exc


class ScriptedServer:
    """Fake vimbrowser-ipc/1 server answering several connections by command name."""

    def __init__(self, directory: Path, replies: dict[str, bytes], delay: float = 0.0) -> None:
        self.path = directory / "ipc.sock"
        self.replies = replies
        self.delay = delay
        self.commands: list[str] = []
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(self.path))
        self._listener.listen(4)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> ScriptedServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self._listener.close()
        self._thread.join(timeout=1)

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            with connection:
                command = b""
                while not command.endswith(b"\n"):
                    chunk = connection.recv(4096)
                    if not chunk:
                        break
                    command += chunk
                text = command.decode("utf-8").strip()
                self.commands.append(text)
                name = text.split(" ", 1)[0]
                if name != "version":
                    time.sleep(self.delay)
                connection.sendall(self.replies.get(name, b"ERR unknown command\n"))


class CliExitTests(unittest.TestCase):
    def test_activity_exact_tab_lease_and_release(self) -> None:
        for duration in (0, 60000, 300000):
            with self.subTest(duration=duration), tempfile.TemporaryDirectory() as tmp:
                with OneShotServer(Path(tmp), b"OK\n") as server:
                    result = subprocess.run(
                        [str(CLI), "activity", "42", str(duration),
                         "--socket", str(server.path)],
                        capture_output=True, text=True, timeout=2)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(server.command, f"tab-activity 42 {duration}\n".encode())

    def test_activity_rejects_unbounded_duration_without_connecting(self) -> None:
        for duration in (-1, 300001):
            result = subprocess.run(
                [str(CLI), "activity", "42", str(duration), "--socket", "/nonexistent"],
                capture_output=True, text=True, timeout=2)
            self.assertEqual(result.returncode, 2)
            self.assertIn("milliseconds must be between", result.stderr)

    def test_help_exits(self) -> None:
        result = subprocess.run(
            [str(CLI), "-h"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage: vimbrowser-cli", result.stdout)

    def test_protocol_response_is_printed_and_process_exits(self) -> None:
        response = b'{"protocol":"vimbrowser-ipc","version":1}\n'
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-test-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                started = time.monotonic()
                result = subprocess.run(
                    [
                        str(CLI),
                        "protocol",
                        "--socket",
                        str(server.path),
                        "--timeout",
                        "1",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                elapsed = time.monotonic() - started

            self.assertEqual(server.command, b"protocol\n")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, response.decode())
            self.assertLess(elapsed, 1)

    def test_open_uses_background_tab_ipc(self) -> None:
        response = b'{"active_tabid":1,"tabs":[]}\n'
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-open-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = subprocess.run(
                    [
                        str(CLI), "open", "--socket", str(server.path),
                        "--timeout", "1", "https://example.com/path?q=1",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            server.command,
            b"open-background-tab https://example.com/path?q=1\n",
        )

    def test_open_context_uses_background_context_ipc(self) -> None:
        response = b'{"active_tabid":1,"tabs":[]}\n'
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-context-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = subprocess.run(
                    [
                        str(CLI), "open-context", "--socket", str(server.path),
                        "--timeout", "1", "work", "https://example.com",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            server.command,
            b"open-background-context-tab work https://example.com\n",
        )


class FolderOpenTests(unittest.TestCase):
    def test_open_explains_brief_without_opening_a_tab(self) -> None:
        result = subprocess.run(
            [str(CLI), "open", "--socket", "/nonexistent/ipc.sock",
             "--brief", "about:blank"], capture_output=True, text=True, timeout=2)
        self.assertEqual(result.returncode, 2)
        self.assertIn("open-context --brief CONTEXT", result.stderr)

    def test_targeted_opens_use_one_background_command(self) -> None:
        cases = (
            (["open", "--folder", "42", "https://example.com/path?q=1"],
             "open-background-tab-in-folder 42 https://example.com/path?q=1"),
            (["open", "--folder", "0", "two", "words", "--folder", "query"],
             "open-background-tab-in-folder 0 two words --folder query"),
            (["open-context", "--folder", "42", "work", "https://example.com"],
             "open-background-context-tab-in-folder 42 work https://example.com"),
            (["open-context", "--folder", "0", "work", "/tmp/local", "page.html"],
             "open-background-context-tab-in-folder 0 work /tmp/local page.html"),
            (["open", "--folder", "18446744073709551615", "about:blank"],
             "open-background-tab-in-folder 18446744073709551615 about:blank"),
        )
        response = b'{"active_tabid":1,"tabs":[]}\n'
        for argv, expected in cases:
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as tmp:
                with OneShotServer(Path(tmp), response) as server:
                    result = subprocess.run(
                        [str(CLI), argv[0], "--socket", str(server.path), *argv[1:]],
                        capture_output=True, text=True, timeout=2,
                    )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(server.command, expected.encode() + b"\n")
                self.assertEqual(result.stdout, response.decode())

    def test_invalid_folder_fails_before_connecting(self) -> None:
        for command in ("open", "open-context"):
            for folder in ("-1", "+1", "1.0", "abc", "１２", "",
                           "18446744073709551616", "1\nopen-tab"):
                with self.subTest(command=command, folder=folder):
                    tail = ["work", "about:blank"] if command == "open-context" else ["about:blank"]
                    result = subprocess.run(
                        [str(CLI), command, "--socket", "/nonexistent/ipc.sock",
                         f"--folder={folder}", *tail],
                        capture_output=True, text=True, timeout=2,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("folder must be", result.stderr)

    def test_missing_target_fails_before_connecting(self) -> None:
        for argv in (["open", "--folder", "0"],
                     ["open-context", "--folder", "0", "work"]):
            result = subprocess.run(
                [str(CLI), *argv], capture_output=True, text=True, timeout=2)
            self.assertEqual(result.returncode, 2)
            self.assertIn("missing target", result.stderr)

    def test_browser_errors_do_not_fallback_to_open_then_move(self) -> None:
        for response in (b"ERR no such folder\n", b"ERR unknown command\n"):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as tmp:
                with OneShotServer(Path(tmp), response) as server:
                    result = subprocess.run(
                        [str(CLI), "open", "--socket", str(server.path),
                         "--folder", "42", "about:blank"],
                        capture_output=True, text=True, timeout=2,
                    )
                self.assertEqual(result.returncode, 1)
                self.assertIn(response.decode().strip(), result.stderr)
                self.assertEqual(server.command,
                                 b"open-background-tab-in-folder 42 about:blank\n")


class ReplyTests(unittest.TestCase):
    def reply(self, response: bytes, command: str, *args: str):
        with tempfile.TemporaryDirectory() as tmp:
            with OneShotServer(Path(tmp), response) as server:
                return subprocess.run(
                    [str(CLI), command, "--socket", str(server.path), *args],
                    capture_output=True, text=True, timeout=2)

    def test_structured_failures_are_nonzero_and_stay_json(self):
        response = b'{"ok":false,"error":{"code":"fixture"}}\n'
        for args in (("frame-tree", "7"), ("tabs", "--json"), ("status",),
                     ("screenshot", "7", "--json"), ("open-context", "--brief", "work", "about:blank")):
            with self.subTest(args=args):
                result = self.reply(response, *args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(json.loads(result.stdout), json.loads(response))

    def test_bad_tabs_reply_does_not_mean_no_tabs(self):
        for response in (b'{"ok":false}', b'{}', b'{"tabs":null}', b'{"tabs":[null]}'):
            with self.subTest(response=response):
                result = self.reply(response, "tabs")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn("No tabs", result.stdout)
                self.assertNotIn("Traceback", result.stderr)
        result = self.reply(b'{"tabs":[]}', "tabs")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "No tabs\n")

    def test_incomplete_json_is_not_printed(self):
        for args in (("tabs", "--json"), ("screenshot", "7", "--json"), ("screenshot", "7")):
            with self.subTest(args=args):
                result = self.reply(b'{"data":"PRIVATE', *args)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("PRIVATE", result.stdout + result.stderr)
                self.assertIn("invalid JSON", result.stderr)

    def test_missing_open_confirmation_warns_about_the_outcome(self):
        for args, response in ((("open", "about:blank"), b""),
                               (("open-context", "--brief", "work", "about:blank"), b'{"ok":true}'),
                               (("open-context", "--brief", "work", "about:blank"), b'{"tab":')):
            with self.subTest(args=args, response=response):
                result = self.reply(response, *args)
                self.assertEqual(result.returncode, 1)
                self.assertIn("do not blindly retry", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_screenshot_output_failure_has_no_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.reply(b'{"data":"YWJj"}', "screenshot", "7", "-o", tmp)
        self.assertEqual(result.returncode, 1)
        self.assertIn("screenshot", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_screenshot_success_retains_all_output_modes(self):
        response = b'{"data":"YWJj","tabid":7}\n'
        self.assertEqual(self.reply(response, "screenshot", "7").stdout, "abc")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "new" / "file.png"
            raw = self.reply(response, "screenshot", "7", "--json", "-o", str(output))
            self.assertEqual(raw.stdout, response.decode())
            self.assertFalse(output.exists())
            saved = self.reply(response, "screenshot", "7", "-o", str(output))
            self.assertEqual(saved.returncode, 0, saved.stderr)
            self.assertEqual(output.read_bytes(), b"abc")
            self.assertEqual(json.loads(saved.stdout), {"path": str(output), "bytes": 3, "tabid": 7})


class StdinPayloadTests(unittest.TestCase):
    def run_cli(self, *args: str, input_text: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(CLI), *args], input=input_text, capture_output=True, text=True,
            timeout=2, check=False,
        )

    def test_js_preserves_exact_multiline_utf8_via_base64(self) -> None:
        source = "  const value = `$HOME  ${USER}`;\\n\nvalue + ' 👁️  ';  \n"
        response = b'{"ok":true,"value":"ok"}\n'
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-js-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = self.run_cli(
                    "js", "7", "--socket", str(server.path), "--timeout", "1",
                    input_text=source,
                )
        self.assertEqual(result.returncode, 0, result.stderr)
        command, tab, encoded = server.command.decode("utf-8").strip().split()
        self.assertEqual((command, tab), ("js-base64", "7"))
        self.assertEqual(base64.b64decode(encoded).decode("utf-8"), source)

    def test_frame_js_preserves_exact_payload_via_base64(self) -> None:
        source = "\n(() => 'two  spaces')()\n"
        response = b'{"ok":true,"value":"two  spaces"}\n'
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-frame-js-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = self.run_cli(
                    "frame-js", "7", "frame-A", "--socket", str(server.path),
                    "--timeout", "1", input_text=source,
                )
        self.assertEqual(result.returncode, 0, result.stderr)
        command, tab, frame, encoded = server.command.decode("utf-8").strip().split()
        self.assertEqual((command, tab, frame), ("frame-js-base64", "7", "frame-A"))
        self.assertEqual(base64.b64decode(encoded).decode("utf-8"), source)

    def test_raw_sends_one_exact_command_line(self) -> None:
        command = "network 7 detail request-$HOME"
        response = b'{"ok":true}\n'
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-raw-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = self.run_cli(
                    "raw", "--socket", str(server.path), "--timeout", "1",
                    input_text=command,
                )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(server.command, command.encode("utf-8") + b"\n")

    def test_network_execute_preserves_sensitive_json_via_base64(self) -> None:
        payload = {
            "version": 1,
            "templateRequestId": 73,
            "url": "https://mail.example.test/sync?opaque=$TOKEN",
            "method": "POST",
            "bodyUtf8": "line one\nline two $BODY",
            "headerOverrides": {"X-Framework-Xsrf-Token": "$SECRET"},
        }
        source = json.dumps(payload, ensure_ascii=False, indent=2)
        response = b'{"ok":true,"status":200}\n'
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-network-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = self.run_cli(
                    "network-execute", "--socket", str(server.path),
                    "--timeout", "1", "7", input_text=source,
                )

        self.assertEqual(result.returncode, 0, result.stderr)
        command, tab, encoded = server.command.rstrip(b"\n").split(b" ", 2)
        self.assertEqual((command, tab), (b"network-execute-base64", b"7"))
        self.assertEqual(base64.b64decode(encoded), source.encode("utf-8"))
        self.assertNotIn(b"$SECRET", server.command)
        self.assertEqual(result.stdout, response.decode())

    def test_network_execute_rejects_inline_payload(self) -> None:
        result = self.run_cli(
            "network-execute", "7", '{"version":1,"templateRequestId":1}',
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must be provided via stdin", result.stderr)

    def test_inline_and_missing_payloads_fail_before_ipc(self) -> None:
        cases = (
            (("js", "7", "document.title"), "JavaScript must be provided via stdin"),
            (("frame-js", "7", "frame-A", "document.title"), "JavaScript must be provided via stdin"),
            (("raw", "status"), "raw command must be provided via stdin"),
            (("network-execute", "7"), "network execute JSON payload is required on stdin"),
            (("js", "7"), "JavaScript is required on stdin"),
            (("frame-js", "7", "frame-A"), "JavaScript is required on stdin"),
            (("raw",), "raw command is required on stdin"),
        )
        for args, message in cases:
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)

    def test_invalid_js_stdin_fails_before_tab_lookup(self) -> None:
        for args in (("js", "@active"), ("frame-js", "@last", "frame-A")):
            for source, error in (("", "required on stdin"), ("x" * (1024**2 + 1), "exceeds")):
                with self.subTest(args=args, error=error):
                    result = self.run_cli(*args, "--socket", "/nonexistent/ipc.sock",
                                          input_text=source)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(error, result.stderr)

    def test_raw_rejects_multiple_lines_without_trimming(self) -> None:
        result = self.run_cli("raw", input_text="status\n")
        self.assertEqual(result.returncode, 2)
        self.assertIn("exactly one command line without CR, LF, or NUL", result.stderr)


class UploadFileTests(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(CLI), *args],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )

    def test_help_lists_upload_file(self) -> None:
        result = self.run_cli("-h")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("upload-file", result.stdout)
        self.assertIn("activate-control", result.stdout)

    def test_activate_control_sends_exact_handle(self) -> None:
        handle = "eh1_exact-control-capability"
        response = (
            b'{"ok":true,"tabid":7,"target":{"kind":"handle"},'
            b'"activation":{"dispatched":true,"user_activation":true}}\n'
        )
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-activate-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = self.run_cli(
                    "activate-control", "7", handle,
                    "--socket", str(server.path), "--timeout", "1",
                )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            server.command.decode("utf-8").strip(),
            f"activate-control 7 {handle}",
        )
        self.assertTrue(json.loads(result.stdout)["activation"]["user_activation"])

    def test_activate_control_rejects_malformed_handle_before_ipc(self) -> None:
        result = self.run_cli("activate-control", "7", "not-a-handle")
        self.assertEqual(result.returncode, 2)
        self.assertIn("handle is malformed", result.stderr)

    SCHEDULED = b'{"protocol":"vimbrowser-ipc","version":1,"features":["pointer-scheduled-moves"]}\n'
    LEGACY = b'{"protocol":"vimbrowser-ipc","version":1}\n'

    def _input_command(self, *args: str, stdin: str | None = None,
                       response: bytes = b'{"ok":true,"tabid":7}\n',
                       version: bytes = SCHEDULED, delay: float = 0.0):
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-input-") as tmp:
            name = args[0] if args[0] != "pointer" else "pointer-gesture"
            with ScriptedServer(Path(tmp), {"version": version, name: response}, delay) as server:
                result = subprocess.run(
                    [str(CLI), *args, "--socket", str(server.path), "--timeout", "1"],
                    input=stdin, capture_output=True, text=True, timeout=30, check=False)
        sent = [c for c in server.commands if not c.startswith("version")]
        command = sent[-1].split(" ") if sent else []
        payload = json.loads(base64.b64decode(command[2])) if len(command) == 3 else None
        return result, command, payload

    def test_input_region_encodes_frame_and_point(self) -> None:
        result, command, payload = self._input_command(
            "input-region", "7", "--frame", "5-ABC", "--at", "120.5,40")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(command[:2], ["input-region", "7"])
        self.assertEqual(payload, {"version": 1, "frame_id": "5-ABC", "x": 120.5, "y": 40.0})

    def test_pointer_click_encodes_viewport_steps(self) -> None:
        handle = "ph1_0123456789abcdef0123456789abcdef"
        result, command, payload = self._input_command(
            "pointer", "7", handle, "click", "--at", "212.5,96", "--hold", "90")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(command[:2], ["pointer-gesture", "7"])
        self.assertEqual(payload["handle"], handle)
        self.assertEqual(payload["bound"], "element")
        self.assertEqual([(s["type"], s["x"], s["y"]) for s in payload["steps"]],
                         [("move", 212.5, 96.0), ("down", 212.5, 96.0), ("up", 212.5, 96.0)])
        self.assertEqual(payload["steps"][-1]["delay_ms"], 90)

    def test_pointer_drag_interpolates_a_frame_bound_path(self) -> None:
        result, _, payload = self._input_command(
            "pointer", "7", "ph1_0123456789abcdef0123456789abcdef", "drag", "--from", "100,50", "--to", "260,50",
            "--via", "180,56", "--duration", "480", "--frame-bound")
        self.assertEqual(result.returncode, 0, result.stderr)
        steps = payload["steps"]
        self.assertEqual(payload["bound"], "frame")
        self.assertEqual([s["type"] for s in steps[:2]], ["move", "down"])
        self.assertEqual(steps[-1]["type"], "up")
        self.assertEqual((steps[-1]["x"], steps[-1]["y"]), (260.0, 50.0))
        self.assertGreaterEqual(len(steps), 30)
        self.assertTrue(all(s["type"] == "move" for s in steps[2:-1]))

    def test_pointer_drag_uses_few_moves_when_the_browser_waits_for_frames(self) -> None:
        # Older browsers ack each move only with a rendered frame (~1 s in an
        # off-screen window), so a 60 Hz path would outlast every timeout.
        for version in (self.LEGACY, b"ERR unknown command\n"):
            result, _, payload = self._input_command(
                "pointer", "7", "ph1_0123456789abcdef0123456789abcdef", "drag",
                "--from", "100,50", "--to", "260,50", "--frame-bound", version=version)
            self.assertEqual(result.returncode, 0, result.stderr)
            steps = payload["steps"]
            self.assertEqual([s["type"] for s in steps], ["move", "down"] + ["move"] * 8 + ["up"])
            self.assertEqual((steps[-2]["x"], steps[-1]["x"]), (260.0, 260.0))
            self.assertAlmostEqual(sum(s["delay_ms"] for s in steps[2:-1]), 600, delta=8)

    def test_pointer_drag_moves_can_be_set_exactly(self) -> None:
        for version in (self.LEGACY, self.SCHEDULED):
            result, _, payload = self._input_command(
                "pointer", "7", "ph1_0123456789abcdef0123456789abcdef", "drag",
                "--from", "100,50", "--to", "260,50", "--moves", "20", "--duration", "160",
                version=version)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(payload["steps"]), 23)
        bad = subprocess.run([str(CLI), "pointer", "7", "ph1_0123456789abcdef0123456789abcdef", "drag",
                              "--from", "1,1", "--to", "9,9", "--moves", "1", "--socket", "/nonexistent"],
                             capture_output=True, text=True, timeout=5)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("--moves must be", bad.stderr)

    def test_pointer_waits_for_the_gesture_beyond_the_default_timeout(self) -> None:
        # Disconnecting mid-gesture would not stop it, only hide the result.
        response = b'{"ok":true,"tabid":7,"gesture":{"dispatched_steps":11,"trusted":true}}\n'
        result, _, payload = self._input_command(
            "pointer", "7", "ph1_0123456789abcdef0123456789abcdef", "drag",
            "--from", "100,50", "--to", "260,50", response=response, version=self.LEGACY, delay=1.6)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["gesture"]["dispatched_steps"], 11)
        self.assertEqual(len(payload["steps"]), 11)

    def test_pointer_drag_may_leave_its_element_by_default(self) -> None:
        # A slider knob is pressed on the knob and released far along the track.
        handle = "ph1_0123456789abcdef0123456789abcdef"
        result, _, payload = self._input_command(
            "pointer", "7", handle, "drag", "--from", "1033,765", "--to", "1160,765")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(payload["bound"], "frame")
        _, _, payload = self._input_command(
            "pointer", "7", handle, "drag", "--from", "1033,765", "--to", "1040,765", "--element-bound")
        self.assertEqual(payload["bound"], "element")
        _, _, payload = self._input_command("pointer", "7", handle, "click", "--at", "5,5")
        self.assertEqual(payload["bound"], "element")
        press = '[{"type":"down","x":1,"y":1},{"type":"move","x":90,"y":1},{"type":"up","x":90,"y":1}]'
        _, _, payload = self._input_command("pointer", "7", handle, "steps", stdin=press)
        self.assertEqual(payload["bound"], "frame")
        _, _, payload = self._input_command("pointer", "7", handle, "steps",
                                            stdin='[{"type":"move","x":1,"y":1}]')
        self.assertEqual(payload["bound"], "element")
        both = subprocess.run([str(CLI), "pointer", "7", handle, "drag", "--from", "1,1", "--to", "9,9",
                               "--frame-bound", "--element-bound", "--socket", "/nonexistent"],
                              capture_output=True, text=True, timeout=5)
        self.assertEqual(both.returncode, 2)

    def test_pointer_refusals_say_what_to_change(self) -> None:
        handle = "ph1_0123456789abcdef0123456789abcdef"
        drag = ("pointer", "7", handle, "drag", "--from", "10,10", "--to", "300,10")

        def refused(code: str, sent: int, *extra: str) -> str:
            response = ('{"ok":false,"error":{"code":"%s","message":"m"},'
                        '"gesture":{"dispatched_steps":%d,"button_released":true}}\n' % (code, sent))
            result, _, _ = self._input_command(*drag, *extra, response=response.encode())
            self.assertEqual(result.returncode, 1)
            return json.loads(result.stdout)["hint"]

        self.assertIn("--at the same X,Y as --from", refused("outside_region", 0))
        self.assertIn("drop --element-bound", refused("outside_region", 5, "--element-bound"))
        self.assertIn("inside that frame and on screen", refused("outside_region", 5))
        self.assertIn("inside the same frame", refused("target_obscured", 5))
        self.assertIn("--at the same X,Y as --from", refused("target_obscured", 1))
        self.assertIn("inside the same frame", refused("target_obscured", 2))
        self.assertIn("mint a new one", refused("expired_handle", 0))

    def test_pointer_rejects_bad_input_before_ipc(self) -> None:
        for args, stdin, needle in (
            (["ph1_0123456789abcdef0123456789abcdef", "steps"], '[{"type":"jump","x":0,"y":0}]', "type move|down|up"),
            (["eh1_not-a-region-handle", "click", "--at", "1,1"], None, "handle is malformed"),
            (["ph1_0123456789abcdef0123456789abcdef", "click"], None, "click needs --at"),
            (["ph1_0123456789abcdef0123456789abcdef", "click", "--at=-4,2"], None, "non-negative"),
        ):
            bad = subprocess.run([str(CLI), "pointer", "7", *args, "--socket", "/nonexistent"],
                                 input=stdin, capture_output=True, text=True, timeout=5)
            self.assertEqual(bad.returncode, 2, args)
            self.assertIn(needle, bad.stderr)

    def test_separate_negative_point_is_rejected_before_ipc(self) -> None:
        # Older argparse treats "-4,2" as another option. The equals form
        # above always exercises the point validator itself.
        bad = self.run_cli("pointer", "7", "ph1_0123456789abcdef0123456789abcdef",
                           "click", "--at", "-4,2", "--socket", "/nonexistent")
        self.assertEqual(bad.returncode, 2)
        self.assertRegex(bad.stderr, "non-negative|argument --at: expected one argument")

    def test_pointer_refusal_is_nonzero_with_progress(self) -> None:
        response = (b'{"ok":false,"error":{"code":"target_obscured","message":"m"},'
                    b'"gesture":{"dispatched_steps":4,"button_released":true}}\n')
        result, _, _ = self._input_command(
            "pointer", "7", "ph1_0123456789abcdef0123456789abcdef", "drag", "--from", "10,10", "--to", "10,200", response=response)
        self.assertEqual(result.returncode, 1)
        self.assertTrue(json.loads(result.stdout)["gesture"]["button_released"])

    def test_key_input_text_and_named_key(self) -> None:
        result, command, payload = self._input_command("key-input", "7", "ph1_0123456789abcdef0123456789abcdef", stdin="W7KQ\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(command[0], "key-input")
        self.assertEqual(payload, {"version": 1, "handle": "ph1_0123456789abcdef0123456789abcdef", "text": "W7KQ"})
        result, _, payload = self._input_command("key-input", "7", "ph1_0123456789abcdef0123456789abcdef", "--key", "Enter")
        self.assertEqual(payload["key"], "Enter")
        bad = subprocess.run([str(CLI), "key-input", "7", "ph1_0123456789abcdef0123456789abcdef", "--socket", "/nonexistent"],
                             input="a\tb", capture_output=True, text=True, timeout=5)
        self.assertEqual(bad.returncode, 2)

    def test_css_target_and_paths_are_encoded_in_versioned_payload(self) -> None:
        response = (
            b'{"ok":true,"tabid":7,"file_count":2,'
            b'"target":{"kind":"css","match_count":1},'
            b'"input":{"multiple":true,"accept":""}}\n'
        )
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-upload-") as tmp:
            directory = Path(tmp)
            first = directory / "one file.txt"
            second = directory / "two.txt"
            first.write_text("one", encoding="utf-8")
            second.write_text("two", encoding="utf-8")
            with OneShotServer(directory, response) as server:
                result = self.run_cli(
                    "upload-file",
                    "7",
                    "css:#attachments",
                    str(first),
                    str(second),
                    "--socket",
                    str(server.path),
                    "--timeout",
                    "1",
                )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["file_count"], 2)
            words = server.command.decode("utf-8").strip().split()
            self.assertEqual(words[:2], ["upload-file", "7"])
            self.assertEqual(len(words), 3)
            self.assertNotIn(str(first), server.command.decode("utf-8"))
            payload = json.loads(base64.b64decode(words[2], validate=True))
            self.assertEqual(payload["version"], 1)
            self.assertEqual(payload["target"], {"kind": "css", "value": "#attachments"})
            self.assertEqual(payload["paths"], [str(first.resolve()), str(second.resolve())])

    def test_explicit_input_index_target(self) -> None:
        response = b'{"ok":true,"tabid":2,"file_count":1}\n'
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-upload-") as tmp:
            directory = Path(tmp)
            upload = directory / "upload.bin"
            upload.write_bytes(b"payload")
            with OneShotServer(directory, response) as server:
                result = self.run_cli(
                    "upload-file", "2", "index:1", str(upload),
                    "--socket", str(server.path), "--timeout", "1",
                )

            self.assertEqual(result.returncode, 0, result.stderr)
            token = server.command.decode("utf-8").strip().split()[2]
            payload = json.loads(base64.b64decode(token, validate=True))
            self.assertEqual(payload["target"], {"kind": "index", "value": 1})

    def test_chooser_target_arms_versioned_payload_without_selector(self) -> None:
        response = (
            b'{"ok":true,"tabid":2,"target":{"kind":"chooser"},'
            b'"chooser":{"state":"armed","file_count":1,'
            b'"expires_in_ms":60000,"dialog_mode":"none"}}\n'
        )
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-upload-") as tmp:
            directory = Path(tmp)
            upload = directory / "resume.pdf"
            upload.write_bytes(b"pdf fixture")
            with OneShotServer(directory, response) as server:
                result = self.run_cli(
                    "upload-file", "2", "chooser", str(upload),
                    "--socket", str(server.path), "--timeout", "1",
                )

            self.assertEqual(result.returncode, 0, result.stderr)
            token = server.command.decode("utf-8").strip().split()[2]
            payload = json.loads(base64.b64decode(token, validate=True))
            self.assertEqual(payload["target"], {"kind": "chooser"})

    def test_activate_target_encodes_atomic_native_activation_selector(self) -> None:
        response = (
            b'{"ok":true,"tabid":2,"file_count":1,'
            b'"target":{"kind":"activate","match_count":1},'
            b'"chooser":{"state":"consumed","dialog_mode":"open"}}\n'
        )
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-upload-") as tmp:
            directory = Path(tmp)
            upload = directory / "resume.pdf"
            upload.write_bytes(b"pdf fixture")
            with OneShotServer(directory, response) as server:
                result = self.run_cli(
                    "upload-file", "2", "activate:#browse-resume", str(upload),
                    "--socket", str(server.path), "--timeout", "1",
                )

            self.assertEqual(result.returncode, 0, result.stderr)
            token = server.command.decode("utf-8").strip().split()[2]
            payload = json.loads(base64.b64decode(token, validate=True))
            self.assertEqual(
                payload["target"],
                {"kind": "activate", "value": "#browse-resume"},
            )

    def test_exact_handle_target_is_encoded_without_frame_or_selector(self) -> None:
        response = (
            b'{"ok":true,"tabid":2,"file_count":1,'
            b'"target":{"kind":"handle","match_count":1},'
            b'"chooser":{"state":"consumed","dialog_mode":"open"}}\n'
        )
        handle = "eh1_0123456789ABCDEF0123456789ABCDEF"
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-upload-") as tmp:
            directory = Path(tmp)
            upload = directory / "resume.pdf"
            upload.write_bytes(b"pdf fixture")
            with OneShotServer(directory, response) as server:
                result = self.run_cli(
                    "upload-file", "2", f"handle:{handle}", str(upload),
                    "--socket", str(server.path), "--timeout", "1",
                )

        self.assertEqual(result.returncode, 0, result.stderr)
        token = server.command.decode("utf-8").strip().split()[2]
        payload = json.loads(base64.b64decode(token, validate=True))
        self.assertEqual(payload["target"], {"kind": "handle", "value": handle})

    def test_chooser_status_and_cancel_have_cli_surfaces(self) -> None:
        response = (
            b'{"ok":true,"tabid":2,"target":{"kind":"chooser"},'
            b'"chooser":{"state":"armed","file_count":1}}\n'
        )
        for cli_name, ipc_name in (
            ("upload-file-status", "upload-file-status"),
            ("upload-file-cancel", "upload-file-cancel"),
        ):
            with self.subTest(command=cli_name):
                with tempfile.TemporaryDirectory(
                    prefix="vimbrowser-cli-upload-"
                ) as tmp:
                    with OneShotServer(Path(tmp), response) as server:
                        result = self.run_cli(
                            cli_name, "2", "--socket", str(server.path),
                            "--timeout", "1",
                        )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        server.command.decode("utf-8").strip(), f"{ipc_name} 2"
                    )

    def test_relative_path_is_rejected_before_ipc(self) -> None:
        result = self.run_cli("upload-file", "1", "#upload", "relative.txt")
        self.assertEqual(result.returncode, 2)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "invalid_path")
        self.assertIn("must be absolute", payload["error"]["message"])

    def test_nonexistent_path_is_rejected_without_echoing_path(self) -> None:
        missing = "/tmp/vimbrowser-cli-definitely-missing-upload-77a36f"
        result = self.run_cli("upload-file", "1", "#upload", missing)
        self.assertEqual(result.returncode, 2)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["code"], "invalid_path")
        self.assertNotIn(missing, result.stdout + result.stderr)

    def test_directory_is_rejected_as_non_regular(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-upload-") as tmp:
            result = self.run_cli("upload-file", "1", "#upload", tmp)
        self.assertEqual(result.returncode, 2)
        self.assertIn("not a regular file", json.loads(result.stdout)["error"]["message"])

    def test_invalid_index_target_is_structured_error(self) -> None:
        with tempfile.NamedTemporaryFile() as upload:
            result = self.run_cli("upload-file", "1", "index:-1", upload.name)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["error"]["code"], "invalid_target")

    def test_browser_structured_error_is_printed_and_exits_nonzero(self) -> None:
        response = (
            b'{"ok":false,"error":{"code":"target_not_file_input",'
            b'"message":"target is not an input of type file"}}\n'
        )
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-upload-") as tmp:
            directory = Path(tmp)
            upload = directory / "upload.txt"
            upload.write_text("not logged", encoding="utf-8")
            with OneShotServer(directory, response) as server:
                result = self.run_cli(
                    "upload-file", "1", "#ordinary-text-input", str(upload),
                    "--socket", str(server.path), "--timeout", "1",
                )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["error"]["code"], "target_not_file_input")
        self.assertNotIn(str(upload), result.stdout + result.stderr)


class FrameInspectionTests(unittest.TestCase):
    def test_named_frame_sends_same_exact_command(self) -> None:
        source = "  'héllo'\n"
        encoded = base64.b64encode(source.encode()).decode()
        for command, expected in (("frame-js", f"frame-js-base64 7 frame-A {encoded}"),
                                  ("frame-text", "frame-text 7 frame-A"),
                                  ("frame-html", "frame-html 7 frame-A")):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                with OneShotServer(Path(tmp), b"ok\n") as server:
                    result = subprocess.run(
                        [str(CLI), command, "7", "--frame", "frame-A", "--socket", str(server.path)],
                        input=source, capture_output=True, text=True, timeout=2)
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(server.command, (expected + "\n").encode())
                self.assertEqual(result.stdout, "ok\n")

    def test_options_between_positional_tab_and_frame(self) -> None:
        for command, expected in (("frame-js", b"frame-js-base64 7 frame-A MQ==\n"),
                                  ("frame-text", b"frame-text 7 frame-A\n"),
                                  ("frame-html", b"frame-html 7 frame-A\n")):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                with OneShotServer(Path(tmp), b"ok\n") as server:
                    result = subprocess.run(
                        [str(CLI), command, "7", "--socket", str(server.path), "frame-A"],
                        input=b"1", capture_output=True, timeout=2)
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(server.command, expected)

    def test_one_frame_is_required_before_ipc(self) -> None:
        for args in ((), ("frame-A", "--frame", "frame-B"),
                     ("--frame", "frame-A", "--frame", "frame-B"), ("--frame", "")):
            with self.subTest(args=args):
                result = self.run_cli("frame-text", "7", *args, "--socket", "/nonexistent/ipc.sock")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("frame", result.stderr)

    def test_json_flag_on_json_metadata_commands(self) -> None:
        for command in ("frame-tree", "status", "commands", "protocol", "version"):
            args = ["7"] if command == "frame-tree" else []
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                with OneShotServer(Path(tmp), b'{"ok":true}\n') as server:
                    result = self.run_cli(command, *args, "--json", "--socket", str(server.path))
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(server.command, (" ".join([command, *args]) + "\n").encode())
                self.assertEqual(json.loads(result.stdout), {"ok": True})

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(CLI), *args], capture_output=True, text=True, timeout=2,
            check=False,
        )

    def test_frame_tree_command(self) -> None:
        response = b'{"ok":true,"tabid":7,"main_frame_id":"main","frames":[]}\n'
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-frame-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = self.run_cli(
                    "frame-tree", "7", "--socket", str(server.path),
                    "--timeout", "1",
                )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(server.command, b"frame-tree 7\n")

    def test_inspect_controls_encodes_exact_frame_and_filters(self) -> None:
        response = (
            b'{"ok":true,"tabid":7,"frame":{"id":"frame-A"},'
            b'"inspection":{"match_count":1,"controls":[{'
            b'"handle":"eh1_token","role":"button","name":"Browse"}]}}\n'
        )
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-frame-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = self.run_cli(
                    "inspect-controls", "7", "--frame", "frame-A",
                    "--role", "button", "--name-exact", "Browse",
                    "--context-contains", "Upload files", "--require-one",
                    "--socket", str(server.path), "--timeout", "1",
                )
        self.assertEqual(result.returncode, 0, result.stderr)
        words = server.command.decode("utf-8").strip().split()
        self.assertEqual(words[:2], ["inspect-controls", "7"])
        query = json.loads(base64.b64decode(words[2], validate=True))
        self.assertEqual(query["frame_id"], "frame-A")
        self.assertEqual(query["filter"]["role"], "button")
        self.assertEqual(query["filter"]["exact_name"], "Browse")
        self.assertEqual(query["filter"]["context_contains"], "Upload files")

    def test_require_one_rejects_ambiguous_results_without_hiding_candidates(self) -> None:
        response = (
            b'{"ok":true,"tabid":7,"frame":{"id":"frame-A"},'
            b'"inspection":{"match_count":2,"controls":['
            b'{"handle":"eh1_one"},{"handle":"eh1_two"}]}}\n'
        )
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-frame-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = self.run_cli(
                    "inspect-controls", "7", "--frame", "frame-A",
                    "--name-exact", "Browse", "--require-one",
                    "--socket", str(server.path), "--timeout", "1",
                )
        self.assertEqual(result.returncode, 1)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["code"], "ambiguous_target")
        self.assertEqual(len(payload["inspection"]["controls"]), 2)

    def test_require_one_rejects_truncated_single_return(self) -> None:
        response = (
            b'{"ok":true,"tabid":7,"frame":{"id":"frame-A"},'
            b'"inspection":{"match_count":2,"returned_count":1,'
            b'"truncated":true,"controls":[{"handle":"eh1_one"}]}}\n'
        )
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-frame-") as tmp:
            with OneShotServer(Path(tmp), response) as server:
                result = self.run_cli(
                    "inspect-controls", "7", "--frame", "frame-A",
                    "--name-exact", "Browse", "--limit", "1", "--require-one",
                    "--socket", str(server.path), "--timeout", "1",
                )
        self.assertEqual(result.returncode, 1)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["code"], "ambiguous_target")
        self.assertTrue(payload["error"]["truncated"])
        self.assertEqual(len(payload["inspection"]["controls"]), 1)

    def test_inspect_controls_preserves_browser_error(self) -> None:
        response = (
            b'{"ok":false,"error":{"code":"stale_document",'
            b'"message":"frame document changed"}}\n'
        )
        with tempfile.TemporaryDirectory(prefix="vimbrowser-cli-frame-") as tmp:
            with OneShotServer(Path(tmp), response):
                result = self.run_cli(
                    "inspect-controls", "7", "--frame", "frame-A",
                    "--require-one", "--socket", str(Path(tmp) / "ipc.sock"),
                    "--timeout", "1",
                )
        self.assertEqual(result.returncode, 1)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["code"], "stale_document")
        self.assertNotIn("inspection", payload)


if __name__ == "__main__":
    unittest.main()
