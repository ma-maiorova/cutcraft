"""Prepare the Docker build context for the CutCraft web studio."""
import argparse
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.source_bundle import digest, export, local_file, verify
from studio import ORIGINALS

VIDEO_HASHES = {
    "ryazan-post": "9a2de75766d0e9c2787675ec458f61bfb0b6bb9bd70ee4ba16777f02bb45c3df",
    "open-culture-voices": "1517bded36ecaecaeaa30667268a217272dcf97bc2ec937659eba212967a114b",
    "shtern_big_bang": "e0af434f8c9a8383e3b7d30b7ae7a8c58b5cfc190e41903af90edee257098c03",
}
TRANSCRIPTS = {
    "ryazan-post": "81e16de1da2d984c371fbeac2183d9c0b6a3eb09e3cf115cd701ffebfdc290e7",
    "open-culture-voices": "4e4021f8b2cffd55f7924755d4c328b8af687b445ba6128084a4ca2be0d4d63a",
    "shtern_big_bang": "76948ee636e0f0a12de8f0e32d5eeb49fe77d6c721217d3c5c6fa719d9c01843",
}
FILES = """
web.py studio.py studio.css data/studio/preview-extras.json main.py contracts.py planner.py render.py reviewer.py model_client.py
runtime_protocols.py run_context.py evaluation.py
scripts/source_bundle.py scripts/ingest.py scripts/render_short.py
prompts/planner.txt prompts/reviewer.txt schemas/plan.schema.json schemas/plan-1.1.schema.json schemas/review.schema.json
requirements-web.txt requirements-ingest.txt
""".split()


def stage(dest):
    if dest.exists():
        raise ValueError("Для сборки нужна новая папка")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        base = Path(tmp)

        def copy(name, target=None):
            path = base / (target or name)
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(local_file(ROOT, name), path)

        for name in FILES:
            copy(name)
        copy("Dockerfile.studio", "Dockerfile")
        (base / "media").mkdir()
        for name, filename in ORIGINALS.items():
            target = f"data/sources/{name}"
            if name == "shtern_big_bang":
                export(ROOT / "data/catalog.json", base / target, dict(
                    source_id=name, title="Борис Штерн — подтверждения Большого взрыва",
                    source_url="https://www.youtube.com/watch?v=8qWEW1nT4h8",
                    usage_note="НаукаPRO · Стандартная лицензия YouTube.",
                    notes="Учебный монтаж. Транскрипт Whisper с частичной ручной сверкой."))
                transcript = "data/transcript.json"
            else:
                manifest, _, _ = verify(ROOT / target)
                for leaf in ["source-manifest.json", "catalog.json", *(a["file"] for a in manifest["assets"])]:
                    copy(f"{target}/{leaf}")
                transcript = f"data/studio/transcripts/{name}.json"
            verify(base / target)
            (base / target).chmod(0o755)
            original = f"media/{filename}"
            if not (ROOT / original).is_file():
                print(f"Без {original} пример {name} будет скрыт")
                continue
            if digest(ROOT / original) != VIDEO_HASHES[name] or digest(ROOT / transcript) != TRANSCRIPTS[name]:
                raise ValueError(f"Контрольная сумма видео или транскрипта {name} не совпадает")
            copy(original)
            copy(transcript, f"data/prepared/{name}/transcript.json")
        base.rename(dest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    stage(parser.parse_args().destination)
