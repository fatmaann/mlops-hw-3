import argparse
import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import psycopg

from nimbusdesk.agent.checkpoints import setup_checkpoints
from nimbusdesk.knowledge.index import index_documents
from nimbusdesk.memory.index import rebuild_memory
from nimbusdesk.platform.config import ConfigError, load_config
from nimbusdesk.platform.database import migrate
from nimbusdesk.platform.embeddings import EmbeddingError, Embeddings
from nimbusdesk.platform.seed import seed_documents, seed_domain


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=("migrate", "seed-domain", "seed-documents", "index", "reindex-memory", "health"),
    )
    parser.add_argument("--input", type=Path)
    parser.add_argument("--url", default="http://127.0.0.1:8080/health")
    arguments = parser.parse_args()
    result: object
    try:
        if arguments.command == "migrate":
            result = {"applied": migrate(Path("migrations"))}
            setup_checkpoints()
        elif arguments.command == "reindex-memory":
            config = load_config(Path(os.environ.get("CONFIG_FILE", "configs/baseline.json")))
            result = rebuild_memory(Embeddings(config))
        elif arguments.command == "index":
            if arguments.input is None:
                parser.error("index requires --input pointing to its complete versioned corpus")
            config = load_config(Path(os.environ.get("CONFIG_FILE", "configs/baseline.json")))
            result = index_documents(arguments.input, Embeddings(config))
        elif arguments.command in {"seed-domain", "seed-documents"}:
            if arguments.input is None:
                parser.error("seed requires --input pointing to its source file")
            result = (
                seed_domain(arguments.input)
                if arguments.command == "seed-domain"
                else seed_documents(arguments.input)
            )
        else:
            with urlopen(arguments.url, timeout=15) as response:
                payload: object = json.load(response)
                result = payload
    except psycopg.Error as error:
        print(
            f"Database operation failed ({type(error).__name__}); "
            "check health, .env and migrations",
            file=sys.stderr,
        )
        return 1
    except HTTPError as error:
        if arguments.command == "health":
            try:
                payload = json.loads(error.read(16384))
                print(json.dumps(payload))
            except ValueError:
                print("Health response is not valid JSON; inspect service logs", file=sys.stderr)
        else:
            print("HTTP operation failed; check service health", file=sys.stderr)
        return 1
    except (ConfigError, EmbeddingError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except (ValueError, OSError) as error:
        print(
            f"Operation failed ({type(error).__name__}); check input schema and service health",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
