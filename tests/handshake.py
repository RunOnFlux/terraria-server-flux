#!/usr/bin/env python3
"""What a server answers to a client's hello: handshake.py <host> <port> <protocol>

Prints `accepted` (no password), `password` (asks for one) or `refused` (another version).
"""
import socket
import struct
import sys


def handshake(host, port, protocol, timeout=10):
    hello = f'Terraria{protocol}'.encode()
    body = bytes([1, len(hello)]) + hello
    with socket.create_connection((host, port), timeout) as sock:
        sock.sendall(struct.pack('<H', len(body) + 2) + body)
        buffer = b''
        while True:
            data = sock.recv(4096)
            if not data:
                return 'closed'
            buffer += data
            while len(buffer) >= 3 and len(buffer) >= struct.unpack('<H', buffer[:2])[0]:
                kind, buffer = buffer[2], buffer[struct.unpack('<H', buffer[:2])[0]:]
                answer = {2: 'refused', 3: 'accepted', 37: 'password'}.get(kind)
                if answer:
                    return answer


if __name__ == '__main__':
    print(handshake(sys.argv[1], int(sys.argv[2]), int(sys.argv[3])))
