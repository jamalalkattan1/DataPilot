"""Strict HTTPS self-check for the production start script (2026-11-29). Standard library only (ssl = OpenSSL).

    python -I scripts/ops/https_selfcheck.py --host my-server.example-tailnet.ts.net --port 5443 \
        --cafile instance/tls/datapilot-local-root-ca.crt [--path /api/health]

Trusts ONLY the given root certificate (no system roots), requires a valid chain (CERT_REQUIRED) and the exact hostname
(check_hostname), then requests the path and requires HTTP 200. Nothing is disabled or relaxed: no insecure mode, no revocation
bypass (OpenSSL does not do online revocation checks; Caddy's private CA has no revocation service).
Exit codes: 0 = verified and healthy, 2 = TLS verification failed, 3 = HTTP check failed, 4 = connection error, 5 = bad arguments.
Prints one line describing the result; never prints or reads any private key."""
import argparse
import http.client
import os
import socket
import ssl
import sys


def main() -> int:
    ap = argparse.ArgumentParser(description="Strict HTTPS self-check (trusts only --cafile).")
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, default=443)
    ap.add_argument("--cafile", required=True)
    ap.add_argument("--path", default="/api/health")
    ap.add_argument("--timeout", type=float, default=15.0)
    a = ap.parse_args()
    if not os.path.isfile(a.cafile):
        print(f"FAIL: root certificate not found: {a.cafile}")
        return 5
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)      # CERT_REQUIRED and check_hostname are on by default here
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cafile=a.cafile)         # the ONLY trust anchor: no system or user roots are loaded
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    try:
        with socket.create_connection((a.host, a.port), timeout=a.timeout) as raw, ctx.wrap_socket(raw, server_hostname=a.host) as tls:
            cert = tls.getpeercert()
            names = [v for k, v in cert.get("subjectAltName", ()) if k == "DNS"]
            issuer = dict(x[0] for x in cert.get("issuer", ())).get("commonName", "?")
            version = tls.version()
    except ssl.SSLCertVerificationError as e:
        print(f"FAIL: certificate verification failed for {a.host}: {e.verify_message or e}")
        return 2
    except ssl.SSLError as e:
        print(f"FAIL: TLS error with {a.host}:{a.port}: {e}")
        return 2
    except OSError as e:
        print(f"FAIL: cannot connect to {a.host}:{a.port}: {e}")
        return 4
    try:
        conn = http.client.HTTPSConnection(a.host, a.port, context=ctx, timeout=a.timeout)
        conn.request("GET", a.path)
        resp = conn.getresponse()
        resp.read()
        conn.close()
    except ssl.SSLError as e:
        print(f"FAIL: TLS error during the request: {e}")
        return 2
    except OSError as e:
        print(f"FAIL: request error: {e}")
        return 4
    if resp.status != 200:
        print(f"FAIL: GET {a.path} returned HTTP {resp.status}")
        return 3
    print(f"OK: {version}, certificate for {', '.join(names)} issued by '{issuer}', verified against {os.path.basename(a.cafile)} only; "
          f"GET {a.path} -> 200")
    return 0


if __name__ == "__main__":
    sys.exit(main())
