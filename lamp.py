"""Command queue and counter for the local Tuya panel."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

import codec
from radio import WinUsbRadio


MAX_COUNTER = 0xFFFFFF
COMMAND_SECONDS = 0.150
FIRST_RECEIVE_SECONDS = 0.200
COLD_PING_NUMBER = 3
LAMP_SILENCE_SECONDS = 6.0


class PanelError(ValueError):
    pass


def valid_number(number, low=0, high=MAX_COUNTER):
    return type(number) is int and low <= number <= high


class Counter:
    def __init__(self, path):
        self.path = Path(path)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.last = None
            return
        except (OSError, ValueError) as error:
            raise PanelError("Не удалось прочитать сохранённый счётчик Python.") from error
        if not isinstance(data, dict) or data.get("schema") != 1 or not valid_number(data.get("lastCounter")):
            raise PanelError("Сохранённый счётчик Python повреждён.")
        self.last = data["lastCounter"]

    def save(self, number):
        temp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if number is None:
                self.path.unlink(missing_ok=True)
            else:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", prefix=".counter-", dir=self.path.parent, delete=False
                ) as stream:
                    temp = Path(stream.name)
                    json.dump({"schema": 1, "lastCounter": number}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, self.path)
                temp = None
        except OSError as error:
            raise PanelError("Не удалось сохранить счётчик Python.") from error
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
        self.last = number

    def import_number(self, number):
        if not valid_number(number):
            raise PanelError("Неверный сохранённый номер из браузера.")
        if self.last is None or number > self.last:
            self.save(number)


class Lamp:
    def __init__(self, state_path, radio=None):
        self.radio = radio if radio is not None else WinUsbRadio()
        self.counter = Counter(state_path)
        self.key = None
        self.observed = None
        self.pending = {}
        self.controls_lock = asyncio.Lock()
        self.queue = None
        self.queue_stop = None
        self.monitor = None
        self.monitor_stop = None
        self._reset_presence()
        self.watch_failed = False
        self.switching = False
        self.closing = False
        self.message = "Подключите адаптер ASUS."
        self.error = False
        self.key_message = ""

    @property
    def ready(self):
        return self.radio.connected and self.key is not None and not self.switching and not self.closing

    @property
    def availability(self):
        if self.last_lamp_report_at is None:
            return "waiting"
        return "silent" if time.monotonic() - self.last_lamp_report_at >= LAMP_SILENCE_SECONDS else "seen"

    def status(self):
        return {
            "connected": bool(self.radio.connected),
            "unlocked": self.key is not None,
            "switching": self.switching,
            "message": self.message,
            "error": self.error,
            "keyMessage": self.key_message,
            "availability": self.availability if self.ready and not self.watch_failed else "",
        }

    def say(self, text, error=False):
        self.message, self.error = text, error

    async def connect(self, seed=None):
        async with self.controls_lock:
            if self.closing:
                raise PanelError("Помощник завершает работу.")
            if self.radio.connected:
                return
            self.switching = True
            try:
                if seed is not None:
                    self.counter.import_number(seed)
                await self.radio.connect()
                self.watch_failed = False
                self._reset_presence()
                self.say("Готово." if self.key is not None else "Введите ключ лампы.")
            finally:
                self.switching = False
                self._start_monitor()

    async def disconnect(self):
        async with self.controls_lock:
            self.switching = True
            try:
                await self._stop_tasks()
                await self.radio.disconnect()
                self._reset_presence()
                self.say("ASUS отключён.")
            finally:
                self.switching = False

    async def unlock(self, text):
        async with self.controls_lock:
            if self.closing:
                raise PanelError("Помощник завершает работу.")
            if self.key is not None:
                return
            candidate = None
            try:
                candidate = codec.key_bytes(text)
                if not codec.verify_key(candidate):
                    raise ValueError("Проверьте ключ лампы.")
            except (TypeError, ValueError) as error:
                if candidate is not None:
                    candidate[:] = bytes(len(candidate))
                self.key_message = str(error)
                raise PanelError(self.key_message) from None
            self.key = candidate
            self.watch_failed = False
            self._reset_presence()
            self.key_message = "Лампа разблокирована."
            if self.radio.connected:
                self.say("Готово.")
            self._start_monitor()

    async def forget(self):
        async with self.controls_lock:
            self.switching = True
            try:
                await self._stop_tasks()
                self._clear_key()
                self.say("Введите ключ лампы." if self.radio.connected else "Подключите адаптер ASUS.")
            finally:
                self.switching = False

    async def shutdown(self):
        async with self.controls_lock:
            self.closing = True
            await self._stop_tasks()
            self._clear_key()
            await self.radio.disconnect()

    async def close_panel(self):
        async with self.controls_lock:
            self.switching = True
            try:
                await self._stop_tasks()
                self._clear_key()
                await self.radio.disconnect()
                self.say("Подключите адаптер ASUS.")
            finally:
                self.switching = False

    def _clear_key(self):
        if self.key is not None:
            self.key[:] = bytes(len(self.key))
            self.key = None
        self.key_message = ""
        self._reset_presence()

    def _reset_presence(self):
        self.first_command = True
        self.last_lamp_report_at = None

    async def _stop_tasks(self):
        self.pending.clear()
        if self.queue_stop:
            self.queue_stop.set()
        if self.monitor_stop:
            self.monitor_stop.set()
        tasks = [task for task in (self.queue, self.monitor) if task is not None]
        if tasks:
            await asyncio.gather(*tasks)

    def _record_advertisement(self, data, stop):
        if stop.is_set() or self.key is None:
            return None
        report = codec.read_air_report(data, self.key)
        if report is None:
            return None
        number, source = report
        if source == "lamp":
            if self.availability == "silent":
                self.first_command = True
            self.last_lamp_report_at = time.monotonic()
        if number is None:
            return report
        old = self.observed
        if old is None or number > old[0] or (number == old[0] and source == "lamp" and old[1] != "lamp"):
            self.observed = report
            if self.queue is None:
                self.say("Получен счётчик лампы." if source == "lamp" else "Получен номер команды по Bluetooth.")
        return report

    def _start_monitor(self):
        if not self.ready or self.monitor or self.queue or self.watch_failed:
            return
        self.monitor_stop = asyncio.Event()
        self.monitor = asyncio.create_task(self._run_monitor(self.monitor_stop))

    def _known_number(self):
        numbers = [number for number in (self.counter.last, self.observed[0] if self.observed else None)
                   if number is not None]
        return max(numbers, default=None)

    async def _run_monitor(self, stop):
        try:
            if not stop.is_set() and self.ready and self.queue is None:
                await self.radio.watch(stop, lambda data: self._record_advertisement(data, stop))
        except Exception as error:
            if not stop.is_set():
                self.watch_failed = True
                self.say("Автоприём недоступен. " + str(error), True)
        finally:
            self.monitor = self.monitor_stop = None

    def enqueue(self, kind, percent=None):
        if not self.ready:
            raise PanelError("Подключите ASUS и разблокируйте лампу.")
        if kind not in ("on", "off", "brightness"):
            raise PanelError("Неизвестная команда.")
        if kind == "brightness" and not valid_number(percent, 1, 100):
            raise PanelError("Яркость должна быть целым числом от 1 до 100%.")
        setting = "brightness" if kind == "brightness" else "power"
        self.pending.pop(setting, None)
        self.pending[setting] = kind, percent
        if self.queue is None:
            self.queue_stop = asyncio.Event()
            self.queue = asyncio.create_task(self._run_queue(self.queue_stop))

    async def _run_queue(self, stop):
        try:
            monitor = self.monitor
            if monitor is not None:
                self.monitor_stop.set()
                await monitor
            while self.pending and not stop.is_set():
                setting = next(iter(self.pending))
                kind, percent = self.pending.pop(setting)
                self.say("Отправляем…")
                await self._send(setting, kind, percent, stop)
        except Exception as error:
            if not stop.is_set():
                self.pending.clear()
                self.say(str(error), True)
        finally:
            self.queue = self.queue_stop = None
            self._start_monitor()

    async def _request_initial_counter(self, stop):
        def receive(data):
            report = self._record_advertisement(data, stop)
            return report is not None and report[0] is not None

        uuid = codec.build_counter_ping(self.key, COLD_PING_NUMBER)
        report = await self.radio.publish_and_listen(
            uuid, codec.LOCAL_NAME, COMMAND_SECONDS, FIRST_RECEIVE_SECONDS, stop, receive,
        )
        return self._transmission_succeeded(report, stop)

    async def _send(self, setting, kind, percent, stop):
        last = self._known_number()
        if last is None:
            if not await self._request_initial_counter(stop) or setting in self.pending:
                return
            last = self._known_number()
        if last is None:
            raise PanelError("Счётчика пока нет. Отправьте одну команду с телефона, пока ASUS слушает эфир.")
        if last == MAX_COUNTER:
            raise PanelError("Достигнут предел счётчика.")
        number = last + 1
        check_first = self.first_command or self.availability == "silent"
        lamp_number = None

        def receive(data):
            nonlocal lamp_number
            report = self._record_advertisement(data, stop)
            if report is None or report[1] != "lamp" or report[0] is None:
                return False
            lamp_number = max(lamp_number or 0, report[0])
            return lamp_number == number

        if not await self._transmit(number, kind, percent, stop, receive if check_first else None):
            return
        if check_first:
            self.first_command = False
            last = self._known_number()
            if lamp_number != number and last < MAX_COUNTER and not self.pending:
                if not await self._transmit(last + 1, kind, percent, stop):
                    return
        self.say("Команда отправлена.")

    async def _transmit(self, number, kind, percent, stop, on_ad=None):
        if stop.is_set():
            return False
        uuid = codec.build_frame(self.key, number, kind, percent)
        previous = self.counter.last
        self.counter.save(number)
        if on_ad is None:
            report = await self.radio.publish(uuid, codec.LOCAL_NAME, COMMAND_SECONDS, stop)
        else:
            report = await self.radio.publish_and_listen(
                uuid, codec.LOCAL_NAME, COMMAND_SECONDS, FIRST_RECEIVE_SECONDS, stop, on_ad,
            )
        if report.get("start_requested") is False:
            self.counter.save(previous)
        return self._transmission_succeeded(report, stop)

    @staticmethod
    def _transmission_succeeded(report, stop):
        if stop.is_set():
            return False
        if report.get("error") or not report.get("controller_reported_started") or not report.get("controller_confirmed_stop"):
            raise PanelError(report.get("error") or "ASUS не подтвердил передачу.")
        return True
