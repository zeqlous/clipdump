"""The confirmation dialog for replacing originals and purging the quarantine (invariant 7).

Shown on every run, with the file count, total size and space freed. The confirm button
stays disabled until the user types the exact word (`replace` or `purge`). There is no
"don't ask again" and no setting that skips it. What the user typed is handed back to the
core, which checks the word again itself (`quarantine.confirm_and_replace`).
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QWidget

from clipdump.core.quarantine import ConfirmRequest
from clipdump.core.units import format_size
from clipdump.gui.controls import button, card, column, field, row, text
from clipdump.gui.dialogs import Dialog
from clipdump.gui.theme import XS
from clipdump.gui.words import plural


def facts(request: ConfirmRequest, delete_after: str = "") -> list[tuple[str, str]]:
    """The numbers to agree to. `delete_after`: the user's delete setting, in words."""
    files, total = f"{request.files:,}", format_size(request.total_bytes)
    freed = format_size(request.freed_bytes)
    if request.action == "purge":
        return [
            ("Originals that are deleted now", files),
            ("Their total size", total),
            ("Space freed", freed),
        ]
    shown = [
        ("Originals that move to quarantine", files),
        ("Their total size", total),
        ("Space freed once they are deleted from quarantine", freed),
    ]
    if delete_after:
        shown.append(("Deleted from quarantine after (your setting)", delete_after))
    return shown


def explain(request: ConfirmRequest) -> str:
    if request.action == "purge":
        return (
            "These originals are permanently deleted from quarantine. This cannot be undone: they "
            "cannot be restored afterwards. Their compressed copies stay."
        )
    return (
        "The compressed copies take their place. Until the originals are deleted they still use "
        "their space, and you can restore them."
    )


class TypedConfirmDialog(Dialog):
    def __init__(
        self, request: ConfirmRequest, delete_after: str = "", parent: QWidget | None = None
    ) -> None:
        self.request = request
        purge = request.action == "purge"
        self.answer = field()
        self.confirm_button = button("Delete" if purge else "Replace", kind="primary")
        self.confirm_button.setEnabled(False)
        self.confirm_button.setAutoDefault(False)
        self.cancel_button = button("Cancel")
        self.cancel_button.setDefault(True)  # Enter cancels unless the word was typed
        prompt = text(f"Type <b>{request.word}</b> to confirm")
        prompt.setTextFormat(Qt.TextFormat.RichText)
        numbers = [
            row(text(label, tone="text2"), None, text(value, "strong"))
            for label, value in facts(request, delete_after)
        ]
        verb = "Delete" if purge else "Replace"
        super().__init__(
            f"{verb} {plural(request.files, 'original')}?",
            card(*numbers),
            text(explain(request), wrap=True),
            column(prompt, self.answer, gap=XS),
            buttons=(self.cancel_button, self.confirm_button),
            width=560,
            parent=parent,
        )
        self.answer.textChanged.connect(self._typed)
        self.confirm_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)
        self.answer.setFocus()

    def _matches(self) -> bool:
        return self.answer.text().strip() == self.request.word

    def _typed(self, _text: str) -> None:
        ok = self._matches()
        self.confirm_button.setEnabled(ok)
        # Enter confirms only once the word is typed; until then it cancels.
        self.confirm_button.setDefault(ok)
        self.cancel_button.setDefault(not ok)

    def accept(self) -> None:
        """Only possible with the word typed, whatever triggered it."""
        if self._matches():
            super().accept()

    def typed(self) -> str | None:
        """What was typed if the dialog was confirmed, else None."""
        if self.result() != QDialog.DialogCode.Accepted:
            return None
        return self.answer.text()


def ask_typed_confirmation(
    parent: QWidget | None, request: ConfirmRequest, delete_after: str = ""
) -> str | None:
    """Show the dialog modally; the typed word, or None if cancelled."""
    dialog = TypedConfirmDialog(request, delete_after, parent)
    dialog.exec()
    return dialog.typed()
