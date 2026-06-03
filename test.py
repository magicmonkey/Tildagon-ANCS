"""
MicroPython ANCS Client (ESP32)

Receives iOS push notifications via the Apple Notification Center Service (ANCS)
using the built-in `bluetooth` low-level API on an ESP32 (NimBLE stack).

  1. Advertise (Heart Rate Service + ANCS service solicitation) so iOS lists us.
  2. iOS connects -> we initiate pairing/bonding (Just Works).
  3. Once the link is encrypted, iOS exposes ANCS. We act as GATT *client*:
     discover the ANCS service + its characteristics, subscribe to the
     Notification Source and Data Source, then request attributes for each
     new notification via the Control Point.
  4. Parsed notifications are printed to the serial console as one JSON object
     per line.

Bonds are persisted to flash (ancs_secrets.json) so the device auto-reconnects
without re-pairing after a reboot.

Requires a MicroPython build with bonding support (NimBLE on ESP32).
"""

import bluetooth
import json
import binascii
from micropython import const

# ============================================================================
# Configuration
# ============================================================================

_DEVICE_NAME = "ESP32 ANCS"
_SECRETS_FILE = "ancs_secrets.json"
_ADV_INTERVAL_US = const(100_000)

# Set False to pair WITHOUT bonding (still encrypts the link, but keys are not
# persisted and the secret-store callbacks are skipped). Useful for isolating
# bonding/secret-store issues during bring-up; ANCS works for a single session.
_ENABLE_BONDING = True

# Set False to use legacy Just Works pairing instead of LE Secure Connections.
# LE SC performs a P-256 ECDH key exchange at pairing time - a CPU + radio
# current spike that can brown out / crash an underpowered board. Legacy
# pairing avoids that heavy crypto. iOS accepts legacy Just Works for ANCS.
_USE_LE_SECURE = False

# ============================================================================
# bluetooth IRQ event constants
# ============================================================================

_IRQ_CENTRAL_CONNECT = const(1)
_IRQ_CENTRAL_DISCONNECT = const(2)
_IRQ_GATTC_SERVICE_RESULT = const(9)
_IRQ_GATTC_SERVICE_DONE = const(10)
_IRQ_GATTC_CHARACTERISTIC_RESULT = const(11)
_IRQ_GATTC_CHARACTERISTIC_DONE = const(12)
_IRQ_GATTC_DESCRIPTOR_RESULT = const(13)
_IRQ_GATTC_DESCRIPTOR_DONE = const(14)
_IRQ_GATTC_WRITE_DONE = const(17)
_IRQ_GATTC_NOTIFY = const(18)
_IRQ_ENCRYPTION_UPDATE = const(28)
_IRQ_GET_SECRET = const(29)
_IRQ_SET_SECRET = const(30)
_IRQ_PASSKEY_ACTION = const(31)

# I/O capability: no input, no output -> "Just Works" pairing
_IO_CAPABILITY_NO_INPUT_OUTPUT = const(3)

# Passkey actions
_PASSKEY_ACTION_NUMCMP = const(4)

# GATT write modes
_WRITE_WITH_RESPONSE = const(1)

# ============================================================================
# ANCS UUIDs
# ============================================================================

_ANCS_SERVICE_UUID = bluetooth.UUID("7905F431-B5CE-4E99-A40F-4B1E122D00D0")
_NOTIFICATION_SOURCE_UUID = bluetooth.UUID("9FBF120D-6301-42D9-8C58-25E699A21DBD")
_CONTROL_POINT_UUID = bluetooth.UUID("69D1D8F3-45E1-49A8-9821-9BBDFDAAD9D9")
_DATA_SOURCE_UUID = bluetooth.UUID("22EAC6E9-24D6-4BB5-BE44-B36ACE7C7BFB")

# Client Characteristic Configuration Descriptor (used to enable notifications).
_CCCD_UUID = bluetooth.UUID(0x2902)

# ============================================================================
# ANCS protocol constants
# ============================================================================

_ANCS_EVENT_ADDED = const(0)
_ANCS_EVENT_MODIFIED = const(1)
_ANCS_EVENT_REMOVED = const(2)

_CMD_GET_NOTIFICATION_ATTRIBUTES = const(0)

_ATTR_APP_ID = const(0)
_ATTR_TITLE = const(1)
_ATTR_SUBTITLE = const(2)
_ATTR_MESSAGE = const(3)
_ATTR_MESSAGE_SIZE = const(4)
_ATTR_DATE = const(5)

# Attributes we request (kept in request order so we know when a response is
# complete during reassembly).
_REQUESTED_ATTRS = (_ATTR_APP_ID, _ATTR_TITLE, _ATTR_MESSAGE, _ATTR_DATE)

_CATEGORY_NAMES = {
    0: "Other",
    1: "Incoming Call",
    2: "Missed Call",
    3: "Voicemail",
    4: "Social",
    5: "Schedule",
    6: "Email",
    7: "News",
    8: "Health/Fitness",
    9: "Business/Finance",
    10: "Location",
    11: "Entertainment",
}

_ATTR_KEYS = {
    _ATTR_APP_ID: "app",
    _ATTR_TITLE: "title",
    _ATTR_SUBTITLE: "subtitle",
    _ATTR_MESSAGE: "message",
    _ATTR_DATE: "date",
}

# ============================================================================
# Application states
# ============================================================================

_STATE_IDLE = const(0)
_STATE_ADVERTISING = const(1)
_STATE_CONNECTED = const(2)
_STATE_DISCOVERING_SERVICE = const(3)
_STATE_DISCOVERING_CHARS = const(4)
_STATE_DISCOVERING_DESCRIPTORS = const(8)
_STATE_SUBSCRIBING_DATA_SOURCE = const(5)
_STATE_SUBSCRIBING_NOTIFICATION_SOURCE = const(6)
_STATE_READY = const(7)


def _log(event_type, message):
    print(json.dumps({"type": event_type, "message": message}))


# ============================================================================
# Advertising payload helpers
# ============================================================================

# Raw advertising data, byte-for-byte identical to the C versions:
#   - Flags: LE General Discoverable, BR/EDR not supported
#   - Complete list of 16-bit Service UUIDs: Heart Rate (0x180D) so iOS lists us
#   - Service Solicitation: 128-bit ANCS UUID (type 0x15), little-endian
_ADV_DATA = bytes(
    (
        0x02, 0x01, 0x06,
        0x03, 0x03, 0x0D, 0x18,
        0x11, 0x15,
        0xD0, 0x00, 0x2D, 0x12, 0x1E, 0x4B, 0x0F, 0xA4,
        0x99, 0x4E, 0xCE, 0xB5, 0x31, 0xF4, 0x05, 0x79,
    )
)


def _build_scan_response(name):
    name_bytes = name.encode()
    payload = bytearray()
    # Complete Local Name (type 0x09)
    payload.append(len(name_bytes) + 1)
    payload.append(0x09)
    payload.extend(name_bytes)
    # Appearance: Heart Rate Sensor (0x0340), little-endian (type 0x19)
    payload.extend((0x03, 0x19, 0x40, 0x03))
    return bytes(payload)


# ============================================================================
# Bond / secret store persisted to flash
# ============================================================================


class SecretStore:
    """Implements the _IRQ_GET_SECRET / _IRQ_SET_SECRET bond store, backed by
    a JSON file on the device's flash filesystem so bonds survive reboots."""

    def __init__(self, path):
        self._path = path
        self._store = {}  # (sec_type, bytes(key)) -> bytes(value)
        self._load()

    def _load(self):
        try:
            with open(self._path) as f:
                entries = json.load(f)
            for sec_type, key_hex, val_hex in entries:
                key = binascii.unhexlify(key_hex)
                val = binascii.unhexlify(val_hex)
                self._store[(sec_type, key)] = val
            _log("status", "Loaded %d bond secret(s)" % len(self._store))
        except (OSError, ValueError):
            # Missing or corrupt file -> start with an empty store.
            pass

    def _save(self):
        entries = [
            [sec_type, binascii.hexlify(key).decode(), binascii.hexlify(val).decode()]
            for (sec_type, key), val in self._store.items()
        ]
        try:
            with open(self._path, "w") as f:
                json.dump(entries, f)
        except OSError:
            _log("error", "Failed to persist bond secrets")

    def get(self, sec_type, index, key):
        if key is None:
            i = 0
            for (st, _k), val in self._store.items():
                if st == sec_type:
                    if i == index:
                        return val
                    i += 1
            return None
        return self._store.get((sec_type, bytes(key)), None)

    def set(self, sec_type, key, value):
        item_key = (sec_type, bytes(key))
        if value is None:
            if item_key in self._store:
                del self._store[item_key]
                self._save()
        else:
            self._store[item_key] = bytes(value)
            self._save()
        return True


# ============================================================================
# ANCS client
# ============================================================================


class ANCSClient:
    def __init__(self):
        self._ble = bluetooth.BLE()
        self._secrets = SecretStore(_SECRETS_FILE)
        self._scan_response = _build_scan_response(_DEVICE_NAME)

        self._state = _STATE_IDLE
        self._conn_handle = None

        # Discovered GATT handles.
        self._ancs_start = 0
        self._ancs_end = 0
        self._notif_src_handle = 0
        self._ctrl_pt_handle = 0
        self._data_src_handle = 0
        self._notif_src_found = False
        self._ctrl_pt_found = False
        self._data_src_found = False

        # CCCD (notify-enable descriptor) handles, resolved by descriptor
        # discovery; default to value_handle + 1 as a fallback.
        self._notif_src_cccd = 0
        self._data_src_cccd = 0
        self._discovered_cccds = []

        # Data Source reassembly buffer.
        self._attr_buffer = bytearray()

        # Pending notification metadata (from the Notification Source).
        self._pending_event_id = 0
        self._pending_event_flags = 0
        self._pending_category_id = 0

    def start(self):
        self._ble.active(True)
        self._ble.config(gap_name=_DEVICE_NAME)
        # Just Works pairing (with bonding, unless disabled) + LE Secure
        # Connections.
        self._ble.config(
            io=_IO_CAPABILITY_NO_INPUT_OUTPUT,
            mitm=False,
            le_secure=_USE_LE_SECURE,
            bond=_ENABLE_BONDING,
        )
        # Larger MTU reduces Data Source fragmentation when iOS accepts it.
        try:
            self._ble.config(mtu=256)
        except (OSError, ValueError):
            pass
        self._ble.irq(self._irq)
        _log("status", "ANCS starting")
        self._reset_connection_state()
        self._advertise()

    # ------------------------------------------------------------------
    # Advertising
    # ------------------------------------------------------------------

    def _advertise(self):
        self._ble.gap_advertise(
            _ADV_INTERVAL_US,
            adv_data=_ADV_DATA,
            resp_data=self._scan_response,
            connectable=True,
        )
        self._state = _STATE_ADVERTISING
        _log("status", "Advertising")

    def _reset_connection_state(self):
        self._conn_handle = None
        self._ancs_start = 0
        self._ancs_end = 0
        self._notif_src_handle = 0
        self._ctrl_pt_handle = 0
        self._data_src_handle = 0
        self._notif_src_found = False
        self._ctrl_pt_found = False
        self._data_src_found = False
        self._notif_src_cccd = 0
        self._data_src_cccd = 0
        self._discovered_cccds = []
        self._attr_buffer = bytearray()
        self._state = _STATE_IDLE

    # ------------------------------------------------------------------
    # IRQ dispatch
    # ------------------------------------------------------------------

    def _irq(self, event, data):
        # Surface any Python error as a log line rather than letting it stall
        # the BLE event loop silently. (Does not catch firmware-level faults.)
        try:
            return self._irq_dispatch(event, data)
        except Exception as exc:  # noqa: BLE001 - diagnostics during bring-up
            import sys

            _log("error", "IRQ %d raised %s" % (event, repr(exc)))
            sys.print_exception(exc)
            return None

    def _irq_dispatch(self, event, data):
        if event == _IRQ_CENTRAL_CONNECT:
            conn_handle, _addr_type, _addr = data
            self._conn_handle = conn_handle
            self._state = _STATE_CONNECTED
            _log("status", "Connected")
            # ANCS requires an encrypted link -> initiate pairing/bonding.
            _log("status", "Requesting pairing")
            self._ble.gap_pair(conn_handle)

        elif event == _IRQ_CENTRAL_DISCONNECT:
            _log("status", "Disconnected")
            self._reset_connection_state()
            self._advertise()

        elif event == _IRQ_ENCRYPTION_UPDATE:
            conn_handle, encrypted, _authenticated, bonded, _key_size = data
            if encrypted:
                _log("status", "Pairing complete" if not bonded else "Encrypted (bonded)")
                # Avoid re-running discovery if encryption updates again.
                if self._state in (_STATE_CONNECTED, _STATE_DISCOVERING_SERVICE):
                    self._state = _STATE_DISCOVERING_SERVICE
                    _log("status", "Discovering services")
                    self._ble.gattc_discover_services(conn_handle, _ANCS_SERVICE_UUID)
            else:
                _log("error", "Encryption failed")

        elif event == _IRQ_GATTC_SERVICE_RESULT:
            conn_handle, start_handle, end_handle, uuid = data
            if uuid == _ANCS_SERVICE_UUID:
                _log("status", "Found ANCS service")
                self._ancs_start = start_handle
                self._ancs_end = end_handle

        elif event == _IRQ_GATTC_SERVICE_DONE:
            if self._ancs_start:
                _log("status", "Discovering characteristics")
                self._state = _STATE_DISCOVERING_CHARS
                self._ble.gattc_discover_characteristics(
                    self._conn_handle, self._ancs_start, self._ancs_end
                )
            else:
                _log("error", "ANCS service not found")

        elif event == _IRQ_GATTC_CHARACTERISTIC_RESULT:
            conn_handle, _end_handle, value_handle, _props, uuid = data
            if uuid == _NOTIFICATION_SOURCE_UUID:
                _log("status", "Found Notification Source")
                self._notif_src_handle = value_handle
                self._notif_src_found = True
            elif uuid == _CONTROL_POINT_UUID:
                _log("status", "Found Control Point")
                self._ctrl_pt_handle = value_handle
                self._ctrl_pt_found = True
            elif uuid == _DATA_SOURCE_UUID:
                _log("status", "Found Data Source")
                self._data_src_handle = value_handle
                self._data_src_found = True

        elif event == _IRQ_GATTC_CHARACTERISTIC_DONE:
            if self._notif_src_found and self._ctrl_pt_found and self._data_src_found:
                # Discover descriptors to locate each characteristic's CCCD
                # rather than assuming value_handle + 1.
                _log("status", "Discovering descriptors")
                self._state = _STATE_DISCOVERING_DESCRIPTORS
                self._discovered_cccds = []
                self._ble.gattc_discover_descriptors(
                    self._conn_handle, self._ancs_start, self._ancs_end
                )
            else:
                _log("error", "Not all ANCS characteristics found")

        elif event == _IRQ_GATTC_DESCRIPTOR_RESULT:
            conn_handle, dsc_handle, uuid = data
            if uuid == _CCCD_UUID:
                self._discovered_cccds.append(dsc_handle)

        elif event == _IRQ_GATTC_DESCRIPTOR_DONE:
            self._resolve_cccds()
            _log("status", "Subscribing to notifications")
            self._state = _STATE_SUBSCRIBING_DATA_SOURCE
            # Subscribe to Data Source first, then Notification Source.
            self._subscribe(self._data_src_cccd)

        elif event == _IRQ_GATTC_WRITE_DONE:
            conn_handle, value_handle, status = data
            self._on_write_done(value_handle, status)

        elif event == _IRQ_GATTC_NOTIFY:
            conn_handle, value_handle, notify_data = data
            # Copy out of the borrowed buffer immediately.
            payload = bytes(notify_data)
            if value_handle == self._notif_src_handle:
                self._handle_notification_source(payload)
            elif value_handle == self._data_src_handle:
                self._handle_data_source(payload)

        elif event == _IRQ_GET_SECRET:
            sec_type, index, key = data
            return self._secrets.get(sec_type, index, key)

        elif event == _IRQ_SET_SECRET:
            sec_type, key, value = data
            return self._secrets.set(sec_type, key, value)

        elif event == _IRQ_PASSKEY_ACTION:
            conn_handle, action, _passkey = data
            # With NO_INPUT_OUTPUT this should be Just Works, but accept a
            # numeric-comparison request if the peer asks for one.
            if action == _PASSKEY_ACTION_NUMCMP:
                self._ble.gap_passkey(conn_handle, action, 1)

    # ------------------------------------------------------------------
    # Subscription chaining
    # ------------------------------------------------------------------

    def _resolve_cccds(self):
        """Map discovered CCCD handles to their characteristics. A CCCD belongs
        to the characteristic whose value handle is the greatest value handle
        below it. Falls back to value_handle + 1 if discovery found nothing."""
        cccds = sorted(self._discovered_cccds)

        def pick(value_handle):
            candidates = [h for h in cccds if h > value_handle]
            return min(candidates) if candidates else value_handle + 1

        self._data_src_cccd = pick(self._data_src_handle)
        self._notif_src_cccd = pick(self._notif_src_handle)

    def _subscribe(self, cccd_handle):
        self._ble.gattc_write(
            self._conn_handle, cccd_handle, b"\x01\x00", _WRITE_WITH_RESPONSE
        )

    def _on_write_done(self, value_handle, status):
        if self._state == _STATE_SUBSCRIBING_DATA_SOURCE and value_handle == self._data_src_cccd:
            if status == 0:
                self._state = _STATE_SUBSCRIBING_NOTIFICATION_SOURCE
                self._subscribe(self._notif_src_cccd)
            else:
                _log("error", "Data source subscription failed")
        elif (
            self._state == _STATE_SUBSCRIBING_NOTIFICATION_SOURCE
            and value_handle == self._notif_src_cccd
        ):
            if status == 0:
                self._state = _STATE_READY
                _log("status", "Ready")
            else:
                _log("error", "Notification source subscription failed")

    # ------------------------------------------------------------------
    # ANCS protocol
    # ------------------------------------------------------------------

    def _request_notification_attributes(self, uid):
        if not self._ctrl_pt_found:
            _log("error", "Control point not ready")
            return
        cmd = bytearray()
        cmd.append(_CMD_GET_NOTIFICATION_ATTRIBUTES)
        # Notification UID (4 bytes, little-endian).
        cmd.append(uid & 0xFF)
        cmd.append((uid >> 8) & 0xFF)
        cmd.append((uid >> 16) & 0xFF)
        cmd.append((uid >> 24) & 0xFF)
        # App Identifier (no max length).
        cmd.append(_ATTR_APP_ID)
        # Title (max length 64).
        cmd.append(_ATTR_TITLE)
        cmd.append(64)
        cmd.append(0)
        # Message (max length 256).
        cmd.append(_ATTR_MESSAGE)
        cmd.append(0)
        cmd.append(1)
        # Date (no max length).
        cmd.append(_ATTR_DATE)
        self._attr_buffer = bytearray()
        self._ble.gattc_write(
            self._conn_handle, self._ctrl_pt_handle, cmd, _WRITE_WITH_RESPONSE
        )

    def _handle_notification_source(self, data):
        if len(data) < 8:
            return
        event_id = data[0]
        self._pending_event_id = event_id
        self._pending_event_flags = data[1]
        self._pending_category_id = data[2]
        uid = data[4] | (data[5] << 8) | (data[6] << 16) | (data[7] << 24)
        if event_id == _ANCS_EVENT_ADDED:
            self._request_notification_attributes(uid)

    def _handle_data_source(self, data):
        # Data Source responses can span multiple notifications; accumulate
        # until we have a complete attribute set, then emit.
        self._attr_buffer.extend(data)
        result = self._parse_notification_attributes(self._attr_buffer)
        if result is not None:
            self._emit(result)
            self._attr_buffer = bytearray()

    def _parse_notification_attributes(self, data):
        """Parse a (possibly partial) Get Notification Attributes response.

        Returns a dict once all requested attributes are present, otherwise
        None to signal that more data is still expected.
        """
        if len(data) < 5:
            return None
        if data[0] != _CMD_GET_NOTIFICATION_ATTRIBUTES:
            return None

        uid = data[1] | (data[2] << 8) | (data[3] << 16) | (data[4] << 24)
        attrs = {}
        pos = 5
        n = len(data)
        while pos + 3 <= n:
            attr_id = data[pos]
            attr_len = data[pos + 1] | (data[pos + 2] << 8)
            pos += 3
            if pos + attr_len > n:
                # Value not fully received yet; wait for more notifications.
                return None
            try:
                value = bytes(data[pos:pos + attr_len]).decode("utf-8")
            except UnicodeError:
                value = bytes(data[pos:pos + attr_len]).decode("ascii", "replace")
            attrs[attr_id] = value
            pos += attr_len

        # Complete only once every requested attribute has arrived.
        if not all(a in attrs for a in _REQUESTED_ATTRS):
            return None

        return (uid, attrs)

    def _emit(self, result):
        uid, attrs = result
        if self._pending_event_id == _ANCS_EVENT_ADDED:
            event = "added"
        elif self._pending_event_id == _ANCS_EVENT_MODIFIED:
            event = "modified"
        else:
            event = "removed"

        out = {
            "uid": uid,
            "event": event,
            "flags": self._pending_event_flags,
            "category": _CATEGORY_NAMES.get(self._pending_category_id, "Unknown"),
            "app": attrs.get(_ATTR_APP_ID, ""),
            "title": attrs.get(_ATTR_TITLE, ""),
        }
        subtitle = attrs.get(_ATTR_SUBTITLE, "")
        if subtitle:
            out["subtitle"] = subtitle
        out["message"] = attrs.get(_ATTR_MESSAGE, "")
        out["date"] = attrs.get(_ATTR_DATE, "")
        # json.dumps emits a single line and handles escaping.
        print(json.dumps(out))


def main():
    client = ANCSClient()
    client.start()
    # The bluetooth stack runs in the background via IRQs; keep the script
    # alive so the REPL/USB serial stays connected and prints keep flowing.
    import time

    while True:
        time.sleep(1)


if __name__ == "__main__":
    main()
