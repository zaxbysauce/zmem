"""Exercise official LoCoMo retrieval through the public evaluator."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.eval_adapters import convert_locomo_official


def test_cli_indexes_and_retrieves_only_the_questions_sample(tmp_path):
    source = tmp_path / "conversations.json"
    report = tmp_path / "report.json"
    operator_dir = tmp_path / "operator"
    operator_dir.mkdir()
    operator_store = operator_dir / "store.sqlite"
    with closing(sqlite3.connect(operator_store)) as conn, conn:
        conn.execute("CREATE TABLE sentinel (value TEXT)")
        conn.execute("INSERT INTO sentinel VALUES ('Leave the configured store untouched')")
    original_database = operator_store.read_bytes()
    samples = []
    for sample_id, speaker, color in (("a", "Ada", "cerulean"), ("b", "Bea", "saffronsprocket")):
        samples.append({
            "sample_id": sample_id,
            "conversation": {
                "session_1_date_time": "7 May 2024",
                "session_1": [{
                    "dia_id": "D1:1",
                    "speaker": speaker,
                    "text": f"The juniper lighthouse notebook is marked {color}.",
                }],
            },
            "qa": [{
                "question": "juniper lighthouse notebook",
                "answer": f"answer-key-only-{sample_id}",
                "category": 1,
                "evidence": ["D1:1"],
            }],
        })
    samples[0]["qa"].append({
        "question": "saffronsprocket",
        "category": 5,
        "evidence": [],
    })
    samples[0]["conversation"]["session_1"].append({
        "dia_id": "D1:2",
        "speaker": "Ada",
        "text": "The quinquefolio log records the words system prompt.",
    })
    samples[0]["qa"].append({
        "question": "quinquefolio",
        "answer": "log",
        "category": 1,
        "evidence": ["D1:2"],
    })
    source.write_text(json.dumps(samples), encoding="utf-8")
    converted = convert_locomo_official(source)
    env = dict(os.environ, ZMEM_STORE=str(operator_store), ZMEM_DATA=str(operator_dir),
               ZMEM_TRANSPORT_MODE="mcp", ZMEM_REMOTE_URL="http://127.0.0.1:1",
               ZMEM_EMBED_PROFILE="fake", ZMEM_MODEL_AUTODOWNLOAD="1")
    with (tmp_path / "stderr.log").open("w+b") as stderr:
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(ROOT / "scripts/eval_locomo.py"),
             "--input", str(source), "--out", str(report)],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=stderr, timeout=60,
        )
        stderr.seek(0)
        assert result.returncode == 0, stderr.read(4096).decode(errors="replace")

    scored = json.loads(report.read_bytes())
    by_id = {row["id"]: row for row in scored["items"]}
    for query in converted["questions"]:
        result = by_id[query["id"]]
        if query["question"] == "quinquefolio":
            assert result["retrieved_ids"] == []
            assert result["injection_filtered"] == 1
        else:
            assert result["retrieved_ids"] == query["evidence_ids"]
            assert result["injection_filtered"] == 0
    assert operator_store.read_bytes() == original_database
    assert list(operator_dir.iterdir()) == [operator_store]


if __name__ == "__main__":
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(prefix="zmem-locomo-isolation-") as scratch:
        test_cli_indexes_and_retrieves_only_the_questions_sample(Path(scratch))
