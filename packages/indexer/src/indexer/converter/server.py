"""Office conversion over HTTP on a Unix socket (or a TCP port for development): `POST /convert?from=<kind>&to=<kind>`
with the file as the body answers the converted file.

It runs in a container with no network, no data volume and no secrets (contract 3.6): a document that links to a
file or an address finds neither. The missing network is what guarantees that: LibreOffice still asks for a linked
picture whatever its settings say, so this service is never run with a network. Where its callers cannot share its
socket (development), `--forward` passes their connections on from a process that opens no document. Inside it, one conversion runs at a time, so the only upload on disk is the one
being converted; each gets its own directory and a fresh LibreOffice profile that runs no macro and follows no link,
and both are removed afterwards. Standard library only: the image holds nothing else.

Answers: 200 the file; 422 `failed` (LibreOffice made nothing of it); 504 `timeout`; 503 `aborted` (the converter
process was killed, which says nothing about the file); 400/413 a request that is not one.
"""
import argparse
import json
import os
import signal
import socket
import socketserver
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

MAX_INPUT_BYTES = int(os.getenv("CONVERTER_MAX_INPUT_BYTES", str(200 * 1024 * 1024)))
TIMEOUT_SECONDS = float(os.getenv("CONVERTER_TIMEOUT_SECONDS", "180"))
SOFFICE = os.getenv("CONVERTER_SOFFICE", "soffice")

# (source kind, target kind) -> (import filter, export filter). The import filter is named so that a file is never
# read as whatever LibreOffice sniffs it to be (a broken one would come out as a "document" of its bytes).
CONVERSIONS = {
    ("doc", "docx"): ("MS Word 97", "docx:MS Word 2007 XML"),
    ("xls", "xlsx"): ("MS Excel 97", "xlsx:Calc MS Excel 2007 XML"),
    ("ppt", "pptx"): ("MS PowerPoint 97", "pptx:Impress MS PowerPoint 2007 XML"),
}

_SETTINGS = {
    "/org.openoffice.Office.Common/Security/Scripting": {
        "DisableMacrosExecution": "true", "MacroSecurityLevel": "3", "BlockUntrustedRefererLinks": "true"},
    "/org.openoffice.Office.Writer/Content/Update": {"Link": "0"},  # never
    "/org.openoffice.Office.Calc/Content/Update": {"Link": "1"},  # never
}
_ONE_AT_A_TIME = threading.Lock()


class ConversionFailed(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status, self.code = status, code


def _profile(folder: Path) -> Path:
    user = folder / "user"
    user.mkdir(parents=True)
    items = "".join(
        f'<item oor:path="{path}">' + "".join(
            f'<prop oor:name="{name}" oor:op="fuse"><value>{value}</value></prop>' for name, value in props.items())
        + "</item>" for path, props in _SETTINGS.items())
    (user / "registrymodifications.xcu").write_text(
        '<?xml version="1.0" encoding="UTF-8"?><oor:items xmlns:oor="http://openoffice.org/2001/registry" '
        'xmlns:xs="http://www.w3.org/2001/XMLSchema" '
        f'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">{items}</oor:items>', encoding="utf-8")
    return folder


def _office_pipes() -> set[Path]:
    return set(Path("/tmp").glob("OSL_PIPE_*"))


def _reap(group: int) -> None:
    """In its container this is process 1: the office processes orphaned by the kill become its children, and an
    unreaped one counts against the process limit for good."""
    while True:
        try:
            os.waitpid(-group, 0)
        except ChildProcessError:
            return


def convert(data: bytes, source: str, target: str) -> bytes:
    """One at a time: the caller holds `_ONE_AT_A_TIME`."""
    import_filter, export_filter = CONVERSIONS[source, target]
    with tempfile.TemporaryDirectory(prefix="convert-") as directory:
        root = Path(directory)
        original = root / f"source.{source}"
        original.write_bytes(data)
        original.chmod(0o400)
        out = root / "out"
        out.mkdir()
        profile = _profile(root / "profile")
        pipes = _office_pipes()
        process = subprocess.Popen(
            [SOFFICE, f"-env:UserInstallation={profile.as_uri()}", "--headless", "--norestore", "--nolockcheck",
             f"--infilter={import_filter}", "--convert-to", export_filter, "--outdir", str(out), str(original)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            env={"PATH": os.environ.get("PATH", ""), "HOME": directory, "TMPDIR": directory, "LANG": "C.UTF-8"})
        try:
            code = process.wait(timeout=TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as error:
            raise ConversionFailed(504, "timeout") from error
        finally:
            try:  # soffice starts children of its own: none outlives the conversion
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait()
            _reap(process.pid)
            for pipe in _office_pipes() - pipes:  # LibreOffice leaves it in /tmp, whatever TMPDIR says
                pipe.unlink(missing_ok=True)
        produced = out / f"source.{target}"
        # the launcher script reports a killed office process as 128 + signal
        if code < 0 or code >= 128:
            raise ConversionFailed(503, "aborted")
        if not produced.is_file() or produced.stat().st_size == 0:
            raise ConversionFailed(422, "failed")
        return produced.read_bytes()


class Handler(BaseHTTPRequestHandler):
    timeout = 60  # seconds a request may stall: it holds the turn while its body is read

    def log_message(self, format, *args):
        pass

    def address_string(self) -> str:
        return "local"

    def _answer(self, status: int, body: bytes, media_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _refuse(self, status: int, code: str) -> None:
        self._answer(status, json.dumps({"code": code}).encode(), "application/json")

    def do_GET(self):
        self._answer(200, b"ok", "text/plain") if self.path == "/health" else self._refuse(404, "unknown")

    def do_POST(self):
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        source, target = query.get("from", [""])[0], query.get("to", [""])[0]
        if parts.path != "/convert" or (source, target) not in CONVERSIONS:
            return self._refuse(400, "unknown")
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_INPUT_BYTES:
            return self._refuse(413, "too_large")
        try:
            with _ONE_AT_A_TIME:  # the body is read in turn: waiting requests hold no upload in memory
                data = self.rfile.read(length)
                if len(data) != length:
                    return self._refuse(400, "incomplete")
                output = convert(data, source, target)
        except ConversionFailed as error:
            return self._refuse(error.status, error.code)
        except Exception:  # noqa: BLE001 - the request is answered; nothing about the file is logged
            return self._refuse(503, "aborted")
        self._answer(200, output, "application/octet-stream")


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class TcpServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads, allow_reuse_address = True, True


def serve(address: str) -> socketserver.BaseServer:
    """`address`: `unix:///path/to.sock` or `http://host:port`."""
    parts = urlsplit(address)
    if parts.scheme == "unix":
        path = Path(parts.path)
        path.unlink(missing_ok=True)
        server = UnixServer(str(path), Handler)
        path.chmod(0o660)
        return server
    return TcpServer((parts.hostname, parts.port), Handler)


def forward(address: str, socket_path: str) -> socketserver.BaseServer:
    """Listen on `address` (`http://host:port`) and pass every connection to the converter's socket, byte for byte."""
    class Relay(socketserver.BaseRequestHandler):
        def handle(self):
            with socket.socket(socket.AF_UNIX) as upstream:
                upstream.connect(socket_path)
                sending = threading.Thread(target=_pipe, args=(self.request, upstream), daemon=True)
                sending.start()
                _pipe(upstream, self.request)

    parts = urlsplit(address)
    return TcpServer((parts.hostname, parts.port), Relay)


def _pipe(source: socket.socket, target: socket.socket) -> None:
    try:
        while chunk := source.recv(1024 * 1024):
            target.sendall(chunk)
        target.shutdown(socket.SHUT_WR)
    except OSError:  # one side went away: the other sees its connection end
        pass


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="office conversion service")
    parser.add_argument("--listen", default=os.getenv("CONVERTER_LISTEN", "unix:///run/converter/converter.sock"))
    parser.add_argument("--forward", metavar="SOCKET", help="only relay --listen to the converter at SOCKET")
    options = parser.parse_args(argv)
    with forward(options.listen, options.forward) if options.forward else serve(options.listen) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
