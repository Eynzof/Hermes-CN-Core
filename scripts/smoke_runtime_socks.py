"""P-225: check SOCKS modules, metadata and lazy transports without opening connections."""
from importlib.metadata import version

import httpx
import httpx2
import requests
import socks
import socksio
import urllib3.contrib.socks


def main() -> None:
    for name, module in (("socksio", socksio), ("PySocks", socks), ("urllib3", urllib3)):
        if version(name) != module.__version__:
            raise RuntimeError(f"{name} code and distribution metadata do not match")
        print(f"{name} {module.__version__}")
    # Exercise optional backends loaded only when a SOCKS route is selected.
    socksio.SOCKS5Connection()
    with requests.Session() as session:
        adapter = session.get_adapter("https://example.invalid")
        for scheme in ("socks5", "socks5h"):
            proxy = f"{scheme}://127.0.0.1:1080"
            with httpx.HTTPTransport(proxy=proxy), httpx2.HTTPTransport(proxy=proxy):
                manager = adapter.proxy_manager_for(proxy)
                if not isinstance(manager, urllib3.contrib.socks.SOCKSProxyManager):
                    raise RuntimeError(f"Requests did not select SOCKS for {scheme}")
    print("SOCKS transports OK")


if __name__ == "__main__":
    main()
