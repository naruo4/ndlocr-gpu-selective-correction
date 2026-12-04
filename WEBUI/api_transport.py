"""Keep GUI calibration credentials on the selected endpoint."""

from pathlib import Path
import runpy
import sys
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


if __name__ == "__main__":
    urllib.request.install_opener(opener())
    script = Path(sys.argv.pop(1))
    sys.path.insert(0, str(script.parent))
    runpy.run_path(str(script), run_name="__main__")
