#!/usr/bin/env python3
"""Giro completo contro un finto Flexisip + finto modulo (TLS, digest, SRTP via ffmpeg).

Richiede `cryptography`, `openssl` e `ffmpeg` con libx264.
"""
import asyncio
import json
import re
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "urmet_callme"))
from lib.client import CallMeClient  # noqa: E402
from lib.cloud import _STATIC_KEY, parse_sip_data  # noqa: E402
from lib.media import SUITE, new_key, parse_sdp  # noqa: E402
from lib.sip import AuthError, SipClient, build, make_ha1, md5, read_message  # noqa: E402

USER, PASSWORD, DOMAIN = "cfwTEST", "segreta", "sip.urmet.com"
MAC, MACU = "00:1E:E0:AA:BB:CC", "00_1E_E0_AA_BB_CC"
HA1 = make_ha1(USER, DOMAIN, PASSWORD)
log, acks, events = [], [], []


class Server:
    writer = None
    ffmpeg = None

    async def handle(self, reader, writer):
        self.writer = writer
        try:
            while True:
                msg = await read_message(reader)
                await self.on(msg)
        except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError):
            pass

    def send(self, data):
        self.writer.write(data)

    def reply(self, req, status, extra=(), body=b"", tag="srv"):
        to = req.header("to")
        if ";tag=" not in to:
            to += f";tag={tag}"
        via = req.header("via").replace(";rport", ";rport=40000;received=203.0.113.5")
        self.send(build(f"SIP/2.0 {status} X", [
            ("Via", via), ("From", req.header("from")), ("To", to),
            ("Call-ID", req.header("call-id")), ("CSeq", req.header("cseq")), *extra], body))

    async def on(self, m):
        if m.is_response:
            log.append(("resp", m.status, m.header("cseq"), m.body.decode()))
            return
        method = m.method
        if method == "ACK":
            acks.append(m)
            return
        auth = m.header("authorization") or m.header("proxy-authorization")
        if method in ("REGISTER", "INVITE") and not auth:
            code, name = (401, "WWW") if method == "REGISTER" else (407, "Proxy")
            return self.reply(m, code, [(f"{name}-Authenticate",
                              f'Digest realm="{DOMAIN}", nonce="abc", opaque="o", algorithm=MD5, qop="auth"')])
        if auth:
            p = {k: a or b for k, a, b in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]+))', auth)}
            want = md5(f"{HA1}:abc:{p['nc']}:{p['cnonce']}:auth:{md5(method + ':' + p['uri'])}")
            if want != p["response"]:
                return self.reply(m, 401, [("WWW-Authenticate", f'Digest realm="{DOMAIN}", nonce="abc", qop="auth"')])
        log.append(("req", method, m.start, m.body.decode(errors="replace"), m))
        if method == "MESSAGE":
            self.reply(m, 200)
            rid = json.loads(m.body)["id"]
            body = json.dumps({"id": rid, "type": "introduction_resp", "mac": MAC, "name": "Citofono",
                               "missed_calls": [{"time": "2026-12-01 10:00:00"}]}).encode()
            self.send(build(f"MESSAGE sip:{USER}@x SIP/2.0", [
                ("Via", "SIP/2.0/TLS fake;branch=z9hG4bK.m1"), ("From", f"<sip:{MACU}@{DOMAIN}>;tag=a"),
                ("To", f"<sip:{USER}@{DOMAIN}>"), ("Call-ID", "msg1"), ("CSeq", "1 MESSAGE"),
                ("Content-Type", "text/plain")], body))
        elif method == "INVITE":
            self.reply(m, 100)
            video = next(x for x in parse_sdp(m.body.decode()) if x.kind == "video")
            key = new_key()
            sdp = (f"v=0\r\no=m 1 1 IN IP4 127.0.0.1\r\ns=Talk\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                   f"m=audio 9 RTP/SAVP 8\r\na=crypto:1 {SUITE} inline:{new_key()}\r\n"
                   f"m=video 9 RTP/SAVP 97\r\na=rtpmap:97 H264/90000\r\na=crypto:1 {SUITE} inline:{key}\r\n")
            self.reply(m, 200, [("Contact", f"<sip:{MACU}@192.0.2.1:5000;transport=tls>"),
                                ("Record-Route", "<sips:a.example;lr>, <sip:b.example;lr>"),
                                ("Content-Type", "application/sdp")], sdp.encode())
            self.ffmpeg = subprocess.Popen(
                ["ffmpeg", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10",
                 "-t", "8", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "10",
                 "-bsf:v", "dump_extra", "-payload_type", "97", "-f", "rtp",
                 "-srtp_out_suite", SUITE, "-srtp_out_params", key,
                 f"srtp://127.0.0.1:{video.port}?pkt_size=600"], stdout=subprocess.DEVNULL)
        else:
            self.reply(m, 200)

    def ring(self, call_id):
        key = new_key()
        sdp = (f"v=0\r\no=m 1 1 IN IP4 127.0.0.1\r\ns=Talk\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
               f"m=audio 9 RTP/SAVP 0 8 101\r\na=crypto:1 {SUITE} inline:{key}\r\n"
               f"m=video 9 RTP/SAVP 96\r\na=rtpmap:96 H264/90000\r\na=sendonly\r\n"
               f"a=crypto:1 {SUITE} inline:{key}\r\n").encode()
        headers = [("Via", f"SIP/2.0/TLS fake;branch=z9hG4bK.{call_id}"), ("Record-Route", "<sips:a.example;lr>"),
                   ("From", f'"Citofono" <sip:{MACU}@{DOMAIN}>;tag=mod'), ("To", f"<sip:{USER}@{DOMAIN}>"),
                   ("Call-ID", call_id), ("CSeq", "21 INVITE"),
                   ("Contact", f"<sip:{MACU}@192.0.2.1:5000;transport=tls>"),
                   ("Content-Type", "application/sdp")]
        self.send(build(f"INVITE sip:{USER}@x SIP/2.0", headers, sdp))
        return headers


def requests(name):
    return [x for x in log if x[0] == "req" and x[1] == name]


def responses(cseq):
    return [x for x in log if x[0] == "resp" and x[2] == cseq]


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        cert, pkey = f"{tmp}/c.pem", f"{tmp}/k.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", f"/CN={DOMAIN}", "-addext", f"subjectAltName=DNS:{DOMAIN}",
                        "-keyout", pkey, "-out", cert], check=True, capture_output=True)
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(cert, pkey)
        fake = Server()
        server = await asyncio.start_server(fake.handle, "127.0.0.1", 0, ssl=server_ctx)
        port = server.sockets[0].getsockname()[1]
        ctx = ssl.create_default_context(cafile=cert)

        def make(ha1):
            return CallMeClient(SipClient(USER, ha1, host="127.0.0.1", port=port, ssl_context=ctx))

        bad = make("0" * 32)
        try:
            await bad.start(5)
            raise AssertionError("password errata accettata")
        except AuthError:
            print("ok  password errata rifiutata")
        await bad.stop()

        client = make(HA1)
        client.add_listener(lambda e, mac, d: events.append((e, mac, d)))
        await client.start(5)
        assert "203.0.113.5:40000" in client.sip.contact()
        print("ok  registrazione TLS + NAT")

        modules = await client.discover(0.5)
        assert modules[MAC].name == "Citofono"
        print("ok  scoperta moduli")

        # squillo poi annullato (risposto da un telefono)
        h = fake.ring("ring1")
        await asyncio.sleep(0.3)
        assert client.ringing(MAC)
        assert [r[1] for r in responses("21 INVITE")] == [100, 180]
        fake.send(build(f"CANCEL sip:{USER}@x SIP/2.0", [*h[:5], ("CSeq", "21 CANCEL"),
                        ("Reason", 'SIP;cause=200;text="Call completed elsewhere"')]))
        await asyncio.sleep(0.3)
        assert not client.rings and responses("21 INVITE")[-1][1] == 487
        assert ("ring_end", MAC, {"answered_elsewhere": True}) in events
        print("ok  campanello / annullamento")

        # apertura con chiamata uscente
        await client.open(MAC)
        fake.ffmpeg.kill()
        info = requests("INFO")[-1]
        assert info[3] == "Signal=1\r\nDuration=250\r\n" and "192.0.2.1:5000" in info[2]
        assert info[4].all("route") == ["<sip:b.example;lr>", "<sips:a.example;lr>"]
        assert requests("BYE") and acks
        print("ok  apriporta (INVITE, ACK, INFO, BYE)")

        # apertura mentre suona: deve rispondere alla chiamata
        log.clear()
        h = fake.ring("ring2")
        await asyncio.sleep(0.2)
        task = asyncio.create_task(client.open(MAC, "2"))
        await asyncio.sleep(0.3)
        final = responses("21 INVITE")[-1]
        assert final[1] == 200 and "a=recvonly" in final[3] and SUITE in final[3]
        fake.send(build(f"ACK sip:{USER}@x SIP/2.0", [*h[:5], ("CSeq", "21 ACK")]))
        await task
        assert not requests("INVITE") and requests("INFO")[0][3].startswith("Signal=2")
        print("ok  apriporta durante lo squillo")

        # fermo immagine: SRTP cifrato da ffmpeg, decifrato da noi
        image = await client.snapshot(MAC)
        fake.ffmpeg.kill()
        assert image and image[:2] == b"\xff\xd8"
        print(f"ok  fermo immagine ({len(image)} byte JPEG)")

        await client.stop()
        assert requests("REGISTER")[-1][4].header("expires") == "0"
        print("ok  deregistrazione")
        server.close()

    # formato cloud (solo andata e ritorno: non verificabile offline)
    import base64
    plain = json.dumps({"currentSipCredentialsType": "TYPE_AUTOGENERATED", "autogeneratedSipCredentials":
                        {"username": USER, "password": PASSWORD, "realm": DOMAIN}}).encode()
    k = bytes(range(32))
    blob = bytes(b ^ k[i % 32] for i, b in enumerate(plain)) + bytes(a ^ b for a, b in zip(k, _STATIC_KEY))
    assert parse_sip_data(base64.encodebytes(blob).decode()) == (USER, PASSWORD, DOMAIN)
    print("ok  decodifica dati cloud")


asyncio.run(asyncio.wait_for(main(), 90))
