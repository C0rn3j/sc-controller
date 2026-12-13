"""Gyro modifiers set behind a Gyro Enable/Disable Button survive the action editor.

With an enable button, the editor stores the "More..." modifiers (sensitivity,
deadzone, feedback) inside the ModeModifier. They have to be recognised, loaded
back into the editor and kept when the action is generated again, both from the
gyro pages and from the Custom Action page.
"""

import re

import pytest

from scc.actions import Action
from scc.gui.action_editor import ActionEditor
from scc.gui.ae import gyro_action
from scc.gui.ae.gyro import GyroComponent
from scc.parser import ActionParser

parser = ActionParser()

GYROABS = "gyroabs(Axes.ABS_Y, Axes.ABS_RX, Axes.ABS_X)"
ENABLE_PLAIN = f"mode(LGRIP, {GYROABS}, None)"
ENABLE_WITH_MODIFIERS = (
	f"mode(LGRIP, deadzone(1500, feedback(BOTH, 1454.0, sens(1.4142, 1.4142, 1.4142, {GYROABS}))), None)"
)
DISABLE_WITH_MODIFIERS = f"mode(LGRIP, None, sens(2.0, 2.0, 2.0, {GYROABS}))"


def parse(text: str) -> Action:
	return parser.restart(text).parse()


def normalized(text: str) -> str:
	"""Action string with whole floats written as integers (1454.0 -> 1454)."""
	return re.sub(r"\b(\d+)\.0\b", r"\1", text)


class FakeWidget:
	"""Stands in for the Gtk widgets the modifier code reads and writes."""

	def __init__(self, value: float = 0) -> None:
		self.active = False
		self.value = value
		self.sensitive = True

	def set_active(self, value: bool | int) -> None:
		self.active = value

	def get_active(self) -> bool | int:
		return self.active

	def set_value(self, value: float) -> None:
		self.value = value

	def get_value(self) -> float:
		return self.value

	def set_sensitive(self, value: bool) -> None:
		self.sensitive = value

	def get_sensitive(self) -> bool:
		return self.sensitive

	def __getattr__(self, name: str):  # noqa: ANN204 - any other widget method is a no-op
		return lambda *_args, **_kwargs: None


class FakeBuilder:
	def __init__(self) -> None:
		self.widgets = {}

	def get_object(self, name: str) -> FakeWidget:
		return self.widgets.setdefault(name, FakeWidget())


def make_editor(modifiers_enabled: bool = True) -> ActionEditor:
	"""ActionEditor with its modifier state set as setup_widgets() would, without Gtk."""
	editor = object.__new__(ActionEditor)
	editor.builder = FakeBuilder()
	editor._mode = Action.AC_GYRO
	editor._modifiers_enabled = modifiers_enabled
	editor._recursing = False
	editor.sens = [1.0, 1.0, 1.0]
	editor.feedback = [512.0, 4.0, 1024.0]
	editor.deadzone = [0, 32767]
	editor.deadzone_mode = None
	editor.feedback_position = None
	editor.smoothing = None
	editor.friction = -1
	editor.click = False
	editor.rotation_angle = 0
	editor.osd = False
	editor.sens_widgets = [tuple(FakeWidget(1.0) for _ in range(4)) for _ in range(3)]
	editor.feedback_widgets = [(FakeWidget(d), FakeWidget(), FakeWidget(), d) for d in editor.feedback]
	editor.smoothing_widgets = [(FakeWidget(), FakeWidget(), FakeWidget(), 0) for _ in range(3)]
	editor.deadzone_widgets = [(FakeWidget(), FakeWidget(d), FakeWidget(), d) for d in editor.deadzone]
	return editor


@pytest.mark.parametrize("text", [ENABLE_PLAIN, ENABLE_WITH_MODIFIERS, DISABLE_WITH_MODIFIERS])
def test_is_gyro_enable_looks_through_modifiers(text: str) -> None:
	assert gyro_action.is_gyro_enable(parse(text))


def test_strip_gyro_modifiers() -> None:
	action = parse(ENABLE_WITH_MODIFIERS)
	inner = next(iter(action.mods.values()))
	assert gyro_action.strip_gyro_modifiers(inner).to_string() == GYROABS


@pytest.mark.parametrize("text", [ENABLE_PLAIN, ENABLE_WITH_MODIFIERS, DISABLE_WITH_MODIFIERS])
def test_per_axis_page_handles_gyro_with_modifiers(text: str) -> None:
	component = object.__new__(GyroComponent)
	assert component.handles(Action.AC_GYRO, parse(text))


@pytest.mark.parametrize(
	("text", "stripped"),
	[
		(ENABLE_WITH_MODIFIERS, ENABLE_PLAIN),
		(DISABLE_WITH_MODIFIERS, f"mode(LGRIP, None, {GYROABS})"),
	],
)
def test_load_modifiers_reads_them_behind_enable_button(text: str, stripped: str) -> None:
	editor = make_editor()
	assert editor.load_modifiers(parse(text)).to_string() == stripped


@pytest.mark.parametrize("text", [ENABLE_PLAIN, ENABLE_WITH_MODIFIERS, DISABLE_WITH_MODIFIERS])
def test_modifiers_survive_gyro_page_round_trip(text: str) -> None:
	editor = make_editor(modifiers_enabled=True)
	loaded = editor.load_modifiers(parse(text))
	assert normalized(editor.generate_modifiers(loaded).to_string()) == normalized(parse(text).to_string())


@pytest.mark.parametrize("text", [ENABLE_PLAIN, ENABLE_WITH_MODIFIERS, DISABLE_WITH_MODIFIERS])
def test_modifiers_survive_custom_action_round_trip(text: str) -> None:
	# Custom Action page: "More..." is disabled, generation is asked from_custom
	editor = make_editor(modifiers_enabled=False)
	loaded = editor.load_modifiers(parse(text))
	generated = editor.generate_modifiers(loaded, from_custom=True)
	assert normalized(generated.to_string()) == normalized(parse(text).to_string())
