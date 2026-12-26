#!/usr/bin/env python3
"""Prova il protocollo da PC, senza Home Assistant (serve solo `cryptography`).

  python callme_cli.py --user cfwXXXX --ulinphonerc .ulinphonerc list
  python callme_cli.py --user cfwXXXX --ask-password listen
  python callme_cli.py ... open 00:1E:E0:AA:BB:CC [--stairs]
  python callme_cli.py ... snapshot 00:1E:E0:AA:BB:CC foto.jpg [--stairs]
"""
import argparse
import asyncio
import configparser
import getpass
import logging
import ssl
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "urmet_callme"))
from lib.client import MAIN, STAIRS, CallMeClient  # noqa: E402
from lib.sip import SipClient, make_ha1  # noqa: E402


def ha1_from_rc(path: str, user: str) -> str:
    config = configparser.ConfigParser(strict=False, interpolation=None)
    config.read(path)
    for name in config.sections():
        if name.startswith("auth_info") and config[name].get("username") == user:
            return config[name]["ha1"]
    sys.exit(f"utente {user} non trovato in {path}")


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--user", required=True)
    p.add_argument("--ulinphonerc")
    p.add_argument("--ask-password", action="store_true")
    p.add_argument("--domain", default="sip.urmet.com")
    p.add_argument("--cafile", help="es. il rootca.pem dell'app")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("listen")
    o = sub.add_parser("open")
    o.add_argument("mac")
    o.add_argument("--stairs", action="store_true")
    s = sub.add_parser("snapshot")
    s.add_argument("mac")
    s.add_argument("output")
    s.add_argument("--stairs", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)

    if args.ulinphonerc:
        ha1 = ha1_from_rc(args.ulinphonerc, args.user)
    else:
        ha1 = make_ha1(args.user, args.domain, getpass.getpass("Password SIP: "))
    context = ssl.create_default_context(cafile=args.cafile)
    client = CallMeClient(SipClient(args.user, ha1, domain=args.domain, ssl_context=context))
    client.add_listener(lambda event, mac, data: print(event, mac or "", data))
    try:
        await client.start()
        if args.cmd == "list":
            for m in (await client.discover()).values():
                print(f"{m.mac}  {m.name}  ultima persa: {(m.missed_calls or ['-'])[0]}")
        elif args.cmd == "listen":
            print("In ascolto: suona il campanello (Ctrl+C per uscire)")
            await asyncio.Event().wait()
        elif args.cmd == "open":
            await client.open_panel(args.mac, STAIRS if args.stairs else MAIN)
            print("comando accettato dal modulo")
        else:
            await client.view(args.mac, STAIRS if args.stairs else MAIN)
            await asyncio.sleep(6)
            if not (client.call and client.call.frame):
                sys.exit("nessun fotogramma ricevuto")
            Path(args.output).write_bytes(client.call.frame)
            print("salvato", args.output)
    finally:
        await client.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
