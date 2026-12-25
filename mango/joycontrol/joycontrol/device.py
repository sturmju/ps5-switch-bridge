import logging
import uuid

from dbus_next import BusType, Message, MessageType, Variant
from dbus_next.aio import MessageBus

from joycontrol import utils

logger = logging.getLogger(__name__)

HID_UUID = '00001124-0000-1000-8000-00805f9b34fb'
HID_PATH = '/bluez/switch/hid'

_shared_bus = None


async def get_system_bus():
    global _shared_bus
    if _shared_bus is None or not _shared_bus.connected:
        _shared_bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    return _shared_bus


async def _dbus_call(bus, path, interface, member, signature='', body=None):
    reply = await bus.call(
        Message(
            destination='org.bluez',
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=body or [],
        )
    )
    if reply.message_type == MessageType.ERROR:
        raise RuntimeError(f'D-Bus error {reply.error_name}: {reply.body}')
    return reply.body


class HidDevice:
    def __init__(self, device_id=None, adapter_path=None, address=None):
        self._device_id = device_id
        self.adapter_path = adapter_path
        self.address = address
        self._adapter_name = adapter_path.split('/')[-1] if adapter_path else None

    @classmethod
    async def create(cls, device_id=None):
        bus = await get_system_bus()
        body = await _dbus_call(bus, '/', 'org.freedesktop.DBus.ObjectManager', 'GetManagedObjects')
        managed = body[0]
        for path, ifaces in managed.items():
            adapter_info = ifaces.get('org.bluez.Adapter1')
            if adapter_info is None:
                continue
            addr = adapter_info['Address'].value
            if device_id is None or str(device_id).upper() == addr.upper() or path.endswith(str(device_id)):
                return cls(device_id=device_id, adapter_path=path, address=addr)
        raise ValueError(f'Adapter {device_id} not found.')

    def get_address(self) -> str:
        return self.address

    async def _set_prop(self, name: str, sig: str, val):
        bus = await get_system_bus()
        await _dbus_call(
            bus,
            self.adapter_path,
            'org.freedesktop.DBus.Properties',
            'Set',
            'ssv',
            ['org.bluez.Adapter1', name, Variant(sig, val)],
        )

    async def powered(self, boolean=True):
        await self._set_prop('Powered', 'b', bool(boolean))

    async def discoverable(self, boolean=True):
        if boolean:
            await self._set_prop('DiscoverableTimeout', 'u', 0)
        await self._set_prop('Discoverable', 'b', bool(boolean))

    async def pairable(self, boolean=True):
        if boolean:
            await self._set_prop('PairableTimeout', 'u', 0)
        await self._set_prop('Pairable', 'b', bool(boolean))

    async def set_class(self, cls_hex='0x002508'):
        logger.info(f'setting device class to {cls_hex}...')
        await utils.run_system_command(f'hciconfig {self._adapter_name} class {cls_hex}')

    async def set_name(self, name: str):
        logger.info(f'setting device name to {name}...')
        await self._set_prop('Alias', 's', str(name))

    @staticmethod
    async def register_sdp_record(record_path):
        _uuid = str(uuid.uuid4())
        with open(record_path, 'r', encoding='utf-8') as record:
            opts = {
                'ServiceRecord': Variant('s', record.read()),
                'Role': Variant('s', 'server'),
                'Service': Variant('s', HID_UUID),
                'RequireAuthentication': Variant('b', False),
                'RequireAuthorization': Variant('b', False),
            }
        bus = await get_system_bus()
        await _dbus_call(
            bus,
            '/org/bluez',
            'org.bluez.ProfileManager1',
            'RegisterProfile',
            'osa{sv}',
            [HID_PATH, _uuid, opts],
        )
        return _uuid
