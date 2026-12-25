"""What a command printed, made readable: terminal codes removed, the cause of a failure picked out, and the console log."""

import json
import re
from typing import Dict, List, Optional

from . import request_files
from .agent_protocol import redact_text
from .constants import ANSI_ESCAPE_RE, ERROR_KEYWORDS, PROGRESS_KEYWORDS
from .failure_hints import hook_output, start_reason
from .public_text import PublicLines
from .session import plain_output

#: Terminal control sequences: OSC (titles, links), CSI (colours, ``ESC[2K``
#: line erases, cursor moves, 7- and 8-bit), the other ESC sequences, and a
#: stray ESC.
_TERMINAL_SEQUENCE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b(?:[@-Z\\-_]|[ -/]*[0-~])?"
)
#: Control characters left after that, except tab and newline.
_CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
#: Bidirectional embeddings, overrides and isolates: they reorder what a reader
#: sees (``admin \u202egnp.exe`` shows as ``admin exe.png``), so they are shown
#: as their code point instead. Marks (LRM, RLM, ALM) stay: Arabic text uses them.
_BIDI_CONTROL_RE = re.compile("[\u202a-\u202e\u2066-\u2069]")


def strip_terminal_controls(text) -> str:
    """``text`` as plain text for a page: no escape sequences, no control characters.

    A carriage return ends a line (a progress line redrawn in place becomes one
    line per redraw), so what a terminal would have shown is still there.
    """
    plain = _TERMINAL_SEQUENCE_RE.sub("", str(text or ""))
    plain = plain.replace("\r\n", "\n").replace("\r", "\n")
    plain = _BIDI_CONTROL_RE.sub(lambda match: f"<U+{ord(match.group()):04X}>", plain)
    return _CONTROL_CHARACTER_RE.sub("", plain)


class OutputUtilsMixin:
    def sanitize_output(self, text: str) -> str:
        return ANSI_ESCAPE_RE.sub("", text or "").replace("\r", "\n")

    def summarize_output(self, *texts: str, max_lines: int = 10) -> str:
        lines: List[str] = []
        seen = set()

        for text in texts:
            for raw_line in self.sanitize_output(text).splitlines():
                line = raw_line.strip()
                if not line or line in seen:
                    continue
                seen.add(line)
                lines.append(line)

        if not lines:
            return ""

        matched = [
            line
            for line in lines
            if any(keyword in line.lower() for keyword in ERROR_KEYWORDS)
        ]
        selected = matched[-max_lines:] if matched else lines[-max_lines:]
        return "\n".join(selected)

    def build_failure_detail(self, stdout: str = "", stderr: str = "", diagnostics: str = "") -> str:
        details: List[str] = []
        command_summary = self.summarize_output(stderr, stdout)
        if command_summary:
            details.append(command_summary)
        diagnostics = diagnostics.strip()
        if diagnostics:
            details.append(diagnostics)
        if not details:
            details.append("Docker Compose did not return a detailed error.")
        return "\n\n".join(details)

    def failure_detail(self, stdout: str = "", stderr: str = "", diagnostics: str = "") -> str:
        """A failed Compose command in full, with the reason on the first line.

        The reason is read from the whole output. A failed start-up step follows
        with what it said, any other failure with a summary of the output. A
        streamed command has everything in ``stdout``, so a caller passes both
        and never ``stderr`` alone.
        """
        said = f"{stdout}\n{stderr}"
        reason, step = start_reason(said), hook_output(said)
        if step:
            detail = "\n\n".join(part for part in (step, diagnostics.strip()) if part)
        else:
            detail = self.build_failure_detail(stdout, stderr, diagnostics)
        return detail if not reason or detail.splitlines()[0].strip() == reason else f"{reason}\n\n{detail}"

    def parse_compose_json_output(self, text: str) -> List[Dict[str, str]]:
        payload = self.sanitize_output(text).strip()
        if not payload:
            return []

        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            parsed = None

        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
        if isinstance(parsed, dict):
            return [parsed]

        items: List[Dict[str, str]] = []
        for line in payload.splitlines():
            line = line.strip().rstrip(",")
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                items.append(item)
        return items

    def extract_progress_message(self, raw_line: str) -> Optional[str]:
        line = self.sanitize_output(raw_line).strip()
        if not line:
            return None

        lower = line.lower()
        if line.startswith("#") or line.startswith("[+]") or "=>" in line:
            return line
        if any(keyword in lower for keyword in PROGRESS_KEYWORDS):
            return line
        return None

    def append_console(self, text: str):
        """Append a clean, ANSI-free line to COMPOSER_LOG_FILE (if set), so a
        resident watcher / proxy can serve a live console for the update. The
        terminal panel is unaffected; this is a separate, append-only record."""
        path = getattr(self, "log_file", None)
        if not path:
            return
        lines = str(text).splitlines() or [""]
        # The proxy serves this file to anyone while the app is down. A streamed value can go on in the next call.
        self._console_lines = getattr(self, "_console_lines", None) or PublicLines()
        request_files.append_log(path, "".join(self._console_lines.line(redact_text(line.rstrip())) + "\n" for line in lines))

    def emit_progress(self, label: str, raw_line: str):
        message = self.extract_progress_message(raw_line)
        if not message or message == self.last_progress_text:
            return
        self.last_progress_text = message
        self.last_progress_label = label
        self.append_console(f"[{label}] {message}")
        self.print_progress_line(label, message)

    def emit_status(self, label: str, message: str):
        if message == self.last_progress_text:
            return
        self.last_progress_text = message
        self.last_progress_label = label
        self.append_console(f"[{label}] {message}")
        self.print_progress_line(label, message)

    def print_progress_line(self, label: str, message: str):
        if plain_output():
            print(f"   [{label}] {message}", flush=True)
            return
        print(f"\r\033[2K   [{label}] {message}", end="", flush=True)

    def finish_progress_line(self):
        """Close the in-place status line so later output starts on its own row."""
        if self.last_progress_text and not plain_output():
            print("", flush=True)
        self.last_progress_text = ""
        self.last_progress_label = ""

    def emit_pull_progress(self, label: str, raw_line: str):
        """Draw the aggregated pull bar; anything that is not pull output keeps
        the plain status line. A pull is the one step long enough to look like a
        hang, so it gets a bar instead of the last line Docker happened to say."""
        if not self.pull_progress.feed(raw_line):
            self.emit_progress(label, raw_line)
            return

        summary = self.pull_progress.summary()
        if summary == self.last_progress_text:
            return
        self.last_progress_text = summary
        self.last_progress_label = label
        self.append_console(f"[{label}] {summary}")
        if plain_output():
            # No terminal to repaint: the coarse summary keeps the log readable.
            print(f"   [{label}] {summary}", flush=True)
            return
        print(f"\r\033[2K   [{label}] {self.pull_progress.bar()}", end="", flush=True)
