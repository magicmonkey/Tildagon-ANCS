"""
ANCS BLE client for Tildagon badge.

Receives iOS push notifications via Apple Notification Center Service (ANCS).
with callback-based output.

Bonds are persisted to flash so the device auto-reconnects without re-pairing.
"""

import bluetooth
import json
import binascii
from micropython import const

_DEVICE_NAME = "Tildagon"
_ADV_INTERVAL_US = const(100_000)
_ENABLE_BONDING = True
_USE_LE_SECURE = False

_status_cb = None


def _log(event_type, message):
    if _status_cb:
        _status_cb(event_type, message)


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
_IRQ_MTU_EXCHANGED = const(21)
_IRQ_ENCRYPTION_UPDATE = const(28)
_IRQ_GET_SECRET = const(29)
_IRQ_SET_SECRET = const(30)
_IRQ_PASSKEY_ACTION = const(31)

_IO_CAPABILITY_NO_INPUT_OUTPUT = const(3)
_PASSKEY_ACTION_NUMCMP = const(4)
_WRITE_WITH_RESPONSE = const(1)

_ANCS_SERVICE_UUID = bluetooth.UUID("7905F431-B5CE-4E99-A40F-4B1E122D00D0")
_NOTIFICATION_SOURCE_UUID = bluetooth.UUID("9FBF120D-6301-42D9-8C58-25E699A21DBD")
_CONTROL_POINT_UUID = bluetooth.UUID("69D1D8F3-45E1-49A8-9821-9BBDFDAAD9D9")
_DATA_SOURCE_UUID = bluetooth.UUID("22EAC6E9-24D6-4BB5-BE44-B36ACE7C7BFB")
_CCCD_UUID = bluetooth.UUID(0x2902)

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
    payload.append(len(name_bytes) + 1)
    payload.append(0x09)
    payload.extend(name_bytes)
    payload.extend((0x03, 0x19, 0x40, 0x03))
    return bytes(payload)


class SecretStore:
    def __init__(self, path):
        self._path = path
        self._store = {}
        self._load()

    def _load(self):
        try:
            with open(self._path) as f:
                entries = json.load(f)
            for sec_type, key_hex, val_hex in entries:
                key = binascii.unhexlify(key_hex)
                val = binascii.unhexlify(val_hex)
                self._store[(sec_type, key)] = val
            _log("status", "Loaded %d bond(s)" % len(self._store))
        except (OSError, ValueError):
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
            _log("error", "Failed to save bonds")

    def get(self, sec_type, index, key):
        if key is None:
            i = 0
            for (st, _k), val in self._store.items():
                if st == sec_type:
                    if i == index:
                        return val
                    i += 1
            return None
        key_bytes = bytes(key)
        result = self._store.get((sec_type, key_bytes), None)
        if result is not None:
            return result
        # NimBLE stores bonds keyed by the peer's identity address but
        # looks them up by the random address on reconnection.  The two
        # differ because iOS uses a resolvable random address.  Fall back
        # to returning any stored bond of the matching sec_type.
        for (st, _k), val in self._store.items():
            if st == sec_type:
                return val
        return None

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

    def has_bonds(self):
        return len(self._store) > 0

    def clear(self):
        self._store = {}
        self._save()
        _log("status", "Bonds cleared")


class ANCSClient:
    def __init__(self, on_notification=None, on_status=None, secrets_path="ancs_secrets.json"):
        global _status_cb
        _status_cb = on_status
        self._on_notification = on_notification
        self._ble = bluetooth.BLE()
        self._secrets = SecretStore(secrets_path)
        self._scan_response = _build_scan_response(_DEVICE_NAME)

        self._state = 0  # IDLE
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

        self._pending_event_id = 0
        self._pending_event_flags = 0
        self._pending_category_id = 0

        self._connect_failures = 0

        # ANCS requires GetNotificationAttributes requests to be serialized -
        # only one may be outstanding at a time. The initial subscribe often
        # triggers a burst of "Added" events for the phone's entire existing
        # notification backlog, so incoming uids are queued here and sent one
        # at a time as each Data Source response completes.
        self._pending_uids = []
        self._request_in_flight = False

    def clear_bonds(self):
        self._secrets.clear()

    def poll(self):
        pass

    def start(self):
        self._ble.active(True)
        self._ble.config(gap_name=_DEVICE_NAME)
        self._ble.config(
            io=_IO_CAPABILITY_NO_INPUT_OUTPUT,
            mitm=False,
            le_secure=_USE_LE_SECURE,
            bond=_ENABLE_BONDING,
        )
        try:
            self._ble.config(mtu=256)
        except (OSError, ValueError):
            pass
        self._ble.irq(self._irq)
        _log("status", "Starting")
        self._reset_connection_state()
        self._advertise()

    def _advertise(self):
        try:
            self._ble.gap_advertise(
                _ADV_INTERVAL_US,
                adv_data=_ADV_DATA,
                resp_data=self._scan_response,
                connectable=True,
            )
        except OSError:
            _log("error", "Advertise failed")
            return
        self._state = 1  # ADVERTISING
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
        self._pending_uids = []
        self._request_in_flight = False
        self._state = 0  # IDLE

    def _irq(self, event, data):
        try:
            return self._irq_dispatch(event, data)
        except Exception as exc:
            import sys
            sys.print_exception(exc)
            return None

    def _irq_dispatch(self, event, data):
        import time

        if event == _IRQ_CENTRAL_CONNECT:
            conn_handle, _addr_type, _addr = data
            self._conn_handle = conn_handle
            # On bonded reconnection NimBLE may fire ENCRYPTION_UPDATE
            # before CONNECT.  Only advance to state 2 and pair if we
            # haven't already progressed past that.
            if self._state < 2:
                self._state = 2  # CONNECTED
                _log("status", "Pairing...")
                self._ble.gap_pair(conn_handle)

        elif event == _IRQ_CENTRAL_DISCONNECT:
            if self._state != 7:  # Didn't reach READY
                self._connect_failures += 1
                if self._connect_failures >= 3:
                    self._secrets.clear()
                    self._connect_failures = 0
            _log("status", "Disconnected")
            self._reset_connection_state()
            self._advertise()

        elif event == _IRQ_ENCRYPTION_UPDATE:
            conn_handle, encrypted, _authenticated, bonded, _key_size = data
            if encrypted:
                self._conn_handle = conn_handle
                self._connect_failures = 0
                _log("status", "Paired" if not bonded else "Encrypted (bonded)")
                # Accept state 1 (ADVERTISING) here because on bonded
                # reconnection NimBLE resolves encryption before delivering
                # the CONNECT event.
                if self._state in (1, 2):
                    self._state = 3  # DISCOVERING_SERVICE
                    _log("status", "Discovering ANCS...")
                    self._ble.gattc_discover_services(conn_handle, _ANCS_SERVICE_UUID)
            else:
                _log("error", "Encryption failed")
                try:
                    self._ble.gap_disconnect(conn_handle)
                except Exception:
                    pass

        elif event == _IRQ_MTU_EXCHANGED:
            pass

        elif event == _IRQ_PASSKEY_ACTION:
            conn_handle, action, _passkey = data
            if action == _PASSKEY_ACTION_NUMCMP:
                self._ble.gap_passkey(conn_handle, action, 1)

        elif event == _IRQ_GATTC_SERVICE_RESULT:
            conn_handle, start_handle, end_handle, uuid = data
            if uuid == _ANCS_SERVICE_UUID:
                _log("status", "Found ANCS")
                self._ancs_start = start_handle
                self._ancs_end = end_handle

        elif event == _IRQ_GATTC_SERVICE_DONE:
            if self._ancs_start:
                self._state = 4  # DISCOVERING_CHARS
                self._ble.gattc_discover_characteristics(
                    self._conn_handle, self._ancs_start, self._ancs_end
                )
            else:
                _log("error", "ANCS not found")

        elif event == _IRQ_GATTC_CHARACTERISTIC_RESULT:
            conn_handle, _end_handle, value_handle, _props, uuid = data
            if uuid == _NOTIFICATION_SOURCE_UUID:
                self._notif_src_handle = value_handle
                self._notif_src_found = True
            elif uuid == _CONTROL_POINT_UUID:
                self._ctrl_pt_handle = value_handle
                self._ctrl_pt_found = True
            elif uuid == _DATA_SOURCE_UUID:
                self._data_src_handle = value_handle
                self._data_src_found = True

        elif event == _IRQ_GATTC_CHARACTERISTIC_DONE:
            if self._notif_src_found and self._ctrl_pt_found and self._data_src_found:
                self._state = 8  # DISCOVERING_DESCRIPTORS
                self._discovered_cccds = []
                self._ble.gattc_discover_descriptors(
                    self._conn_handle, self._ancs_start, self._ancs_end
                )
            else:
                _log("error", "Missing ANCS characteristics")

        elif event == _IRQ_GATTC_DESCRIPTOR_RESULT:
            conn_handle, dsc_handle, uuid = data
            if uuid == _CCCD_UUID:
                self._discovered_cccds.append(dsc_handle)

        elif event == _IRQ_GATTC_DESCRIPTOR_DONE:
            self._resolve_cccds()
            _log("status", "Subscribing...")
            self._state = 5  # SUBSCRIBING_DATA_SOURCE
            self._subscribe(self._data_src_cccd)

        elif event == _IRQ_GATTC_WRITE_DONE:
            conn_handle, value_handle, status = data
            self._on_write_done(value_handle, status)

        elif event == _IRQ_GATTC_NOTIFY:
            conn_handle, value_handle, notify_data = data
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

    def _resolve_cccds(self):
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
        if self._state == 5 and value_handle == self._data_src_cccd:
            if status == 0:
                self._state = 6  # SUBSCRIBING_NOTIFICATION_SOURCE
                self._subscribe(self._notif_src_cccd)
            else:
                _log("error", "Data source subscribe failed")
        elif self._state == 6 and value_handle == self._notif_src_cccd:
            if status == 0:
                self._state = 7  # READY
                _log("status", "Ready")
            else:
                _log("error", "Notification subscribe failed")

    def _request_notification_attributes(self, uid):
        import time

        if not self._ctrl_pt_found:
            return
        cmd = bytearray()
        cmd.append(_CMD_GET_NOTIFICATION_ATTRIBUTES)
        cmd.append(uid & 0xFF)
        cmd.append((uid >> 8) & 0xFF)
        cmd.append((uid >> 16) & 0xFF)
        cmd.append((uid >> 24) & 0xFF)
        cmd.append(_ATTR_APP_ID)
        cmd.append(_ATTR_TITLE)
        cmd.append(64)
        cmd.append(0)
        cmd.append(_ATTR_MESSAGE)
        cmd.append(0)
        cmd.append(1)
        cmd.append(_ATTR_DATE)
        self._attr_buffer = bytearray()
        try:
            self._ble.gattc_write(
                self._conn_handle, self._ctrl_pt_handle, cmd, _WRITE_WITH_RESPONSE
            )
        except OSError:
            pass

    def _handle_notification_source(self, data):
        if len(data) < 8:
            return
        event_id = data[0]
        event_flags = data[1]
        category_id = data[2]
        uid = data[4] | (data[5] << 8) | (data[6] << 16) | (data[7] << 24)
        if event_id == _ANCS_EVENT_ADDED:
            self._pending_uids.append((uid, event_id, event_flags, category_id))
            self._send_next_request()

    def _send_next_request(self):
        if self._request_in_flight or not self._pending_uids or not self._ctrl_pt_found:
            return
        uid, event_id, event_flags, category_id = self._pending_uids.pop(0)
        self._pending_event_id = event_id
        self._pending_event_flags = event_flags
        self._pending_category_id = category_id
        self._request_in_flight = True
        self._request_notification_attributes(uid)

    def _handle_data_source(self, data):
        self._attr_buffer.extend(data)
        result = self._parse_notification_attributes(self._attr_buffer)
        if result is not None:
            self._emit(result)
            self._attr_buffer = bytearray()
            self._request_in_flight = False
            self._send_next_request()

    def _parse_notification_attributes(self, data):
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
                return None
            try:
                value = bytes(data[pos:pos + attr_len]).decode("utf-8")
            except UnicodeError:
                value = bytes(data[pos:pos + attr_len]).decode("ascii", "replace")
            attrs[attr_id] = value
            pos += attr_len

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

        if self._on_notification:
            self._on_notification(out)
