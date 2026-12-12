from dataclasses import replace
from screenrec.qt.QtWidgets import (QDialog, QFormLayout, QComboBox, QDialogButtonBox,
                              QLabel, QPushButton, QCheckBox, QSpinBox, QHBoxLayout)
from screenrec.config.recording import FORMATS, QUALITIES, AUDIO_MODES
from screenrec.config.perf import MACHINE_MODES, detect
from screenrec.config.encoders import PREFS as ENCODER_PREFS
from screenrec.config import encoders
from screenrec.config.segments import MAX_MINUTES, MAX_SIZE, SIZE_UNITS
from screenrec.recorder.audio import devices
from screenrec.localization import Translator


class SettingsDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.translator = Translator(settings.language)
        self.setWindowTitle(self.t("settings.dialog.title"))
        self.setMinimumWidth(510)
        form = QFormLayout(self)
        self.file_format = self.combo(FORMATS, settings.file_format)
        self.quality = self.combo({key: self.t(f"settings.quality.{key}") for key in QUALITIES}, settings.quality)
        self.fps = self.combo({i: str(i) for i in (15, 24, 30, 60)}, settings.fps)
        self.audio_mode = self.combo({key: self.t(f"settings.audio_mode.{key}") for key in AUDIO_MODES}, settings.audio_mode)
        self.microphone = QComboBox()
        self.system_device = QComboBox()
        self.bitrate = self.combo({i: self.t("settings.bitrate").format(value=i) for i in (96, 128, 192, 256, 320)}, settings.audio_bitrate)
        self.chunk_minutes = QSpinBox()
        self.chunk_minutes.setRange(0, MAX_MINUTES)
        self.chunk_minutes.setValue(settings.segment_minutes)
        self.chunk_minutes.setSpecialValueText(self.t("settings.chunk.off"))
        self.chunk_size = QSpinBox()
        self.chunk_size.setRange(0, MAX_SIZE)
        self.chunk_size.setValue(settings.segment_size)
        self.chunk_size.setSpecialValueText(self.t("settings.chunk.off"))
        self.chunk_unit = self.combo({key: self.t(f"unit.{key}") for key in SIZE_UNITS}, settings.segment_unit)
        self.machine = self.combo({key: self.t(f"settings.machine.{key}") for key in MACHINE_MODES},
                                  settings.machine_profile)
        self.encoder = self.combo({key: self.t(f"settings.encoder.{key}") for key in ENCODER_PREFS},
                                  settings.video_encoder)
        chunk_size = QHBoxLayout()
        chunk_size.addWidget(self.chunk_size)
        chunk_size.addWidget(self.chunk_unit)
        self.allow_multiple_instances = QCheckBox(self.t("app.allow_multiple"))
        self.allow_multiple_instances.setChecked(settings.allow_multiple_instances)
        self.allow_multiple_instances.setToolTip(self.t("tip.allow_multiple"))
        form.addRow(self.t("settings.format"), self.file_format)
        form.addRow(self.t("settings.video_quality"), self.quality)
        form.addRow(self.t("settings.fps"), self.fps)
        form.addRow(self.t("settings.chunk_minutes"), self.chunk_minutes)
        form.addRow(self.t("settings.chunk_size"), chunk_size)
        form.addRow(self.t("settings.machine"), self.machine)
        self.machine_note = QLabel()
        self.machine_note.setWordWrap(True)
        form.addRow(self.machine_note)
        form.addRow(self.t("settings.encoder"), self.encoder)
        self.encoder_note = QLabel()
        self.encoder_note.setWordWrap(True)
        form.addRow(self.encoder_note)
        form.addRow(self.t("settings.audio"), self.audio_mode)
        form.addRow(self.t("settings.microphone"), self.microphone)
        form.addRow(self.t("settings.system_audio"), self.system_device)
        form.addRow(self.t("settings.audio_quality"), self.bitrate)
        form.addRow(self.t("settings.single_instance"), self.allow_multiple_instances)
        filename_button = QPushButton(self.t("settings.filename"))
        filename_button.clicked.connect(self.configure_filename)
        form.addRow(filename_button)
        self.refresh = QPushButton(self.t("settings.refresh_audio"))
        form.addRow(self.refresh)
        self.message = QLabel()
        self.message.setWordWrap(True)
        form.addRow(self.message)
        self.chunk_summary = QLabel()
        self.chunk_summary.setWordWrap(True)
        form.addRow(self.chunk_summary)
        note = QLabel(self.t("settings.note_quality") + "\n" + self.t("settings.note_audio") + "\n"
                      + self.t("settings.note_chunks"))
        note.setWordWrap(True)
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(self.t("common.save"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(self.t("common.cancel"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.refresh.clicked.connect(self.refresh_devices)
        self.audio_mode.currentIndexChanged.connect(self.update_audio)
        self.chunk_minutes.valueChanged.connect(self.update_chunks)
        self.chunk_size.valueChanged.connect(self.update_chunks)
        self.chunk_unit.currentIndexChanged.connect(self.update_chunks)
        self.machine.currentIndexChanged.connect(self.update_machine)
        self.encoder.currentIndexChanged.connect(self.update_encoder)
        self.file_format.currentIndexChanged.connect(self.update_encoder)
        self.fill_devices([], settings.microphone_id, settings.system_device_id)
        self.file_format.setToolTip(self.t("tip.format"))
        self.quality.setToolTip(self.t("tip.video_quality"))
        self.fps.setToolTip(self.t("tip.fps"))
        self.audio_mode.setToolTip(self.t("tip.audio_mode"))
        self.microphone.setToolTip(self.t("tip.microphone"))
        self.system_device.setToolTip(self.t("tip.system_audio"))
        self.bitrate.setToolTip(self.t("tip.audio_bitrate"))
        self.chunk_minutes.setToolTip(self.t("tip.chunk_minutes"))
        self.chunk_size.setToolTip(self.t("tip.chunk_size"))
        self.chunk_unit.setToolTip(self.t("tip.chunk_unit"))
        self.machine.setToolTip(self.t("tip.machine"))
        self.encoder.setToolTip(self.t("tip.encoder"))
        self.update_audio()
        self.update_chunks()
        self.update_machine()
        self.update_encoder()

    def update_encoder(self):
        """Name the encoder the next recording really gets, so "automatic" is not a mystery.

        The probe is the only honest answer here: an encoder that exists in this FFmpeg
        build still fails at start on an old driver, and WebM cannot hold H.264 at all.
        """
        mode, file_format = self.encoder.currentData(), self.file_format.currentData()
        if file_format == "webm" and mode != "cpu":
            self.encoder_note.setText(self.t("settings.encoder.webm"))
            return
        if mode != "cpu" and not encoders.ready():
            # Asking from this thread would freeze the dialog on a driver, so the
            # warm-up thread is left to answer and the label says so meanwhile.
            self.encoder_note.setText(self.t("settings.encoder.probing"))
            return
        backend = encoders.select(file_format, mode)
        self.encoder_note.setText(self.t("settings.encoder.used").format(name=encoders.describe(backend)))

    def update_machine(self):
        """Say what the probe found, so an automatic choice is not a mystery."""
        profile = detect(self.machine.currentData())
        specs = f"{profile['cores']}\u00d7{int(profile['memory_gb']) or '?'}GB"
        self.machine_note.setText(self.t("settings.machine.detected." + ("low" if profile["low"] else "full"))
                                 .format(specs=specs))

    def t(self,key):
        return self.translator.tr(key)

    def update_chunks(self):
        minutes, size = self.chunk_minutes.value(), self.chunk_size.value()
        if not minutes and not size:
            self.chunk_summary.setText(self.t("settings.chunk.none"))
            return
        parts = []
        if minutes:
            parts.append(self.t("settings.chunk.every_minutes").format(minutes=minutes))
        if size:
            parts.append(self.t("settings.chunk.every_size").format(value=size, unit=self.chunk_unit.currentText()))
        self.chunk_summary.setText(self.t("settings.chunk.first").format(limits=" / ".join(parts)))

    def configure_filename(self):
        from .filename_dialog import FilenameDialog
        dialog = FilenameDialog(replace(self.settings, file_format=self.file_format.currentData()), self)
        if dialog.exec():
            self.settings = dialog.result_settings()

    @staticmethod
    def combo(options, value):
        box = QComboBox()
        for key, label in options.items():
            box.addItem(label, key)
        box.setCurrentIndex(max(0, box.findData(value)))
        return box

    def fill_devices(self, items, mic_id, system_id):
        for box, selected, loopback in ((self.microphone, mic_id, False), (self.system_device, system_id, True)):
            box.clear()
            box.addItem(self.t("settings.default_device"), "")
            for device_id, name, is_loopback in items:
                if is_loopback == loopback:
                    box.addItem(name, device_id)
            if selected and box.findData(selected) < 0:
                box.addItem(self.t("settings.saved_device").format(id=selected), selected)
            box.setCurrentIndex(max(0, box.findData(selected)))

    def refresh_devices(self):
        try:
            items = devices()
            self.fill_devices(items, self.microphone.currentData(), self.system_device.currentData())
            self.message.setText(self.t("settings.devices_updated") if items else self.t("settings.devices_none"))
        except Exception as exc:
            self.message.setText(self.t("settings.devices_error").format(error=exc))

    def update_audio(self):
        mode = self.audio_mode.currentData()
        self.microphone.setEnabled(mode in ("microphone", "both"))
        self.system_device.setEnabled(mode in ("system", "both"))
        self.bitrate.setEnabled(mode != "none")
        self.refresh.setEnabled(mode != "none")

    def result_settings(self):
        return replace(self.settings, file_format=self.file_format.currentData(), quality=self.quality.currentData(),
                       fps=self.fps.currentData(), audio_mode=self.audio_mode.currentData(),
                       microphone_id=self.microphone.currentData(), system_device_id=self.system_device.currentData(),
                       audio_bitrate=self.bitrate.currentData(), allow_multiple_instances=self.allow_multiple_instances.isChecked(),
                       segment_minutes=self.chunk_minutes.value(), segment_size=self.chunk_size.value(),
                       segment_unit=self.chunk_unit.currentData(), machine_profile=self.machine.currentData(),
                       video_encoder=self.encoder.currentData())

