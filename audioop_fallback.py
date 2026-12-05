"""Stand-in for the `audioop` module where it is missing.

Python 3.13 removed `audioop`. discord.py gets it back from the `audioop-lts`
package, but that package has no Wasmer (WASIX) build, so on Wasmer the installer
falls back to an older discord.py that imports `audioop` directly and crashes.
Importing this module first registers a small pure-Python version of the one
function discord.py uses (`mul`, for voice volume). Where a real `audioop`
exists (Render), it is left untouched.
"""
import sys

try:
    import audioop  # noqa: F401
except ImportError:
    import array
    import types

    _CODES = {1: "b", 2: "h", 4: "i"}

    class error(Exception):
        pass

    def mul(fragment, width, factor):
        if width not in _CODES:
            raise error("Size should be 1, 2 or 4")
        if len(fragment) % width:
            raise error("not a whole number of frames")
        samples = array.array(_CODES[width])
        samples.frombytes(bytes(fragment))
        top = (1 << (8 * width - 1)) - 1
        low = -top - 1
        for i, s in enumerate(samples):
            v = int(s * factor)
            samples[i] = top if v > top else low if v < low else v
        return samples.tobytes()

    _mod = types.ModuleType("audioop")
    _mod.error = error
    _mod.mul = mul
    sys.modules["audioop"] = _mod
