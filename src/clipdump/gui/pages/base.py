"""What every page has in common: the same frame (title, one-line purpose, content that scrolls
as a whole, and a bar with the page's one main action at the bottom), the shared session, and
running one background task at a time with errors shown as dialogs."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QFrame, QScrollArea, QVBoxLayout, QWidget

from clipdump.gui import dialogs
from clipdump.gui.controls import Badge, Item, box, column, row, set_text, text
from clipdump.gui.session import Session
from clipdump.gui.steps import Card, Step
from clipdump.gui.tasks import Task, Work
from clipdump.gui.theme import XL, XS, XXL, L, M, S


class ActionBar(QFrame):
    """The bar at the bottom of a page: what is selected on the left, the action on the right."""

    def __init__(self, *actions: Item) -> None:
        super().__init__()
        self.setProperty("look", "bar")
        self.summary = text("", "strong")
        self.note = text("", "small")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(XXL, M, XXL, M)
        content = row(column(self.summary, self.note, gap=0), None, *actions, gap=L)
        layout.addLayout(content)
        self.setFixedHeight(60)

    def say(self, summary: str, note: str = "", *, tone: str = "text") -> None:
        """`summary` in bold, with `note` below it. Either may be empty."""
        set_text(self.summary, summary, tone)
        self.summary.setVisible(bool(summary))
        self.note.setText(note)
        self.note.setVisible(bool(note))


class NextCard(QFrame):
    """What comes after a finished step. Its button is the page's main button, in the bar."""

    def __init__(self) -> None:
        super().__init__()
        self.badge = Badge(1)
        self.heading = text("", "strong")
        self.detail = text("", "small", wrap=True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        words = column(self.heading, self.detail, gap=XS)
        layout.addWidget(box("card", self.badge, (words, 1), gap=M, margin=(L, M, L, M),
                             horizontal=True))  # fmt: skip
        self.hide()

    def show_card(self, card: Card | None) -> None:
        self.setVisible(card is not None)
        if card is None:
            return
        self.badge.number = int(card.step)
        self.badge.show_look("idle")
        self.heading.setText(card.title)
        self.detail.setText(card.detail)


class PageScroll(QScrollArea):
    """Scrolls a page only if its content does not fit even at its smallest. Qt's own resizing
    gives the content its preferred height, so a page with a long table would always scroll
    as a whole instead of inside the table."""

    def __init__(self, body: QWidget, layout: QVBoxLayout) -> None:
        super().__init__()
        self._body, self._layout = body, layout
        layout.addStretch(0)  # takes what is left when nothing else wants it
        self.setWidget(body)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body.installEventFilter(self)

    def _fit(self) -> None:
        view, bar = self.maximumViewportSize(), self.verticalScrollBar().sizeHint().width()
        width = view.width()
        if self._needed(width) > view.height():
            width -= bar
        self._body.resize(width, max(self._needed(width), view.height()))

    def _needed(self, width: int) -> int:
        layout = self._layout
        if layout.hasHeightForWidth():
            return layout.minimumHeightForWidth(width)
        return layout.minimumSize().height()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._body and event.type() == QEvent.Type.LayoutRequest:
            self._fit()
        return super().eventFilter(watched, event)


class Page(QWidget):
    busy_changed = Signal(bool)
    step_wanted = Signal(object)  # a Step (gui/steps.py) to go to

    title = ""
    step = 0  # 1 to 4 for the pages that are one of the four steps

    def __init__(self, session: Session) -> None:
        super().__init__()
        self.session = session
        self.task: Task | None = None
        # The last finished task, kept until the next one starts. Tasks have no Qt parent:
        # Python owns them, so the page never deletes a thread object that Python still
        # references (that crashed on teardown), and a task is never freed inside the slot
        # its own `ended` signal is running.
        self._last_task: Task | None = None
        self._lookups: list[Task] = []
        self._next: Callable[[], object] | None = None

    def compose(
        self,
        title: str,
        purpose: str,
        *content: Item,
        right: tuple[Item, ...] = (),
        crumb: QWidget | None = None,
        bar: ActionBar | None = None,
        gap: int = XL,
    ) -> None:
        """Lay the page out in the one frame all pages share."""
        self.title_label = text(title, "title")
        self.purpose_label = text(purpose, tone="text2", wrap=True)
        head: list[Item] = [crumb] if crumb is not None else []
        if self.step:
            head.append(text(f"Step {self.step} of {len(Step)}", "small", "accent"))
        head += [row(self.title_label, None, *right, gap=S), self.purpose_label]
        body = QWidget()
        body_layout = column(column(*head, gap=XS), *content, gap=gap, margin=(XXL, XL, XXL, XL))
        body.setLayout(body_layout)
        self.scroller = PageScroll(body, body_layout)
        frame = QVBoxLayout(self)
        frame.setContentsMargins(0, 0, 0, 0)
        frame.setSpacing(0)
        frame.addWidget(self.scroller, 1)
        if bar is not None:
            frame.addWidget(bar)

    @property
    def busy(self) -> bool:
        return self.task is not None

    def start(
        self,
        work: Work,
        on_success: Callable[[object], None],
        *,
        on_progress: Callable[[object], None] | None = None,
        on_cancelled: Callable[[], None] | None = None,
        on_failed: Callable[[BaseException], None] | None = None,
    ) -> Task | None:
        """Run `work` in the background. Returns None (and does nothing) if a task is
        already running on this page."""
        if self.task is not None:
            return None
        task = Task(work)  # no Qt parent on purpose (see __init__)
        if on_progress is not None:
            task.progress.connect(on_progress)
        task.succeeded.connect(on_success)
        task.failed.connect(on_failed or self.show_error)
        if on_cancelled is not None:
            task.cancelled.connect(on_cancelled)
        task.ended.connect(self._task_ended)
        self.task = task
        self.busy_changed.emit(True)
        task.start()
        return task

    def cancel_task(self) -> None:
        if self.task is not None:
            self.task.cancel()

    def _task_ended(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.wait()  # `ended` is the last thing run() does; this returns at once
        self._last_task = task
        self.busy_changed.emit(False)
        following, self._next = self._next, None
        if following is not None:
            following()

    def when_idle(self, following: Callable[[], object]) -> None:
        """Call `following` once no task runs: now, or when the running one has ended. A task's
        result slot runs while the page is still busy, so this is how it starts the next one."""
        if self.task is None:
            following()
        else:
            self._next = following

    def lookup(
        self,
        work: Work,
        on_success: Callable[[object], None],
        *,
        on_failed: Callable[[BaseException], None] | None = None,
    ) -> Task:
        """Run a short, read-only lookup (probe a clip, find a keyframe, test encoders) in the
        background. Unlike `start`, several may run at once and alongside the main task; the
        page keeps them until they end, and `shutdown` waits for them."""
        task = Task(work)
        task.succeeded.connect(on_success)
        task.failed.connect(on_failed or self.show_error)
        task.ended.connect(lambda: self._lookup_ended(task))
        self._lookups.append(task)
        task.start()
        return task

    def _lookup_ended(self, task: Task) -> None:
        task.wait()
        # Dropped on the next lookup's end, never inside the slot of its own signal.
        self._lookups = [t for t in self._lookups if t is task or t.isRunning()]

    def shutdown(self) -> None:
        """Cancel and wait for the running tasks (the app is closing)."""
        for task in [self.task, *self._lookups]:
            if task is not None:
                task.cancel()
                task.wait()

    def show_error(self, exc: object) -> None:
        if isinstance(exc, BaseException):
            dialogs.show_error(self, exc)

    def refresh(self) -> None:
        """Called when the page is shown. Default: nothing."""

    def take_focus(self) -> bool:
        """Put the keyboard where the page needs it when it is opened. Default: nowhere (False),
        and it stays in the sidebar."""
        return False

    def focus_search(self) -> None:
        """Ctrl+F. Default: the page has no search field."""

    def go_back(self) -> None:
        """Esc. Default: there is nothing to go back from."""
