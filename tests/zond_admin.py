"""Admin requests to an isolated Zond test daemon."""

import json
import socket


def admin_request(runtime, body):
    with socket.socket(socket.AF_UNIX) as client, client.makefile("rb") as stream:
        client.settimeout(5)
        client.connect(str(runtime / "admin.sock"))
        client.sendall(b'{"handshake":1,"protocols":[4,2],"capabilities":[]}\n')
        reply = json.loads(stream.readline())
        assert reply["protocol"] in (4, 2), reply
        client.sendall((json.dumps({"version": 1, "id": 1, "body": body}) + "\n").encode())
        return json.loads(stream.readline())["body"]
