"""Logica CallMe: scoperta moduli, campanello, apriporta, fermo immagine."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field

from .media import SUITE, MediaSession, VideoStats, parse_sdp, stream_video
from .sip import ALLOW, Dialog, Message, SipClient, SipError, tag_of, token, uri_of, user_of

_LOGGER = logging.getLogger(__name__)

DOOR, GATE, NEXT_CAMERA, OPEN_AUDIO = "1", "2", "3", "4"
MAIN, STAIRS = 0, 1          # posti esterni: l'autoaccensione parte sempre dal principale
VIEW_SECONDS = 60
# Il modulo inizia a mandare video circa 2 s dopo la risposta: un tono inviato prima va perso
MEDIA_TIMEOUT = 8       # s di attesa del video dopo l'autoaccensione
SETTLE = 1.0            # s tra il primo pacchetto video e il cambio telecamera
OPEN_DELAY = 1.5        # s tra la risposta del modulo e l'apertura senza cambio
SWITCH_DELAY = 3.0      # s dopo il "3" (cambio telecamera) prima di un altro comando
FAST_UPDATE = ('<?xml version="1.0" encoding="utf-8" ?><media_control><vc_primitive><to_encoder>'
               "<picture_fast_update></picture_fast_update></to_encoder></vc_primitive></media_control>")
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


@dataclass
class Call:
    """Chiamata attiva con un modulo."""
    mac: str
    dialog: Dialog
    media: MediaSession
    panel: int | None           # None: risposta a uno squillo, posto esterno ignoto
    ready_at: float = 0.0
    deadline: float = 0.0
    frame: bytes | None = None
    started: float = 0.0
    has_video: bool = False
    settled: bool = False
    stats: VideoStats = field(default_factory=VideoStats)
    media_seen: asyncio.Event = field(default_factory=asyncio.Event)
    tasks: list = field(default_factory=list)


class CallMeClient:
    def __init__(self, sip: SipClient, modules: dict[str, str] | None = None,
                 ffmpeg: str = "ffmpeg", switch_delay: float = SWITCH_DELAY) -> None:
        self.sip, self.ffmpeg, self.switch_delay = sip, ffmpeg, switch_delay
        self.modules = {m: Module(m, n) for m, n in (modules or {}).items()}
        self.rings: dict[str, Ring] = {}          # per Call-ID
        self.listeners: list = []                 # callback(evento, mac, dati)
        self._lock = asyncio.Lock()               # una sola chiamata per volta
        self._periodic: asyncio.Task | None = None
        self.call: Call | None = None
        self.last_frames: dict[str, bytes] = {}
        self._closed_at = 0.0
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
        await self.close_view()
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

    # ---- chiamata attiva (usare con self._lock) ------------------------

    async def _start(self, mac: str, ring: Ring | None = None) -> Call:
        loop = asyncio.get_running_loop()
        media = MediaSession()
        begin = loop.time()
        try:
            if ring:
                dialog = await self._answer(ring, media)
                self.rings.pop(dialog.call_id, None)
                self._emit("ring_end", mac, {"answered_elsewhere": False})
                remote = parse_sdp(ring.invite.body.decode(errors="replace"))
            else:
                for attempt in range(3):
                    try:
                        dialog, remote = await self._dial(mac, media)
                        break
                    except ConnectionError:
                        if attempt == 2:
                            raise
                        media.close()
                        media = MediaSession()
                        await self.sip.wait_registered(15)
                    except SipError:
                        # appena chiusa una chiamata il modulo può essere ancora occupato
                        if attempt == 2 or loop.time() - self._closed_at > 5:
                            raise
                        media.close()
                        media = MediaSession()
                        await asyncio.sleep(1)
        except BaseException:
            media.close()
            raise
        call = self.call = Call(mac, dialog, media, None if ring else MAIN,
                                deadline=loop.time() + VIEW_SECONDS, started=loop.time())
        _LOGGER.info("Chiamata con il modulo stabilita in %.1f s", loop.time() - begin)
        video = next((m for m in remote if m.kind == "video" and m.port and SUITE in m.crypto), None)
        if video:
            call.has_video = True

            def on_frame(jpeg: bytes) -> None:
                if not call.stats.frames:
                    _LOGGER.info("Primo fotogramma dopo %.1f s", loop.time() - call.started)
                call.stats.frames += 1
                call.frame = self.last_frames[mac] = jpeg

            call.tasks.append(self.sip.spawn(stream_video(
                media, video.crypto[SUITE][1], self.ffmpeg, on_frame, call.stats, call.media_seen)))
            call.tasks.append(self.sip.spawn(self._ask_keyframes(call)))
        call.tasks.append(self.sip.spawn(self._watch(call)))
        self._emit("view", mac)
        return call

    async def _keyframe(self, call: Call) -> None:
        try:
            await self.sip.in_dialog(call.dialog, "INFO", FAST_UPDATE.encode(),
                                     "application/media_control+xml")
        except (SipError, OSError, asyncio.TimeoutError) as err:
            _LOGGER.debug("Richiesta fotogramma chiave fallita: %s", err)

    async def _ask_keyframes(self, call: Call) -> None:
        """Senza fotogramma chiave non si decodifica nulla: lo chiede finché non arriva."""
        for _ in range(5):
            await asyncio.sleep(2.5)
            if call.stats.frames or call.dialog.ended.is_set():
                return
            await self._keyframe(call)

    async def _watch(self, call: Call) -> None:
        """Chiude quando scade il tempo o quando chiude il modulo."""
        loop = asyncio.get_running_loop()
        while not call.dialog.ended.is_set() and (left := call.deadline - loop.time()) > 0:
            try:
                await asyncio.wait_for(call.dialog.ended.wait(), min(left, 1))
            except asyncio.TimeoutError:
                pass
        async with self._lock:
            await self._end(call)

    async def _end(self, call: Call) -> None:
        if self.call is not call:
            return
        self.call = None
        if call.has_video and not call.stats.frames and \
                asyncio.get_running_loop().time() - call.started > 4:
            _LOGGER.warning("Nessuna immagine: %d pacchetti video ricevuti, %d decifrati",
                            call.stats.packets, call.stats.decrypted)
        for task in call.tasks:
            if task is not asyncio.current_task():
                task.cancel()
        try:
            await self.sip.hangup(call.dialog)
        finally:
            call.media.close()
            self._closed_at = asyncio.get_running_loop().time()
            self._emit("view", call.mac)

    async def _release_ring(self, mac: str) -> None:
        """Risponde e chiude subito, per poter richiamare partendo dal principale."""
        if ring := self.ringing(mac):
            await self._end(await self._start(mac, ring))

    async def _send(self, call: Call, digit: str, require_video: bool = True) -> None:
        loop = asyncio.get_running_loop()
        if digit != NEXT_CAMERA:
            # l'apertura sul posto esterno di partenza non ha bisogno del video
            if not call.settled:
                await asyncio.sleep(max(0, call.started + OPEN_DELAY - loop.time()))
        elif not call.settled:
            try:
                await asyncio.wait_for(call.media_seen.wait(),
                                       max(0, call.started + MEDIA_TIMEOUT - loop.time()))
            except asyncio.TimeoutError:
                if require_video:
                    raise SipError("il video del modulo non arriva: cambio cancello annullato "
                                   "per non aprire quello sbagliato") from None
            else:
                await asyncio.sleep(SETTLE)
                call.settled = True
        await asyncio.sleep(max(0, call.ready_at - loop.time()))
        if call.dialog.ended.is_set():
            raise SipError("il modulo ha chiuso la chiamata prima del comando")
        status = await self.sip.in_dialog(
            call.dialog, "INFO", f"Signal={digit}\r\nDuration=250\r\n".encode(),
            "application/dtmf-relay", [("mac", call.mac)])
        if status != 200:
            raise SipError(f"comando rifiutato ({status})")
        _LOGGER.info("Comando %s inviato %.1f s dopo l'inizio", digit, loop.time() - call.started)
        call.ready_at = loop.time() + (self.switch_delay if digit == NEXT_CAMERA else 1.0)
        if digit == NEXT_CAMERA and call.has_video:
            call.tasks.append(self.sip.spawn(self._keyframe(call)))
        call.deadline = loop.time() + VIEW_SECONDS

    async def _select(self, mac: str, panel: int) -> tuple[Call, bool]:
        """Porta la chiamata sul posto esterno richiesto. Il bool dice se è nuova."""
        call, new = self.call, False
        if call and (call.mac != mac or call.panel is None or call.dialog.ended.is_set()):
            await self._end(call)
            call = None
        if not call:
            await self._release_ring(mac)
            call, new = await self._start(mac), True
        if call.panel != panel:
            try:
                await self._send(call, NEXT_CAMERA)
            except BaseException:
                await self._end(call)
                raise
            call.panel = panel
            self._emit("view", mac)
        return call, new

    # ---- comandi -------------------------------------------------------

    async def view(self, mac: str, panel: int) -> None:
        """Autoaccensione sul posto esterno scelto."""
        async with self._lock:
            await self._select(normalize_mac(mac), panel)

    async def view_caller(self, mac: str) -> None:
        """Risponde allo squillo in corso e mostra chi ha suonato."""
        mac = normalize_mac(mac)
        async with self._lock:
            if not (ring := self.ringing(mac)):
                raise SipError("nessuno sta suonando")
            if self.call:
                await self._end(self.call)
            await self._start(mac, ring)

    async def next_camera(self, mac: str) -> None:
        mac = normalize_mac(mac)
        async with self._lock:
            if not self.call or self.call.mac != mac:
                raise SipError("nessuna videochiamata attiva")
            await self._send(self.call, NEXT_CAMERA)
            if self.call.panel is not None:
                self.call.panel = STAIRS if self.call.panel == MAIN else MAIN
            self._emit("view", mac)

    async def open_panel(self, mac: str, panel: int) -> None:
        """Apre il cancello principale o della scala, anche se sta suonando."""
        mac = normalize_mac(mac)
        async with self._lock:
            call, new = await self._select(mac, panel)
            try:
                await self._send(call, DOOR)
                self._emit("opened", mac, {"panel": panel})
                await asyncio.sleep(0.5)
            finally:
                if new:
                    await self._end(call)

    async def open_caller(self, mac: str) -> None:
        """Apre a chi ha suonato (o nella videochiamata aperta rispondendo)."""
        mac = normalize_mac(mac)
        async with self._lock:
            call, new = self.call, False
            if not (call and call.mac == mac and call.panel is None):
                if not (ring := self.ringing(mac)):
                    raise SipError("nessuno sta suonando")
                if call:
                    await self._end(call)
                call, new = await self._start(mac, ring), True
            try:
                await self._send(call, DOOR)
                self._emit("opened", mac, {"panel": None})
                await asyncio.sleep(0.5)
            finally:
                if new:
                    await self._end(call)

    async def open_both(self, mac: str) -> None:
        """Apre il principale e poi la scala, nella stessa chiamata se il modulo la tiene aperta."""
        mac = normalize_mac(mac)
        async with self._lock:
            created, opened = False, []
            try:
                for panel in (MAIN, STAIRS):
                    call, new = await self._select(mac, panel)
                    created = created or new
                    await self._send(call, DOOR)
                    opened.append(panel)
                    self._emit("opened", mac, {"panel": panel})
                await asyncio.sleep(0.5)
            except (SipError, OSError, asyncio.TimeoutError) as err:
                if opened:
                    raise SipError(f"aperto solo il cancello principale: {err}") from err
                raise
            finally:
                if created and self.call:
                    await self._end(self.call)

    async def debug_dtmf(self, mac: str, digit: str) -> None:
        """Invia un tono qualsiasi e lascia aperta la chiamata, per vederne l'effetto."""
        mac = normalize_mac(mac)
        async with self._lock:
            call = self.call
            if call and (call.mac != mac or call.dialog.ended.is_set()):
                await self._end(call)
                call = None
            if not call:
                call = await self._start(mac, self.ringing(mac))
            _LOGGER.info("Debug: invio il tono %s", digit)
            await self._send(call, digit, require_video=False)
            if digit == NEXT_CAMERA and call.panel is not None:
                call.panel = STAIRS if call.panel == MAIN else MAIN
            self._emit("view", mac)

    async def close_view(self) -> None:
        async with self._lock:
            if self.call:
                await self._end(self.call)
