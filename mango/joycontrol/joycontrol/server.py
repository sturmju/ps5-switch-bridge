import asyncio
import logging
import os
import socket

from joycontrol.device import HidDevice
from joycontrol.report import InputReport
from joycontrol.transport import L2CAP_Transport

PROFILE_PATH = os.path.join(os.path.dirname(__file__), 'profile', 'sdp_record_hid.xml')
logger = logging.getLogger(__name__)


async def _send_empty_input_reports(transport):
    report = InputReport()
    for _ in range(10):
        await transport.write(report)
        await asyncio.sleep(1)


async def create_hid_server(protocol_factory, ctl_psm=17, itr_psm=19, device_id=None, reconnect_bt_addr=None,
                            capture_file=None):
    protocol = protocol_factory()

    if reconnect_bt_addr is None:
        ctl_sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        itr_sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        ctl_sock.setblocking(False)
        itr_sock.setblocking(False)
        ctl_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        itr_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        hid = await HidDevice.create(device_id=device_id)
        try:
            ctl_sock.bind((hid.address, ctl_psm))
            itr_sock.bind((hid.address, itr_psm))
            ctl_sock.listen(1)
            itr_sock.listen(1)
        except Exception:
            ctl_sock.close()
            itr_sock.close()
            raise

        await hid.powered(True)
        await hid.pairable(True)
        await hid.set_name(protocol.controller.device_name())

        logger.info('Advertising the Bluetooth SDP record...')
        try:
            await HidDevice.register_sdp_record(PROFILE_PATH)
        except Exception as dbus_err:
            logger.debug(dbus_err)

        await hid.set_class()
        await hid.discoverable(True)
        await asyncio.sleep(0.2)
        await hid.set_class()

        logger.info('Waiting for Switch to connect... Please open the "Change Grip/Order" menu.')

        loop = asyncio.get_event_loop()
        try:
            client_ctl, ctl_address = await loop.sock_accept(ctl_sock)
            logger.info(f'Accepted connection at psm {ctl_psm} from {ctl_address}')
            client_itr, itr_address = await loop.sock_accept(itr_sock)
            logger.info(f'Accepted connection at psm {itr_psm} from {itr_address}')
            assert ctl_address[0] == itr_address[0]
        finally:
            try:
                ctl_sock.close()
            except Exception:
                pass
            try:
                itr_sock.close()
            except Exception:
                pass

        await hid.discoverable(False)
        await hid.pairable(False)
    else:
        hid = await HidDevice.create(device_id=device_id)
        await hid.powered(True)
        await hid.set_name(protocol.controller.device_name())
        await hid.set_class()
        client_ctl = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        client_itr = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        client_ctl.bind((hid.address, 0))
        client_itr.bind((hid.address, 0))
        client_ctl.connect((reconnect_bt_addr, ctl_psm))
        client_itr.connect((reconnect_bt_addr, itr_psm))
        client_ctl.setblocking(False)
        client_itr.setblocking(False)

    transport = L2CAP_Transport(asyncio.get_event_loop(), protocol, client_itr, client_ctl, 50, capture_file=capture_file)
    protocol.connection_made(transport)

    asyncio.ensure_future(_send_empty_input_reports(transport))
    await protocol.wait_for_output_report()
    return protocol.transport, protocol
