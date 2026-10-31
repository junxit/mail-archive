"""A scripted IMAP server behind real TLS on 127.0.0.1, and throwaway certificates for it.

``connect()`` insists on verified TLS, which the fake socket in ``tests/scripted_imap.py`` can't
give. :class:`TlsImapServer` runs the same script on a real socket, in a thread, with TLS from
the first byte or after STARTTLS, and notes when TLS began. :func:`make_certificates` makes a
CA and two server certificates with ``openssl``; tests that use them are skipped without it.

    server = TlsImapServer(certificates.server, starttls=True)
    connect("127.0.0.1", server.port, tls="starttls", login=..., ssl_context=...)
    assert "LOGIN" in server.script.commands[server.tls_from :]
"""

import contextlib
import secrets
import shutil
import socket
import ssl
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from tests.scripted_imap import ScriptedServer

_CONFIG = """\
[req]
distinguished_name = dn
prompt = no

[dn]
CN = mail-archive test CA

[ca]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash

[server]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = {names}
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""


@dataclass(frozen=True)
class Certificates:
    """A test CA, and certificates it signed.

    Attributes:
        ca: The CA's certificate, for the client to trust.
        server: The certificate and key for 127.0.0.1 and localhost.
        wrong_host: The certificate and key for another host name.
    """

    ca: Path
    server: tuple[Path, Path]
    wrong_host: tuple[Path, Path]


def make_certificates(directory: Path) -> Certificates:
    """Make a CA and two server certificates, valid for a day.

    Args:
        directory: Where to write them.

    Returns:
        Their paths.

    Raises:
        FileNotFoundError: If ``openssl`` isn't on PATH.
        subprocess.CalledProcessError: If it fails.
    """
    openssl = shutil.which("openssl")
    if openssl is None:
        raise FileNotFoundError("openssl")

    def run(config: Path, *args: str | Path) -> None:
        # openssl from PATH, with arguments these tests choose.
        subprocess.run(  # noqa: S603
            [openssl, *args, "-config" if args[0] == "req" else "-extfile", config],
            check=True,
            capture_output=True,
            timeout=60,
        )

    ca_config = directory / "ca.cnf"
    ca_config.write_text(_CONFIG.format(names="DNS:unused.test"))
    ca, ca_key = directory / "ca.crt", directory / "ca.key"
    run(
        ca_config, "req", "-x509", "-new", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-extensions", "ca", "-keyout", ca_key, "-out", ca,
    )  # fmt: skip
    signed = {}
    for name, names in (("server", "DNS:localhost, IP:127.0.0.1"), ("wrong", "DNS:elsewhere.test")):
        config = directory / f"{name}.cnf"
        config.write_text(_CONFIG.format(names=names))
        key, request, certificate = (
            directory / f"{name}.{suffix}" for suffix in "key csr crt".split()
        )
        run(
            config, "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=test server",
            "-keyout", key, "-out", request,
        )  # fmt: skip
        run(
            config, "x509", "-req", "-in", request, "-CA", ca, "-CAkey", ca_key,
            "-set_serial", f"0x{secrets.token_hex(8)}", "-days", "1", "-extensions", "server",
            "-out", certificate,
        )  # fmt: skip
        signed[name] = (certificate, key)
    return Certificates(ca=ca, server=signed["server"], wrong_host=signed["wrong"])


class TlsImapServer:
    """A :class:`ScriptedServer` on a real socket with TLS, serving one connection in a thread.

    Attributes:
        script: The scripted server, which records what the client sent.
        port: The port it listens on, on 127.0.0.1.
        tls_from: How many commands the script had read when TLS began: 0 for TLS from the
            first byte, None if TLS never began.
    """

    def __init__(
        self,
        certificate: tuple[Path, Path],
        *,
        starttls: bool = False,
        script: ScriptedServer | None = None,
    ) -> None:
        """Start listening.

        Args:
            certificate: The certificate and key to present.
            starttls: Speak plain text until STARTTLS, rather than TLS from the start.
            script: The scripted server to put behind it, or a new one.
        """
        self.script = ScriptedServer() if script is None else script
        self.tls_from: int | None = None
        self._starttls = starttls
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(*certificate)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop listening, and wait for the connection to end."""
        self._listener.close()
        self._thread.join(timeout=15)

    def _serve(self) -> None:
        """Serve one connection, bridging it to the script."""
        try:
            connection, _ = self._listener.accept()
        except OSError:
            return
        try:
            connection.settimeout(10)
            if not self._starttls:
                connection = self._context.wrap_socket(connection, server_side=True)
                self.tls_from = 0
            connection.sendall(self.script.recv(1 << 20))
            while data := connection.recv(1 << 16):
                self.script.sendall(data)
                if reply := self.script.recv(1 << 24):
                    connection.sendall(reply)
                if self.tls_from is None and self.script.commands[-1:] == ["STARTTLS"]:
                    connection = self._context.wrap_socket(connection, server_side=True)
                    self.tls_from = len(self.script.commands)
        except OSError:
            pass  # The client went away, or refused the certificate.
        finally:
            with contextlib.suppress(OSError):
                connection.close()
