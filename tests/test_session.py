import io
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from composer import session
from composer.launcher import TERMINAL_BOUND_COMMANDS, DockerComposeLauncher
from composer.subprocess_runner import SubprocessRunnerMixin


POSIX_ONLY = unittest.skipIf(sys.platform == "win32", "POSIX signal behaviour")

REPO_ROOT = Path(__file__).resolve().parent.parent


class HangupGuardTests(unittest.TestCase):
    def tearDown(self):
        session._reset_for_tests()

    @POSIX_ONLY
    def test_guard_installs_a_hangup_handler(self):
        previous = signal.getsignal(signal.SIGHUP)
        try:
            self.assertTrue(session.install_hangup_guard())
            self.assertIs(signal.getsignal(signal.SIGHUP), session._on_hangup)
            self.assertIs(signal.getsignal(signal.SIGTTOU), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGHUP, previous)

    @POSIX_ONLY
    def test_hangup_keeps_the_run_alive_and_moves_output_to_a_log(self):
        """The whole point: closing the terminal must not abort the run."""
        script = textwrap.dedent(
            """
            import os, signal, sys
            sys.path.insert(0, sys.argv[1])
            from composer.session import install_hangup_guard, terminal_detached

            install_hangup_guard()
            print("before hangup")
            os.kill(os.getpid(), signal.SIGHUP)
            assert terminal_detached()
            print("after hangup")
            sys.stderr.write("stderr after hangup\\n")
            sys.exit(0)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "detached.log")
            env = dict(os.environ, COMPOSER_DETACH_LOG=log_path)
            result = subprocess.run(
                [sys.executable, "-c", script, str(REPO_ROOT)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("before hangup", result.stdout)
            self.assertNotIn("after hangup", result.stdout)

            logged = Path(log_path).read_text(encoding="utf-8")
            self.assertIn("keeps running detached", logged)
            self.assertIn("after hangup", logged)
            self.assertIn("stderr after hangup", logged)

    @POSIX_ONLY
    def test_a_hangup_in_the_middle_of_a_line_does_not_end_the_run(self):
        """Python refuses a second write to a stream while the first one is still going on."""
        script = textwrap.dedent(
            """
            import os, signal, sys, threading
            sys.path.insert(0, sys.argv[1])
            from composer.session import install_hangup_guard, terminal_detached

            reader, writer = os.pipe()
            os.dup2(writer, 1)
            install_hangup_guard()
            threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGHUP)).start()
            threading.Timer(0.8, os.read, (reader, 1 << 20)).start()
            print("x" * (1 << 17), flush=True)
            assert terminal_detached()
            print("after hangup", flush=True)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "detached.log")
            result = subprocess.run([sys.executable, "-c", script, str(REPO_ROOT)], stderr=subprocess.PIPE, text=True,
                                    env=dict(os.environ, COMPOSER_DETACH_LOG=log_path), timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            logged = Path(log_path).read_text(encoding="utf-8")
            self.assertIn("keeps running detached", logged)
            self.assertIn("after hangup", logged)

    @POSIX_ONLY
    def test_a_pipe_as_the_console_log_ends_no_run_whose_terminal_closed(self):
        """Whoever reads it may be gone with the terminal, or stop reading."""
        script = textwrap.dedent(
            """
            import os, signal, sys
            sys.path.insert(0, sys.argv[1])
            from composer.session import install_hangup_guard

            install_hangup_guard()
            os.kill(os.getpid(), signal.SIGHUP)
            print("x" * (1 << 18), flush=True)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            pipe = os.path.join(tmp, "pipe")
            os.mkfifo(pipe)
            reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
            self.addCleanup(os.close, reader)
            env = {**os.environ, "COMPOSER_LOG_FILE": pipe}
            env.pop("COMPOSER_DETACH_LOG", None)
            result = subprocess.run([sys.executable, "-c", script, str(REPO_ROOT)], stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True, env=env, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    @POSIX_ONLY
    def test_ctrl_c_still_cancels_after_the_guard_is_installed(self):
        script = textwrap.dedent(
            """
            import os, signal, sys
            sys.path.insert(0, sys.argv[1])
            from composer.session import install_hangup_guard

            install_hangup_guard()
            try:
                os.kill(os.getpid(), signal.SIGINT)
            except KeyboardInterrupt:
                sys.exit(130)
            sys.exit(1)
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(REPO_ROOT)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 130, result.stderr)

    def test_detach_log_prefers_explicit_override_then_console_log(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(session.resolve_detach_log(), session.DEFAULT_DETACH_LOG)
        with patch.dict(os.environ, {"COMPOSER_LOG_FILE": "deploy-log.txt"}, clear=True):
            self.assertEqual(session.resolve_detach_log(), "deploy-log.txt")
        with patch.dict(
            os.environ,
            {"COMPOSER_LOG_FILE": "deploy-log.txt", "COMPOSER_DETACH_LOG": "run.log"},
            clear=True,
        ):
            self.assertEqual(session.resolve_detach_log(), "run.log")

    def test_terminal_bound_commands_are_not_guarded(self):
        self.assertEqual(TERMINAL_BOUND_COMMANDS, {"run", "migrate", "log", "logs"})

    @POSIX_ONLY
    def test_deploy_installs_the_guard_but_log_does_not(self):
        for argv, guarded in (([], True), (["update"], True), (["log", "-F"], False)):
            with self.subTest(argv=argv):
                launcher = DockerComposeLauncher()
                with (
                    patch.object(sys, "argv", ["composer"] + argv),
                    patch("composer.launcher.routing.install_hangup_guard") as guard,
                    patch("composer.launcher.pipeline_settings.parse_args", side_effect=SystemExit(0)),
                    patch.object(
                        DockerComposeLauncher, "handle_log", return_value=None
                    ),
                    patch.object(
                        DockerComposeLauncher, "configure_update", side_effect=SystemExit(0)
                    ),
                    patch.object(DockerComposeLauncher, "cleanup", return_value=None),
                ):
                    try:
                        launcher.run()
                    except SystemExit:
                        pass
                self.assertEqual(guard.called, guarded)


class DetachedChildTests(unittest.TestCase):
    def setUp(self):
        self.runner = SubprocessRunnerMixin()

    @POSIX_ONLY
    def test_compose_children_run_in_their_own_session(self):
        self.assertEqual(
            self.runner._detached_child_kwargs(), {"start_new_session": True}
        )

    @POSIX_ONLY
    def test_streaming_child_leaves_the_terminal_process_group(self):
        """A hangup aimed at composer's process group cannot reach Compose."""
        ok, output, err = self.runner.run_command_streaming(
            [sys.executable, "-c", "import os; print(os.getpgrp())"],
            timeout=30,
        )
        self.assertTrue(ok, f"{output}\n{err}")
        self.assertNotEqual(int(output.strip()), os.getpgrp())

    @POSIX_ONLY
    def test_ctrl_c_relays_the_interrupt_to_the_detached_child(self):
        child = textwrap.dedent(
            """
            import sys, time
            print("child started", flush=True)
            try:
                time.sleep(30)
            except KeyboardInterrupt:
                print("child interrupted", flush=True)
                sys.exit(130)
            """
        )

        def interrupt(line):
            if line.strip() == "child started":
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.runner.run_command_streaming(
                [sys.executable, "-c", child],
                timeout=30,
                progress_callback=interrupt,
            )

    def test_run_command_still_captures_output_and_timeouts(self):
        ok, out, err = self.runner.run_command(
            [sys.executable, "-c", "import sys; print('hi'); sys.stderr.write('bye')"],
            timeout=30,
        )
        self.assertTrue(ok)
        self.assertIn("hi", out)
        self.assertIn("bye", err)

        ok, _, err = self.runner.run_command(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=1,
        )
        self.assertFalse(ok)
        self.assertIn("timed out", err)

    def test_missing_executable_is_reported_not_raised(self):
        ok, _, err = self.runner.run_command(["composer-no-such-binary-xyz"])
        self.assertFalse(ok)
        self.assertTrue(err)


class TerminalBuffer(io.StringIO):
    """A captured stdout that says it is a terminal, so frames repaint in place."""

    def isatty(self):
        return True


class DetachedRenderingTests(unittest.TestCase):
    def tearDown(self):
        session._reset_for_tests()

    def test_progress_lines_drop_cursor_control_when_detached(self):
        launcher = DockerComposeLauncher()
        with patch("sys.stdout", new=TerminalBuffer()), patch("builtins.print") as printer:
            launcher.print_progress_line("pull", "downloading")
        self.assertIn("\033[2K", printer.call_args.args[0])

        session._detached = True
        with patch("builtins.print") as printer:
            launcher.print_progress_line("pull", "downloading")
        self.assertNotIn("\033[2K", printer.call_args.args[0])

    def test_render_appends_plain_frames_when_detached(self):
        launcher = DockerComposeLauncher()
        launcher.resolve_active_compose_files()
        session._detached = True
        printed = []
        with patch("builtins.print", side_effect=lambda *a, **k: printed.append(a[0] if a else "")):
            launcher.render()

        self.assertEqual(launcher.last_render_line_count, 0)
        joined = "\n".join(str(line) for line in printed)
        self.assertIn("COMPOSER", joined)
        self.assertNotIn("\033[", joined)

    def test_an_error_frame_ends_its_line(self):
        launcher = DockerComposeLauncher()
        launcher.resolve_active_compose_files()
        calls = []
        with patch("sys.stdout", new=TerminalBuffer()), \
                patch("builtins.print", side_effect=lambda *a, **k: calls.append((a, k))):
            launcher.render("Refused: nothing changed.")

        last_args, last_kwargs = calls[-1]
        self.assertEqual(last_kwargs.get("end", "\n"), "\n")
        self.assertEqual(launcher.last_render_line_count, 0)
        self.assertIn("Refused: nothing changed.", "\n".join(str(a[0]) for a, _ in calls if a))

    def test_a_failed_deploy_ends_on_a_new_line(self):
        # R2-086 (f): "…whenever web cannot answer." ran into the shell's next output.
        import io
        from contextlib import redirect_stdout

        launcher = DockerComposeLauncher()
        launcher.resolve_active_compose_files()
        out = TerminalBuffer()
        with redirect_stdout(out):
            launcher.render()
            launcher.render("Failed to start containers\n\n  The edge proxy (caddy) is running: visitors get the "
                            "maintenance page whenever web cannot answer.")
        self.assertTrue(out.getvalue().endswith("web cannot answer.\n"), repr(out.getvalue()[-80:]))

    def test_a_progress_frame_keeps_the_cursor_on_its_last_line(self):
        launcher = DockerComposeLauncher()
        launcher.resolve_active_compose_files()
        calls = []
        with patch("sys.stdout", new=TerminalBuffer()), \
                patch("builtins.print", side_effect=lambda *a, **k: calls.append((a, k))):
            launcher.render()

        self.assertEqual(calls[-1][1].get("end"), "")
        self.assertGreater(launcher.last_render_line_count, 0)

    def test_output_to_a_file_or_pipe_carries_no_redraw(self):
        # 1.17.0b2 acceptance F2: a captured log kept ESC[2K and carriage returns.
        from contextlib import redirect_stdout

        launcher = DockerComposeLauncher()
        launcher.resolve_active_compose_files()
        out = io.StringIO()
        with redirect_stdout(out):
            launcher.render()
            launcher.emit_status("Pull", "downloading")
            launcher.emit_status("Pull", "extracting")
            launcher.finish_progress_line()
            launcher.render("Refused: nothing changed.")
        text = out.getvalue()
        self.assertNotIn("\033[", text)
        self.assertNotIn("\r", text)
        self.assertIn("   [Pull] downloading\n   [Pull] extracting\n", text)
        self.assertTrue(text.endswith("Refused: nothing changed.\n"), repr(text[-60:]))


class StdoutOrderTests(unittest.TestCase):
    def test_stdout_is_line_buffered_so_it_keeps_order_with_stderr(self):
        import io

        from composer.main import line_buffer_stdout

        stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with patch("sys.stdout", stream):
            line_buffer_stdout()
        self.assertTrue(stream.line_buffering)

    def test_a_stdout_without_reconfigure_is_left_alone(self):
        from composer.main import line_buffer_stdout

        with patch("sys.stdout", object()):
            line_buffer_stdout()


if __name__ == "__main__":
    unittest.main()
