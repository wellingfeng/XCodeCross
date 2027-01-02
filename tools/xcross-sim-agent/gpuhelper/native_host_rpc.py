#!/usr/bin/env python3
import base64
import json
import socket
import sys


def main():
    port = int(sys.argv[1])
    req = base64.b64decode(sys.argv[2]).decode("utf-8")
    timeout = float(sys.argv[3]) if len(sys.argv) > 3 else 120.0
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        s.settimeout(timeout)
        s.sendall(req.encode("utf-8") + b"\n")
        buf = bytearray()
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
    finally:
        s.close()
    line = bytes(buf).split(b"\n")[0].decode("utf-8", "replace")
    json.loads(line)
    sys.stdout.write(line + "\n")


if __name__ == "__main__":
    main()
