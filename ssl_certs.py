"""Make HTTPS work on hosts whose Python has no CA certificates (Wasmer).

Import this before aiohttp/discord: aiohttp builds its verified SSL context when it is
imported, so the certificate bundle has to be in place first. If aiohttp was already
imported, certifi's certificates are added to its existing contexts as well.
"""
import os
import sys

try:
    import certifi

    _CA = certifi.where()
    os.environ.setdefault("SSL_CERT_FILE", _CA)

    _aio = sys.modules.get("aiohttp.connector")
    if _aio is not None:
        for _name in dir(_aio):
            _ctx = getattr(_aio, _name, None)
            if _name.startswith("_SSL_CONTEXT") and hasattr(_ctx, "load_verify_locations"):
                try:
                    _ctx.load_verify_locations(cafile=_CA)
                except Exception:
                    pass
except Exception:  # certifi missing: leave the host's defaults alone
    pass
