#!/usr/bin/env python3
"""
Emulator backendu Rovio Cloud dla "The Croods" (Stone 1.3.1) - stdlib only.
Uruchomienie:
  sudo python3 croods_server_emulator.py --https 443 --http 80 --cert cert.pem --key key.pem
"""
import argparse
import base64
import hashlib
import json
import os
import ssl
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# Kody kolorow ANSI dla terminala
C_RESET  = "\033[0m"
C_HTTPS  = "\033[92m"  # Zielony dla HTTPS (TLS)
C_HTTP   = "\033[93m"  # Zolty dla HTTP (bez TLS)
C_ERR    = "\033[91m"  # Czerwony dla bledow (4xx / 5xx)
C_INFO   = "\033[96m"  # Cyjan dla naglowkow / informacji

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "croods_data")
RAW = os.path.join(DATA, "raw")
STORE = os.path.join(DATA, "storage")
ASSETS = os.path.join(DATA, "assets")
for d in (DATA, RAW, STORE, ASSETS):
    os.makedirs(d, exist_ok=True)

SERVICE_IDS = [
    "time", "cloud", "identity", "identityLevel2", "storage",
    "assets", "wallet3", "catalog3", "analytics", "friends",
    "profile", "sync", "push", "payment"
]

BASE = "https://cloud.rovio.com"
CDN_BASE = "https://cloud.rovio.com"

_lock = threading.Lock()
_tokens = {}
_counter = [0]


def ensure_default_assets():
    """Tworzy minimalne poprawne pliki sterujace, jesli ich brakuje lub sa puste."""
    defaults = {
        "version_check": b"131",
        "config": b"{}",
        "alerts": b"{}",
        "IAP": b"{}",
    }
    for fname, content in defaults.items():
        fpath = os.path.join(ASSETS, fname)
        if not os.path.isfile(fpath) or os.path.getsize(fpath) == 0:
            with open(fpath, "wb") as f:
                f.write(content)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def show_body(b):
    """Wypisuje cala zawartosc bez zadnego skracania."""
    if not b:
        return "<empty>"
    try:
        t = b.decode("utf-8")
        if t.isprintable() or "\n" in t:
            return t
    except UnicodeDecodeError:
        pass
    return "<%d bytes binary> hex=%s" % (len(b), b.hex())


def services_doc(base):
    out = []
    for sid in SERVICE_IDS:
        url = "%s/%s/" % (base.rstrip("/"), sid)
        out.append({
            "name": sid,
            "url": url,
            "parameters": {}
        })
    return {"services": out}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CloudEmu/0.4"

    def log_message(self, *a):
        pass

    def _is_https(self):
        return isinstance(self.connection, ssl.SSLSocket)

    def _proto_color(self):
        return C_HTTPS if self._is_https() else C_HTTP

    def _proto_tag(self):
        if self._is_https():
            return f"{C_HTTPS}[HTTPS]{C_RESET}"
        return f"{C_HTTP}[HTTP]{C_RESET}"

    def _read(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            return self.rfile.read(n)
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            data = b""
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                size = int(line, 16)
                if size == 0:
                    self.rfile.readline()
                    break
                data += self.rfile.read(size)
                self.rfile.readline()
            return data
        return b""

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        if body or code != 204:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True

        status_color = C_ERR if code >= 400 else self._proto_color()
        log(f"  {self._proto_tag()} <-- {status_color}{code} {ctype}{C_RESET} |\n{show_body(body)}")

    def handle_any(self):
        body = self._read()
        host = self.headers.get("Host", "?")
        proto = "https" if self._is_https() else "http"
        p_color = self._proto_color()
        full = f"{p_color}{proto}://{host}{self.path}{C_RESET}"

        with _lock:
            _counter[0] += 1
            n = _counter[0]

        log("=" * 70)
        log(f"#{n} {self._proto_tag()} {p_color}{self.command}{C_RESET} {full}")
        for k, v in self.headers.items():
            log(f"  {k}: {v}")
        log("  BODY: " + show_body(body))

        if body:
            raw_fn = "%05d_%s_%s_%s.bin" % (n, proto.upper(), self.command, self.path.strip("/").replace("/", "_")[:50])
            with open(os.path.join(RAW, raw_fn), "wb") as f:
                f.write(body)
        try:
            self.route(body)
        except Exception as e:
            log(f"  {C_ERR}!! blad routingu: {repr(e)}{C_RESET}")
            self._send(500, {"error": str(e)})

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = handle_any

    def route(self, body):
        path = self.path.split("?", 1)[0]
        base = BASE if BASE else "https://%s" % self.headers.get("Host", "cloud.rovio.com")

        # 1. Identity level 1 login
        if path.startswith("/identity/2.0/access") and self.command == "POST":
            try:
                req = json.loads(body or b"{}")
            except ValueError:
                req = {}
            tok = uuid.uuid4().hex
            _tokens[tok] = req.get("clientId", "")
            log(f"  {C_INFO}login clientId={req.get('clientId')} installationId={req.get('installationId')}{C_RESET}")
            return self._send(200, {"accessToken": tok, "refreshToken": uuid.uuid4().hex, "expiresIn": 86400})

        # 2. Identity level 2
        if ("/identityLevel2" in path or "/identity/2.0/level2" in path) and self.command == "POST":
            tok = uuid.uuid4().hex
            return self._send(200, {"accessToken": tok, "refreshToken": uuid.uuid4().hex, "expiresIn": 86400})

        if path.endswith("/profile/own") and self.command == "GET":
            return self._send(200, {
                "accountId": "1000000000000001",
                "abid": "1000000000000001",
                "email": "player@local.test",
                "isConfirmed": True,
                "phoneNumber": "",
                "personal": {},
                "facebook": {}
            })

        # 3. Konfiguracja uslug (klucze z binarki: name, url, parameters)
        if path.startswith("/identity/2.0/config"):
            return self._send(200, services_doc(base))

        # 4. Czas serwera
        if path.rstrip("/").endswith("time") and self.command == "GET":
            return self._send(200, {"time": int(time.time())})

        # 5. Zapis i odczyt stanu gry (/storage/state -> klucze: result, accountId, states, key, value, hash)
        if "/storage/state" in path:
            qs = parse_qs(urlparse(self.path).query)
            save_key = qs.get("key", ["stone_save_23"])[0]
            safe_key = save_key.replace("/", "_").replace("[", "").replace("]", "")
            save_file = os.path.join(STORE, f"{safe_key}.json")

            if self.command in ("POST", "PUT"):
                state_hash = hashlib.md5(body).hexdigest()
                try:
                    val_str = body.decode("utf-8")
                    is_b64 = False
                except UnicodeDecodeError:
                    val_str = base64.b64encode(body).decode("ascii")
                    is_b64 = True

                save_record = {
                    "accountId": "1000000000000001",
                    "key": save_key,
                    "value": val_str,
                    "is_b64": is_b64,
                    "hash": state_hash
                }
                with open(save_file, "w", encoding="utf-8") as f:
                    json.dump(save_record, f)
                log(f"  {C_INFO}[STORAGE SAVE] key={save_key} hash={state_hash} len={len(body)}{C_RESET}")
                return self._send(200, {
                    "result": "OK",
                    "states": [{
                        "accountId": "1000000000000001",
                        "key": save_key,
                        "hash": state_hash
                    }]
                })

            if self.command == "GET":
                if os.path.isfile(save_file):
                    with open(save_file, "r", encoding="utf-8") as f:
                        rec = json.load(f)
                    return self._send(200, {
                        "states": [{
                            "accountId": rec["accountId"],
                            "key": rec["key"],
                            "value": rec["value"],
                            "hash": rec["hash"]
                        }]
                    })
                return self._send(204, b"")

        # 6. Pobieranie konkretnego pliku assetu (/assets/file/<nazwa>)
        if path.startswith("/assets/file/") and self.command == "GET":
            name = os.path.basename(path)
            fn = os.path.join(ASSETS, name)
            if os.path.isfile(fn):
                with open(fn, "rb") as f:
                    data = f.read()
                ctype = "text/csv; charset=utf-8" if name.endswith(".csv") else "application/octet-stream"
                return self._send(200, data, ctype)
            log(f"  {C_ERR}[BRAK PLIKU ASSETU] {fn}{C_RESET}")
            return self._send(404, {"error": "file not found", "name": name})
                
            if "/asset" in path and self.command == "GET":
                qs = parse_qs(urlparse(self.path).query)
                names = qs.get("assetNames", [])
                assets_dict = {}
                for name in names:
                    safe_name = os.path.basename(name)
                    fn = os.path.join(ASSETS, safe_name)
                    if not os.path.isfile(fn):
                        with open(fn, "wb") as f:
                            f.write(b"")
                    with open(fn, "rb") as f:
                        raw_data = f.read()
                    md5_hex = hashlib.md5(raw_data).hexdigest()
                    file_url = "%s/assets/file/%s" % (CDN_BASE.rstrip("/"), safe_name)
                    assets_dict[safe_name] = {
                        "hash": md5_hex,
                        "cdnURL": file_url
                    }
                return self._send(200, {"assets": assets_dict})

def main():
    global BASE, CDN_BASE
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", type=int, default=80, help="port HTTP (bez TLS, domyslnie 80)")
    ap.add_argument("--https", type=int, default=443, help="port HTTPS (domyslnie 443)")
    ap.add_argument("--cert", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--public-base", default="https://cloud.rovio.com")
    ap.add_argument("--cdn-base", default="https://cloud.rovio.com",
                    help="baza URL dla pobierania plikow assetow (domyslnie https://cloud.rovio.com)")
    a = ap.parse_args()
    BASE = a.public_base
    CDN_BASE = a.cdn_base

    ensure_default_assets()

    servers = []
    if a.http:
        s_http = ThreadingHTTPServer((a.bind, a.http), H)
        s_http.request_queue_size = 64
        servers.append(s_http)
        log(f"{C_HTTP}[HTTP]{C_RESET}  nasluchuje na {a.bind}:{a.http}")

    if a.https:
        if not (a.cert and a.key):
            sys.exit("--https wymaga --cert i --key")
        s_https = ThreadingHTTPServer((a.bind, a.https), H)
        s_https.request_queue_size = 64
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(a.cert, a.key)
        s_https.socket = ctx.wrap_socket(s_https.socket, server_side=True)
        servers.append(s_https)
        log(f"{C_HTTPS}[HTTPS]{C_RESET} nasluchuje na {a.bind}:{a.https}")

    log(f"{C_INFO}Katalog danych:{C_RESET} {DATA}")
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
