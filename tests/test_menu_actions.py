from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scc.constants import LSTICK, RSTICK, SCButtons, SCPads
from scc.special_actions import GridMenuAction, HorizontalMenuAction, MenuAction, RadialMenuAction


@pytest.mark.parametrize("action_type", [MenuAction, HorizontalMenuAction, GridMenuAction, RadialMenuAction])
@pytest.mark.parametrize(
	("pad", "confirm", "cancel"),
	[
		(SCPads.LPAD, SCButtons.LPAD, SCButtons.LPADTOUCH),
		(SCPads.RPAD, SCButtons.RPAD, SCButtons.RPADTOUCH),
		(SCPads.CPAD, SCButtons.CPADPRESS, SCButtons.CPADTOUCH),
	],
)
def test_touchpad_opens_menu(action_type, pad, confirm, cancel):
	action = action_type("test")
	action.execute = Mock()
	mapper = SimpleNamespace(was_pressed=Mock(return_value=False))

	action.whole(mapper, 12000, -8000, pad)

	args = action.execute.call_args.args
	assert args[0] is mapper
	assert args[args.index("--control-with") + 1] == pad
	assert args[args.index("--confirm-with") + 1] == confirm.name
	assert args[args.index("--cancel-with") + 1] == cancel.name
	assert "--use-cursor" in args
	mapper.was_pressed.assert_called_once_with(cancel)

	action.execute.reset_mock()
	action.whole(mapper, 0, 0, pad)
	action.execute.assert_not_called()

	mapper.was_pressed.return_value = True
	action.whole(mapper, 12000, -8000, pad)
	action.execute.assert_not_called()


@pytest.mark.parametrize("stick", [LSTICK, RSTICK])
def test_radial_menu_stick_threshold(stick):
	action = RadialMenuAction("test")
	action.execute = Mock()
	mapper = SimpleNamespace()

	action.whole(mapper, 1000, 0, stick)
	action.execute.assert_not_called()
	action.whole(mapper, 16000, 0, stick)
	args = action.execute.call_args.args
	assert args[args.index("--control-with") + 1] == stick
	assert args[args.index("--confirm-with") + 1] == stick + "PRESS"
	assert args[args.index("--cancel-with") + 1] == stick

	action.execute.reset_mock()
	action.whole(mapper, 18000, 0, stick)
	action.execute.assert_not_called()


@pytest.mark.parametrize("pad", [SCPads.LPAD, SCPads.RPAD, SCPads.CPAD])
def test_button_opened_touchpad_menu_uses_cursor(pad):
	action = RadialMenuAction("test", control_with=pad)
	action.execute = Mock()
	action.button_press(SimpleNamespace())
	assert "--use-cursor" in action.execute.call_args.args


def test_osd_accepts_center_touchpad():
	from argparse import ArgumentParser

	from scc.osd.menu import Menu

	menu = SimpleNamespace(argparser=ArgumentParser())
	Menu._add_arguments(menu)
	assert menu.argparser.parse_args(["--control-with", "CPAD"]).control_with == SCPads.CPAD


def test_osd_center_touchpad_same_confirmation():
	from scc.constants import SAME
	from scc.osd.menu import Menu

	controller = Mock()
	controller.get_flags.return_value = 0
	menu = SimpleNamespace(
		config=Mock(),
		args=SimpleNamespace(control_with=SCPads.CPAD, cancel_with="B", confirm_with=SAME),
	)
	Menu.use_controller(menu, controller)
	assert menu._confirm_with == SCButtons.CPADTOUCH.name
