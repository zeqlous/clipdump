"""The confirmation dialog for replacing originals and purging the quarantine (invariant 7).

Shown on every run, with the file count, total size and space freed. The confirm button
stays disabled until the user types the exact word (`replace` or `purge`). There is no
"don't ask again" and no setting that skips it. What the user typed is handed back to the
core, which checks the word again itself (`quarantine.confirm_and_replace`).
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from clipdump.core.quarantine import ConfirmRequest
from clipdump.core.units import format_size


def explain(request: ConfirmRequest, where: str = "") -> str:
    files = f"{request.files} file(s)"
    if request.action == "purge":
        return (
            f"{files} in the quarantine, {format_size(request.total_bytes)} in total, will be "
            f"permanently deleted.\n\nSpace freed: {format_size(request.freed_bytes)}.\n\n"
            "This cannot be undone: these originals cannot be restored afterwards."
        )
    folder = f" ({where})" if where else ""
    return (
        f"{files}, {format_size(request.total_bytes)} of originals, will be moved into the "
        f"quarantine folder{folder}, and their verified compressed versions will take their "
        f"place.\n\nSpace freed once the quarantined originals are purged: "
        f"{format_size(request.freed_bytes)}. Until then they still use their space, and "
        "Restore puts them back."
    )


class TypedConfirmDialog(QDialog):
    def __init__(
        self, request: ConfirmRequest, where: str = "", parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.request = request
        purge = request.action == "purge"
        self.setWindowTitle("Delete quarantined originals" if purge else "Replace originals")
        self.setModal(True)
        self.setMinimumWidth(460)

        message = QLabel(explain(request, where))
        message.setWordWrap(True)
        prompt = QLabel(f"Type <b>{request.word}</b> to confirm:")
        self.answer = QLineEdit()
        self.answer.setPlaceholderText(request.word)
        self.answer.textChanged.connect(self._typed)

        buttons = QDialogButtonBox()
        self.confirm_button = QPushButton("Delete" if purge else "Replace")
        self.confirm_button.setEnabled(False)
        self.confirm_button.setAutoDefault(False)
        self.cancel_button = buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        assert self.cancel_button is not None
        self.cancel_button.setDefault(True)  # Enter cancels unless the word was typed
        buttons.addButton(self.confirm_button, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(message)
        layout.addWidget(prompt)
        layout.addWidget(self.answer)
        layout.addWidget(buttons)
        self.answer.setFocus()

    def _matches(self) -> bool:
        return self.answer.text().strip() == self.request.word

    def _typed(self, _text: str) -> None:
        ok = self._matches()
        self.confirm_button.setEnabled(ok)
        # Enter confirms only once the word is typed; until then it cancels.
        self.confirm_button.setDefault(ok)
        assert self.cancel_button is not None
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
    parent: QWidget | None, request: ConfirmRequest, where: str = ""
) -> str | None:
    """Show the dialog modally; the typed word, or None if cancelled."""
    dialog = TypedConfirmDialog(request, where, parent)
    dialog.exec()
    return dialog.typed()
