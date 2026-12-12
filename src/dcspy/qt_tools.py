from __future__ import annotations

import sys
import traceback
from collections.abc import Callable
from functools import partial
from logging import Handler, LogRecord, getLogger
from pathlib import Path
from time import sleep
from typing import Any, ClassVar

from PySide6.QtCore import QFile, QIODevice, QMetaObject, QObject, QRunnable, Signal, Slot
from PySide6.QtGui import QColor, QColorConstants, QTextCharFormat
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QTextEdit, QWidget

from dcspy.utils import CloneProgress, check_github_repo, run_command

LOG = getLogger(__name__)


class UiLoader(QUiLoader):
    """UI file loader that supports loading into an existing base instance."""

    def __init__(self) -> None:
        """UI file loader that supports loading into an existing base instance."""
        super().__init__()
        self._base_instance: QWidget | None = None

    def createWidget(self, className: str, parent: QWidget | None = None, name: str = '') -> QWidget:
        """
        Create a widget of the specified class.

        :param className: Name of the class to create
        :param parent: Parent widget for the created widget
        :param name: Name of the widget
        :return: The created widget
        """
        if parent is None and self._base_instance is not None:
            return self._base_instance
        widget = super().createWidget(className, parent, name)
        if self._base_instance is not None and name:
            setattr(self._base_instance, name, widget)
        return widget

    def load_ui(self, ui_path: str | bytes | Path, base_instance: QWidget | None = None) -> QWidget:
        """
        Load a UI file into the specified base instance.

        :param ui_path: Path to the UI file
        :param base_instance: Base instance to load the UI into
        :return: The loaded widget
        """
        self._base_instance = base_instance
        ui_file = QFile(ui_path)
        if not ui_file.open(QIODevice.OpenModeFlag.ReadOnly):
            raise RuntimeError(f'Cannot open UI file: {ui_path!r}')
        try:
            widget = self.load(ui_file)
            QMetaObject.connectSlotsByName(base_instance or widget)
            return widget
        finally:
            ui_file.close()
            self._base_instance = None


class WorkerSignals(QObject):
    """
    Defines the signals available from a running worker thread.

    Supported signals are:
    * finished - no data
    * error - tuple with exctype, value, traceback.format_exc()
    * result - object/any type - data returned from processing
    * progress - float between zero (0) and one (1) as an indication of progress
    * stage - string with current stage
    """

    finished = Signal()
    error = Signal(tuple)
    result = Signal(object)
    progress = Signal(int)
    stage = Signal(str)


class WorkerSignalsMixIn:
    """Worker signals Mixin."""

    def __init__(self) -> None:
        """Signal handler for WorkerSignals."""
        self.signals = WorkerSignals()

    def setup_signal_handlers(self, signal_handlers: dict[str, Callable[[Any], None]]) -> None:
        """
        Connect handlers to signals.

        :param signal_handlers: Dict with signals and handlers as value.
        """
        for signal, handler in signal_handlers.items():
            getattr(self.signals, signal).connect(handler)


class Worker(QRunnable, WorkerSignalsMixIn):
    """Runnable worker."""

    def __init__(self, func: partial, with_progress: bool) -> None:
        """
        Worker thread.

        Inherits from QRunnable to handler worker thread setup, signals and wrap-up.
        :param func: The function callback to run on a worker thread
        """
        super().__init__()
        self.func = func
        if with_progress:
            self.func.keywords['progress_callback'] = self.signals.progress

    @Slot()
    def run(self) -> None:
        """Run the worker function."""
        try:
            result = self.func()
        except Exception:
            exctype, value = sys.exc_info()[:2]
            self.signals.error.emit((exctype, value, traceback.format_exc()))
        else:
            self.signals.result.emit(result)
        finally:
            self.signals.finished.emit()


class GitCloneWorker(QRunnable, WorkerSignalsMixIn):
    """Worker for git clone with reporting progress."""

    def __init__(self, git_ref: str, bios_path: Path, to_path: Path, repo: str, silence: bool = False) -> None:
        """
        Inherits from QRunnable to handler worker thread setup, signals and wrap-up.

        :param git_ref: Git reference
        :param repo: Valid git repository address
        :param bios_path: Path to DCS-BIOS
        :param to_path: Path to which the repository should be cloned to
        :param silence: Perform action with silence
        """
        super().__init__()
        self.git_ref = git_ref
        self.repo = repo
        self.to_path = to_path
        self.bios_path = bios_path
        self.silence = silence

    @Slot()
    def run(self) -> None:
        """Clone the repository and report progress using a special object CloneProgress."""
        try:
            sha = check_github_repo(git_ref=self.git_ref, update=True, repo=self.repo, repo_dir=self.to_path,
                                    progress=CloneProgress(self.signals.progress, self.signals.stage))
            if not self.bios_path.is_symlink():
                target = self.to_path / 'Scripts' / 'DCS-BIOS'
                cmd_symlink = f'"New-Item -ItemType SymbolicLink -Path \\"{self.bios_path}\\" -Target \\"{target}\\"'
                ps_command = f"Start-Process powershell.exe -ArgumentList '-Command {cmd_symlink}' -Verb RunAs"
                LOG.debug(f'Make symbolic link: {ps_command}')
                run_command(cmd=['powershell.exe', '-Command', ps_command])
                sleep(0.8)
            LOG.debug(f'Directory: {self.bios_path} is symbolic link: {self.bios_path.is_symlink()}')
        except Exception:
            exctype, value = sys.exc_info()[:2]
            self.signals.error.emit((exctype, value, traceback.format_exc()))
        else:
            self.signals.result.emit((sha, self.silence))
        finally:
            self.signals.finished.emit()


class QTextEditLogHandler(Handler):
    """GUI log handler."""
    colors: ClassVar[dict[str, QColor]] = {
        'DEBUG': QColorConstants.Svg.grey,
        'INFO': QColorConstants.Svg.green,
        'WARNING': QColorConstants.Svg.darkorange,
        'ERROR': QColorConstants.Svg.red,
        'CRITICAL': QColorConstants.Svg.blue
    }

    def __init__(self, text_widget: QTextEdit) -> None:
        """
        Log handler for GUI application.

        :param text_widget: widget to emit logs to.
        """
        super().__init__()
        self.text_widget = text_widget
        self.paused = False

    def emit(self, record: LogRecord) -> None:
        """
        Emit a log record.

        :param record: LogRecord instance.
        """
        if self.paused:
            return
        cursor = self.text_widget.textCursor()
        text_format = QTextCharFormat()
        text_format.setForeground(self.colors.get(record.levelname, QColorConstants.Svg.black))
        cursor.movePosition(cursor.MoveOperation.End)
        cursor.insertText(f'{self.format(record)}\n', text_format)
        self.text_widget.setTextCursor(cursor)

    def toggle_logging(self, state: bool) -> None:
        """
        Toggle a logging state on and off.

        :param state: State of logging
        """
        self.paused = not state
