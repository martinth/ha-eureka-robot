"""Integration constants."""

from homeassistant.const import Platform

DOMAIN = "eureka_robot"
J12 = "J12 Ultra"
J15 = "J15 Pro Ultra"
PLATFORMS = [
    Platform.VACUUM,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.IMAGE,
]
VERSION = "0.9.2"
