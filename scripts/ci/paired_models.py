"""Run a model-dependent paired file in a private copy, never the absent checkout."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen

from paired import parse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "skills/memory/scripts"))
from embed_profiles import MINILM_SHA256, TOKENIZER_SHA256  # noqa: E402

MEDIA = "https://media.githubusercontent.com/media/zaxbysauce/zmem/597fc62d115655e2cd7940e0384819b69996d83a/"
MODEL = "https://github.com/zaxbysauce/zmem/releases/download/model-minilm-bbd7b466/minilm.onnx"
SCORER = "tests/fixtures/cross_encoder/mini_pair_scorer.onnx"
SCORER_SHA256 = "0c0a343a4b37434ddc50972961b1292247884d5c69e20afd4d3c2ab949612a70"


def fetch(path, url, pin):
    with urlopen(url, timeout=120) as response, path.open("wb") as out:
        shutil.copyfileobj(response, out)
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != pin:
            raise ValueError(f"invalid bytes for {path.name}")


def main(receipt, script):
    with tempfile.TemporaryDirectory(prefix="paired-") as tmp:
        root = Path(tmp)
        for folder in ("skills/memory/scripts", "tests/fixtures/cross_encoder",
                       "tests/fixtures/embedding_health"):
            shutil.copytree(ROOT / folder, root / folder,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copyfile(ROOT / "tests/_store_guard.py", root / "tests/_store_guard.py")
        if script == "tests/test_final_critic_fixes.py":
            # The profile tests pin the pointer itself; only real inference
            # consumes the 268-byte LFS object identified by that pointer.
            if f"oid sha256:{SCORER_SHA256}" not in (root / SCORER).read_text(encoding="ascii").splitlines():
                raise ValueError("unexpected cross-encoder pointer")
            fetch(root / SCORER, MEDIA + SCORER, SCORER_SHA256)
        elif script in ("tests/test_global_union.py", "tests/test_model_fallback.py",
                        "tests/test_subject_dedup_supp.py"):
            models = root / "skills/memory/models"
            models.mkdir()
            fetch(models / "minilm.onnx", MODEL, MINILM_SHA256)
            fetch(models / "tokenizer.json", MEDIA + "skills/memory/models/tokenizer.json", TOKENIZER_SHA256)
        else:
            raise ValueError(f"not a provisioned suite: {script}")
        shutil.copyfile(ROOT / script, root / script)
        env = dict(os.environ, ZMEM_MODEL_AUTODOWNLOAD="0")
        for key in ("ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE"):
            env.pop(key, None)
        output = Path(receipt).resolve()
        status = subprocess.call([sys.executable, str(ROOT / "scripts/ci/paired_run.py"),
                                  str(output), script, "-v"], cwd=root, env=env)
        if status:
            return status
        results = parse(output.read_text(encoding="utf-8"))
        if any(reason is not None for reason in results.values()):
            raise RuntimeError(f"{script}: provisioned tests must not skip")
        return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
