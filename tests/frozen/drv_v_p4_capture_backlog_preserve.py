import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

base = Path.cwd()
scripts = base / "skills" / "memory" / "scripts"
for suite in ("test_embeddings_ci.py", "test_embed_profiles.py",
              "test_embedder_checksum.py", "test_reembed.py"):
    with TemporaryDirectory(prefix="zmem477-floor-") as temporary:
        scratch = Path(temporary)
        home = scratch / "home"
        home.mkdir()
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith(("ZMEM_", "MCP_ZMEM_"))}
        env.update(
            ZMEM_STORE=str(scratch / "store.sqlite"), ZMEM_DATA=str(scratch),
            ZMEM_MODELS_DIR=str(scratch / "models"), ZMEM_MODEL_AUTODOWNLOAD="0",
            HOME=str(home), USERPROFILE=str(home), PYTHONDONTWRITEBYTECODE="1",
            PYTHONUTF8="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            PYTHONPATH=os.pathsep.join([str(base / "tests"), str(scripts)]),
        )
        test = str(base / "tests" / suite)
        print("PRESERVING", suite, flush=True)
        subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "pytest", "-q",
             "--basetemp", str(scratch / "pytest"), test], env=env, check=True,
        )
