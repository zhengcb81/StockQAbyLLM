"""Test-only TLS material for the loopback provider.

A self-signed certificate for ``127.0.0.1`` and ``localhost`` and its key, kept
as text so the fixture is tracked: ``.gitignore`` excludes every certificate
extension, and an untracked fixture would silently disappear from CI. The
material is disposable, protects nothing, and is only ever served by a socket
bound to ``127.0.0.1`` inside the test process.
"""

from __future__ import annotations

CERT_PEM = """\
-----BEGIN CERTIFICATE-----
MIIBmDCCAT2gAwIBAgIUPC4DujQF+z9Hy+7bv8XK/AQ16sowCgYIKoZIzj0EAwIw
KzEpMCcGA1UEAwwgU3RvY2tRQSBvZmZsaW5lIGxvb3BiYWNrIGZpeHR1cmUwHhcN
MjYxMjA3MTYxMTIwWhcNNDYxMjAzMTYxMTIwWjArMSkwJwYDVQQDDCBTdG9ja1FB
IG9mZmxpbmUgbG9vcGJhY2sgZml4dHVyZTBZMBMGByqGSM49AgEGCCqGSM49AwEH
A0IABM3FZPBUSwC8+PB8+lBsgBbUT75SQ7ge4C5zmQBr7viXOGH0QrBaXj5wpkrX
QUIuf1tQRXkqXqEStl4Vz9Qmxk6jPzA9MA8GA1UdEwEB/wQFMAMBAf8wGgYDVR0R
BBMwEYIJbG9jYWxob3N0hwR/AAABMA4GA1UdDwEB/wQEAwIBhjAKBggqhkjOPQQD
AgNJADBGAiEA4SsbXlt/OorKpiVePycZlFU1e8689oVTjuLAe8Cn1v8CIQC1X/HQ
igMeW2eeltbWXok9H143e20U2VvrYoYhn+Tfpg==
-----END CERTIFICATE-----
"""

KEY_PEM = """\
-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgVEH80mdHWAP7yrG9
e7vUU0Io3kleuvB+4Rt1Fh1cOauhRANCAATNxWTwVEsAvPjwfPpQbIAW1E++UkO4
HuAuc5kAa+74lzhh9EKwWl4+cKZK10FCLn9bUEV5Kl6hErZeFc/UJsZO
-----END PRIVATE KEY-----
"""

__all__ = ["CERT_PEM", "KEY_PEM"]
