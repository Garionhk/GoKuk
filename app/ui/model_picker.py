"""The song model switch: YuE 2 or ACE Music V1 Flash.

Shown on the Create and Cover tabs. The choice is remembered in settings.json
("model" for Create, "cover_model" for Cover), and every song records the model
that made it, so loading a past song's settings switches back to that model. A model that is not installed is
listed but greyed out, with a hint to add it in Gokuk Setup.
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from app.i18n import t
from app.jobs import requests as rq
from app.ui import theme
from app.ui.widgets import heading


class ModelPicker(QWidget):
    changed = Signal(str)

    def __init__(self, cfg, installed: list[str], key: str = "model", parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.key = key
        self.installed = list(installed)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(2)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        outer.addLayout(row)
        row.addWidget(heading(t("Model")))
        self.combo = QComboBox()
        self.combo.setToolTip(t("Which AI model makes the song"))
        for model, label in rq.MODELS:
            self.combo.addItem(t(label), model)
            if model not in self.installed:
                index = self.combo.count() - 1
                item = self.combo.model().item(index)
                item.setEnabled(False)
                item.setToolTip(t("Not installed - add it with Settings → Repair / add components"))
                self.combo.setItemText(index, t(label) + "  ·  " + t("not installed"))
        row.addWidget(self.combo, 1)
        if "acemusic" in self.installed:
            # Required by the ACE Music v1 Flash Community License (section 3): the text
            # "ACE Music" linked to acemusic.ai, visible where music is made.
            credit = QLabel(t("Songs by ACE Music use {link}",
                              link=f'<a href="https://acemusic.ai" style="color:{theme.ACCENT}">ACE Music</a> (acemusic.ai)'))
            credit.setObjectName("Hint")
            credit.setOpenExternalLinks(True)
            outer.addWidget(credit)
        self.set_model(cfg.get(key))
        self.combo.currentIndexChanged.connect(self._changed)

    def model(self) -> str:
        return self.combo.currentData() or rq.pick_model(None, self.installed)

    def set_model(self, model: str | None) -> None:
        chosen = rq.pick_model(model, self.installed)
        self.combo.setCurrentIndex(max(0, self.combo.findData(chosen)))

    def _changed(self) -> None:
        self.cfg.set(self.key, self.model())
        self.changed.emit(self.model())
