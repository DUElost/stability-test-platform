"""One-shot HTTP bridge executed inside the U3 server. No proxy, redirect or supplied address."""

import json
import sys
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlencode


def request(path, body, token):
    headers = {"Origin": "http://server:8000"}
    if path == "/auth/token":
        body = urlencode({"username": "p1-runner", "password": Path("/run/secrets/admin").read_text().strip()})
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    else:
        headers["Authorization"] = "Bearer " + token
        if body is not None:
            body = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
    connection = HTTPConnection("127.0.0.1", 8000, timeout=10)
    try:
        connection.request("GET" if body is None else "POST", "/api/v1" + path, body, headers)
        response = connection.getresponse()
        if response.status not in (200, 201, 202):
            return {"http_error": response.status}
        return json.loads(response.read())
    finally:
        connection.close()


if __name__ == "__main__":
    print(json.dumps(request(**json.load(sys.stdin))))
