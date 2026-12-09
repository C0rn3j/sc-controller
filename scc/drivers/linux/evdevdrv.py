"""Universal driver for gamepads managed by evdev

Handles no devices by default. Instead of trying to guess which evdev device
is a gamepad and which user actually wants to be handled by SCC, list of enabled
devices is read from config file.
"""
from __future__ import annotations

import binascii
import errno
import logging
import os
import re
import sys
from typing import TYPE_CHECKING, NamedTuple

from scc.constants import STICK_PAD_MAX, STICK_PAD_MIN, TRIGGER_MAX, TRIGGER_MIN, ControllerFlags, SCButtons
from scc.controller import Controller
from scc.device_config import load_device_config
from scc.paths import get_config_path
from scc.tools import clamp

HAVE_EVDEV = False
try:
	# Driver disables itself if evdev is not available
	import evdev
	from evdev import ecodes

	HAVE_EVDEV = True
except ImportError:
	class FakeECodes:
		def __getattr__(self, key):
			return key

	ecodes = FakeECodes()

if TYPE_CHECKING:
	from evdev.device import InputDevice

	from scc.mapper import Mapper
	from scc.sccdaemon import SCCDaemon

log = logging.getLogger("evdev")

RE_EVENT_NODE = re.compile(r"event\d+")
SYS_CLASS_HIDRAW = "/sys/class/hidraw"
DEV_INPUT = "/dev/input"

TRIGGERS = "ltrig", "rtrig"
FIRST_BUTTON = 288

class EvdevControllerInput(NamedTuple):
	buttons: SCButtons = SCButtons(0)
	ltrig: int = 0
	rtrig: int = 0
	lstick_x: int = 0
	lstick_y: int = 0
	rstick_x: int = 0
	rstick_y: int = 0
	lpad_x: int = 0
	lpad_y: int = 0
	rpad_x: int = 0
	rpad_y: int = 0
	accel_x: int = 0
	accel_y: int = 0
	accel_z: int = 0
	gpitch: int = 0
	groll: int = 0
	gyaw: int = 0
	q1: int = 0
	q2: int = 0
	q3: int = 0
	q4: int = 0
	cpad_x: int = 0
	cpad_y: int = 0
	dpad_x: int = 0
	dpad_y: int = 0


class AxisCalibrationData(NamedTuple):
	scale: float
	offset: float
	center: int | str
	clamp_min: int
	clamp_max: int
	deadzone: float


class EvdevController(Controller):
	"""Wrapper around evdev device.

	To keep stuff simple, this class tries to provide and use same methods
	as SCController class does.
	"""

	PADPRESS_EMULATION_TIMEOUT = 0.2
	ECODES = ecodes
	flags = (
		ControllerFlags.HAS_RSTICK
		| ControllerFlags.SEPARATE_LSTICK
		| ControllerFlags.HAS_DPAD
		| ControllerFlags.NO_GRIPS
	)

	def __init__(self, daemon: SCCDaemon, device: evdev.InputDevice[str], config_file: str, config: dict):
		try:
			self._parse_config(config)
		except Exception:
			log.error("Failed to parse config for evdev controller")
			raise
		Controller.__init__(self)
		self.device: InputDevice[str] = device
		self.config_file: str = config_file
		self.config = config
		self.daemon: SCCDaemon = daemon
		self.poller = None
		if daemon:
			self.poller = daemon.get_poller()
			self.poller.register(self.device.fd, self.poller.POLLIN, self.input)
			self.device.grab()
			self._id = self._generate_id()
		self._state = EvdevControllerInput()
		self._padpressemu_task = None

	def _parse_config(self, config: dict):
		self._button_map = {}
		self._axis_map = {}
		self._dpad_map = {}
		self._calibrations = {}

		for x, value in config.get("buttons", {}).items():
			try:
				keycode = int(x)
				if value in TRIGGERS:
					self._axis_map[keycode] = value
				else:
					sc = getattr(SCButtons, value)
					self._button_map[keycode] = sc
			except Exception:
				log.exception("Unknown exception parsing buttons in config")
		for x, value in config.get("axes", {}).items():
			code, axis = int(x), value.get("axis")
			if axis in EvdevControllerInput._fields:
				self._calibrations[code] = parse_axis(value)
				self._axis_map[code] = axis
		for x, value in config.get("dpads", {}).items():
			code, axis = int(x), value.get("axis")
			if axis in EvdevControllerInput._fields:
				self._calibrations[code] = parse_axis(value)
				self._dpad_map[code] = value.get("positive", False)
				self._axis_map[code] = axis

	def close(self):
		self.poller.unregister(self.device.fd)
		try:
			self.device.ungrab()
		except Exception:
			log.exception("Unknown exception when closing evdev controller")
		self.device.close()

	def get_type(self) -> str:
		return "evdev"

	def get_id(self):
		return self._id

	def get_device_filename(self) -> str:
		return self.device.path

	def get_device_name(self) -> str:
		return self.device.name

	def is_bluetooth(self) -> bool:
		return self.device.info.bustype == ecodes.BUS_BLUETOOTH

	def _generate_id(self):
		"""ID is generated as 'ev' + upper_case(hex(crc32(device name + X)))
		where 'X' starts as 0 and increases as controllers with same name are
		connected.
		"""
		magic_number = 0
		id = None
		while id is None or id in self.daemon.get_active_ids():
			crc32 = binascii.crc32(b"%s%d" % (bytes(self.device.name, "utf-8"), magic_number))
			id = "ev%s" % (hex(crc32).upper().strip("-0X"),)
			magic_number += 1
		return id

	def get_gui_config_file(self):
		return self.config_file

	def __repr__(self):
		return f"<Evdev {self.device.name}>"

	def input(self, *a):
		new_state = self._state
		need_cancel_padpressemu = False
		try:
			for event in self.device.read():
				if event.type == ecodes.EV_KEY and event.code in self._dpad_map:
					cal = self._calibrations[event.code]
					if event.value:
						if self._dpad_map[event.code]:
							# Positive
							value = STICK_PAD_MAX
						else:
							value = STICK_PAD_MIN
						cal = self._calibrations[event.code]
						value = int(value * cal.scale * STICK_PAD_MAX)
					else:
						value = 0
					axis = self._axis_map[event.code]
					if not new_state.buttons & SCButtons.LPADTOUCH and axis in ("lpad_x", "lpad_y"):
						b = new_state.buttons | SCButtons.LPAD | SCButtons.LPADTOUCH
						need_cancel_padpressemu = True
						new_state = new_state._replace(buttons=b, **{axis: value})
					elif not new_state.buttons & SCButtons.RPADTOUCH and axis in ("rpad_x", "rpad_y"):
						b = new_state.buttons | SCButtons.RPADTOUCH
						need_cancel_padpressemu = True
						new_state = new_state._replace(buttons=b, **{axis: value})
					else:
						new_state = new_state._replace(**{axis: value})
				elif event.type == ecodes.EV_KEY and event.code in self._button_map:
					if event.value:
						b = new_state.buttons | self._button_map[event.code]
						new_state = new_state._replace(buttons=b)
					else:
						b = new_state.buttons & ~self._button_map[event.code]
						new_state = new_state._replace(buttons=b)
				elif event.type == ecodes.EV_KEY and event.code in self._axis_map:
					axis = self._axis_map[event.code]
					if event.value:
						new_state = new_state._replace(**{axis: TRIGGER_MAX})
					else:
						new_state = new_state._replace(**{axis: TRIGGER_MIN})
				elif event.type == ecodes.EV_ABS and event.code in self._axis_map:
					cal = self._calibrations[event.code]
					value = (float(event.value) * cal.scale) + cal.offset
					if value >= -cal.deadzone and value <= cal.deadzone:
						value = 0
					else:
						value = clamp(cal.clamp_min, int(value * cal.clamp_max), cal.clamp_max)
					axis = self._axis_map[event.code]
					if not new_state.buttons & SCButtons.LPADTOUCH and axis in ("lpad_x", "lpad_y"):
						b = new_state.buttons | SCButtons.LPAD | SCButtons.LPADTOUCH
						need_cancel_padpressemu = True
						new_state = new_state._replace(buttons=b, **{axis: value})
					elif not new_state.buttons & SCButtons.RPADTOUCH and axis in ("rpad_x", "rpad_y"):
						b = new_state.buttons | SCButtons.RPADTOUCH
						need_cancel_padpressemu = True
						new_state = new_state._replace(buttons=b, **{axis: value})
					else:
						new_state = new_state._replace(**{axis: value})
		except OSError as e:
			# TODO: Maybe check e.errno to determine exact error
			# all of them are fatal for now
			log.error(e)
			_evdevdrv.device_removed(self.device.path)

		if new_state is not self._state:
			# Something got changed
			old_state, self._state = self._state, new_state
			if self.mapper:
				if need_cancel_padpressemu:
					if self._padpressemu_task:
						self.mapper.cancel_task(self._padpressemu_task)
					self._padpressemu_task = self.mapper.schedule(
						self.PADPRESS_EMULATION_TIMEOUT, self.cancel_padpress_emulation,
					)
				self.mapper.input(self, old_state, new_state)

	def test_input(self, event) -> None:
		if event.type == ecodes.EV_KEY:
			if event.code >= FIRST_BUTTON:
				if event.value:
					print("ButtonPress", event.code)
				else:
					print("ButtonRelease", event.code)
				sys.stdout.flush()
		elif event.type == ecodes.EV_ABS:
			print("Axis", event.code, event.value)
			sys.stdout.flush()

	def cancel_padpress_emulation(self, mapper: Mapper) -> None:
		"""Since evdev gamepad typically can't generate LPADTOUCH nor RPADTOUCH
		buttons/events, pushing those buttons is emulated when apropriate stick
		is moved.

		Emulated *PADTOUCH button is held until stick is being moved and then
		for small time set by PADPRESS_EMULATION_TIMEOUT.
		Then, to release those purely virtual buttons, this method is called.
		"""
		need_reschedule = False
		new_state = self._state
		if new_state.buttons & SCButtons.LPADTOUCH:
			if self._state.lpad_x == 0 and self._state.lpad_y == 0:
				b = new_state.buttons & ~(SCButtons.LPAD | SCButtons.LPADTOUCH)
				new_state = new_state._replace(buttons=b)
			else:
				need_reschedule = True

		if new_state.buttons & SCButtons.RPADTOUCH:
			if self._state.rpad_x == 0 and self._state.rpad_y == 0:
				b = new_state.buttons & ~SCButtons.RPADTOUCH
				new_state = new_state._replace(buttons=b)
			else:
				need_reschedule = True

		if new_state is not self._state:
			# Something got changed
			old_state, self._state = self._state, new_state
			if self.mapper:
				self.mapper.input(self, old_state, new_state)

		if need_reschedule:
			self._padpressemu_task = mapper.schedule(self.PADPRESS_EMULATION_TIMEOUT, self.cancel_padpress_emulation)
		else:
			self._padpressemu_task = None

	def apply_config(self, config) -> None:
		# TODO: This?
		pass

	def disconnected(self) -> None:
		# TODO: This!
		pass

	# def configure(self, idle_timeout=None, enable_gyros=None, led_level=None):

	def set_led_level(self, level) -> None:
		# TODO: This?
		pass

	def set_gyro_enabled(self, enabled: bool) -> None:
		# TODO: This, maybe.
		pass

	def turnoff(self) -> None:
		"""Disconnect a Bluetooth controller through BlueZ."""
		if self.device.info.bustype != self.ECODES.BUS_BLUETOOTH:
			log.warning("Ignoring request to turn off wired evdev controller")
			return

		try:
			monitor = self.daemon.get_device_monitor()
			syspath = monitor.get_bluetooth_syspath(self.device.uniq)
			if syspath is None:
				raise OSError(f"Cannot determine Bluetooth connection for {self.device.uniq}")
			monitor.disconnect_bluetooth(syspath)
		except Exception as error:
			log.warning("Failed to turn off Bluetooth evdev controller: %s", error)

	def get_gyro_enabled(self) -> bool:
		"""Returns True if gyroscope input is currently enabled"""
		return False

	def feedback(self, data) -> None:
		"""TODO: It would be nice to have feedback..."""


def parse_axis(axis: dict[str, str | int]) -> AxisCalibrationData:
	min: int = axis.get("min", -127)
	max: int = axis.get("max", 128)
	is_trigger = axis.get("axis") in TRIGGERS
	center = axis.get("center", 0)
	clamp_min = STICK_PAD_MIN
	clamp_max = STICK_PAD_MAX
	deadzone = axis.get("deadzone", 0)
	# Map stick endpoints to -1..1
	scale = 2.0 / (max - min) if min != max else 1.0
	offset = -1.0 - float(min) * scale
	deadzone = abs(float(deadzone) * scale)
	if is_trigger:
		clamp_min = TRIGGER_MIN
		clamp_max = TRIGGER_MAX
		# Map the controller's trigger range to 0..255:
		scale = 1.0 / (max - min) if min != max else 1.0
		offset = -float(min) * scale

	return AxisCalibrationData(scale, offset, center, clamp_min, clamp_max, deadzone)


class EvdevDriver:
	SCAN_INTERVAL = 5

	def __init__(self) -> None:
		self.daemon: SCCDaemon | None = None
		self._devices = {}
		self._scan_thread = None
		self._next_scan = None

	def start(self) -> None:
		self.daemon.get_device_monitor().add_callback(
			"input", None, None, self.handle_new_device, self.handle_removed_device,
		)

	def set_daemon(self, daemon: SCCDaemon) -> None:
		self.daemon = daemon

	@staticmethod
	def get_event_node(syspath: str) -> str | None:
		filename = syspath.rsplit("/", maxsplit=1)[-1]
		# Digit check to prevent returning funny endpoints like /dev/input/event_count
		if not filename.startswith("event") or not filename[5:].isdigit():
			return None
		return f"/dev/input/{filename}"

	def handle_new_device(self, syspath: str, *bunchofnones) -> bool:
		# There is no way to get anything usefull from /sys/.../input node,
		# but I'm interested about event devices here anyway
		eventnode = EvdevDriver.get_event_node(syspath)
		if eventnode is None:
			return False  # Not evdev
		if eventnode in self._devices:
			return False  # Already handled

		try:
			dev = evdev.InputDevice(eventnode)
			assert dev.path == eventnode
			info = dev.info
			if (
				info.bustype == ecodes.BUS_BLUETOOTH
				and self.daemon is not None
				and self.daemon.get_device_monitor().is_bluetooth_reserved(info.vendor, info.product)
			):
				log.debug("Skipping evdev node %s handled by a dedicated Bluetooth driver", eventnode)
				dev.close()
				return False
			config_fn = "evdev-{}.json".format(dev.name.strip().replace("/", ""))
			config_file = os.path.join(get_config_path(), "devices", config_fn)
		except OSError as ose:
			if ose.errno == errno.EACCES:
				log.debug("Permission error, skipping evdev node %s: %s", eventnode, ose)
				return False
			if ose.errno == errno.ENOENT:
				log.warning("Device vanished while enumerating, skipping evdev node %s: %s", eventnode, ose)
				return False
			log.exception("Unhandled OSError, skipping evdev node %s", eventnode)
			return False
		except Exception:
			log.exception("Unknown exception, skipping evdev node %s", eventnode)
			return False

		if os.path.exists(config_file):
			config = None
			try:
				config = load_device_config(config_file)
			except Exception:
				log.exception("Unknown exception loading config, skipping evdev node %s", eventnode)
				return False
			try:
				controller = EvdevController(self.daemon, dev, config_file, config)
			except Exception:
				log.exception("Failed to add evdev device: %s")
				return False
			self._devices[eventnode] = controller
			self.daemon.add_controller(controller)
			log.debug("Evdev device added: %s", dev.name)
			return True
		return False

	def handle_removed_device(self, syspath, *bunchofnones) -> None:
		eventnode = EvdevDriver.get_event_node(syspath)
		self.device_removed(eventnode)

	def device_removed(self, eventnode) -> None:
		if eventnode in self._devices:
			controller = self._devices[eventnode]
			del self._devices[eventnode]
			self.daemon.remove_controller(controller)
			controller.close()

	def handle_callback(self, callback, devices) -> None:
		try:
			controller = callback(devices)
		except Exception as e:
			log.debug("Failed to add evdev device: %s", e)
			log.exception(e)
			return
		if controller is not None:
			self._devices[controller.get_device_filename()] = controller
			self.daemon.add_controller(controller)
			log.debug("Evdev device added: %s", controller.get_device_name())

	def make_new_device(self, factory, evdevdevice: evdev.InputDevice[str], *userdata):
		"""Similar to handle_new_device, but meant for use by other drivers.

		See global make_new_device method for more info
		"""
		try:
			controller = factory(self.daemon, evdevdevice, *userdata)
		except OSError as e:
			print("Failed to open device:", str(e), file=sys.stderr)
			return None
		if controller:
			self._devices[evdevdevice.path] = controller
			self.daemon.add_controller(controller)
			log.debug("Evdev device added: %s", controller.get_device_name())
		return controller


if HAVE_EVDEV:
	# Just like USB driver, EvdevDriver is process-wide singleton
	_evdevdrv = EvdevDriver()

	def start(daemon: SCCDaemon) -> None:
		_evdevdrv.start()


def init(daemon: SCCDaemon, config) -> bool:
	if not HAVE_EVDEV:
		log.warning("Failed to enable Evdev driver: 'python-evdev' package is missing.")
		return False

	_evdevdrv.set_daemon(daemon)
	return True


def make_new_device(factory, evdevdevice, *userdata):
	"""Create and register device using given evdev device and given factory method.

	Factory is called as factory(daemon, device, *userdata) and if it returns device,
	this device is added into watch list, so it can be closed automatically.

	Returns whatever Factory returned.
	"""
	assert HAVE_EVDEV, "evdev driver is not available"
	return _evdevdrv.make_new_device(factory, evdevdevice, *userdata)


def get_evdev_devices_from_syspath(syspath: str) -> list[evdev.InputDevice[str]]:
	"""For given syspath, returns all assotiated event devices."""
	# Broken because sometimes it uses UHID which the HCI string does not point to for some reason - https://github.com/C0rn3j/sc-controller/issues/21
	# /sys/devices/pci0000:00/0000:00:02.1/0000:03:00.0/0000:04:0c.0/0000:13:00.0/usb3/3-7/3-7:1.0/bluetooth/hci0/hci0:50
	# /sys/bus/hid/devices/0005:054C:05C4.0038
	assert HAVE_EVDEV, "evdev driver is not available"
	rv = []
	for name in os.listdir(syspath):
		path = os.path.join(syspath, name)
		if name.startswith("event"):
			eventnode = EvdevDriver.get_event_node(path)
			if eventnode is not None:
				try:
					dev = evdev.InputDevice(eventnode)
					assert dev.path == eventnode
					rv.append(dev)
				except PermissionError:
					# udev may create the node before applying its uaccess ACL.
					# Bluetooth discovery will retry once the node is accessible.
					log.debug("Evdev node is not accessible yet: %s", eventnode)
					continue
				except Exception as e:
					log.exception(e)
					continue
		elif os.path.isdir(path) and not os.path.islink(path):
			rv += get_evdev_devices_from_syspath(path)
	return rv


def evdev_nodes_from_hidraw(hidraw_path: str) -> list[str]:
	"""Return the evdev nodes belonging to a hidraw device."""
	name = os.path.basename(hidraw_path.rstrip("/"))
	device = os.path.realpath(os.path.join(SYS_CLASS_HIDRAW, name, "device"))
	inputs = os.path.join(device, "input")
	if not os.path.isdir(inputs):
		return []

	nodes = []
	for entry in sorted(os.listdir(inputs)):
		subdir = os.path.join(inputs, entry)
		if not os.path.isdir(subdir):
			continue
		for node in sorted(os.listdir(subdir)):
			if RE_EVENT_NODE.fullmatch(node):
				nodes.append(os.path.join(DEV_INPUT, node))
	return nodes


def grab_evdev_nodes(hidraw_path: str) -> list[evdev.InputDevice[str]]:
	"""Exclusively grab every evdev node belonging to a hidraw device."""
	if not HAVE_EVDEV:
		log.warning("evdev not available; kernel input nodes remain active for %s", hidraw_path)
		return []

	try:
		paths = evdev_nodes_from_hidraw(hidraw_path)
	except Exception as error:
		log.warning("Could not enumerate evdev nodes for %s: %s", hidraw_path, error)
		return []

	if not paths:
		log.warning("Found no kernel evdev nodes for %s; its physical input may remain active", hidraw_path)

	grabbed = []
	for path in paths:
		try:
			device = evdev.InputDevice(path)
		except Exception as error:
			log.warning("Could not open %s: %s", path, error)
			continue

		try:
			device.grab()
			grabbed.append(device)
			log.info("Grabbed kernel evdev node %s (%s)", device.path, device.name)
		except Exception as error:
			log.warning("Could not grab %s (%s): %s", device.path, device.name, error)
			try:
				device.close()
			except Exception as error2:
				log.debug("Failed to close device after a failed grab %s (%s): %s", device.path, device.name, error2)
	return grabbed


def ungrab_evdev_nodes(devices: list[evdev.InputDevice[str]] | None) -> None:
	"""Release and close nodes previously returned by grab_evdev_nodes()."""
	for device in devices or ():
		try:
			device.ungrab()
		except Exception as error:
			log.debug("Could not ungrab %s (%s): %s", device.path, device.name, error)
		try:
			device.close()
		except Exception as error:
			log.debug("Could not close %s (%s): %s", device.path, device.name, error)


def get_axes(dev):
	"""Get list of available axes."""
	assert HAVE_EVDEV, "evdev driver is not available"
	caps = dev.capabilities(verbose=False)
	return [axis for (axis, trash) in caps.get(ecodes.EV_ABS, [])]


def evdevdrv_test(args):
	"""Small input test used by GUI while setting up the device.

	Output and usage matches one from hiddrv.
	"""
	from scc.scripts import InvalidArguments

	try:
		path = args[0]
		dev = evdev.InputDevice(path)
	except IndexError:
		raise InvalidArguments()
	except Exception as e:
		print("Failed to open device:", str(e), file=sys.stderr)
		return 2

	c = EvdevController(None, dev, None, {})
	caps = dev.capabilities(verbose=False)
	print("Buttons:", " ".join([str(x) for x in caps.get(ecodes.EV_KEY, [])]))
	print("Axes:", " ".join([str(axis) for (axis, trash) in caps.get(ecodes.EV_ABS, [])]))
	print("Ready")
	sys.stdout.flush()
	for event in dev.read_loop():
		c.test_input(event)
	return 0


if __name__ == "__main__":
	""" Called when executed as script """
	from scc.tools import init_logging, set_logging_level

	init_logging()
	set_logging_level(True, True)
	sys.exit(evdevdrv_test(sys.argv[1:]))
