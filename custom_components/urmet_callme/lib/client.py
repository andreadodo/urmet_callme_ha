"""Logica CallMe: scoperta moduli, campanello, apriporta, fermo immagine."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field

from .media import SUITE, MediaSession, h264_to_jpeg, parse_sdp, receive_keyframe
from .sip import ALLOW, Dialog, Message, SipClient, SipError, tag_of, token, uri_of, user_of

_LOGGER = logging.getLogger(__name__)

DOOR, GATE = "1", "2"
_MAC_USER = re.compile(r"^(?:[0-9A-Fa-f]{2}_){5}[0-9A-Fa-f]{2}$")


def normalize_mac(value: str) -> str:
    digits = re.sub(r"[^0-9A-Fa-f]", "", value).upper()
    if len(digits) != 12:
        raise ValueError(f"MAC non valido: {value}")
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2))


@dataclass
class Module:
    mac: str
    name: str
    missed_calls: list[str] = field(default_factory=list)


@dataclass
class Ring:
    mac: str
    invite: Message
    to_tag: str
    acked: asyncio.Event = field(default_factory=asyncio.Event)
    answered: bool = False


class CallMeClient:
    def __init__(self, sip: SipClient, modules: dict[str, str] | None = None,
                 ffmpeg: str = "ffmpeg") -> None:
        self.sip, self.ffmpeg = sip, ffmpeg
        self.modules = {m: Module(m, n) for m, n in (modules or {}).items()}
        self.rings: dict[str, Ring] = {}          # per Call-ID
        self.listeners: list = []                 # callback(evento, mac, dati)
        self._lock = asyncio.Lock()               # una sola chiamata per volta
        self._periodic: asyncio.Task | None = None
        sip.on_request = self._on_request
        sip.on_state = lambda up: self._emit("connection", None, {"connected": up})

    def add_listener(self, callback):
        self.listeners.append(callback)
        return lambda: self.listeners.remove(callback)

    def _emit(self, event: str, mac: str | None, data: dict | None = None) -> None:
        for callback in list(self.listeners):
            try:
                callback(event, mac, data or {})
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Errore in un listener")

    async def start(self, timeout: float = 20) -> None:
        self.sip.start()
        await self.sip.wait_registered(timeout)

    def start_periodic_refresh(self, interval: float = 900) -> None:
        async def run() -> None:
            while True:
                try:
                    await self.sip.registered.wait()
                    await self.request_introduction()
                except (SipError, OSError, asyncio.TimeoutError) as err:
                    _LOGGER.debug("introduction_req fallita: %s", err)
                await asyncio.sleep(interval)
        self._periodic = asyncio.create_task(run())

    async def stop(self) -> None:
        if self._periodic:
            self._periodic.cancel()
        await self.sip.stop()

    # ---- messaggi ------------------------------------------------------

    async def request_introduction(self) -> None:
        """I moduli sono registrati sul nostro stesso account: si scrive a se stessi."""
        payload = {"channel": 0, "ts": 0, "id": int(time.time() * 1000),
                   "type": "introduction_req", "version": 2}
        status = await self.sip.message(self.sip.aor, json.dumps(payload, separators=(",", ":")))
        if status >= 300:
            raise SipError(f"MESSAGE rifiutato ({status})")

    async def discover(self, wait: float = 8) -> dict[str, Module]:
        await self.request_introduction()
        await asyncio.sleep(wait)
        return self.modules

    def _handle_message(self, msg: Message) -> None:
        if "text/plain" not in msg.header("content-type"):
            return
        try:
            data = json.loads(msg.body)
            if data.get("type") != "introduction_resp":
                return
            mac = normalize_mac(data["mac"])
            calls = [c["time"] for c in data.get("missed_calls", []) if "time" in c]
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        new = mac not in self.modules
        module = self.modules.setdefault(mac, Module(mac, mac))
        module.name = str(data.get("name") or module.name)
        module.missed_calls = sorted(calls, reverse=True)
        self._emit("new_module" if new else "module", mac)

    # ---- richieste in arrivo -------------------------------------------

    async def _on_request(self, msg: Message) -> None:
        method, call_id = msg.method, msg.header("call-id")
        ring = self.rings.get(call_id)
        if method == "MESSAGE":
            self.sip.reply(msg, 200, "Ok", to_tag=token())
            self._handle_message(msg)
        elif method == "INVITE":
            caller = user_of(msg.header("from"))
            if ring or tag_of(msg.header("to")) or not _MAC_USER.match(caller):
                return
            mac = normalize_mac(caller)
            ring = self.rings[call_id] = Ring(mac, msg, token())
            self.sip.reply(msg, 100, "Trying")
            # Solo 180: un rifiuto chiuderebbe la chiamata anche sui telefoni
            self.sip.reply(msg, 180, "Ringing", to_tag=ring.to_tag)
            if mac not in self.modules:
                name = re.match(r'\s*"([^"]+)"', msg.header("from"))
                self.modules[mac] = Module(mac, name.group(1) if name else mac)
                self._emit("new_module", mac)
            self._emit("ring", mac)
            self.sip.spawn(self._expire(call_id))
        elif method == "CANCEL":
            self.sip.reply(msg, 200, "Ok")
            if ring and not ring.answered:
                self.rings.pop(call_id, None)
                self.sip.reply(ring.invite, 487, "Request Terminated", to_tag=ring.to_tag)
                elsewhere = "cause=200" in msg.header("reason")
                self._emit("ring_end", ring.mac, {"answered_elsewhere": elsewhere})
        elif method == "ACK":
            if ring:
                ring.acked.set()
        elif method == "BYE":
            self.sip.reply(msg, 200, "Ok")
        elif method == "INFO":
            self.sip.reply(msg, 200, "Ok")

    async def _expire(self, call_id: str) -> None:
        await asyncio.sleep(90)
        if (ring := self.rings.get(call_id)) and not ring.answered:
            self.rings.pop(call_id, None)
            self._emit("ring_end", ring.mac, {"answered_elsewhere": False})

    def ringing(self, mac: str) -> Ring | None:
        return next((r for r in self.rings.values() if r.mac == mac and not r.answered), None)

    # ---- chiamate ------------------------------------------------------

    def _uri(self, mac: str) -> str:
        return f"sip:{mac.replace(':', '_')}@{self.sip.domain}"

    async def _dial(self, mac: str, session: MediaSession) -> tuple[Dialog, list]:
        await session.open(self.sip.local_ip)
        sdp = session.sdp(self.sip.username, self.sip.local_ip)
        dialog, response = await self.sip.invite(self._uri(mac), sdp, [("mac", mac)])
        remote = parse_sdp(response.body.decode(errors="replace"))
        session.punch(remote)
        return dialog, remote

    async def _answer(self, ring: Ring, session: MediaSession) -> Dialog:
        invite = ring.invite
        offer = parse_sdp(invite.body.decode(errors="replace"))
        await session.open(self.sip.local_ip)
        sdp = session.sdp(self.sip.username, self.sip.local_ip, offer)
        ring.answered = True
        dialog = Dialog(invite.header("call-id"), f"{invite.header('to')};tag={ring.to_tag}",
                        invite.header("from"), uri_of(invite.header("contact")),
                        invite.list_header("record-route"), 20)
        self.sip.dialogs[dialog.call_id] = dialog
        self.sip.reply(invite, 200, "Ok", to_tag=ring.to_tag, body=sdp.encode(), headers=[
            ("Contact", self.sip.contact()), ("Allow", ALLOW), ("Content-Type", "application/sdp")])
        try:
            await asyncio.wait_for(ring.acked.wait(), 8)
        except asyncio.TimeoutError:
            await self.sip.hangup(dialog)
            raise SipError("chiamata già presa da un altro dispositivo") from None
        session.punch(offer)
        return dialog

    async def open(self, mac: str, digit: str = DOOR) -> None:
        """Apre porta ('1') o cancello ('2'). Se sta suonando risponde alla chiamata."""
        mac = normalize_mac(mac)
        async with self._lock:
            session = MediaSession()
            dialog = None
            try:
                if ring := self.ringing(mac):
                    dialog = await self._answer(ring, session)
                    self.rings.pop(dialog.call_id, None)
                    self._emit("ring_end", mac, {"answered_elsewhere": False})
                else:
                    dialog, _ = await self._dial(mac, session)
                await asyncio.sleep(1.5)
                if dialog.ended.is_set():
                    raise SipError("il modulo ha chiuso la chiamata prima del comando")
                status = await self.sip.in_dialog(
                    dialog, "INFO", f"Signal={digit}\r\nDuration=250\r\n".encode(),
                    "application/dtmf-relay", [("mac", mac)])
                if status != 200:
                    raise SipError(f"comando rifiutato ({status})")
                await asyncio.sleep(1)
                self._emit("opened", mac, {"digit": digit})
            finally:
                if dialog:
                    await self.sip.hangup(dialog)
                session.close()

    async def snapshot(self, mac: str, timeout: float = 10) -> bytes | None:
        """Autoaccensione, un fotogramma, chiusura. None se non disponibile."""
        mac = normalize_mac(mac)
        if self.rings or self._lock.locked():
            return None                      # non disturbare una chiamata in corso
        async with self._lock:
            session = MediaSession()
            dialog = None
            try:
                dialog, remote = await self._dial(mac, session)
                video = next((m for m in remote if m.kind == "video" and m.port
                              and SUITE in m.crypto), None)
                if not video:
                    raise SipError("il modulo non ha offerto video")
                data = await receive_keyframe(session, video.crypto[SUITE][1], timeout)
            finally:
                if dialog:
                    await self.sip.hangup(dialog)
                session.close()
        return await h264_to_jpeg(data, self.ffmpeg) if data else None
