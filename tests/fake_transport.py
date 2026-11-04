"""Run one script with the network replaced by a fake transport. test_second_opinion.py starts this as a child process.

Before the script loads, urllib.request.urlopen is replaced by a fake that records each request and serves a canned
reply, and socket connect and create_connection are blocked, so anything that slips past the fake raises instead of
dialling out. No case reaches a vendor and no case costs money.

Usage: python fake_transport.py <spec.json>
"""
import io
import json
import os
import pathlib
import runpy
import socket
import sys
import urllib.error
import urllib.request


def rows(path):
    if not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8") as fh:
        return sum(1 for line in fh if line.strip())


class FakeResp:
    def __init__(self, data=b"", lines=()):
        self.data, self.lines = data, list(lines)

    def read(self):
        return self.data

    def __iter__(self):
        return iter(self.lines)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def main(spec_path):
    with open(spec_path, encoding="utf-8") as fh:
        spec = json.load(fh)

    def blocked(*a, **k):
        raise RuntimeError("network blocked by the test fake transport")
    socket.socket.connect = blocked
    socket.create_connection = blocked

    def fake_urlopen(req, timeout=None, **kw):
        url = getattr(req, "full_url", str(req))
        data = getattr(req, "data", None)
        headers = {k.lower(): v for k, v in req.header_items()}
        with open(spec["calls_file"], "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"url": url, "timeout": timeout, "headers": headers,
                                 "body": json.loads(data.decode("utf-8")) if data else None}) + "\n")
        for rep in spec["replies"]:
            if rep["match"] in url:
                break
        else:
            raise RuntimeError("no fake reply for " + url)
        if rep["kind"] == "http_error":
            raise urllib.error.HTTPError(url, rep["code"], "fake", {}, io.BytesIO(rep["body"].encode()))
        if rep["kind"] == "sse":
            return FakeResp(lines=[("data: " + (c if isinstance(c, str) else json.dumps(c)) + "\n").encode("utf-8")
                                   for c in rep["chunks"]])
        return FakeResp(json.dumps(rep["body"]).encode("utf-8"))
    urllib.request.urlopen = fake_urlopen

    probe = spec.get("probe")
    if probe:
        class Probe:
            """Records how many usage rows exist at the moment the reply text first reaches stdout."""
            def __init__(self, inner):
                self.inner, self.done = inner, False

            def write(self, s):
                if not self.done and probe["sentinel"] in s:
                    self.done = True
                    with open(probe["marker"], "w", encoding="utf-8") as fh:
                        fh.write(str(rows(probe["log"])))
                return self.inner.write(s)

            def __getattr__(self, name):
                return getattr(self.inner, name)
        sys.stdout = Probe(sys.stdout)

    write_probe = spec.get("write_probe")
    if write_probe:
        orig = pathlib.Path.write_text
        want = os.path.normcase(os.path.abspath(write_probe["target"]))

        def write_text(self, *a, **k):
            if os.path.normcase(os.path.abspath(str(self))) == want:
                with open(write_probe["marker"], "w", encoding="utf-8") as fh:
                    fh.write(str(rows(write_probe["log"])))
            return orig(self, *a, **k)
        pathlib.Path.write_text = write_text

    if spec.get("stdin") is not None:
        sys.stdin = io.StringIO(spec["stdin"])
    sys.argv = [spec["target"]] + spec["argv"]
    runpy.run_path(spec["target"], run_name="__main__")


if __name__ == "__main__":
    main(sys.argv[1])
