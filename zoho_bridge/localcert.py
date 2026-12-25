"""TLS certificates for the localhost bridge.

Two rules this file exists to enforce:

1. **A leaf signed by a local CA, never a self-signed leaf.** NSS-based clients
   (Thunderbird, Firefox) reject a self-signed certificate carrying
   `basicConstraints CA:TRUE` when it is presented as the end-entity cert, with
   `MOZILLA_PKIX_ERROR_CA_CERT_USED_AS_END_ENTITY`; dropping CA:TRUE instead
   breaks validators that want a root. CA + leaf satisfies both, and trusting
   the CA (not the leaf) survives reissuing the leaf.

2. **A recipe change must actually apply.** A "generate if the files exist"
   helper keeps serving an old certificate forever once the generator changes,
   so the pair is stamped with a recipe version and regenerated when that
   version no longer matches. This is how a self-signed CA:TRUE leaf survived
   long after the generator was fixed.

`mkcert` is preferred when present (it manages the CA and its trust store);
otherwise a CA + leaf pair is built with openssl directly.
"""
import os
import shutil
import ssl
import subprocess

# Bump whenever the generated output must change (extensions, CA+leaf shape, …).
CERT_RECIPE = "3"
_MARKER = "cert-recipe"
_HOSTS = ["localhost", "127.0.0.1"]


def _dir(path):
    return os.path.dirname(path) or "."


def _marker(cert_path):
    return os.path.join(_dir(cert_path), _MARKER)


def _recipe_current(cert_path):
    try:
        with open(_marker(cert_path)) as fh:
            return fh.read().strip() == CERT_RECIPE
    except OSError:
        return False


def _stamp(cert_path):
    try:
        with open(_marker(cert_path), "w") as fh:
            fh.write(CERT_RECIPE + "\n")
    except OSError:
        pass


def ca_path(cert_path):
    """The CA that issued this leaf, when we generated the pair ourselves.

    This — not the leaf — is what belongs in a trust store.
    """
    return os.path.join(_dir(cert_path), "ca.pem")


def ensure_cert(key_path, cert_path, days=3650):
    """Return (key, cert), regenerating when missing or produced by an older
    recipe. Safe to call on every start."""
    if (os.path.exists(key_path) and os.path.exists(cert_path)
            and _recipe_current(cert_path)):
        return key_path, cert_path
    os.makedirs(_dir(cert_path), exist_ok=True)
    if shutil.which("mkcert"):
        _with_mkcert(key_path, cert_path)
    else:
        _with_openssl(key_path, cert_path, days)
    os.chmod(key_path, 0o600)
    _stamp(cert_path)
    return key_path, cert_path


def _with_mkcert(key_path, cert_path):
    """mkcert keeps its CA in its own CAROOT and can install it into the system
    trust store (`mkcert -install`, which needs a real terminal). Reissuing a
    leaf reuses that CA, so existing trust keeps working."""
    subprocess.run(["mkcert", "-key-file", key_path, "-cert-file", cert_path]
                   + _HOSTS, check=True, capture_output=True)


def _with_openssl(key_path, cert_path, days):
    """Build a local CA and sign a leaf with it."""
    d = _dir(cert_path)
    ca_key, ca_crt = os.path.join(d, "ca-key.pem"), os.path.join(d, "ca.pem")
    if not (os.path.exists(ca_key) and os.path.exists(ca_crt)):
        cnf = os.path.join(d, "ca.cnf")
        with open(cnf, "w") as fh:
            fh.write("[req]\ndistinguished_name=dn\nx509_extensions=v3_ca\n"
                     "prompt=no\n"
                     "[dn]\nCN=zoho-bridge local CA\n"
                     "[v3_ca]\nbasicConstraints=critical,CA:TRUE\n"
                     "keyUsage=critical,keyCertSign,cRLSign\n")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", str(days), "-config", cnf,
                        "-keyout", ca_key, "-out", ca_crt],
                       check=True, capture_output=True)
        os.chmod(ca_key, 0o600)

    cnf = os.path.join(d, "localhost.cnf")
    san = ",".join(("IP:" if h[0].isdigit() else "DNS:") + h for h in _HOSTS)
    with open(cnf, "w") as fh:
        fh.write("[req]\ndistinguished_name=dn\nprompt=no\n"
                 "[dn]\nCN=localhost\n"
                 "[ext]\nsubjectAltName=%s\n"
                 "basicConstraints=critical,CA:FALSE\n"
                 "keyUsage=critical,digitalSignature,keyEncipherment\n"
                 "extendedKeyUsage=serverAuth\n"
                 "subjectKeyIdentifier=hash\n"
                 "authorityKeyIdentifier=keyid\n" % san)
    csr = os.path.join(d, "localhost.csr")
    subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-nodes",
                    "-config", cnf, "-keyout", key_path, "-out", csr],
                   check=True, capture_output=True)
    subprocess.run(["openssl", "x509", "-req", "-in", csr,
                    "-CA", ca_crt, "-CAkey", ca_key, "-CAcreateserial",
                    "-days", str(days), "-extfile", cnf, "-extensions", "ext",
                    "-out", cert_path], check=True, capture_output=True)
    try:
        os.remove(csr)
    except OSError:
        pass


def make_ssl_context(cfg):
    """Server-side TLS context for the configured cert."""
    key, crt = ensure_cert(*cfg.cert_paths())
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    return ctx


def macos_trust_hint(cert_path):
    """Trust guidance. The CA is what gets trusted, never the leaf."""
    ca = ca_path(cert_path)
    use_mkcert = bool(shutil.which("mkcert")) and not os.path.exists(ca)
    return (
        "Trust the CA, not the leaf:\n"
        "  macOS (Outlook for Mac, Apple Mail, Safari):\n"
        "    %s\n"
        "  Thunderbird keeps its OWN store and ignores macOS trust — import the\n"
        "  CA under Preferences > Privacy & Security > Certificates > Authorities\n"
        "  (tick \"trust this CA to identify websites\").\n"
        "  Verify: security verify-cert -c %s\n"
        "Outlook for Mac has no 'continue anyway' prompt, so trust is mandatory."
        % ("mkcert -install   # creates and trusts the local CA in one step"
           if use_mkcert else
           "sudo security add-trusted-cert -d -r trustRoot "
           "-k /Library/Keychains/System.keychain %s" % ca,
           cert_path))
