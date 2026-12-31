# Based on https://github.com/ldebruijn/elro-connects-k2-protocol (Apache-2.0),
# modified for lib-elro-connects. See elro/k2/NOTICE.
"""ELRO Connects K2 local protocol library."""

from elro.k2.device_profiles import (
    DEVICE_PROFILES,
    UNIVERSAL_CAPABILITIES,
    UNKNOWN_PROFILE,
    get_profile,
)
from elro.k2.gateway import (
    PAIRING_TIMEOUT_SECONDS,
    K2Gateway,
    discover_gateway,
    discover_gateways,
)
from elro.k2.models import (
    AlarmState,
    DeviceCapability,
    DeviceProfile,
    GatewayInfo,
    PairingResult,
    SubDevice,
    ThermostatMode,
    UpdateSource,
)
from elro.k2.parser import (
    decode_co2_th_measurement,
    decode_device_status,
    decode_thermostat_status,
    normalize_type,
    parse_add_sub_device,
    parse_alarm_message,
    parse_push_update,
    parse_sub_device_info_response,
    parse_sync_response,
)

__all__ = [
    "DEVICE_PROFILES",
    "PAIRING_TIMEOUT_SECONDS",
    "UNIVERSAL_CAPABILITIES",
    "UNKNOWN_PROFILE",
    "AlarmState",
    "DeviceCapability",
    "DeviceProfile",
    "GatewayInfo",
    "K2Gateway",
    "PairingResult",
    "SubDevice",
    "ThermostatMode",
    "UpdateSource",
    "decode_co2_th_measurement",
    "decode_device_status",
    "decode_thermostat_status",
    "discover_gateway",
    "discover_gateways",
    "get_profile",
    "normalize_type",
    "parse_add_sub_device",
    "parse_alarm_message",
    "parse_push_update",
    "parse_sub_device_info_response",
    "parse_sync_response",
]
