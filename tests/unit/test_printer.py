#
# Copyright 2021-2023 Canonical Ltd.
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

"""Tests that check the whole Printer machinery."""

import os
import re
import shutil
import sys
import textwrap
import threading
import time
from datetime import datetime
from io import StringIO
from pathlib import Path
from typing import cast

import pytest
from craft_cli import printer as printermod
from craft_cli.printer import Printer, _MessageInfo, _Spinner

pytestmark = [
    # Always use capsys, giving the printer its own stdout and stderr.
    # This is useful because the printer will print control characters
    # directly to stderr.
    pytest.mark.usefixtures("capsys"),
]


@pytest.fixture(autouse=True)
def init_emitter():
    """Disable the automatic init emitter fixture for this entire module."""


@pytest.fixture
def log_filepath(tmp_path):
    """Provide a temporary log file path."""
    return tmp_path / "tempfilepath.log"


@pytest.fixture(autouse=True)
def thread_guard(tmp_path):
    """Ensure that any started spinner is stopped after the test."""
    # let's run the test first
    yield

    # stop all spinner threads
    for thread in threading.enumerate():
        if isinstance(thread, _Spinner):
            thread.stop()


@pytest.fixture(autouse=True)
def clear_stream_is_terminal_cache():
    """Clear the _stream_is_terminal cache before and after tests.

    Otherwise our isatty monkey-patching can either confuse or be confused
    by other tests.
    """
    printermod._stream_is_terminal.cache_clear()
    yield
    printermod._stream_is_terminal.cache_clear()


@pytest.fixture(params=[True, False])
def ansi_escape_support(monkeypatch, request):
    def _supports_ansi_escape_sequences():
        return request.param

    monkeypatch.setattr(
        printermod, "_supports_ansi_escape_sequences", _supports_ansi_escape_sequences
    )

    return request.param


def remove_control_characters(string: str) -> str:
    """Strip the non-printing characters from an output string."""
    return (
        string.replace(printermod.ANSI_CLEAR_LINE_TO_END, "")
        .replace(printermod.ANSI_HIDE_CURSOR, "")
        .replace(printermod.ANSI_SHOW_CURSOR, "")
    )


# -- simple helpers


def test_terminal_width():
    """Check the terminal width helper."""
    assert printermod._get_terminal_width() == shutil.get_terminal_size().columns


def test_streamisterminal_no_isatty_method():
    """The stream does not have an isatty method."""
    stream = object()
    assert not hasattr(stream, "isatty")
    result = printermod._stream_is_terminal(stream)
    assert result is False


def test_streamisterminal_tty_not():
    """The stream is not a terminal."""

    class FakeStream:
        def isatty(self):
            return False

    result = printermod._stream_is_terminal(FakeStream())
    assert result is False


def test_streamisterminal_tty_yes_usable(monkeypatch):
    """The stream is a terminal of use."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)

    class FakeStream:
        def isatty(self):
            return True

    result = printermod._stream_is_terminal(FakeStream())
    assert result is True


def test_streamisterminal_tty_yes_unusable(monkeypatch):
    """The stream is a terminal that cannot really be used (no columns!)."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 0)

    class FakeStream:
        def isatty(self):
            return True

    result = printermod._stream_is_terminal(FakeStream())
    assert result is False


def test_supports_ansi_escape_sequences_linux(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Linux")
    printermod._supports_ansi_escape_sequences.cache_clear()
    assert printermod._supports_ansi_escape_sequences()
    printermod._supports_ansi_escape_sequences.cache_clear()


def test_supports_ansi_escape_sequences_windows_terminal(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setenv("WT_SESSION", "yes")
    printermod._supports_ansi_escape_sequences.cache_clear()
    assert printermod._supports_ansi_escape_sequences()
    printermod._supports_ansi_escape_sequences.cache_clear()


def test_supports_ansi_escape_sequences_windows_con(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.delenv("WT_SESSION", raising=False)
    printermod._supports_ansi_escape_sequences.cache_clear()
    assert not printermod._supports_ansi_escape_sequences()
    printermod._supports_ansi_escape_sequences.cache_clear()


@pytest.mark.parametrize("text", ["", "something"])
def test_fill_line_escape(monkeypatch, text):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    assert printermod._fill_line(text) == text + printermod.ANSI_CLEAR_LINE_TO_END


@pytest.mark.parametrize(
    ("text", "expected"), [("", " " * 19), ("something", "something" + " " * 10)]
)
def test_fill_line_spaces(monkeypatch, text, expected):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: False)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 20)
    assert printermod._fill_line(text) == expected


# -- tests for the writing line (terminal version) function


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_simple_complete(capsys, monkeypatch, log_filepath):
    """Complete verification of _write_line_terminal for a simple case."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    test_text = "test text"
    msg = _MessageInfo(sys.stdout, test_text)
    printer._write_line_terminal(msg)
    assert printer.unfinished_stream == sys.stdout

    out, err = capsys.readouterr()
    assert not err

    # output completes the terminal width (leaving space for the cursor), and
    # without a finishing newline
    assert out == printermod._fill_line(test_text)


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_simple_too_long(capsys, monkeypatch, log_filepath):
    """A permanent message that exceeds the line length."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 20)
    printer = Printer(log_filepath)

    test_text = "012345678901234567890123456789"
    msg = _MessageInfo(sys.stdout, test_text)
    printer._write_line_terminal(msg)
    assert printer.unfinished_stream == sys.stdout

    out, err = capsys.readouterr()
    assert not err

    # output is NOT truncated, and it's completed so the cursor at the second line is still
    # to the right
    assert out.endswith((printermod.ANSI_CLEAR_LINE_TO_END, " " * 9))
    assert out == printermod._fill_line(test_text)


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_different_stream(capsys, monkeypatch, log_filepath):
    """Use a different stream."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    test_text = "test text"
    msg = _MessageInfo(sys.stderr, test_text)
    printer._write_line_terminal(msg)
    assert printer.unfinished_stream == sys.stderr

    out, err = capsys.readouterr()
    assert not out

    # output completes the terminal width (leaving space for the cursor), and
    # without a finishing newline
    assert err == printermod._fill_line(test_text)


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_with_timestamp(capsys, monkeypatch, log_filepath):
    """A timestamp was indicated to use."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    fake_now = datetime(2009, 9, 1, 12, 13, 15, 123456)
    msg = _MessageInfo(sys.stdout, "test text", use_timestamp=True, created_at=fake_now)
    printer._write_line_terminal(msg)

    out, _ = capsys.readouterr()

    # output completes the terminal width (leaving space for the cursor), and
    # without a finishing newline
    expected_text = "2009-09-01 12:13:15.123 test text"
    assert out == printermod._fill_line(expected_text)


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_having_previous_message_out(
    capsys, monkeypatch, log_filepath
):
    """There is a previous message to be completed (in stdout)."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)
    printer.prv_msg = _MessageInfo(sys.stdout, "previous text")

    test_text = "test text"
    msg = _MessageInfo(sys.stdout, test_text)
    printer._write_line_terminal(msg)

    # stdout has the expected text but with an extra newline before
    out, err = capsys.readouterr()
    assert out == "\n" + printermod._fill_line(test_text)
    assert not err


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_having_previous_message_err(
    capsys, monkeypatch, log_filepath
):
    """There is a previous message to be completed (in stderr)."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)
    printer.prv_msg = _MessageInfo(sys.stderr, "previous text")

    test_text = "test text"
    msg = _MessageInfo(sys.stdout, test_text)
    printer._write_line_terminal(msg)

    # stdout just has the expected text, and an extra newline was sent to stderr
    out, err = capsys.readouterr()
    assert out == printermod._fill_line(test_text)
    assert err == "\n"


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_having_previous_message_complete(
    capsys, monkeypatch, log_filepath
):
    """There is a previous message which is already complete."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)
    printer.prv_msg = _MessageInfo(sys.stdout, "previous text", end_line=True)

    test_text = "test text"
    msg = _MessageInfo(sys.stdout, test_text)
    printer._write_line_terminal(msg)

    # stdout has the expected text without anything extra
    out, err = capsys.readouterr()
    assert out == printermod._fill_line(test_text)
    assert not err


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_indicated_to_complete(capsys, monkeypatch, log_filepath):
    """The message is indicated to complete the line."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    test_text = "test text"
    msg = _MessageInfo(sys.stdout, test_text, end_line=True)
    printer._write_line_terminal(msg)

    out, err = capsys.readouterr()
    assert not err

    # output completes the terminal width (leaving space for the cursor), and
    # WITH a finishing newline
    assert out == printermod._fill_line(test_text) + "\n"


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_ephemeral_message_short(capsys, monkeypatch, log_filepath):
    """Complete verification of _write_line_terminal for a simple case."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    test_text = "test text"
    msg = _MessageInfo(sys.stdout, test_text)
    printer._write_line_terminal(msg)
    assert printer.unfinished_stream == sys.stdout

    out, err = capsys.readouterr()
    assert not err

    # output completes the terminal width (leaving space for the cursor), and
    # without a finishing newline
    assert out == printermod._fill_line(test_text)


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_ephemeral_message_too_long(
    capsys, monkeypatch, log_filepath
):
    """Complete verification of _write_line_terminal for a simple case."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 20)
    printer = Printer(log_filepath)

    test_text = "0123456789012345678901234567890"
    msg = _MessageInfo(sys.stdout, test_text, ephemeral=True)
    printer._write_line_terminal(msg)
    assert printer.unfinished_stream == sys.stdout

    out, err = capsys.readouterr()
    assert not err

    out = out.replace(printermod.ANSI_CLEAR_LINE_TO_END, "")
    # output is truncated (with an extra ellipsis), still leaving space for the cursor
    assert len(out) == 19
    assert out == "012345678901234567…"


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_having_previous_message_ephemeral(
    capsys, monkeypatch, log_filepath
):
    """There is a previous message to be overwritten."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)
    printer.prv_msg = _MessageInfo(sys.stdout, "previous text", ephemeral=True)

    test_text = "test text"
    msg = _MessageInfo(sys.stdout, test_text)
    printer._write_line_terminal(msg)

    # stdout has the expected text but with a carriage return before
    out, err = capsys.readouterr()
    assert out == "\r" + printermod._fill_line(test_text)
    assert not err


@pytest.mark.parametrize(
    "prv_msg",
    [
        None,
        _MessageInfo(sys.stdout, "previous text", end_line=True),
        _MessageInfo(sys.stdout, "previous text", ephemeral=True),
    ],
)
@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_spintext_simple(capsys, monkeypatch, log_filepath, prv_msg):
    """A message with spintext."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    if prv_msg:  # sys.stdout gets changed by capsys.
        prv_msg.stream = sys.stdout
    printer = Printer(log_filepath)
    printer.prv_msg = prv_msg  # will overwrite previous message not matter what

    msg = _MessageInfo(sys.stdout, "test text")
    printer._write_line_terminal(msg, spintext=" * 3.15s")

    # stdout has the expected text, overwriting previous message, with the spin text at the end
    out, err = capsys.readouterr()
    assert out == "\r" + printermod._fill_line("test text * 3.15s")
    assert not err


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_spintext_message_too_long(capsys, monkeypatch, log_filepath):
    """A message with spintext that is too long only overwrites the last "real line"."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 20)
    printer = Printer(log_filepath)

    msg = _MessageInfo(sys.stdout, "0.1.2.3.4.5.6.7.8.9.a.b.c.d.e.")
    printer._write_line_terminal(msg, spintext=" * 3.15s")

    out, err = capsys.readouterr()
    assert not err

    # output the last line only (with the spin text, of course)
    assert out == "\r" + printermod._fill_line("a.b.c.d.e. * 3.15s")


@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_spintext_length_just_exceeded(
    capsys, monkeypatch, log_filepath
):
    """A message that would fit, but it just exceeds the line length because of the spin text."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 20)
    printer = Printer(log_filepath)

    msg = _MessageInfo(sys.stdout, "0x1x2x3x4x5x6x7x8x")  # len 16, it would fit!
    printer._write_line_terminal(
        msg, spintext=" * 3.15s"
    )  # adding this would exceed the length

    out, err = capsys.readouterr()
    assert not err

    # the message is slightly truncated so the spin text does not trigger a multiline situation
    assert out == "\r" + printermod._fill_line("0x1x2x3x4x… * 3.15s")


@pytest.mark.parametrize("test_text", ["", "Some test text."])
@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_ephemeral_spam(capsys, monkeypatch, log_filepath, test_text):
    """Spam _write_line_terminal with the same message over and over."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    for _ in range(10):
        # Recreate the message here so we're checking equality, not just identity.
        msg = _MessageInfo(sys.stdout, test_text, end_line=False, ephemeral=True)
        printer._write_line_terminal(msg)
        printer.prv_msg = msg

    assert printer.unfinished_stream == sys.stdout

    out, err = capsys.readouterr()
    assert not err

    # output completes the terminal width (leaving space for the cursor), and
    # without a finishing newline
    # There will only be one copy of the text.
    assert out == printermod._fill_line(test_text)


@pytest.mark.parametrize(
    ("ephemeral", "end_line"), [(False, False), (False, True), (True, True)]
)
@pytest.mark.parametrize("text", ["", "Some test text"])
@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_rewrites_same_message(
    capsys, monkeypatch, log_filepath, text, ephemeral, end_line
):
    """Spam _write_line_terminal with the same message and ensure it keeps writing."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    for _ in range(10):
        message = _MessageInfo(sys.stdout, text, ephemeral=ephemeral, end_line=end_line)
        printer._write_line_terminal(message)
        printer.prv_msg = message

    out, err = capsys.readouterr()
    assert not err

    # output completes the terminal width (leaving space for the cursor), and
    # without a finishing newline
    assert out.strip() == "\n".join([printermod._fill_line(text)] * 10).strip()


@pytest.mark.parametrize("ephemeral", [True, False])
@pytest.mark.parametrize("text", ["", "Some test text"])
@pytest.mark.parametrize(
    "spintext",
    [
        "!!!!!!!!!!",
        "\\|/-",
        "1234567890",
    ],
)
@pytest.mark.usefixtures("ansi_escape_support")
def test_writelineterminal_rewrites_same_message_with_spintext(
    capsys, monkeypatch, log_filepath, text, spintext, ephemeral
):
    """Spam _write_line_terminal with the same message over and over."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    for spin in spintext:
        message = _MessageInfo(sys.stdout, text, ephemeral=ephemeral, end_line=False)
        printer._write_line_terminal(message, spintext=spin)
        printer.prv_msg = message

    out, err = capsys.readouterr()
    assert not err

    # output completes the terminal width (leaving space for the cursor), and
    # without a finishing newline
    expected = "\r".join(printermod._fill_line(text + s) for s in spintext)
    assert out.strip() == expected.strip()


# -- tests for the writing line (captured version) function


@pytest.mark.parametrize(
    "test_text",
    [
        "test text",
        "012345678901234567890123456789",
        "a very long, long text -" * 20,
    ],
)
def test_writelinecaptured_simple_complete(
    capsys, monkeypatch, log_filepath, test_text
):
    """Complete verification of _write_line_captured several text cases."""
    printer = Printer(log_filepath)

    msg = _MessageInfo(sys.stdout, test_text)
    printer._write_line_captured(msg)
    assert printer.unfinished_stream is None

    out, err = capsys.readouterr()
    assert not err

    # output is just the text with the finishing newline
    assert out == test_text + "\n"


def test_writelinecaptured_with_timestamp(capsys, monkeypatch, log_filepath):
    """A timestamp was indicated to use."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    fake_now = datetime(2009, 9, 1, 12, 13, 15, 123456)
    msg = _MessageInfo(sys.stdout, "test text", use_timestamp=True, created_at=fake_now)
    printer._write_line_captured(msg)

    out, _ = capsys.readouterr()

    # output is just the timestamp and the text with the finishing newline
    assert out == "2009-09-01 12:13:15.123 test text\n"


# -- tests for the writing bar (terminal version) function


def test_writebarterminal_simple(capsys, monkeypatch, log_filepath):
    """Complete verification of _write_bar_terminal for a simple case."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=50, bar_total=100)
    printer._write_bar_terminal(msg)
    assert printer.unfinished_stream == sys.stdout

    out, err = capsys.readouterr()
    assert not err

    # output completes the terminal width (leaving space for the cursor), and
    # without a finishing newline
    assert len(out) == 39
    assert out == "test text [██████████          ] 50/100"


def test_writebarterminal_timestamp(capsys, monkeypatch, log_filepath):
    """A timestamp was indicated to use."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 60)
    printer = Printer(log_filepath)

    fake_now = datetime(2009, 9, 1, 12, 13, 15, 123456)
    msg = _MessageInfo(
        sys.stdout,
        "test text",
        bar_progress=50,
        bar_total=100,
        use_timestamp=True,
        created_at=fake_now,
    )
    printer._write_bar_terminal(msg)
    assert printer.unfinished_stream == sys.stdout

    out, err = capsys.readouterr()
    assert not err

    # output completes the terminal width (leaving space for the cursor), and
    # without a finishing newline
    assert len(out) == 59
    assert out == "2009-09-01 12:13:15.123 test text [████████        ] 50/100"


def test_writebarterminal_simple_empty(capsys, monkeypatch, log_filepath):
    """The indicated progress is zero."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=0, bar_total=100)
    printer._write_bar_terminal(msg)

    out, _ = capsys.readouterr()
    assert len(out) == 39
    assert out == "test text [                     ] 0/100"


def test_writebarterminal_simple_total(capsys, monkeypatch, log_filepath):
    """The indicated progress is the total."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=100, bar_total=100)
    printer._write_bar_terminal(msg)

    out, _ = capsys.readouterr()
    assert len(out) == 39
    assert out == "test text [███████████████████] 100/100"


def test_writebarterminal_simple_exceeding(capsys, monkeypatch, log_filepath):
    """The indicated progress exceeds the total."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=120, bar_total=100)
    printer._write_bar_terminal(msg)

    out, _ = capsys.readouterr()
    assert len(out) == 39
    assert out == "test text [███████████████████] 120/100"


def test_writebarterminal_zero_total(capsys, monkeypatch, log_filepath):
    """A zero total means the total is unknown: show only the progress so far."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=50, bar_total=0)
    printer._write_bar_terminal(msg)
    assert printer.unfinished_stream == sys.stdout

    out, err = capsys.readouterr()
    assert not err
    assert out == "test text 50"


def test_writebarterminal_zero_total_with_units(capsys, monkeypatch, log_filepath):
    """A zero total with units shows the progress and the units, and no bar."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    msg = _MessageInfo(
        sys.stdout, "test text", bar_progress=5, bar_total=0, bar_units="items"
    )
    printer._write_bar_terminal(msg)

    out, err = capsys.readouterr()
    assert not err
    assert out == "test text 5 items"


def test_writebarterminal_zero_total_overwrites_previous(
    capsys, monkeypatch, log_filepath, ansi_escape_support
):
    """A zero total overwriting a previous line clears the rest of it."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)
    printer.prv_msg = _MessageInfo(sys.stdout, "previous text", ephemeral=True)

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=50, bar_total=0)
    printer._write_bar_terminal(msg)

    out, err = capsys.readouterr()
    assert not err
    if ansi_escape_support:
        assert out == f"\rtest text 50{printermod.ANSI_CLEAR_LINE_TO_END}"
    else:
        # No ANSI support: the line is padded with spaces to the terminal width.
        assert out == "\rtest text 50" + " " * (40 - len("test text 50") - 1)


def test_writebarterminal_too_long_text(capsys, monkeypatch, log_filepath):
    """No space for the bar because the text is too long."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 20)
    printer = Printer(log_filepath)

    test_text = "012345678901234567890123456789"
    msg = _MessageInfo(sys.stdout, test_text, bar_progress=20, bar_total=100)
    printer._write_bar_terminal(msg)

    out, _ = capsys.readouterr()
    assert len(out) == 19
    assert out == "0123456789012345678"


def test_writebarterminal_too_long_artifacts(capsys, monkeypatch, log_filepath):
    """No space for the bar with all proper artifacts."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 20)
    printer = Printer(log_filepath)

    test_text = "01234567890123456"  # this would really fit
    msg = _MessageInfo(
        sys.stdout, test_text, bar_progress=2000, bar_total=100000
    )  # big numbers!
    printer._write_bar_terminal(msg)

    out, _ = capsys.readouterr()
    assert (
        out == "01234567890123456"
    )  # just the message, no space for "a whole progress bar"


def test_writebarterminal_different_stream(capsys, monkeypatch, log_filepath):
    """Use a different stream."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    msg = _MessageInfo(sys.stderr, "test text", bar_progress=50, bar_total=100)
    printer._write_bar_terminal(msg)
    assert printer.unfinished_stream == sys.stderr

    out, err = capsys.readouterr()
    assert not out

    # output completes the terminal width (leaving space for the cursor), and
    # without a finishing newline
    assert err == "test text [██████████          ] 50/100"


def test_writebarterminal_having_previous_message_out(
    capsys, monkeypatch, log_filepath
):
    """There is a previous message to be completed (in stdout)."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)
    printer.prv_msg = _MessageInfo(sys.stdout, "previous text")

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=50, bar_total=100)
    printer._write_bar_terminal(msg)

    # stdout has the expected text but with an extra newline before
    out, err = capsys.readouterr()
    assert out == "\ntest text [██████████          ] 50/100"
    assert not err


def test_writebarterminal_having_previous_message_err(
    capsys, monkeypatch, log_filepath
):
    """There is a previous message to be completed (in stderr)."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)
    printer.prv_msg = _MessageInfo(sys.stderr, "previous text")

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=50, bar_total=100)
    printer._write_bar_terminal(msg)

    # stdout just has the expected text, and an extra newline was sent to stderr
    out, err = capsys.readouterr()
    assert out == "test text [██████████          ] 50/100"
    assert err == "\n"


def test_writebarterminal_having_previous_message_complete(
    capsys, monkeypatch, log_filepath
):
    """There is a previous message which is already complete."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)
    printer.prv_msg = _MessageInfo(sys.stdout, "previous text", end_line=True)

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=50, bar_total=100)
    printer._write_bar_terminal(msg)

    # stdout has the expected text without anything extra
    out, err = capsys.readouterr()
    assert out == "test text [██████████          ] 50/100"
    assert not err


def test_writebarterminal_having_previous_message_ephemeral(
    capsys, monkeypatch, log_filepath
):
    """There is a previous message to be overwritten."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)
    printer.prv_msg = _MessageInfo(sys.stdout, "previous text", ephemeral=True)

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=50, bar_total=100)
    printer._write_bar_terminal(msg)

    # stdout has the expected text but with a carriage return before
    out, err = capsys.readouterr()
    assert out == "\rtest text [██████████          ] 50/100"
    assert not err


def test_writebarterminal_uses_units(
    capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch, log_filepath: Path
) -> None:
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 100)
    printer = Printer(log_filepath)

    msg = _MessageInfo(
        sys.stdout,
        "counting syllables in 'ubuntu'",
        bar_progress=2,
        bar_total=3,
        bar_units="syllables",
    )
    printer._write_bar_terminal(msg)

    out, err = capsys.readouterr()
    assert (
        out
        == "counting syllables in 'ubuntu' [██████████████████████████████████                  ] 2/3 syllables"
    )
    assert not err


def test_writebarterminal_skip_long_units(
    capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch, log_filepath: Path
) -> None:
    """Don't print out the units if they're too long for the terminal"""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    printer = Printer(log_filepath)

    text = "0123456789"
    msg = _MessageInfo(
        sys.stdout, text, bar_progress=5, bar_total=10, bar_units="A" * 5000
    )
    printer._write_bar_terminal(msg)

    out, _ = capsys.readouterr()
    assert out == "0123456789 [██████████           ] 5/10"


# -- tests for the writing bar (captured version) function


def test_writebarcaptured_simple(capsys, monkeypatch, log_filepath):
    """Complete verification of _write_bar_captured for a simple case."""
    printer = Printer(log_filepath)

    msg = _MessageInfo(sys.stdout, "test text", bar_progress=50, bar_total=100)
    printer._write_bar_captured(msg)
    assert printer.unfinished_stream is None

    out, err = capsys.readouterr()
    assert not err
    assert not out


# -- tests for the logging handling


def test_logfile_opened(log_filepath):
    """The logfile is properly opened."""
    printer = Printer(log_filepath)
    assert not printer.log.closed
    assert printer.log.mode == "at"
    assert printer.log.encoding == "utf8"


def test_logfile_closed(log_filepath):
    """The logfile is properly closed."""
    printer = Printer(log_filepath)
    printer.stop()
    assert printer.log.closed


def test_logfile_used(log_filepath):
    """A message was logged to the file."""
    printer = Printer(log_filepath)

    fake_now = datetime(2009, 9, 1, 12, 13, 15, 123456)
    msg = _MessageInfo(sys.stdout, "test text", use_timestamp=True, created_at=fake_now)
    printer._log(msg)
    printer.stop()

    assert log_filepath.read_text() == "2009-09-01 12:13:15.123 test text\n"


def test_logfile_flush(log_filepath, mocker):
    """Printer flushes the log file after every write."""
    printer = Printer(log_filepath)

    fake_now = datetime(2009, 9, 1, 12, 13, 15, 123456)
    msg = _MessageInfo(None, "test text", created_at=fake_now)

    flush = mocker.spy(printer.log, "flush")
    assert flush.call_count == 0
    printer._log(msg)
    assert flush.call_count == 1
    printer._log(msg)
    assert flush.call_count == 2

    printer.stop()
    assert log_filepath.read_text() == textwrap.dedent(
        """\
        2009-09-01 12:13:15.123 test text
        2009-09-01 12:13:15.123 test text
        """
    )


# -- tests for message showing external API


def test_show_defaults_no_stream(recording_printer):
    """Write a message with all defaults (without a stream)."""
    before = datetime.now()
    recording_printer.show(None, "test text")

    # check message logged
    (msg,) = recording_printer.logged
    assert msg.stream is None
    assert msg.text == "test text"
    assert msg.use_timestamp is False
    assert msg.end_line is False
    assert before <= msg.created_at <= datetime.now()
    assert msg.bar_progress is None
    assert msg.bar_total is None

    # no stream, the message si not sent
    assert not recording_printer.written_terminal_lines
    assert not recording_printer.written_terminal_bars
    assert not recording_printer.written_captured_lines
    assert not recording_printer.written_captured_bars

    # check nothing was stored (as was not sent to the screen)
    assert recording_printer.prv_msg is None

    # the spinner didn't receive anything
    assert not recording_printer.spinner.supervised


@pytest.mark.parametrize("stream", [sys.stdout, sys.stderr])
def test_show_defaults_terminal(stream, monkeypatch, recording_printer):
    """Write a message with all defaults (for the different valid streams), having a terminal."""
    monkeypatch.setattr(stream, "isatty", lambda: True)
    before = datetime.now()
    recording_printer.show(stream, "test text")

    # check message written
    assert not recording_printer.written_terminal_bars
    assert not recording_printer.written_captured_bars
    assert not recording_printer.written_captured_lines
    (msg,) = recording_printer.written_terminal_lines
    assert msg.stream == stream
    assert msg.text == "test text"
    assert msg.use_timestamp is False
    assert msg.end_line is False
    assert msg.ephemeral is False
    assert before <= msg.created_at <= datetime.now()
    assert msg.bar_progress is None
    assert msg.bar_total is None

    # check it was properly stored for the future
    assert (
        recording_printer.prv_msg is msg
    )  # verify it's the same (not rebuilt) for timestamp

    # check it was also logged
    (logged,) = recording_printer.logged
    assert msg is logged

    # the spinner now has the shown message to supervise
    assert recording_printer.spinner.supervised == [msg]


@pytest.mark.parametrize("stream", [sys.stdout, sys.stderr])
def test_show_defaults_captured(stream, monkeypatch, recording_printer):
    """Write a message with all defaults (for the different valid streams), captured output."""
    monkeypatch.setattr(stream, "isatty", lambda: False)
    before = datetime.now()
    recording_printer.show(stream, "test text")

    # check message written
    assert not recording_printer.written_terminal_bars
    assert not recording_printer.written_captured_bars
    assert not recording_printer.written_terminal_lines
    (msg,) = recording_printer.written_captured_lines
    assert msg.stream == stream
    assert msg.text == "test text"
    assert msg.use_timestamp is False
    assert msg.end_line is False
    assert msg.ephemeral is False
    assert before <= msg.created_at <= datetime.now()
    assert msg.bar_progress is None
    assert msg.bar_total is None

    # check it was properly stored for the future
    assert (
        recording_printer.prv_msg is msg
    )  # verify it's the same (not rebuilt) for timestamp

    # check it was also logged
    (logged,) = recording_printer.logged
    assert msg is logged

    # the spinner now has the shown message to supervise
    assert recording_printer.spinner.supervised == [msg]


def test_show_use_timestamp(recording_printer, monkeypatch):
    """Control on message's use_timestamp flag."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    recording_printer.show(sys.stdout, "test text", use_timestamp=True)
    (msg,) = recording_printer.written_terminal_lines
    assert msg.use_timestamp is True


def test_show_end_line(recording_printer, monkeypatch):
    """Control on message's end_line flag."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    recording_printer.show(sys.stdout, "test text", end_line=True)
    (msg,) = recording_printer.written_terminal_lines
    assert msg.end_line is True


def test_show_avoid_logging(recording_printer, monkeypatch):
    """Control if some message should avoid being logged."""
    recording_printer.show(sys.stdout, "test text", avoid_logging=True)
    assert not recording_printer.logged


def test_show_ephemeral(recording_printer, monkeypatch):
    """Control if some message is ephemeral."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    recording_printer.show(sys.stdout, "test text", ephemeral=True)
    (msg,) = recording_printer.written_terminal_lines
    assert msg.ephemeral is True


@pytest.mark.parametrize("stream", [sys.stdout, sys.stderr])
def test_progress_bar_valid_streams_terminal(stream, recording_printer, monkeypatch):
    """Write a progress bar for the different valid streams, having a terminal."""
    monkeypatch.setattr(stream, "isatty", lambda: True)

    # set a message in the spinner, to check that writing a progress bar will remove it
    recording_printer.spinner.prv_msg = _MessageInfo(sys.stdout, "test text")

    before = datetime.now()
    recording_printer.progress_bar(
        stream, "test text", progress=20, total=100, use_timestamp=False, units=None
    )

    # check message written
    assert not recording_printer.written_terminal_lines
    assert not recording_printer.written_captured_lines
    assert not recording_printer.written_captured_bars
    assert not recording_printer.logged
    (msg,) = recording_printer.written_terminal_bars
    assert msg.stream == stream
    assert msg.text == "test text"
    assert msg.bar_progress == 20
    assert msg.bar_total == 100
    assert msg.use_timestamp is False
    assert msg.end_line is False
    assert msg.ephemeral is True
    assert before <= msg.created_at <= datetime.now()

    # check it was properly stored for the future
    assert (
        recording_printer.prv_msg is msg
    )  # verify it's the same (not rebuilt) for timestamp

    # the spinner message was removed
    assert recording_printer.spinner.supervised == [None]


@pytest.mark.parametrize("stream", [sys.stdout, sys.stderr])
def test_progress_bar_valid_streams_captured(stream, recording_printer, monkeypatch):
    """Write a progress bar for the different valid streams, captured output."""
    monkeypatch.setattr(stream, "isatty", lambda: False)

    # set a message in the spinner, to check that writing a progress bar will remove it
    recording_printer.spinner.prv_msg = _MessageInfo(sys.stdout, "test text")

    before = datetime.now()
    recording_printer.progress_bar(
        stream, "test text", progress=20, total=100, use_timestamp=False, units=None
    )

    # check message written
    assert not recording_printer.written_terminal_lines
    assert not recording_printer.written_captured_lines
    assert not recording_printer.written_terminal_bars
    assert not recording_printer.logged
    (msg,) = recording_printer.written_captured_bars
    assert msg.stream == stream
    assert msg.text == "test text"
    assert msg.bar_progress == 20
    assert msg.bar_total == 100
    assert msg.use_timestamp is False
    assert msg.end_line is False
    assert msg.ephemeral is True
    assert before <= msg.created_at <= datetime.now()

    # check it was properly stored for the future
    assert (
        recording_printer.prv_msg is msg
    )  # verify it's the same (not rebuilt) for timestamp

    # the spinner message was removed
    assert recording_printer.spinner.supervised == [None]


@pytest.mark.parametrize("isatty", [True, False])
def test_spin(isatty, monkeypatch, recording_printer):
    """Write a message using a spin text."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: isatty)
    msg = _MessageInfo(sys.stdout, "test text")
    spin_text = "test spint text"
    recording_printer.spin(msg, spin_text)

    # check message written
    assert not recording_printer.written_terminal_bars
    if isatty:
        assert len(recording_printer.written_terminal_lines) == 1
        written_msg, written_spintext = recording_printer.written_terminal_lines[0]
        assert written_msg is msg
        assert written_spintext is spin_text
    else:
        assert len(recording_printer.written_terminal_lines) == 0


def test_progress_bar_no_stream(recording_printer):
    """No stream no message."""
    recording_printer.progress_bar(
        None, "test text", progress=20, total=100, use_timestamp=False, units=None
    )
    assert not recording_printer.written_terminal_lines
    assert not recording_printer.written_terminal_bars
    assert not recording_printer.written_captured_lines
    assert not recording_printer.written_captured_bars
    assert not recording_printer.logged
    assert recording_printer.prv_msg is None


def test_show_when_stopped(recording_printer):
    """Noop after stopping."""
    recording_printer.stop()
    recording_printer.show(None, "test text")

    # nothing is done
    assert not recording_printer.logged
    assert not recording_printer.written_terminal_lines
    assert not recording_printer.written_terminal_bars
    assert not recording_printer.written_captured_lines
    assert not recording_printer.written_captured_bars
    assert recording_printer.prv_msg is None
    assert not recording_printer.spinner.supervised


# -- tests for starting/stopping the printer


def test_init_printer_ok(log_filepath):
    """Printer is initiated as usual."""
    printer = Printer(log_filepath)
    assert printer.spinner.is_alive()


def test_init_printer_testmode(log_filepath, monkeypatch):
    """Printer is initiated as usual."""
    monkeypatch.setattr(printermod, "TESTMODE", True)
    printer = Printer(log_filepath)
    assert not printer.spinner.is_alive()


def test_stop_streams_ok(capsys, log_filepath):
    """Stopping when all streams complete."""
    printer = Printer(log_filepath)
    assert printer.unfinished_stream is None
    printer.stop()

    out, err = capsys.readouterr()
    assert not out
    assert not err


def test_stop_streams_unfinished_out_non_ephemeral(capsys, log_filepath, monkeypatch):
    """Stopping when stdout is not complete."""
    printer = Printer(log_filepath)
    printer.unfinished_stream = sys.stdout
    printer.prv_msg = _MessageInfo(sys.stdout, "test")
    printer.stop()

    out, err = capsys.readouterr()
    assert out == "\n"
    assert not err


def test_stop_streams_unfinished_out_ephemeral(capsys, log_filepath, monkeypatch):
    """Stopping when stdout is not complete."""
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 10)
    printer = Printer(log_filepath)
    printer.unfinished_stream = sys.stdout
    printer.prv_msg = _MessageInfo(sys.stdout, "test", ephemeral=True)
    printer.stop()

    out, err = capsys.readouterr()
    assert out == "\r         \r"  # 9 spaces
    assert not err


def test_stop_streams_unfinished_err(capsys, log_filepath):
    """Stopping when stderr is not complete."""
    printer = Printer(log_filepath)
    printer.unfinished_stream = sys.stderr
    printer.prv_msg = _MessageInfo(sys.stderr, "test")
    printer.stop()

    out, err = capsys.readouterr()
    assert not out
    assert err == "\n"


def _render_test_terminal(data: str) -> str:
    """Interpret the cursor and erase operations used by the block renderer."""
    rows: dict[int, str] = {}
    row, column = 0, 0
    for piece in re.findall(r"\x1b\[\d*[AKJ]|\r|\n|[^\x1b\r\n]+", data):
        if piece == "\r":
            column = 0
        elif piece == "\n":
            row += 1
        elif piece.startswith("\x1b["):
            operation = piece[-1]
            if operation == "A":
                row = max(0, row - int(piece[2:-1] or "1"))
            else:
                rows[row] = rows.get(row, "")[:column]
                if operation == "J":
                    rows = {key: value for key, value in rows.items() if key <= row}
        else:
            current = rows.get(row, "").ljust(column)
            rows[row] = current[:column] + piece + current[column + len(piece) :]
            column += len(piece)
    return "\n".join(rows.values())


@pytest.mark.parametrize("ephemeral", [False, True])
def test_broken_pipe_does_not_raise(log_filepath, monkeypatch, ephemeral):
    """BrokenPipeError should not crash show() or stop()."""
    monkeypatch.setattr(printermod, "TESTMODE", True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 10)

    class BrokenPipeStream:
        closed = False

        def isatty(self):
            return False

        def write(self, _text):
            raise BrokenPipeError

        def flush(self):
            raise BrokenPipeError

    stream = cast("StringIO", BrokenPipeStream())
    printer = Printer(log_filepath)

    printer.show(stream, "test text", ephemeral=ephemeral)

    printer.unfinished_stream = stream
    printer.prv_msg = _MessageInfo(stream, "test", ephemeral=ephemeral)
    printer.stop()


def test_stop_spinner_ok(log_filepath):
    """Stop the spinner."""
    printer = Printer(log_filepath)
    assert printer.spinner.is_alive()
    printer.stop()
    assert not printer.spinner.is_alive()


def test_stop_spinner_testmode(log_filepath, monkeypatch):
    """Stop the spinner."""
    monkeypatch.setattr(printermod, "TESTMODE", True)
    printer = Printer(log_filepath)
    printer.stop()
    assert not printer.spinner.is_alive()


# -- tests for the _Spinner class


class RecordingPrinter(Printer):
    """A Printer isolated from outputs; just records spin calls."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.spinned = []

    def spin(self, message, spintext):
        """Overwrite the real one to avoid it and record the message."""
        self.spinned.append((message, spintext))


@pytest.fixture
def spinner(tmp_path):
    """Provide a spinner easy to test.

    Two characteristics:
    - we'll ensure it is stopped
    - use a fake Printer so we can assert on "spin" calls
    """
    spinner = _Spinner(RecordingPrinter(tmp_path / "test.log"))
    spinner.start()
    try:
        yield spinner
    finally:
        spinner.stop()


def test_spinner_daemon(spinner):
    """It should be a daemon."""
    assert spinner.daemon


def test_spinner_working_simple(spinner, monkeypatch):
    """The spinner at work."""
    # set absurdly low times so we can have several spin texts in the test
    monkeypatch.setattr(printermod, "_SPINNER_THRESHOLD", 0.001)
    monkeypatch.setattr(printermod, "_SPINNER_DELAY", 0.001)

    # send a message, wait enough until we have enough spinned to test, and turn it off
    msg = _MessageInfo(sys.stdout, "test msg")
    spinner.supervise(msg)
    for _ in range(100):
        if len(spinner.printer.spinned) >= 6:
            break
        time.sleep(0.01)
    else:
        pytest.fail("Waited too long for the _Spinner to generate messages")
    spinner.supervise(None)
    to_check = spinner.printer.spinned[:5]

    # check the initial messages complete the "spinner drawing" also showing elapsed time
    spinned_messages, spinned_texts = list(zip(*to_check))
    assert all(spinned_msg is msg for spinned_msg in spinned_messages)
    expected_texts = (
        r" - \(\d\.\ds\)",
        r" \\ \(\d\.\ds\)",
        r" | \(\d\.\ds\)",
        r" / \(\d\.\ds\)",
        r" - \(\d\.\ds\)",
    )
    for expected, real in list(zip(expected_texts, spinned_texts)):
        assert re.match(expected, real)

    # the last message should clean the spinner
    assert spinner.printer.spinned[-1] == (msg, " ")


def test_spinner_spam(spinner, monkeypatch):
    """Test that the spinner works properly when spamming the same message.

    The expected behaviour is to ignore the existence of the fresh message and just
    write when the spinner needs to update.
    """
    # set absurdly low times so we can have several spin texts in the test
    monkeypatch.setattr(printermod, "_SPINNER_THRESHOLD", 0.001)
    monkeypatch.setattr(printermod, "_SPINNER_DELAY", 0.001)

    # send a message, wait enough until we have enough spinned to test, and turn it off
    msg = _MessageInfo(sys.stdout, "test msg")
    for _ in range(100):
        spinner.supervise(_MessageInfo(sys.stdout, "test msg"))
    for _ in range(100):
        if len(spinner.printer.spinned) >= 6:
            break
        time.sleep(0.01)
    else:
        pytest.fail("Waited too long for the _Spinner to generate messages")
    spinner.supervise(None)
    to_check = spinner.printer.spinned[:5]

    # check the initial messages complete the "spinner drawing" also showing elapsed time
    spinned_messages, spinned_texts = list(zip(*to_check))
    assert all(spinned_msg == msg for spinned_msg in spinned_messages)
    expected_texts = (
        r" - \(\d\.\ds\)",
        r" \\ \(\d\.\ds\)",
        r" | \(\d\.\ds\)",
        r" / \(\d\.\ds\)",
        r" - \(\d\.\ds\)",
    )
    for expected, real in list(zip(expected_texts, spinned_texts)):
        assert re.match(expected, real)

    # the last message should clean the spinner
    assert spinner.printer.spinned[-1] == (msg, " ")


def test_spinner_two_messages(spinner, monkeypatch):
    """Two consecutive messages with spinner."""
    # set absurdly low times so we can have several spin texts in the test
    monkeypatch.setattr(printermod, "_SPINNER_THRESHOLD", 0.001)
    monkeypatch.setattr(printermod, "_SPINNER_DELAY", 0.001)

    # send a first message, wait enough until we have enough spinned to test
    msg1 = _MessageInfo(sys.stdout, "test msg 1")
    spinner.supervise(msg1)
    for _ in range(100):
        if len(spinner.printer.spinned) >= 6:
            break
        time.sleep(0.01)
    else:
        pytest.fail("Waited too long for the _Spinner to generate messages")

    # send a second message, wait again, and turn it off
    msg2 = _MessageInfo(sys.stdout, "test msg 2")
    spinner.supervise(msg2)
    first_pass_spinned_length = len(spinner.printer.spinned)
    for _ in range(100):
        if len(spinner.printer.spinned) >= first_pass_spinned_length + 6:
            break
        time.sleep(0.01)
    else:
        pytest.fail("Waited too long for the _Spinner to generate messages")
    spinner.supervise(None)

    # check we have two set of messages
    spinned_1 = [
        sp_text for sp_msg, sp_text in spinner.printer.spinned if sp_msg == msg1
    ]
    spinned_2 = [
        sp_text for sp_msg, sp_text in spinner.printer.spinned if sp_msg == msg2
    ]
    assert spinned_1
    assert spinned_2

    # in both cases, the final message should be to clean the spinner
    assert spinned_1[-1] == " "
    assert spinned_2[-1] == " "


def test_spinner_silent_before_threshold(spinner, monkeypatch):
    """Nothing happens before the threshold time."""
    monkeypatch.setattr(printermod, "_SPINNER_THRESHOLD", 10)
    spinner.supervise(_MessageInfo(sys.stdout, "test msg 1"))
    spinner.supervise(_MessageInfo(sys.stdout, "test msg 2"))
    assert spinner.printer.spinned == []


def test_spinner_in_the_vacuum(spinner, monkeypatch):
    """There is no spinner without a previous message."""
    # set absurdly low times to for the Spinner to start processing
    monkeypatch.setattr(printermod, "_SPINNER_THRESHOLD", 0.001)
    monkeypatch.setattr(printermod, "_SPINNER_DELAY", 0.001)

    # enough time for activation
    time.sleep(0.05)

    # nothing spinned, as no message to spin
    assert spinner.printer.spinned == []


def test_spinner_silent_on_complete_messages(spinner, monkeypatch):
    """Nothing happens before the threshold time."""
    monkeypatch.setattr(printermod, "_SPINNER_THRESHOLD", 0.001)
    spinner.supervise(_MessageInfo(sys.stdout, "test msg 1", end_line=True))

    # enough time for activation
    time.sleep(0.05)

    assert spinner.printer.spinned == []


def test_secrets(capsys, log_filepath):
    printer = Printer(log_filepath)

    secrets = ["banana", "watermelon"]

    message = "apple banana orange watermelon"
    expected = "apple ***** orange *****\n"

    printer.set_secrets(secrets)
    printer.show(sys.stderr, message, avoid_logging=True)

    _, stderr = capsys.readouterr()
    assert stderr == expected


def test_secrets_subwords(capsys, log_filepath):
    printer = Printer(log_filepath)

    secrets = ["range", "term"]

    message = "apple banana orange watermelon"
    # Secrets are replaced "dumbly": they are not expected to be "whole words".
    expected = "apple banana o***** wa*****elon\n"

    printer.set_secrets(secrets)
    printer.show(sys.stderr, message, avoid_logging=True)

    _, stderr = capsys.readouterr()
    assert stderr == expected


def test_secrets_repetitions(capsys, log_filepath):
    printer = Printer(log_filepath)

    secrets = ["range"]

    message = "Free-range strange oranges"
    # Secrets can be replaced multiple times on the same string
    expected = "Free-***** st***** o*****s\n"

    printer.set_secrets(secrets)
    printer.show(sys.stderr, message, avoid_logging=True)

    _, stderr = capsys.readouterr()
    assert stderr == expected


def test_secrets_non_ascii(capsys, log_filepath):
    printer = Printer(log_filepath)

    secrets = ["ação"]

    message = "Ação reação coração"
    # Secrets can be non-ascii words, and match case.
    expected = "Ação re***** cor*****\n"

    printer.set_secrets(secrets)
    printer.show(sys.stderr, message, avoid_logging=True)

    _, stderr = capsys.readouterr()
    assert stderr == expected


def test_secrets_copy(capsys, log_filepath):
    printer = Printer(log_filepath)

    secrets = ["banana", "watermelon"]

    message = "apple banana orange watermelon"
    expected = "apple ***** orange *****\n" * 2

    printer.set_secrets(secrets)
    printer.show(sys.stderr, message, avoid_logging=True)

    # Modify the client-side list to make sure it doesn't affect
    # the printer
    secrets.pop(0)
    printer.show(sys.stderr, message, avoid_logging=True)

    _, stderr = capsys.readouterr()
    assert stderr == expected


def test_secrets_log(log_filepath):
    printer = Printer(log_filepath)

    secrets = ["banana", "watermelon"]

    message = "apple banana orange watermelon"
    expected = "apple ***** orange *****\n"

    printer.set_secrets(secrets)
    printer.show(None, message, use_timestamp=False)

    # Chop off the timestamp
    obtained = log_filepath.read_text()
    start = obtained.find("apple")

    assert obtained[start:] == expected


def test_secrets_progress_bar(capsys, log_filepath, monkeypatch):
    stream = sys.stderr
    monkeypatch.setattr(stream, "isatty", lambda: True)
    printer = Printer(log_filepath)

    secrets = ["banana", "watermelon"]

    message = "apple banana orange watermelon"
    expected = "apple ***** orange *****"

    printer.set_secrets(secrets)
    printer.progress_bar(
        stream, message, progress=0.0, total=1.0, use_timestamp=False, units=None
    )

    _, stderr = capsys.readouterr()
    assert remove_control_characters(stderr).startswith(expected)


def test_secrets_terminal_prefix(capsys, log_filepath, monkeypatch):
    stream = sys.stderr
    monkeypatch.setattr(stream, "isatty", lambda: True)
    printer = Printer(log_filepath)

    message = "apple banana orange watermelon"

    # Set secrets first, then prefix
    printer.set_secrets(["watermelon"])
    printer.set_terminal_prefix("banana watermelon")
    printer.show(stream, message)

    # Set prefix first, then secrets
    printer.set_terminal_prefix("watermelon banana")
    printer.set_secrets(["banana"])
    printer.show(stream, message)

    expected = [
        "banana ***** :: apple banana orange *****",
        "watermelon ***** :: apple ***** orange watermelon",
    ]

    _, stderr = capsys.readouterr()
    obtained = [remove_control_characters(l).rstrip() for l in stderr.splitlines()]  # noqa: E741
    assert obtained == expected


def test_testmode_spinner(log_filepath, monkeypatch):
    """Test that stopping the printer in a mixed TESTMODE environment is OK."""

    # The cause of the original issue is this: the init_emitter() fixture sets TESTMODE
    # to True and creates the Emitter, which creates its Printer. This causes the printer
    # to *not* start the spinner.
    monkeypatch.setattr(printermod, "TESTMODE", True)
    printer = Printer(log_filepath)
    # However, the Printer.stop() method is called at process exit, *after* all fixtures
    # have been torn down, which means that TESTMODE is back to False. This could make
    # Printer.stop() try to stop the spinner (that was never started).
    monkeypatch.setattr(printermod, "TESTMODE", False)
    printer.stop()


def test_testmode_multiple_stop(log_filepath, monkeypatch):
    """Test that repeated Printer.stop() calls are ok, even with variable TESTMODEs.

    This is a similar scenario to test_testmode_spinner(), but testing two stop() calls.
    """

    monkeypatch.setattr(printermod, "TESTMODE", True)
    printer = Printer(log_filepath)
    printer.stop()

    monkeypatch.setattr(printermod, "TESTMODE", False)
    printer.stop()


def test_unfinished_stream_closed(log_filepath, mocker):
    """Test stopping the Printer with an unfinished message on a stream that's closed."""

    # The issue only happened when the stream is connected to a terminal
    mocker.patch.object(printermod, "_stream_is_terminal", return_value=True)

    stream = StringIO()
    printer = Printer(log_filepath)

    printer.show(stream=stream, text="incomplete message", end_line=False)
    assert printer.unfinished_stream is stream

    # Close the stream, and then stop the printer, which will try to "finish" the
    # unfinished message on the (now closed) stream.
    stream.close()
    printer.stop()


class _FakeTerminalStream(StringIO):
    def __init__(self, *, is_terminal: bool = True) -> None:
        super().__init__()
        self._is_terminal = is_terminal

    def isatty(self) -> bool:
        return self._is_terminal

    def clear(self) -> None:
        self.seek(0)
        self.truncate(0)


def _lock_is_held(lock) -> bool:
    return bool(lock._is_owned())


def _install_lock_spy(monkeypatch, printer):
    states: list[bool] = []
    original_safe_print = printermod._safe_print

    def spy(*args, **kwargs):
        states.append(_lock_is_held(printer._lock))
        return original_safe_print(*args, **kwargs)

    monkeypatch.setattr(printermod, "_safe_print", spy)
    return states


def test_reset_terminal_style_locked(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    original_reset = printermod.reset_terminal_style
    states: list[bool] = []

    def reset_spy(target):
        states.append(_lock_is_held(printer._lock))
        original_reset(target)

    monkeypatch.setattr(printermod, "reset_terminal_style", reset_spy)
    printer.reset_terminal_style(stream)

    assert stream.getvalue() == printermod.ANSI_RESET
    assert states == [True]


def test_redraw_block_cursor_up_rows_minus_one(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    printer._redraw_block(["one", "two", "three"], stream=stream)
    assert stream.getvalue() == "\rone\x1b[K\n\rtwo\x1b[K\n\rthree\x1b[K"

    stream.clear()
    printer._redraw_block(["one'", "two'", "three'"], stream=stream)
    assert stream.getvalue() == ("\r\x1b[2A\rone'\x1b[K\n\rtwo'\x1b[K\n\rthree'\x1b[K")
    assert "\x1b[3A" not in stream.getvalue()


def test_redraw_block_ephemeral_global_overwrites_in_place(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    printer._redraw_block(["slot0", "slot1"], stream=stream)
    stream.clear()

    printer.show(stream, "global one", ephemeral=True, avoid_logging=True)
    assert stream.getvalue() == (
        "\r\x1b[1A\rglobal one\x1b[K\n\rslot0\x1b[K\n\rslot1\x1b[K"
    )

    stream.clear()
    printer.show(stream, "global two", ephemeral=True, avoid_logging=True)
    assert stream.getvalue() == (
        "\r\x1b[2A\rglobal two\x1b[K\n\rslot0\x1b[K\n\rslot1\x1b[K"
    )


def test_redraw_block_permanent_global_erases_and_redraws(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    printer._redraw_block(["slot0", "slot1"], stream=stream)
    printer.show(stream, "global", ephemeral=True, avoid_logging=True)
    stream.clear()

    printer.show(stream, "permanent", avoid_logging=True)
    assert stream.getvalue() == (
        "\r\x1b[2A\x1b[Jpermanent\n\rslot0\x1b[K\n\rslot1\x1b[K"
    )


def test_redraw_block_ansi_less_fallback(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: False)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    printer._redraw_block(["one", "two"], stream=stream)
    assert stream.getvalue() == "one\ntwo\n"

    stream.clear()
    printer._redraw_block(["three"], stream=stream)
    assert stream.getvalue() == "three\n"


def test_redraw_block_non_terminal_fallback(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream(is_terminal=False)
    printer = Printer(log_filepath)

    printer._redraw_block(["one", "two"], stream=stream)
    assert stream.getvalue() == "one\ntwo\n"


def test_show_while_spinner_spinning_does_not_deadlock(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_SPINNER_THRESHOLD", 0.01)
    monkeypatch.setattr(printermod, "_SPINNER_DELAY", 0.01)
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    printer.show(stream, "long running", avoid_logging=True)
    deadline = time.monotonic() + 2
    while not printer.spinner.lock.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert printer.spinner.lock.locked()

    finished = threading.Event()

    def worker() -> None:
        for i in range(5):
            printer.show(stream, f"message {i}", avoid_logging=True)
        finished.set()

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert finished.wait(timeout=5)
    finally:
        thread.join(timeout=5)
        printer.stop()
    assert not thread.is_alive()


def test_write_line_terminal_holds_lock(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    states = _install_lock_spy(monkeypatch, printer)

    printer._write_line_terminal(_MessageInfo(stream, "text"))

    assert states
    assert all(states)


def test_redraw_block_holds_lock(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    states = _install_lock_spy(monkeypatch, printer)

    printer._redraw_block(["one", "two"], stream=stream)

    assert states
    assert all(states)


def test_progress_bar_holds_lock(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    states = _install_lock_spy(monkeypatch, printer)

    printer.progress_bar(stream, "progress", progress=1, total=2, use_timestamp=False)

    assert states
    assert all(states)


def test_stop_cleanup_holds_lock(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer._write_line_terminal(_MessageInfo(stream, "unfinished", ephemeral=True))
    states = _install_lock_spy(monkeypatch, printer)

    printer.stop()

    assert states
    assert all(states)


def test_stop_block_finalize_holds_lock(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer._redraw_block(["one", "two"], stream=stream)
    states = _install_lock_spy(monkeypatch, printer)

    printer.stop()

    assert states
    assert all(states)


def test_concurrent_writes_are_serialized(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    original_safe_print = printermod._safe_print
    entered: list[int] = []
    active = 0
    max_active = 0
    first_entered = threading.Event()
    release = threading.Event()

    def slow_print(*args, **kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        entered.append(threading.get_ident())
        try:
            if len(entered) == 1:
                first_entered.set()
                release.wait(timeout=2)
            original_safe_print(*args, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(printermod, "_safe_print", slow_print)

    def write(text: str) -> None:
        printer._write_line_terminal(_MessageInfo(stream, text))

    thread1 = threading.Thread(target=write, args=("first",))
    thread2 = threading.Thread(target=write, args=("second",))
    thread1.start()
    assert first_entered.wait(timeout=2)
    thread2.start()
    time.sleep(0.05)
    assert len(entered) == 1
    release.set()
    thread1.join(timeout=2)
    thread2.join(timeout=2)

    assert not thread1.is_alive()
    assert not thread2.is_alive()
    assert len(entered) == 2
    assert max_active == 1


def test_redraw_block_truncates_long_rows(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 10)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    printer._redraw_block(["1234567890extra", "two"], stream=stream)
    assert stream.getvalue() == "\r12345678…\x1b[K\n\rtwo\x1b[K"

    stream.clear()
    printer._redraw_block(["three", "four"], stream=stream)
    assert stream.getvalue().startswith("\r\x1b[1A")
    assert "\x1b[2A" not in stream.getvalue()


def test_redraw_block_multiline_ephemeral_global(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer._redraw_block(["slot0", "slot1"], stream=stream)

    stream.clear()
    printer.show(stream, "line1\nline2", ephemeral=True, avoid_logging=True)
    assert stream.getvalue() == (
        "\r\x1b[1A\rline1\x1b[K\n\rline2\x1b[K\n\rslot0\x1b[K\n\rslot1\x1b[K"
    )

    stream.clear()
    printer.show(stream, "short", ephemeral=True, avoid_logging=True)
    assert stream.getvalue() == (
        "\r\x1b[3A\x1b[J\rshort\x1b[K\n\rslot0\x1b[K\n\rslot1\x1b[K"
    )


def test_stop_clears_ephemeral_global_from_block(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer._redraw_block(["slot0", "slot1"], stream=stream)
    printer.show(stream, "global", ephemeral=True, avoid_logging=True)
    stream.clear()

    printer.stop()

    assert stream.getvalue() == ("\r\x1b[2A\x1b[J\rslot0\x1b[K\n\rslot1\x1b[K\n")
    assert printer._global_ephemeral is None
    assert printer._block_rows == []


def test_log_after_stop_is_ignored(log_filepath):
    printer = Printer(log_filepath)
    msg = _MessageInfo(sys.stderr, "text")
    printer.stop()

    printer._log(msg)


def test_show_writes_and_updates_previous_message_atomically(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    original = printer._write_line_terminal
    observed: list[tuple[bool, _MessageInfo | None]] = []

    def spy(message, *, spintext=""):
        observed.append((_lock_is_held(printer._lock), printer.prv_msg))
        return original(message, spintext=spintext)

    monkeypatch.setattr(printer, "_write_line_terminal", spy)
    printer.show(stream, "text", avoid_logging=True)

    assert observed == [(True, None)]
    assert printer.prv_msg is not None


def test_slot_progress_renders_sorted_block(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "working 1", ephemeral=True, slot=0, avoid_logging=True)
    assert stream.getvalue() == "\rworking 1\x1b[K"

    stream.clear()
    printer.show(stream, "working 2", ephemeral=True, slot=1, avoid_logging=True)
    assert stream.getvalue() == ("\r\rworking 1\x1b[K\n\r⠋ working 2\x1b[K")

    stream.clear()
    printer.show(stream, "working 0 again", ephemeral=True, slot=0, avoid_logging=True)
    assert stream.getvalue() == (
        "\r\x1b[1A\rworking 0 again\x1b[K\n\r⠋ working 2\x1b[K"
    )


def test_slot_progress_sorts_out_of_order_slots(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "two", ephemeral=True, slot=2, avoid_logging=True)
    stream.clear()
    printer.show(stream, "zero", ephemeral=True, slot=0, avoid_logging=True)

    assert stream.getvalue() == ("\r\rzero\x1b[K\n\r⠋ two\x1b[K")


@pytest.mark.skipif(not hasattr(os, "openpty"), reason="requires a pseudo-terminal")
def test_slot_block_keeps_terminal_when_original_fd_is_redirected(
    monkeypatch, log_filepath
):
    """Parent-action fd redirection must not capture slot redraw sequences."""
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 80)
    master, slave = os.openpty()
    read_fd, write_fd = os.pipe()
    os.set_blocking(master, False)
    os.set_blocking(read_fd, False)
    try:
        with os.fdopen(slave, "w", encoding="utf-8") as terminal:
            printer = Printer(log_filepath)
            printer.spinner.stop()
            printer.show(terminal, "main", ephemeral=True, slot=0, avoid_logging=True)
            printer.show(
                terminal, "Slot 04:", ephemeral=True, slot=4, avoid_logging=True
            )
            saved = os.dup(terminal.fileno())
            try:
                os.dup2(write_fd, terminal.fileno())
                printer.slot_done(4)
                printer.animate_slots()
                printer.show(terminal, "global", ephemeral=True, avoid_logging=True)
                printer.show(terminal, "notice", avoid_logging=True)
                with pytest.raises(BlockingIOError):
                    os.read(read_fd, 65536)
            finally:
                os.dup2(saved, terminal.fileno())
                os.close(saved)
            printer.clear_slot_block()
            printer.stop()
            rendered = os.read(master, 65536).decode()
            assert "✓ Slot 04:" in rendered
            assert "notice" in rendered
    finally:
        os.close(master)
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.skipif(
    not hasattr(os, "openpty") or not hasattr(os, "fork"),
    reason="requires fork and a pseudo-terminal",
)
def test_forked_worker_does_not_redraw_parent_slot_block(monkeypatch, log_filepath):
    """Worker output must follow its redirected stream, not the parent's terminal."""
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 80)
    master, slave = os.openpty()
    read_fd, write_fd = os.pipe()
    os.set_blocking(master, False)
    try:
        with os.fdopen(slave, "w", encoding="utf-8") as terminal:
            printer = Printer(log_filepath)
            printer.spinner.stop()
            printer.show(terminal, "parent main", ephemeral=True, slot=0)
            printer.show(terminal, "parent slot", ephemeral=True, slot=1)
            os.read(master, 65536)
            pid = os.fork()
            if pid == 0:
                try:
                    os.close(read_fd)
                    os.dup2(write_fd, terminal.fileno())
                    printer.show(terminal, "worker output", end_line=True)
                    os._exit(0)
                except BaseException:  # noqa: BLE001 - prevent child from running pytest
                    os._exit(1)
            os.close(write_fd)
            write_fd = -1
            _, status = os.waitpid(pid, 0)
            captured = os.read(read_fd, 65536).decode()
            assert os.waitstatus_to_exitcode(status) == 0
            assert "worker output" in captured
            assert "parent slot" not in captured
            with pytest.raises(BlockingIOError):
                os.read(master, 65536)
            assert len(printer._slot_lines) == 2
            printer.clear_slot_block()
            printer.stop()
    finally:
        os.close(master)
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


def test_slot_progress_global_ephemeral_above_block(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "working 1", ephemeral=True, slot=0, avoid_logging=True)
    printer.show(stream, "working 2", ephemeral=True, slot=1, avoid_logging=True)
    stream.clear()

    printer.show(stream, "global one", ephemeral=True, avoid_logging=True)
    assert stream.getvalue() == (
        "\r\x1b[1A\rglobal one\x1b[K\n\rworking 1\x1b[K\n\r⠋ working 2\x1b[K"
    )

    stream.clear()
    printer.show(stream, "global two", ephemeral=True, avoid_logging=True)
    assert stream.getvalue() == (
        "\r\x1b[2A\rglobal two\x1b[K\n\rworking 1\x1b[K\n\r⠋ working 2\x1b[K"
    )


def test_slot_progress_permanent_global_erases_and_redraws_block(
    monkeypatch, log_filepath
):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "working 1", ephemeral=True, slot=0, avoid_logging=True)
    printer.show(stream, "working 2", ephemeral=True, slot=1, avoid_logging=True)
    printer.show(stream, "global", ephemeral=True, avoid_logging=True)
    stream.clear()

    printer.show(stream, "permanent", avoid_logging=True)
    assert stream.getvalue() == (
        "\r\x1b[2A\x1b[Jpermanent\n\rworking 1\x1b[K\n\r⠋ working 2\x1b[K"
    )


def test_main_slot_line_starts_at_first_column(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "only", ephemeral=True, slot=0, avoid_logging=True)
    assert stream.getvalue() == "\ronly\x1b[K"


def test_worker_slot_line_has_reserved_glyph_prefix(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "only", ephemeral=True, slot=1, avoid_logging=True)
    assert stream.getvalue() == "\r⠋ only\x1b[K"


def test_slot_progress_truncates_with_reserved_prefix(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 10)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "1234567890extra", ephemeral=True, slot=1, avoid_logging=True)
    assert stream.getvalue() == "\r⠋ 123456…\x1b[K"


def test_slot_progress_sanitizes_controls_and_keeps_one_row(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 100)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    original = (
        "build\nnext\rreturn\ttab\x07"
        "\x1b[31mred\x1b[0m\x1b]0;title\x07"
        "\x1bPpayload\x1b\\done\x9b2J\u2028end\u202efinal"
    )

    printer.show(stream, original, ephemeral=True, slot=1)
    printer.show(stream, "other", ephemeral=True, slot=2, avoid_logging=True)
    stream.clear()
    printer.show(stream, "updated", ephemeral=True, slot=2, avoid_logging=True)

    assert stream.getvalue() == (
        "\r\x1b[1A\r⠋ build next return tabreddone endfinal\x1b[K\n\r⠋ updated\x1b[K"
    )
    assert printer._region_rows == 2
    logged = log_filepath.read_bytes()
    for line in original.split("\n"):
        assert line.encode() in logged


@pytest.mark.parametrize("terminal", [True, False])
def test_slot_progress_sanitizes_without_ansi(monkeypatch, log_filepath, terminal):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: False)
    stream = _FakeTerminalStream(is_terminal=terminal)
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "one\ntwo\x1b[2J\rthree", ephemeral=True, slot=1)

    prefix = "  " if terminal else "<slot 1> "
    assert stream.getvalue() == f"{prefix}one two three\n"


def test_slot_progress_truncates_wide_characters_by_columns(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 10)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "界界界界", ephemeral=True, slot=1, avoid_logging=True)
    assert stream.getvalue() == "\r⠋ 界界界…\x1b[K"
    assert printer._region_rows == 1


def test_slot_progress_flattens_crlf_to_single_space(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "a\r\nb", ephemeral=True, slot=1, avoid_logging=True)

    assert stream.getvalue() == "\r⠋ a b\x1b[K"


def test_slot_progress_keeps_emoji_zwj_sequences(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    family = "\U0001f468\u200d\U0001f469"

    printer.show(stream, family, ephemeral=True, slot=1, avoid_logging=True)

    assert stream.getvalue() == f"\r⠋ {family}\x1b[K"


def test_slot_progress_bel_does_not_end_dcs_payload(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(
        stream, "\x1bPa\x07b\x1b\\done", ephemeral=True, slot=1, avoid_logging=True
    )

    assert stream.getvalue() == "\r⠋ done\x1b[K"


def test_slot_progress_combining_marks_not_cut_by_length(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 10)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    # Display width 6 but 12 characters: fits by columns, exceeds by length.
    text = "a\u064e" * 6

    printer.show(stream, text, ephemeral=True, slot=1, avoid_logging=True)

    assert stream.getvalue() == f"\r⠋ {text}\x1b[K"


def test_global_block_message_removes_terminal_controls(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    printer.show(stream, "working", ephemeral=True, slot=1, avoid_logging=True)
    stream.clear()

    printer.show(stream, "global\x1b[2J\nnext\rline", ephemeral=True)

    assert stream.getvalue() == (
        "\r\rglobal\x1b[K\n\rnext line\x1b[K\n\r⠋ working\x1b[K"
    )
    assert printer._region_rows == 3


def test_permanent_global_message_is_sanitized_above_block(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    printer.show(stream, "working", ephemeral=True, slot=1, avoid_logging=True)
    stream.clear()

    printer.show(stream, "warning\x1b]0;title\x1b\\\nnext\x1b[2J", avoid_logging=True)

    assert stream.getvalue() == "\r\x1b[Jwarning\nnext\n\r⠋ working\x1b[K"


def test_wide_global_block_message_does_not_wrap(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 10)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    printer.show(stream, "working", ephemeral=True, slot=1, avoid_logging=True)
    stream.clear()

    printer.show(stream, "界界界界界", ephemeral=True, avoid_logging=True)

    assert stream.getvalue() == "\r\r界界界界…\x1b[K\n\r⠋ working\x1b[K"
    assert printer._region_rows == 2


def test_slot_progress_captured_output_format(monkeypatch, log_filepath):
    stream = _FakeTerminalStream(is_terminal=False)
    printer = Printer(log_filepath)

    printer.show(stream, "hello", ephemeral=True, slot=3, avoid_logging=True)
    printer.show(stream, "plain", ephemeral=True, avoid_logging=True)

    assert stream.getvalue() == "<slot 3> hello\nplain\n"


def test_slot_progress_ansi_less_fallback(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: False)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    printer.show(stream, "one", ephemeral=True, slot=0, avoid_logging=True)
    assert stream.getvalue() == "one\n"

    printer.show(stream, "two", ephemeral=True, slot=1, avoid_logging=True)
    assert stream.getvalue() == "one\n  two\n"

    printer.show(stream, "one again", ephemeral=True, slot=0, avoid_logging=True)
    assert stream.getvalue() == "one\n  two\none again\n"


def test_slot_progress_deduplicates_identical_updates(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: False)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    printer.show(stream, "same", ephemeral=True, slot=0, avoid_logging=True)
    assert stream.getvalue() == "same\n"

    printer.show(stream, "same", ephemeral=True, slot=0, avoid_logging=True)
    assert stream.getvalue() == "same\n"


def test_slot_progress_stops_spinner(recording_printer, monkeypatch):
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    recording_printer.show(sys.stderr, "slot", ephemeral=True, slot=0)

    assert recording_printer.spinner.supervised == [None]

    recording_printer._block_rows = ["slot"]
    recording_printer.show(sys.stderr, "global", ephemeral=True)

    assert recording_printer.spinner.supervised == [None, None]


def test_spin_is_ignored_once_slot_block_exists(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    printer.show(stream, "slot", ephemeral=True, slot=0, avoid_logging=True)
    stream.clear()

    msg = _MessageInfo(stream, "slot", ephemeral=True, slot=0)
    printer.spin(msg, "-")

    assert stream.getvalue() == ""


def test_finalize_block_moves_below_slots_and_allows_error_line(
    monkeypatch, log_filepath
):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "one", ephemeral=True, slot=0, avoid_logging=True)
    printer.show(stream, "two", ephemeral=True, slot=1, avoid_logging=True)
    stream.clear()

    printer.finalize_block()
    assert stream.getvalue() == "\n"
    assert printer._block_stream is None
    assert printer._slot_lines == {}

    stream.clear()
    printer.show(stream, "error line", end_line=True, avoid_logging=True)
    assert stream.getvalue() == "error line\x1b[K\n"


def test_clear_slot_block_erases_region_and_allows_following_output(
    monkeypatch, log_filepath
):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    printer.show(stream, "Packing", ephemeral=True, slot=0, avoid_logging=True)
    printer.show(stream, "Building", ephemeral=True, slot=1, avoid_logging=True)
    printer.slot_done(1)
    assert "✓ Building" in stream.getvalue()
    stream.clear()

    printer.clear_slot_block()
    assert stream.getvalue() == "\r\x1b[1A\x1b[J"
    assert printer._slot_lines == {}
    assert printer._block_stream is None
    stream.clear()
    printer.show(stream, "Packed", end_line=True, avoid_logging=True)
    assert stream.getvalue() == "Packed\x1b[K\n"


@pytest.mark.skipif(not hasattr(os, "openpty"), reason="requires a pseudo-terminal")
@pytest.mark.parametrize("ephemeral", [False, True])
def test_clear_slot_block_after_output_on_same_terminal_other_stream(
    monkeypatch, log_filepath, ephemeral
):
    """Output via stdout must not displace a block being drawn on stderr."""
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    master, slave = os.openpty()
    os.set_blocking(master, False)
    try:
        with (
            os.fdopen(slave, "w", encoding="utf-8") as stderr,
            os.fdopen(os.dup(slave), "w", encoding="utf-8") as stdout,
        ):
            printer = Printer(log_filepath)
            printer.spinner.stop()
            printer.show(stderr, "Running lifecycle", ephemeral=True, slot=0)
            printer.show(stderr, "Slot 01: Building", ephemeral=True, slot=1)
            initial = os.read(master, 65536).decode()

            printer.show(stdout, "linter warning", ephemeral=ephemeral)
            printer.slot_done(1)
            printer.clear_slot_block()
            printer.show(stdout, "Packed", end_line=True)
            rendered = os.read(master, 65536).decode()

            assert rendered.startswith("\r\x1b[1A")
            if not ephemeral:
                assert rendered.startswith("\r\x1b[1A\x1b[Jlinter warning")
            assert "\x1b[J" in rendered
            assert rendered.index("linter warning") < rendered.index("Packed")

            visible = _render_test_terminal(initial + rendered)
            assert "Packed" in visible
            assert "Running lifecycle" not in visible
            assert "Slot 01:" not in visible
            if not ephemeral:
                assert "linter warning" in visible
            assert printer._slot_lines == {}
            assert printer._block_stream is None
            printer.stop()
    finally:
        os.close(master)


def test_clear_slot_block_preserves_unfinished_output_on_other_stream(
    monkeypatch, log_filepath
):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    block_stream = _FakeTerminalStream()
    other_stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    printer.show(block_stream, "Packing", ephemeral=True, slot=0, avoid_logging=True)
    printer.show(other_stream, "output", ephemeral=True, avoid_logging=True)
    assert printer.unfinished_stream is other_stream

    printer.clear_slot_block()

    assert printer.unfinished_stream is other_stream
    assert printer.prv_msg is not None
    assert printer.prv_msg.stream is other_stream
    other_stream.clear()
    printer.show(other_stream, "next", end_line=True, avoid_logging=True)
    assert other_stream.getvalue() == "\rnext\x1b[K\n"


def test_stop_finalizes_slot_block(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    printer.show(stream, "one", ephemeral=True, slot=0, avoid_logging=True)
    printer.show(stream, "two", ephemeral=True, slot=1, avoid_logging=True)
    printer.show(stream, "global", ephemeral=True, avoid_logging=True)
    stream.clear()

    printer.stop()
    assert stream.getvalue().endswith("\rone\x1b[K\n\r⠋ two\x1b[K\n")
    assert printer._slot_lines == {}


def test_slot_progress_starts_below_unfinished_permanent_line(
    monkeypatch, log_filepath
):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "permanent line", avoid_logging=True)
    stream.clear()
    printer.show(stream, "slot line", ephemeral=True, slot=0, avoid_logging=True)

    assert stream.getvalue() == "\n\rslot line\x1b[K"


def test_slot_label_rendered_before_timestamp(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 100)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    created_at = datetime(2024, 1, 2, 3, 4, 5, 123000)
    msg = _MessageInfo(
        stream, "<slot 4> hello", use_timestamp=True, created_at=created_at
    )

    printer._write_line_terminal(msg)
    assert stream.getvalue().startswith("<slot 4> 2024-01-02 03:04:05.123 hello")

    captured = _FakeTerminalStream(is_terminal=False)
    captured_msg = _MessageInfo(
        captured, "<slot 4> hello", use_timestamp=True, created_at=created_at
    )
    printer._write_line_captured(captured_msg)
    assert captured.getvalue() == "<slot 4> 2024-01-02 03:04:05.123 hello\n"


def test_slot_label_only_rendered_before_timestamp(monkeypatch, log_filepath):
    """A label whose content was rstripped away still comes before the timestamp."""
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 100)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    created_at = datetime(2024, 1, 2, 3, 4, 5, 123000)
    msg = _MessageInfo(stream, "<slot 4>", use_timestamp=True, created_at=created_at)

    printer._write_line_terminal(msg)
    assert stream.getvalue().startswith("<slot 4> 2024-01-02 03:04:05.123")

    captured = _FakeTerminalStream(is_terminal=False)
    captured_msg = _MessageInfo(
        captured, "<slot 4>", use_timestamp=True, created_at=created_at
    )
    printer._write_line_captured(captured_msg)
    assert captured.getvalue().startswith("<slot 4> 2024-01-02 03:04:05.123")


def test_main_slot_captured_output_has_no_slot_label_prefix(log_filepath):
    captured = _FakeTerminalStream(is_terminal=False)
    printer = Printer(log_filepath)
    msg = _MessageInfo(captured, "Main: Overlaying alpha", slot=-1)

    printer._write_line_captured(msg)

    assert captured.getvalue() == "Main: Overlaying alpha\n"


def test_slot_animation_advances_frame_and_timer(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "working", ephemeral=True, slot=1, avoid_logging=True)
    assert printer.slots_animatable()
    stream.clear()

    printer.animate_slots()

    value = stream.getvalue()
    assert value.startswith("\r\r⠙ working (")
    assert re.search(r"\(\d+\.\d+s\)", value)
    assert value.endswith("s)\x1b[K")


def test_slot_output_change_keeps_elapsed_timer(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    monkeypatch.setattr(printermod.time, "time", lambda: 55.0)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "first", ephemeral=True, slot=1, avoid_logging=True)
    printer._slot_lines[1].activated_at = 10.0
    printer._slot_lines[1].spintext = " (45.0s)"
    printer.show(stream, "second", ephemeral=True, slot=1, avoid_logging=True)

    assert printer._slot_lines[1].activated_at == 10.0
    assert printer._slot_lines[1].spintext == " (45.0s)"


def test_reused_slot_restarts_elapsed_timer(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod.time, "time", lambda: 55.0)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "first", ephemeral=True, slot=1, avoid_logging=True)
    printer._slot_lines[1].activated_at = 10.0
    printer.slot_done(1)
    printer.show(stream, "first", ephemeral=True, slot=1, avoid_logging=True)

    assert printer._slot_lines[1].activated_at == 55.0
    assert not printer._slot_lines[1].done


def test_slot_done_renders_check_mark(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "working", ephemeral=True, slot=1, avoid_logging=True)
    stream.clear()

    printer.slot_done(1)

    assert stream.getvalue() == "\r\r✓ working\x1b[K"
    assert not printer.slots_animatable()


def test_slot_done_failure_renders_cross(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "working", ephemeral=True, slot=1, avoid_logging=True)
    stream.clear()

    printer.slot_done(1, ok=False)

    assert stream.getvalue() == "\r\r✗ working\x1b[K"
    assert not printer.slots_animatable()


def test_progress_reactivates_finished_slot(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "one", ephemeral=True, slot=1, avoid_logging=True)
    printer.slot_done(1)
    stream.clear()

    printer.show(stream, "two", ephemeral=True, slot=1, avoid_logging=True)

    assert stream.getvalue() == "\r\r⠋ two\x1b[K"
    assert printer.slots_animatable()


def test_slot_done_ignores_unknown_slot(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.slot_done(42)

    assert stream.getvalue() == ""
    assert printer._slot_lines == {}


def test_main_slot_never_gets_a_status_glyph(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "main", ephemeral=True, slot=0, avoid_logging=True)
    # The main slot line is animated for its elapsed-time counter, but it
    # never renders a braille status glyph.
    assert printer.slots_animatable()

    stream.clear()
    printer.animate_slots()
    assert re.search(r"main \(\d+\.\d+s\)", stream.getvalue())
    assert "\u280b" not in stream.getvalue()  # no braille spinner frame

    stream.clear()
    printer.slot_done(0)
    assert stream.getvalue() == "\r\rmain\x1b[K"


def test_slot_done_changes_nothing_on_ansi_less_terminal(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: False)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()

    printer.show(stream, "one", ephemeral=True, slot=1, avoid_logging=True)
    assert stream.getvalue() == "  one\n"
    stream.clear()

    printer.slot_done(1)
    assert stream.getvalue() == ""


def test_spinner_wakes_and_ticks_slot_animation(monkeypatch, log_filepath):
    # keep the threshold at its default so only the wake can start the animation
    monkeypatch.setattr(printermod, "_SPINNER_DELAY", 0.001)
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)

    printer.show(stream, "working", ephemeral=True, slot=1, avoid_logging=True)

    for _ in range(100):  # one second, below the default _SPINNER_THRESHOLD
        if printer._spin_frame >= 3 and re.search(r"\(\d+\.\d+s\)", stream.getvalue()):
            break
        time.sleep(0.01)
    else:
        pytest.fail("slot animation did not start ticking")


def test_slot_progress_brief_captured_indents_instead_of_marker(log_filepath):
    """Brief output labels come from the text; no "<slot N>" markers."""
    stream = _FakeTerminalStream(is_terminal=False)
    printer = Printer(log_filepath)
    printer.render_slot_block = True
    printer.tag_slot_lines = False

    printer.show(
        stream, "Slot 01: Pulling a", ephemeral=True, slot=1, avoid_logging=True
    )
    printer.show(stream, "Staging a", ephemeral=True, slot=0, avoid_logging=True)
    printer.show(stream, ":: unmarked", ephemeral=False, avoid_logging=True)

    assert stream.getvalue() == "  Slot 01: Pulling a\nStaging a\n:: unmarked\n"


def test_embedded_slot_labels_are_stripped_when_tagging_disabled(
    monkeypatch, log_filepath
):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    terminal = _FakeTerminalStream()
    captured = _FakeTerminalStream(is_terminal=False)
    printer = Printer(log_filepath)
    printer.spinner.stop()
    printer.render_slot_block = True
    printer.tag_slot_lines = False

    printer.show(
        terminal, "<slot 1> boom", ephemeral=True, end_line=True, avoid_logging=True
    )
    printer.show(captured, "<slot 1> boom", ephemeral=True, avoid_logging=True)

    assert "boom" in terminal.getvalue()
    assert "<slot 1>" not in terminal.getvalue()
    assert captured.getvalue() == "boom\n"


def test_slot_progress_verbose_terminal_is_permanent_and_tagged(
    monkeypatch, log_filepath
):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    printer.render_slot_block = False
    printer.tag_slot_lines = True

    printer.show(
        stream, "Slot 01: Pulling a", ephemeral=False, slot=1, avoid_logging=True
    )

    assert "<slot 1> Slot 01: Pulling a" in stream.getvalue()
    # no slot block is rendered outside brief mode
    assert printer._slot_lines == {}
    assert printer._block_stream is None


def test_slot_progress_verbose_captured_is_tagged(log_filepath):
    stream = _FakeTerminalStream(is_terminal=False)
    printer = Printer(log_filepath)
    printer.render_slot_block = False
    printer.tag_slot_lines = True

    printer.show(
        stream, "Slot 01: Pulling a", ephemeral=False, slot=1, avoid_logging=True
    )

    assert stream.getvalue() == "<slot 1> Slot 01: Pulling a\n"


def test_slot_messages_skip_the_terminal_prefix(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    printer.set_terminal_prefix("Global")
    printer.render_slot_block = False
    printer.tag_slot_lines = True

    printer.show(
        stream, "Slot 01: Pulling a", ephemeral=False, slot=1, avoid_logging=True
    )

    value = stream.getvalue()
    assert "<slot 1> Slot 01: Pulling a" in value
    assert "Global" not in value


def test_labeled_lines_skip_the_terminal_prefix(monkeypatch, log_filepath):
    monkeypatch.setattr(printermod, "_supports_ansi_escape_sequences", lambda: True)
    monkeypatch.setattr(printermod, "_get_terminal_width", lambda: 40)
    stream = _FakeTerminalStream()
    printer = Printer(log_filepath)
    printer.spinner.stop()
    printer.set_terminal_prefix("Global")

    printer.show(stream, "<slot 2> :: out", ephemeral=False, avoid_logging=True)

    value = stream.getvalue()
    assert "<slot 2> :: out" in value
    assert "Global" not in value
