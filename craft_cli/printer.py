# Copyright 2023 Canonical Ltd.
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License version 3 as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License
# along with this program; if not, write to the Free Software Foundation,
# Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301, USA.

"""The output (for different destinations) handler and helper functions."""

from __future__ import annotations

import itertools
import math
import os
import pathlib
import platform
import queue
import re
import shutil
import sys
import threading
import time
import unicodedata
import weakref
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import Any, TextIO

# the char used to draw the progress bar ('FULL BLOCK')
_PROGRESS_BAR_SYMBOL = "█"

# seconds before putting the spinner to work
_SPINNER_THRESHOLD = 2

# seconds between each spinner char
_SPINNER_DELAY = 0.1

# set to true when running *application* tests so some behaviours change (see
# craft_cli/pytest_plugin.py )
TESTMODE = False

ANSI_CLEAR_LINE_TO_END = "\x1b[K"  # ANSI escape code to clear the rest of the line.
ANSI_HIDE_CURSOR = "\x1b[?25l"
ANSI_SHOW_CURSOR = "\x1b[?25h"
ANSI_RESET = "\x1b[0m"

# Width reserved at the start of each slot line for the slot status glyph.
_SLOT_PREFIX = "  "

# The main slot (0) orchestrates the operation; its line has no status glyph.
_MAIN_SLOT = 0

# Braille frames cycled in the reserved prefix while a slot is active (⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏).
_SPIN_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

# ZERO WIDTH JOINER: a Cf character that joins emoji sequences and displays
# with no width, so it must survive sanitization and width calculations.
_ZWJ = "\u200d"

# Status glyphs shown in the reserved prefix when a slot finishes.
_SLOT_DONE_GLYPH = "✓"
_SLOT_FAILED_GLYPH = "✗"

# Slot label prefix embedded in verbose/debug text by the logging handler or
# stream pipe reader. It must be rendered before any timestamp. The trailing
# space is optional because show() rstrips the text, which can leave a bare
# label when the message content is empty.
_SLOT_LABEL_RE = re.compile(r"^(<slot -?\d+>)(?: |$)")


def _split_slot_label(text: str) -> tuple[str, str]:
    """Split an embedded slot label prefix from the rest of the text."""
    match = _SLOT_LABEL_RE.match(text)
    if match is None:
        return "", text
    return match.group(1) + " ", text[match.end() :]


def _sanitize_block_text(text: str, *, single_line: bool = False) -> str:  # noqa: PLR0912
    """Remove terminal controls from block text, optionally flattening newlines."""
    result: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        index += 1
        if char == "\r" and index < len(text) and text[index] == "\n":
            # CRLF is one line break, not two separators.
            index += 1
            result.append("\n" if not single_line else " ")
            continue
        if char == "\x1b" or char in "\x90\x98\x9b\x9d\x9e\x9f":
            if char == "\x1b":
                if index == len(text):
                    break
                char = text[index]
                index += 1
                # Consume the intermediate bytes and final byte of an ESC sequence.
                if char not in "[P]X^_":
                    while " " <= char <= "/" and index < len(text):
                        char = text[index]
                        index += 1
                    continue
            if char in "[\x9b":
                # CSI parameters and intermediate bytes end at a final byte.
                while index < len(text):
                    char = text[index]
                    index += 1
                    if "@" <= char <= "~":
                        break
            else:
                # OSC strings end at BEL or ST; DCS, SOS, PM and APC only at ST.
                bel_terminates = char in "]\x9d"
                while index < len(text):
                    char = text[index]
                    index += 1
                    if char == "\x9c" or (char == "\x07" and bel_terminates):
                        break
                    if char == "\x1b" and index < len(text) and text[index] == "\\":
                        index += 1
                        break
            continue
        if char in "\r\n\t\v\f\x85\u2028\u2029":
            result.append("\n" if char == "\n" and not single_line else " ")
        elif char == _ZWJ or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}:
            # ZWJ is a Cf character but joins emoji sequences, so keep it.
            result.append(char)
    return "".join(result)


def _truncate_block_text(text: str, available: int) -> str:
    """Fit a block row within terminal columns, including wide characters."""
    widths = [
        0
        if unicodedata.combining(char) or char == _ZWJ
        else 2
        if unicodedata.east_asian_width(char) in {"W", "F"}
        else 1
        for char in text
    ]
    if sum(widths) <= available:
        return text
    if available <= 0:
        return ""
    remaining = available - 1
    end = 0
    for width in widths:
        if width > remaining:
            break
        remaining -= width
        end += 1
    return text[:end] + "…"


def _safe_print(*args: Any, **kwargs: Any) -> None:
    """Print to a stream, ignoring BrokenPipeError from downstream consumers."""
    stream = kwargs.get("file", sys.stdout)

    try:
        print(*args, **kwargs)
    except BrokenPipeError:
        if stream in (sys.stdout, sys.stderr):
            # The pipe is broken, dump all remaining output to /dev/null instead.
            with suppress(OSError, ValueError):
                devnull_fd = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(devnull_fd, stream.fileno())
                finally:
                    os.close(devnull_fd)


def reset_terminal_style(stream: TextIO | None) -> None:
    """Reset ANSI terminal style on the given stream if supported."""
    if stream is None:
        return
    if _stream_is_terminal(stream) and _supports_ansi_escape_sequences():
        _safe_print(ANSI_RESET, end="", flush=True, file=stream)


@dataclass
class _MessageInfo:
    """Comprehensive information for a message that may go to screen and log."""

    stream: TextIO | None
    text: str
    ephemeral: bool = False
    bar_progress: int | float | None = None
    bar_total: int | float | None = None
    bar_units: str | None = None
    use_timestamp: bool = False
    end_line: bool = False
    created_at: datetime = field(default_factory=datetime.now, compare=False)
    terminal_prefix: str = ""
    slot: int | None = None


@dataclass
class _SlotLine:
    """The last message shown on a slot's line in the parallel progress block."""

    text: str
    spintext: str = ""
    done: bool = False
    failed: bool = False
    width: int = 0
    # When the current action started, for the elapsed-time suffix of active lines.
    activated_at: float = field(default_factory=time.time)


@lru_cache
def _stream_is_terminal(stream: TextIO | None) -> bool:
    is_a_terminal = getattr(stream, "isatty", lambda: False)()
    return is_a_terminal and _get_terminal_width() > 0


def _get_terminal_width() -> int:
    """Return the number of columns of the terminal."""
    return shutil.get_terminal_size().columns


@lru_cache
def _supports_ansi_escape_sequences() -> bool:
    """Whether the current environment supports ANSI escape sequences."""
    if platform.system() != "Windows":
        return True
    return (
        "WT_SESSION" in os.environ
    )  # Windows Terminal supports ANSI escape sequences.


def _fill_line(text: str) -> str:
    """Turn the input text into a line that will fill the terminal."""
    if _supports_ansi_escape_sequences():
        return text + ANSI_CLEAR_LINE_TO_END
    width = _get_terminal_width()
    # Fill the line but leave one character for the cursor.
    n_spaces = width - len(text) % width - 1
    return text + " " * n_spaces


def _truncate_text(
    text: str, spintext: str, *, ephemeral: bool, prefix_reserved: int = 0
) -> str:
    """Truncate text to fit the terminal width, leaving room for the spinner."""
    width = _get_terminal_width()
    usable = width - len(spintext) - 1 - prefix_reserved  # the 1 is the cursor itself
    if len(text) > usable:
        if ephemeral:
            text = text[: usable - 1] + "…"
        elif spintext:
            # we need to rewrite the message with the spintext, use only the last line for
            # multiline messages, and ensure (again) that the last real line fits
            remaining_for_last_line = len(text) % width
            text = text[-remaining_for_last_line:]
            if len(text) > usable:
                text = text[: usable - 1] + "…"

    return text


def _format_term_line(
    previous_line_end: str,
    text: str,
    spintext: str,
    *,
    ephemeral: bool,
    prefix: str = "",
    pre_truncated: bool = False,
) -> str:
    """Format a line to print to the terminal."""
    # fill with spaces until the very end, on one hand to clear a possible previous message,
    # but also to always have the cursor at the very end
    # Region rows are already fitted by _truncate_block_text (by display
    # width); re-truncating by length here would cut combining marks short.
    if not pre_truncated:
        text = _truncate_text(
            text, spintext, ephemeral=ephemeral, prefix_reserved=len(prefix)
        )
    return previous_line_end + _fill_line(prefix + text + spintext)


def _format_term_lines(
    previous_line_end: str, text: str, spintext: str, *, ephemeral: bool
) -> str:
    """Format one or more terminal lines, clearing each rendered line fully."""
    lines = text.split("\n")
    if len(lines) == 1:
        return _format_term_line(previous_line_end, text, spintext, ephemeral=ephemeral)

    formatted = [
        _format_term_line(previous_line_end, lines[0], "", ephemeral=ephemeral)
    ]
    formatted.extend(
        _format_term_line("\n", line, "", ephemeral=ephemeral) for line in lines[1:-1]
    )
    formatted.append(_format_term_line("\n", lines[-1], spintext, ephemeral=ephemeral))
    return "".join(formatted)


class _Spinner(threading.Thread):
    """A supervisor thread that will repeat long-standing messages with a spinner besides it.

    This will be a long-lived single thread that will supervise each message received
    through the `supervise` method, and when it stays too long, the printer's `spin`
    will be called with that message and a text to "draw" a spinner, including the elapsed
    time.

    The timing related part of the code uses two constants: _SPINNER_THRESHOLD is how
    many seconds before activating the spinner for the message, and _SPINNER_DELAY is
    the time between `spin` calls.

    When a new message arrives (or None, to indicate that there is nothing to supervise) and
    the previous message was "being spinned", a last `spin` call will be done to clean
    the spinner.
    """

    def __init__(self, printer: Printer) -> None:
        super().__init__()
        # special flag used to stop the spinner thread
        self.stop_flag = object()

        # daemon mode, so if the app crashes this thread does not holds everything
        self.daemon = True

        # communication from the printer
        self.queue: queue.Queue[Any] = queue.Queue()

        # hold the printer, to make it spin
        self.printer = printer

        # a lock to wait the spinner to stop spinning
        self.lock = threading.Lock()

        # Keep the message under supervision available for examination.
        self._under_supervision: _MessageInfo | None = None

    def run(self) -> None:
        prv_msg = None
        t_init = time.time()
        while prv_msg is not self.stop_flag:
            # While slot lines are animating, tick at the animation rate instead of
            # waiting out the full supervision threshold.
            timeout = (
                _SPINNER_DELAY
                if self.printer.slots_animatable()
                else _SPINNER_THRESHOLD
            )
            try:
                new_msg = self.queue.get(timeout=timeout)
            except queue.Empty:
                if self.printer.slots_animatable():
                    with self.lock:
                        self.printer.animate_slots()
                    continue
                # waited too much, start to show a spinner (if have a previous message) until
                # we have further info
                if prv_msg is None or prv_msg.end_line:
                    continue
                spinchars = itertools.cycle("-\\|/")
                with self.lock:
                    while True:
                        t_delta = time.time() - t_init
                        spintext = f" {next(spinchars)} ({t_delta:.1f}s)"
                        self.printer.spin(prv_msg, spintext)
                        try:
                            new_msg = self.queue.get(timeout=_SPINNER_DELAY)
                        except queue.Empty:
                            # still nothing! keep going
                            continue
                        # got a new message: clean the spinner and exit from the spinning state
                        self.printer.spin(prv_msg, " ")
                        break

            prv_msg = new_msg
            t_init = time.time()

    def supervise(self, message: _MessageInfo | None) -> None:
        """Supervise a message to spin it if it remains too long."""
        # Don't bother the spinner if we're repeating the same message
        if message == self._under_supervision:
            return

        self._under_supervision = message
        self.queue.put(message)
        # (maybe) wait for the spinner to exit spinning state (which does some cleaning)
        self.lock.acquire()
        self.lock.release()

    def wake(self) -> None:
        """Wake the supervision loop so it can switch to the animation cadence."""
        self.queue.put(None)

    def stop(self) -> None:
        """Stop self."""
        self.queue.put(self.stop_flag)
        self.join()


class Printer:
    """Handle writing the different messages to the different outputs (out, err and log).

    If TESTMODE is True, this class changes its behaviour: the spinner is never started,
    so there is no thread polluting messages when running tests if they take too long to run.
    """

    def __init__(self, log_filepath: pathlib.Path) -> None:
        self.stopped = False

        # holder of the previous message
        self.prv_msg: _MessageInfo | None = None

        # Serializes terminal writes only. Never acquire the spinner lock while
        # holding this lock: the spinner thread holds its own lock while calling
        # spin(), which needs this printer lock.
        self._lock = threading.RLock()

        # A forked worker must not use the parent's terminal block or its locks.
        self._owner_pid = os.getpid()
        self._block_stream: TextIO | None = None
        # Keep a separate descriptor for block writes: craft-parts can redirect
        # the original standard descriptors while executing a parent action.
        self._block_output: TextIO | None = None
        self._block_rows: list[str] = []
        self._slot_lines: dict[int, _SlotLine] = {}
        self._global_ephemeral: tuple[str, str, bool] | None = None
        self._region_rows = 0

        # Mode flags propagated by Emitter.set_mode (printer cannot import
        # EmitterMode from messages: messages imports printer). Both default to
        # True so direct printer users keep the historical behavior: slot
        # updates render the animated block, and output lines carry slot labels.
        # Brief mode sets tag_slot_lines=False (labels come from the caller's
        # "Slot NN:" text instead); verbose and above set
        # render_slot_block=False (permanent, tagged lines instead of a block).
        self.render_slot_block = True
        self.tag_slot_lines = True

        # Current braille frame for the active slot lines.
        self._spin_frame = 0

        # open the log file (will be closed explicitly later)
        self.log = log_filepath.open("at", encoding="utf8")

        # keep account of output terminal streams with unfinished lines
        self.unfinished_stream: TextIO | None = None

        self.terminal_prefix = ""

        self.secrets: list[str] = []

        # run the spinner supervisor
        self.spinner = _Spinner(self)
        if not TESTMODE:
            self.spinner.start()
            if _supports_ansi_escape_sequences() and _stream_is_terminal(sys.stderr):
                _safe_print(ANSI_HIDE_CURSOR, end="", file=sys.stderr, flush=True)
        weakref.finalize(self, self.stop)

    def _after_fork_if_needed(self) -> None:
        """Discard inherited block state before a worker uses this printer."""
        pid = os.getpid()
        if self._owner_pid == pid:
            return
        self._owner_pid = pid
        self._lock = threading.RLock()
        _stream_is_terminal.cache_clear()
        self._release_block_stream_locked()
        self._block_rows = []
        self._slot_lines = {}
        self._global_ephemeral = None
        self._region_rows = 0
        self.unfinished_stream = None
        self.prv_msg = None
        self.spinner = _Spinner(self)

    def set_terminal_prefix(self, prefix: str) -> None:
        """Set the string to be prepended to every message shown to the terminal."""
        self.terminal_prefix = prefix

    def _split_visible_slot_label(self, text: str) -> tuple[str, str]:
        """Split an embedded slot label, dropping it when tagging is disabled."""
        slot_label, content = _split_slot_label(text)
        if not self.tag_slot_lines:
            return "", content
        return slot_label, content

    def _get_prefixed_message_text(self, message: _MessageInfo) -> str:
        """Get the message's text with the proper terminal prefix, if any."""
        text = message.text
        prefix = message.terminal_prefix

        # Don't repeat text: can happen due to the spinner.
        if not prefix or text == prefix:
            return text

        # Slot-tagged lines carry their own attribution; keep the slot label at
        # the very start of the line instead of the global prefix.
        if message.slot is not None or _SLOT_LABEL_RE.match(text):
            return text

        separator = ":: "

        # Don't duplicate the separator, which can come from multiple different
        # sources.
        if text.startswith(separator):
            separator = ""

        return f"{prefix} {separator}{text}"

    def _get_line_end(self, spintext: str) -> str:
        """Get the end of line to use when writing a line to the terminal."""
        if spintext:
            # forced to overwrite the previous message to present the spinner
            return "\r"
        if self.prv_msg is None or self.prv_msg.end_line:
            # first message, or previous message completed the line: start clean
            return ""
        if self.prv_msg.ephemeral:
            # the last one was ephemeral, overwrite it
            return "\r"
        # Previous line was ended; complete it.
        return "\n"

    def _erase_region_locked(self) -> None:
        """Erase the block region from the terminal, moving the cursor to its first row."""
        if self._region_rows <= 0:
            return
        stream = self._block_stream
        if (
            stream is not None
            and _stream_is_terminal(stream)
            and _supports_ansi_escape_sequences()
        ):
            move = "\r"
            if self._region_rows > 1:
                move += f"\x1b[{self._region_rows - 1}A"
            _safe_print(
                move + "\x1b[J", end="", flush=True, file=self._block_output or stream
            )
        self._region_rows = 0

    def _set_block_stream_locked(self, stream: TextIO | None) -> None:
        """Keep block writes on the original terminal during fd redirection."""
        self._block_stream = stream
        self._block_output = None
        if (
            stream is not None
            and _stream_is_terminal(stream)
            and _supports_ansi_escape_sequences()
        ):
            try:
                fd = os.dup(stream.fileno())
            except (AttributeError, OSError, ValueError):
                return
            try:
                self._block_output = os.fdopen(
                    fd,
                    "w",
                    encoding=getattr(stream, "encoding", None) or "utf-8",
                    errors=getattr(stream, "errors", None) or "replace",
                )
            except BaseException:
                os.close(fd)
                raise

    def _release_block_stream_locked(self) -> None:
        """Close the block's private descriptor without closing its caller's stream."""
        if self._block_output is not None:
            self._block_output.close()
            self._block_output = None
        self._block_stream = None

    def _shares_block_terminal_locked(self, stream: TextIO | None) -> bool:
        """Check whether a stream writes to the terminal containing the block."""
        if stream is self._block_stream:
            return stream is not None
        block_output = self._block_output
        if stream is None or block_output is None or not _stream_is_terminal(stream):
            return False
        try:
            return os.ttyname(stream.fileno()) == os.ttyname(block_output.fileno())
        except (AttributeError, OSError, ValueError):
            return False

    def _build_region_rows_locked(self) -> list[tuple[str, str, str]]:
        """Build the lines to render for the global row and slot block."""
        rows: list[tuple[str, str, str]] = []
        if self._global_ephemeral is not None:
            text, spintext, _ = self._global_ephemeral
            lines = text.split("\n")
            for index, line in enumerate(lines):
                rows.append((line, spintext if index == len(lines) - 1 else "", ""))
        for slot_id in sorted(self._slot_lines):
            slot = self._slot_lines[slot_id]
            prefix = self._slot_prefix_locked(slot_id, slot)
            rows.append((slot.text, slot.spintext, prefix))
        for row in self._block_rows:
            rows.extend((line, "", "") for line in row.split("\n"))
        return rows

    def _active_slot_lines_locked(self) -> dict[int, _SlotLine]:
        """Return the slot lines that need periodic animation.

        The main slot is included so its elapsed-time counter keeps ticking
        (counter only: its row has no status glyph).
        """
        return {
            slot_id: slot
            for slot_id, slot in self._slot_lines.items()
            if not slot.done and not slot.failed
        }

    def _slot_prefix_locked(self, slot_id: int, slot: _SlotLine) -> str:
        """Get the fixed-width status prefix for a slot line."""
        if slot_id == _MAIN_SLOT:
            # The main slot line starts at the first column: no glyph room needed.
            return ""
        if not (
            _stream_is_terminal(self._block_stream)
            and _supports_ansi_escape_sequences()
        ):
            # Without in-place redraws there is no animation: keep static padding.
            return _SLOT_PREFIX
        if slot.failed:
            return _SLOT_FAILED_GLYPH + " "
        if slot.done:
            return _SLOT_DONE_GLYPH + " "
        return _SPIN_FRAMES[self._spin_frame % len(_SPIN_FRAMES)] + " "

    def _redraw_region_locked(self) -> None:
        """Redraw the ephemeral global row and slot block lines."""
        stream = self._block_stream
        if stream is None:
            return

        rows = self._build_region_rows_locked()

        if not rows:
            self._erase_region_locked()
            return

        if not (_stream_is_terminal(stream) and _supports_ansi_escape_sequences()):
            for text, spintext, prefix in rows:
                _safe_print(f"{prefix}{text}{spintext}", file=stream, flush=True)
            self._region_rows = 0
            return

        old_rows = self._region_rows
        if old_rows > len(rows):
            self._erase_region_locked()
            old_rows = 0

        move = ""
        if old_rows > 0:
            move = "\r"
            if old_rows > 1:
                move += f"\x1b[{old_rows - 1}A"

        pieces = [move]
        for index, (text, spintext, prefix) in enumerate(rows):
            if index:
                pieces.append("\n")
            pieces.append("\r")
            available = _get_terminal_width() - len(prefix) - len(spintext) - 1
            rendered_text = _truncate_block_text(text, available)
            pieces.append(
                _format_term_line(
                    "",
                    rendered_text,
                    spintext,
                    ephemeral=True,
                    prefix=prefix,
                    pre_truncated=True,
                )
            )
        _safe_print(
            "".join(pieces), end="", flush=True, file=self._block_output or stream
        )
        self._region_rows = len(rows)

    def _redraw_block(self, rows: list[str], *, stream: TextIO | None = None) -> None:
        """Draw or redraw a block of static lines on the terminal."""
        with self._lock:
            target = (
                stream if stream is not None else (self._block_stream or sys.stderr)
            )
            if self._block_stream is not None and self._block_stream is not target:
                self._erase_region_locked()
                self._block_rows = []
                self._slot_lines = {}
                self._global_ephemeral = None
                self._release_block_stream_locked()
                self._region_rows = 0
                self.unfinished_stream = None
                self.prv_msg = None

            if rows:
                if self._block_stream is None:
                    self._set_block_stream_locked(target)
                self._block_rows = [_sanitize_block_text(row) for row in rows]
                self._slot_lines = {}
                self._redraw_region_locked()
            else:
                self._erase_region_locked()
                self._block_rows = []
                self._slot_lines = {}
                self._global_ephemeral = None
                self._release_block_stream_locked()
                self._region_rows = 0
                self.unfinished_stream = None
                self.prv_msg = None

    def _finalize_block_locked(self) -> None:
        """Finish drawing the block, leaving the cursor on the line below it."""
        if (
            self._global_ephemeral is not None
            and self._region_rows > 0
            and self._block_stream is not None
            and _stream_is_terminal(self._block_stream)
            and _supports_ansi_escape_sequences()
        ):
            self._global_ephemeral = None
            self._redraw_region_locked()
        if (
            self._block_stream is not None
            and self._region_rows > 0
            and not getattr(self._block_stream, "closed", False)
        ):
            _safe_print(flush=True, file=self._block_output or self._block_stream)
        self._release_block_stream_locked()
        self._block_rows = []
        self._slot_lines = {}
        self._global_ephemeral = None
        self._region_rows = 0
        self.unfinished_stream = None
        self.prv_msg = None

    def _update_slot_line_locked(
        self, slot: int, message: _MessageInfo, text: str, spintext: str
    ) -> None:
        """Update one slot's line in the progress block."""
        if self._block_stream is not None and self._block_stream is not message.stream:
            self._erase_region_locked()
            self._block_rows = []
            self._slot_lines = {}
            self._global_ephemeral = None
            self._release_block_stream_locked()
            self._region_rows = 0
            self.unfinished_stream = None
            self.prv_msg = None
        if self._block_stream is None:
            if (
                self.prv_msg is not None
                and self.prv_msg.stream is message.stream
                and not self.prv_msg.end_line
                and not self.prv_msg.ephemeral
            ):
                _safe_print(flush=True, file=message.stream)
            elif (
                self.prv_msg is not None
                and self.prv_msg.ephemeral
                and self.prv_msg.stream is not None
                and self.prv_msg.stream is not message.stream
            ):
                _safe_print("\r", end="", flush=True, file=self.prv_msg.stream)
            self._set_block_stream_locked(message.stream)
            self._global_ephemeral = None
            self._region_rows = 0
            self._block_rows = []
        previous = self._slot_lines.get(slot)
        width = (0 if slot == _MAIN_SLOT else len(_SLOT_PREFIX)) + len(text)
        if previous is None:
            self._slot_lines[slot] = _SlotLine(
                text=text, spintext=spintext, width=width
            )
        elif previous.done or previous.failed:
            # The slot was reused by a different action: restart it as active.
            previous.text = text
            previous.spintext = spintext
            previous.width = width
            previous.done = False
            previous.failed = False
            previous.activated_at = time.time()
        elif previous.text == text:
            # Identical update: keep the line (and its running animation timer)
            # untouched. Callers never pass a spintext for slot messages, so the
            # stored one belongs to the animation and is not compared here.
            return
        else:
            # Worker output can change while the same action is running: swap
            # the text in place. Non-main slots keep their running animation
            # (spintext and timer); the main slot has no animation, so its
            # elapsed-time counter restarts to time the new output.
            previous.text = text
            previous.width = width
            if slot == _MAIN_SLOT:
                previous.activated_at = time.time()
                previous.spintext = ""
        if _stream_is_terminal(message.stream) and _supports_ansi_escape_sequences():
            self._redraw_region_locked()
            self.unfinished_stream = message.stream
        else:
            # The region cannot be redrawn in place: append this slot's update as
            # a permanent line instead of reprinting the whole block (which would
            # duplicate unchanged lines).
            prefix = "" if slot == _MAIN_SLOT else _SLOT_PREFIX
            _safe_print(f"{prefix}{text}{spintext}", file=message.stream, flush=True)
            self.unfinished_stream = None

    def _write_line_terminal_locked(
        self, message: _MessageInfo, *, spintext: str = ""
    ) -> None:
        """Write a simple line message to the screen with the printer lock held."""
        # prepare the text with (maybe) the timestamp and remove trailing spaces
        text = self._get_prefixed_message_text(message).rstrip()

        slot_label, text = self._split_visible_slot_label(text)
        if message.use_timestamp:
            timestamp_str = message.created_at.isoformat(
                sep=" ", timespec="milliseconds"
            )
            text = f"{slot_label}{timestamp_str} {text}"
        elif slot_label:
            text = f"{slot_label}{text}".rstrip()

        if message.slot is not None and self.render_slot_block:
            self._update_slot_line_locked(
                message.slot,
                message,
                _sanitize_block_text(text, single_line=True),
                spintext,
            )
            return

        if message.slot is not None and self.tag_slot_lines and not slot_label:
            # Outside the brief slot block (verbose and above), slot updates
            # are permanent lines tagged with their slot number.
            text = f"<slot {message.slot}> {text}"

        if (
            self._block_stream is not None
            and self._shares_block_terminal_locked(message.stream)
            and (self._slot_lines or self._block_rows)
        ):
            text = _sanitize_block_text(text)
            if spintext or (message.ephemeral and not message.end_line):
                self._global_ephemeral = (text, spintext, message.ephemeral)
                self._redraw_region_locked()
                self.unfinished_stream = self._block_stream
                return

            self._erase_region_locked()
            self._global_ephemeral = None
            for line_text in text.split("\n"):
                _safe_print(
                    line_text, file=self._block_output or message.stream, flush=True
                )
            self._redraw_region_locked()
            self.unfinished_stream = None
            return

        previous_line_end = self._get_line_end(spintext)
        if (
            self.prv_msg
            and self.prv_msg.ephemeral
            and self.prv_msg.stream != message.stream
        ):
            # If the last message's stream is different from this new one,
            # send a carriage return to the original stream only.
            _safe_print("\r", flush=True, file=self.prv_msg.stream, end="")
            previous_line_end = ""
        if self.prv_msg and previous_line_end == "\n":
            previous_line_end = ""
            _safe_print(flush=True, file=self.prv_msg.stream)

        # We don't need to rewrite the same ephemeral message repeatedly.
        should_overwrite = spintext or message.end_line or not message.ephemeral
        if should_overwrite or message != self.prv_msg:
            line = _format_term_lines(
                previous_line_end, text, spintext, ephemeral=message.ephemeral
            )
            _safe_print(line, end="", flush=True, file=message.stream)

        if message.end_line:
            # finish the just shown line, as we need a clean terminal for some external thing
            _safe_print(flush=True, file=message.stream)
            self.unfinished_stream = None
        else:
            self.unfinished_stream = message.stream

    def _write_line_terminal(
        self, message: _MessageInfo, *, spintext: str = ""
    ) -> None:
        """Write a simple line message to the screen."""
        with self._lock:
            self._write_line_terminal_locked(message, spintext=spintext)

    def _write_line_captured(self, message: _MessageInfo) -> None:
        """Write a simple line message to a captured output."""
        with self._lock:
            # prepare the text with (maybe) the timestamp
            slot_label, message_text = self._split_visible_slot_label(message.text)
            if message.use_timestamp:
                timestamp_str = message.created_at.isoformat(
                    sep=" ", timespec="milliseconds"
                )
                text = f"{slot_label}{timestamp_str} {message_text}"
            elif slot_label:
                text = f"{slot_label}{message_text}".rstrip()
            else:
                text = message_text

            if message.slot is not None and self.render_slot_block:
                text = _sanitize_block_text(text, single_line=True)

            if message.slot is not None and message.slot >= 0:
                if self.tag_slot_lines:
                    # Verbose and above: tag the line with its slot number.
                    text = f"<slot {message.slot}> {text}"
                elif self.render_slot_block:
                    # Brief mode without an in-place redraw (redirected output):
                    # permanent, indented "Slot NN:" lines carry the label, so
                    # no "<slot N>" marker is added.
                    prefix = "" if message.slot == _MAIN_SLOT else _SLOT_PREFIX
                    text = f"{prefix}{text}"

            _safe_print(
                text,
                file=message.stream,
                flush=message.stream in (sys.stdout, sys.stderr),
            )

    def _write_bar_terminal(self, message: _MessageInfo) -> None:
        """Write a progress bar to the screen."""
        with self._lock:
            self._write_bar_terminal_locked(message)

    def _write_bar_terminal_locked(self, message: _MessageInfo) -> None:
        """Write a progress bar to the screen with the printer lock held."""
        # prepare the text with (maybe) the timestamp
        if message.use_timestamp:
            timestamp_str = message.created_at.isoformat(
                sep=" ", timespec="milliseconds"
            )
            text = timestamp_str + " " + message.text
        else:
            text = message.text

        if self.prv_msg is None or self.prv_msg.end_line:
            # first message, or previous message completed the line: start clean
            maybe_cr = ""
        elif self.prv_msg.ephemeral:
            # the last one was ephemeral, overwrite it
            maybe_cr = "\r"
        else:
            # complete the previous line, leaving that message ok
            maybe_cr = ""
            _safe_print(flush=True, file=self.prv_msg.stream)

        if (
            message.bar_progress is None or message.bar_total is None
        ):  # pragma: no cover
            # Should not happen as the caller checks the message
            raise ValueError("Tried to write a bar message with invalid attributes")

        if message.bar_units:
            sanitized = message.bar_units.replace("{", "{{").replace("}", "}}")
            units = f" {sanitized}"
        else:
            units = ""

        if message.bar_total == 0:
            # The total is unknown: show only how much is done so far, with
            # no bar and no percentage.
            content = f"{text} {message.bar_progress}{units}"
            # Overwriting a previous ephemeral line: clear the rest of it,
            # so no stale characters survive a shorter line.
            content = _fill_line(content) if maybe_cr == "\r" else content
            line = f"{maybe_cr}{content}"
            _safe_print(line, end="", flush=True, file=message.stream)
            self.unfinished_stream = message.stream
            return

        numerical_progress = f"{message.bar_progress}/{message.bar_total}"
        bar_percentage = min(message.bar_progress / message.bar_total, 1)

        # terminal size minus the text and numerical progress, and 5 (the cursor at the end,
        # two spaces before and after the bar, and two surrounding brackets)
        terminal_width = _get_terminal_width()
        bar_width_no_units = terminal_width - len(text) - len(numerical_progress) - 5
        bar_width = bar_width_no_units - len(units)

        # only show the bar with progress if there is enough space, otherwise just the
        # message (truncated, if needed)
        if bar_width > 0:
            completed_width = math.floor(bar_width * min(bar_percentage, 100))
            completed_bar = _PROGRESS_BAR_SYMBOL * completed_width
            empty_bar = " " * (bar_width - completed_width)
            line = f"{maybe_cr}{text} [{completed_bar}{empty_bar}] {numerical_progress}{units}"
        elif bar_width_no_units > 0:
            completed_width = math.floor(bar_width_no_units * min(bar_percentage, 100))
            completed_bar = _PROGRESS_BAR_SYMBOL * completed_width
            empty_bar = " " * (bar_width_no_units - completed_width)
            line = f"{maybe_cr}{text} [{completed_bar}{empty_bar}] {numerical_progress}"
        else:
            text = text[: terminal_width - 1]  # space for cursor
            line = f"{maybe_cr}{text}"

        _safe_print(line, end="", flush=True, file=message.stream)
        self.unfinished_stream = message.stream

    def _write_bar_captured(self, message: _MessageInfo) -> None:
        """Do not write any progress bar to the captured output."""

    def _show(self, msg: _MessageInfo) -> None:
        """Show the composed message."""
        # show the message in one way or the other only if there is a stream
        if msg.stream is None:
            return

        # the writing functions depend on the final output: if the stream is captured or it's
        # a real terminal
        write_line: Callable[[_MessageInfo], None]
        if _stream_is_terminal(msg.stream):
            write_line = self._write_line_terminal
            write_bar = self._write_bar_terminal
        else:
            write_line = self._write_line_captured
            write_bar = self._write_bar_captured

        if msg.bar_progress is None:
            # Slot and block output manages its own region; stop the spinner
            # so it cannot overwrite or redraw slot lines.
            if msg.slot is not None or self._slot_lines or self._block_rows:
                self.spinner.supervise(None)
            else:
                # regular message, send it to the spinner and write it
                self.spinner.supervise(msg)
            # If this message starts slot animation, wake the spinner so it ticks
            # at the animation rate now instead of after the supervision threshold.
            waking = msg.slot is not None and not self.slots_animatable()
            with self._lock:
                write_line(msg)
                self.prv_msg = msg
            if waking and self.slots_animatable():
                self.spinner.wake()
        else:
            # progress bar, send None to the spinner (as it's not a "spinnable" message)
            # and write it
            self.spinner.supervise(None)
            with self._lock:
                write_bar(msg)
                self.prv_msg = msg

    def _log(self, message: _MessageInfo) -> None:
        """Write the line message to the log file."""
        timestamp_str = message.created_at.isoformat(sep=" ", timespec="milliseconds")
        with self._lock:
            if self.stopped or self.log.closed:
                return
            for line in message.text.split("\n"):
                self.log.write(f"{timestamp_str} {line}\n")
            # Flush the file: protect a bit in case of crashes, and multiprocess-based
            # parallelism.
            self.log.flush()

    def spin(self, message: _MessageInfo, spintext: str) -> None:
        """Write a line message including a spin text, only to a terminal."""
        self._after_fork_if_needed()
        if message.slot is not None or self._slot_lines or self._block_rows:
            return
        if _stream_is_terminal(message.stream):
            self._write_line_terminal(message, spintext=spintext)

    def show(
        self,
        stream: TextIO | None,
        text: str,
        *,
        ephemeral: bool = False,
        use_timestamp: bool = False,
        end_line: bool = False,
        avoid_logging: bool = False,
        slot: int | None = None,
    ) -> None:
        """Show a text to the given stream if not stopped."""
        self._after_fork_if_needed()
        if self.stopped:
            return

        text = self._apply_secrets(text)

        msg = _MessageInfo(
            stream=stream,
            text=text.rstrip(),
            ephemeral=ephemeral,
            use_timestamp=use_timestamp,
            end_line=end_line,
            terminal_prefix=self._apply_secrets(self.terminal_prefix),
            slot=slot,
        )
        self._show(msg)
        if not avoid_logging:
            self._log(msg)

    def progress_bar(
        self,
        stream: TextIO | None,
        text: str,
        *,
        progress: float,
        total: float,
        use_timestamp: bool,
        units: str | None = None,
    ) -> None:
        """Show a progress bar to the given stream."""
        self._after_fork_if_needed()
        text = self._apply_secrets(text)

        msg = _MessageInfo(
            stream=stream,
            text=text.rstrip(),
            bar_progress=progress,
            bar_total=total,
            bar_units=units,
            ephemeral=True,  # so it gets eventually overwritten by other message
            use_timestamp=use_timestamp,
        )
        self._show(msg)

    def finalize_block(self) -> None:
        """Finish the current slot block, leaving the cursor below it."""
        self._after_fork_if_needed()
        with self._lock:
            if self._block_stream is not None:
                self._finalize_block_locked()

    def clear_slot_block(self) -> None:
        """Erase the active slot block and leave the cursor at its first row."""
        self._after_fork_if_needed()
        with self._lock:
            block_stream = self._block_stream
            if block_stream is None:
                return
            previous_on_block = self.prv_msg is not None and (
                self._shares_block_terminal_locked(self.prv_msg.stream)
            )
            self._erase_region_locked()
            self._release_block_stream_locked()
            self._block_rows = []
            self._slot_lines = {}
            self._global_ephemeral = None
            if self.unfinished_stream is block_stream:
                self.unfinished_stream = None
            if previous_on_block:
                self.prv_msg = None

    def slots_animatable(self) -> bool:
        """Return whether any slot line needs periodic animation."""
        self._after_fork_if_needed()
        with self._lock:
            return bool(self._active_slot_lines_locked())

    def animate_slots(self) -> None:
        """Advance the slot animation one frame and redraw the block region."""
        self._after_fork_if_needed()
        with self._lock:
            active = self._active_slot_lines_locked()
            if not active:
                return
            if not (
                _stream_is_terminal(self._block_stream)
                and _supports_ansi_escape_sequences()
            ):
                return
            self._spin_frame = (self._spin_frame + 1) % len(_SPIN_FRAMES)
            now = time.time()
            for slot_line in active.values():
                slot_line.spintext = f" ({now - slot_line.activated_at:.1f}s)"
            self._redraw_region_locked()
            self.unfinished_stream = self._block_stream

    def slot_done(self, slot: int, ok: bool = True) -> None:  # noqa: FBT001, FBT002
        """Mark a slot's line as completed or failed, keeping its last text."""
        self._after_fork_if_needed()
        if self.stopped:
            return
        with self._lock:
            slot_line = self._slot_lines.get(slot)
            if slot_line is None:
                return
            slot_line.done = ok
            slot_line.failed = not ok
            slot_line.spintext = ""
            if (
                _stream_is_terminal(self._block_stream)
                and _supports_ansi_escape_sequences()
            ):
                self._redraw_region_locked()
                self.unfinished_stream = self._block_stream

    def stop(self) -> None:
        """Stop the printing infrastructure.

        In detail:
        - stop the spinner
        - show the cursor
        - add a new line to the screen (if needed)
        - close the log file
        """
        self._after_fork_if_needed()
        if self.stopped:
            # Safe no-op
            return
        if not TESTMODE and self.spinner.is_alive():
            self.spinner.stop()
        with self._lock:
            if self.stopped:
                return
            if self._block_stream is not None:
                self._finalize_block_locked()
            if (
                not TESTMODE
                and _supports_ansi_escape_sequences()
                and _stream_is_terminal(sys.stderr)
            ):
                _safe_print(ANSI_SHOW_CURSOR, end="", file=sys.stderr, flush=True)
            if self.unfinished_stream is not None and not self.unfinished_stream.closed:
                # With unfinished_stream set, the prv_msg object is valid.
                if self.prv_msg is not None and self.prv_msg.ephemeral:
                    # If the last printed message is of 'ephemeral' type, the stop
                    # request must clean and reset the line.
                    cleaner = " " * (_get_terminal_width() - 1)
                    line = "\r" + cleaner + "\r"
                    _safe_print(line, end="", flush=True, file=self.prv_msg.stream)
                else:
                    # The last printed message is permanent. Leave the cursor on
                    # the next clean line.
                    _safe_print(flush=True, file=self.unfinished_stream)
            self.log.close()
            self.stopped = True

    def reset_terminal_style(self, stream: TextIO | None) -> None:
        """Reset ANSI terminal style on the given stream, serialized with writes."""
        self._after_fork_if_needed()
        with self._lock:
            reset_terminal_style(stream)

    def set_secrets(self, secrets: list[str]) -> None:
        """Set the list of strings that should be masked out in all outputs."""
        # Keep a copy, to protect against clients modifying the list on accident.
        self.secrets = secrets.copy()

    def _apply_secrets(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "*****")
        return text
