"""Constants for the EseeCloud integration."""
from __future__ import annotations

DOMAIN = "eseecloud"

# hass.data layout: hass.data[DOMAIN][entry_id] = {"coordinator": <coord>, ...}
DATA_COORDINATOR = "coordinator"
DATA_CLIENT = "client"
DATA_DEVICE = "device"
DATA_CAPABILITIES = "capabilities"

CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_ESEEID = "eseeid"
CONF_DEVICE_NAME = "device_name"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_HISTORY_DAYS = "history_days"

DEFAULT_SCAN_INTERVAL = 60       # seconds; getMessageList is cheap
DEFAULT_HISTORY_DAYS = 2         # first fetch window; subsequent calls use delta

# Event types from AlertMessageInfo (subset we care about for HA).
EVENT_TYPE_MOTION = "md"
EVENT_TYPE_HUMANOID = "hd"
EVENT_TYPE_INFRARED = "ir"
EVENT_TYPE_HUMAN_INFRARED = "bi"
EVENT_TYPE_FACE = "fd"
EVENT_TYPE_VIDEO_COVER = "vm"
EVENT_TYPE_AI_HUMAN = "human"
EVENT_TYPE_AI_PET = "pet"
EVENT_TYPE_AI_VEHICLE = "vehicle"
EVENT_TYPE_AI_PACKAGE = "package"
EVENT_TYPE_DOORBELL = "dk"

# All types that should trigger the "motion" binary sensor + motion event entity.
MOTION_EVENT_TYPES: tuple[str, ...] = (
    EVENT_TYPE_MOTION,
    EVENT_TYPE_HUMANOID,
    EVENT_TYPE_INFRARED,
    EVENT_TYPE_HUMAN_INFRARED,
    EVENT_TYPE_FACE,
    EVENT_TYPE_VIDEO_COVER,
    EVENT_TYPE_AI_HUMAN,
    EVENT_TYPE_AI_PET,
    EVENT_TYPE_AI_VEHICLE,
    EVENT_TYPE_AI_PACKAGE,
)

# Name on hass.bus for broadcast of raw alarms.  Automations can trigger on
# this event type and filter by `event_data`.
BUS_EVENT = f"{DOMAIN}_alarm"

# How long we keep the motion binary sensor "on" after an alarm (seconds).
MOTION_TTL_SECONDS = 60
