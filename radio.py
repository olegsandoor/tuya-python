"""Own one ASUS USB-BT400 WinUSB session and move BLE data via Bumble HCI."""
from __future__ import annotations

import asyncio
import contextlib
import uuid

from bumble import hci
from bumble.host import Host
from bumble.transport import open_transport
from bumble.transport.common import TransportLostError


TRANSPORT = "usb:0B05:17CB!"
COMMAND_TIMEOUT = 2.5


class RadioError(RuntimeError):
    """A local radio operation failed."""


class _Host(Host):
    advertising_started = None

    def on_hci_command_complete_event(self, event):
        # Accept a report immediately after the ACK, even if Bumble drains both
        # events from its receive queue before the awaiting task resumes.
        if (
            self.advertising_started is not None
            and event.command_opcode == hci.HCI_LE_SET_ADVERTISING_ENABLE_COMMAND
            and getattr(event.return_parameters, "status", None) == 0
        ):
            self.advertising_started()
        return super().on_hci_command_complete_event(event)

    def on_transport_lost(self):
        if self.pending_response is not None and not self.pending_response.done():
            self.pending_response.set_exception(TransportLostError("transport lost"))
        self.emit("flush")


def advertising_data(service_uuid, local_name):
    try:
        name = local_name.encode("ascii")
        encoded_uuid = uuid.UUID(service_uuid).bytes[::-1]
    except (AttributeError, TypeError, ValueError) as exc:
        raise RadioError("Некорректное имя или UUID для BLE-рассылки.") from exc
    if not name or len(name) > 8 or any(byte < 0x21 or byte > 0x7E for byte in name):
        raise RadioError("Имя BLE-рассылки должно занимать от 1 до 8 байт.")
    return b"\x02\x01\x06\x11\x07" + encoded_uuid + bytes((len(name) + 1, 0x09)) + name


def error_text(prefix, error):
    if isinstance(error, RadioError):
        return str(error)
    if isinstance(error, hci.HCI_Error):
        return f"{prefix} (HCI 0x{error.error_code:02X})."
    if isinstance(error, TransportLostError):
        return "Связь с ASUS потеряна. Переподключите адаптер."
    if isinstance(error, TimeoutError):
        return f"{prefix}. ASUS не подтвердил операцию вовремя."
    return f"{prefix} ({type(error).__name__})."


class WinUsbRadio:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._transport = None
        self._host = None
        self._closing = False
        self._active_stop = None
        self._scan_prepared = False
        self._concurrent = None

    @property
    def connected(self):
        return self._transport is not None and not self._transport.source.terminated.done()

    async def connect(self):
        async with self._lock:
            if self._closing:
                raise RadioError("Дождитесь отключения ASUS.")
            if self.connected:
                return
            try:
                await self._close()
                async with asyncio.timeout(5):
                    self._transport = await open_transport(TRANSPORT)
                    self._host = _Host(self._transport.source, self._transport.sink)
                    await self._host.reset(driver_factory=None)
                if not self.connected:
                    raise TransportLostError("transport lost")
            except BaseException as exc:
                await self._close()
                if not isinstance(exc, Exception):
                    raise
                raise RadioError(error_text(
                    "Не удалось открыть ASUS через WinUSB. Закройте другие панели, использующие адаптер",
                    exc,
                )) from exc

    async def disconnect(self):
        self._closing = True
        try:
            if self._active_stop is not None:
                self._active_stop.set()
            async with self._lock:
                await self._close()
        finally:
            self._closing = False

    async def _close(self):
        transport = self._transport
        self._transport = self._host = None
        self._scan_prepared = False
        self._concurrent = None
        if transport is not None:
            await transport.close()

    @contextlib.asynccontextmanager
    async def _operation(self, stop):
        async with self._lock:
            if self._closing or not self.connected:
                raise RadioError("Сначала подключите ASUS.")
            self._active_stop = asyncio.Event()
            try:
                yield stop, self._active_stop
            finally:
                self._active_stop = None

    async def _command(self, command):
        if not self.connected:
            raise TransportLostError("transport lost")
        async with asyncio.timeout(COMMAND_TIMEOUT):
            return await self._host.send_sync_command(command, response_timeout=COMMAND_TIMEOUT)

    async def _wait(self, stops, duration=None):
        # Only the stop waiters belong to this operation. Closing or timing out
        # must not cancel the underlying transport's termination future.
        terminated = self._transport.source.terminated
        tasks = [asyncio.create_task(event.wait()) for event in stops]
        try:
            await asyncio.wait(
                [terminated, *tasks], timeout=duration, return_when=asyncio.FIRST_COMPLETED
            )
            if terminated.done():
                raise TransportLostError("transport lost")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _reset(self):
        self._scan_prepared = False
        await self._command(hci.HCI_Reset_Command())

    async def _stop_radio_action(self, disable_command):
        try:
            if disable_command is not None:
                try:
                    await self._command(disable_command)
                    return
                except Exception:
                    pass
            # Reset uses a distinct opcode if the original enable/disable ACK
            # may still be in flight.
            await self._reset()
        except Exception:
            await self._close()
            raise

    async def _broadcast(self, data, duration, stops, started=None):
        report = dict(start_requested=False, controller_reported_started=False, controller_confirmed_stop=False)
        try:
            if any(event.is_set() for event in stops):
                return report
            await self._command(hci.HCI_LE_Set_Advertising_Parameters_Command(
                0x00A0, 0x00A0,
                hci.HCI_LE_Set_Advertising_Parameters_Command.AdvertisingType.ADV_NONCONN_IND,
                0, 0, hci.Address.ANY, 7, 0,
            ))
            await self._command(hci.HCI_LE_Set_Advertising_Data_Command(advertising_data=data))
            if any(event.is_set() for event in stops):
                return report

            report["start_requested"] = True
            host = self._host
            host.advertising_started = started
            try:
                await self._command(hci.HCI_LE_Set_Advertising_Enable_Command(1))
            finally:
                host.advertising_started = None
            report["controller_reported_started"] = True
            if started is not None:
                started()
            await self._wait(stops, duration)
        except Exception as exc:
            report["error"] = error_text("Не удалось выполнить BLE-рассылку", exc)
            if isinstance(exc, hci.HCI_Error):
                report["hci_status"] = exc.error_code
        finally:
            if report["start_requested"]:
                disable = (hci.HCI_LE_Set_Advertising_Enable_Command(0)
                           if report["controller_reported_started"] else None)
                try:
                    await self._stop_radio_action(disable)
                    report["controller_confirmed_stop"] = True
                except Exception:
                    report["error"] = "ASUS не подтвердил остановку рассылки. Переподключите адаптер."
            elif not self.connected:
                await self._close()
        return report

    async def publish(self, service_uuid, local_name, duration_seconds, stop):
        duration = _check_time(duration_seconds, 0.1, 30)
        data = advertising_data(service_uuid, local_name)
        try:
            async with self._operation(stop) as stops:
                return await self._broadcast(data, duration, stops)
        except RadioError as exc:
            return dict(start_requested=False, controller_reported_started=False,
                        controller_confirmed_stop=False, error=str(exc))

    async def _prepare_scan(self, stops):
        if self._scan_prepared:
            return
        for command in (
            hci.HCI_Set_Event_Mask_Command(bytes.fromhex("0000000000000020")),
            hci.HCI_LE_Set_Event_Mask_Command(bytes.fromhex("0200000000000000")),
            hci.HCI_LE_Set_Scan_Parameters_Command(0, 0x60, 0x60, 0, 0),
        ):
            if any(event.is_set() for event in stops):
                return
            await self._command(command)
        self._scan_prepared = True

    @contextlib.asynccontextmanager
    async def _scanning(self, stops):
        await self._prepare_scan(stops)
        if any(event.is_set() for event in stops):
            yield
            return
        enabled = False
        try:
            await self._command(hci.HCI_LE_Set_Scan_Enable_Command(1, 0))
            enabled = True
            yield
        finally:
            disable = hci.HCI_LE_Set_Scan_Enable_Command(0, 0) if enabled else None
            try:
                await self._stop_radio_action(disable)
            except Exception:
                raise RadioError("ASUS не подтвердил остановку сканирования. Переподключите адаптер.")

    @contextlib.contextmanager
    def _advertisements(self, on_ad, stops, accepting, stop_on_match):
        host = self._host
        received = asyncio.Event()
        callback_error = None

        def receive(report):
            nonlocal callback_error
            if (not accepting() or received.is_set() or any(event.is_set() for event in stops)
                    or not isinstance(report, hci.HCI_LE_Advertising_Report_Event.Report)):
                return
            try:
                if on_ad(bytes(report.data)) is True and stop_on_match:
                    received.set()
            except Exception as exc:
                callback_error = exc
                received.set()

        host.on("advertising_report", receive)
        try:
            yield received
            if callback_error is not None:
                raise callback_error
        finally:
            host.remove_listener("advertising_report", receive)

    async def watch(self, stop, on_ad):
        async with self._operation(stop) as stops:
            try:
                with self._advertisements(on_ad, stops, lambda: True, False) as received:
                    async with self._scanning(stops):
                        await self._wait((*stops, received))
            except Exception as exc:
                if not self.connected:
                    await self._close()
                raise RadioError(error_text("Не удалось слушать Bluetooth", exc)) from exc

    async def _can_scan_while_advertising(self):
        if self._concurrent is None:
            try:
                result = await self._command(hci.HCI_LE_Read_Supported_States_Command())
                states = result.le_states
                self._concurrent = len(states) == 8 and bool(states[1] & 1)
            except hci.HCI_Error:
                self._concurrent = False
        return self._concurrent

    async def publish_and_listen(self, service_uuid, local_name, tx_seconds, post_seconds, stop, on_ad):
        duration = _check_time(tx_seconds, 0.1, 30)
        tail = _check_time(post_seconds, 0, 15)
        data = advertising_data(service_uuid, local_name)
        report = dict(start_requested=False, controller_reported_started=False, controller_confirmed_stop=False)
        try:
            async with self._operation(stop) as stops:
                if any(event.is_set() for event in stops):
                    return report
                started = asyncio.Event()
                with self._advertisements(on_ad, stops, started.is_set, True) as received:
                    exchange_stops = (*stops, received)

                    def listen_after_transmission():
                        return (tail and report["controller_reported_started"] and not report.get("error")
                                and not any(event.is_set() for event in exchange_stops))

                    if await self._can_scan_while_advertising():
                        async with self._scanning(exchange_stops):
                            report = await self._broadcast(data, duration, exchange_stops, started.set)
                            rejected_combo = (
                                report.get("hci_status") == hci.HCI_COMMAND_DISALLOWED_ERROR
                                and not report["controller_reported_started"]
                                and (not report["start_requested"] or report["controller_confirmed_stop"])
                            )
                            if not rejected_combo:
                                if listen_after_transmission():
                                    await self._wait(exchange_stops, tail)
                                return report
                        self._concurrent = False
                    report = await self._broadcast(data, duration, exchange_stops, started.set)
                    if listen_after_transmission():
                        async with self._scanning(exchange_stops):
                            await self._wait(exchange_stops, tail)
        except Exception as exc:
            if not self.connected:
                with contextlib.suppress(Exception):
                    await self._close()
            report["error"] = error_text("Не удалось отправить команду и принять ответ лампы", exc)
        return report


def _check_time(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise RadioError("Некорректное время рассылки или сканирования.")
    return value
