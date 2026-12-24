"""See the package docstring of ``mcp``."""
import contextlib


@contextlib.asynccontextmanager
async def streamablehttp_client(url, headers=None):
    yield url, None, None
