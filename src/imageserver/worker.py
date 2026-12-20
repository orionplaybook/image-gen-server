"""The process that runs the model: `python -m imageserver.worker FAMILY MODEL_FOLDER`.

The server starts it for the first request and ends it when idle, which is the one way to be sure
macOS gets every byte back. Between images it holds the libraries, not the model. It talks JSON,
one object per line:

  in   {"prompt", "seed", "steps", "width", "height", "images": [paths], "out": path}
  out  {"event": "ready", "seconds"}
       {"event": "step", "step", "steps"}
       {"event": "done", "seconds", "peak_gb"}
       {"event": "error", "message"}          this request failed; the worker stays usable

It ends when its input closes, so it never outlives the server.
"""

from __future__ import annotations

import gc
import json
import os
import sys
import time


def main() -> None:
    family, path = sys.argv[1], sys.argv[2]
    cache_gb = float(sys.argv[3]) if len(sys.argv) > 3 else 1.0
    # Keep the real stdout for messages; anything a library prints goes to stderr.
    channel = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)

    def send(**message) -> None:
        channel.write(json.dumps(message) + "\n")
        channel.flush()

    started = time.perf_counter()
    try:
        import mlx.core as mx

        from . import engines
        engines.prepare(cache_gb)
    except Exception as e:  # noqa: BLE001 - tell the server why, then go
        send(event="error", message=f"could not start: {type(e).__name__}: {e}"[:500])
        sys.exit(1)
    send(event="ready", seconds=round(time.perf_counter() - started, 1))

    for line in sys.stdin:
        job = json.loads(line)
        out = job.pop("out")
        started = time.perf_counter()
        mx.reset_peak_memory()
        model = None
        try:
            model = engines.load(family, path, bool(job["images"]),
                                 lambda step, steps: send(event="step", step=step, steps=steps))
            image = engines.generate(family, model, **job)
            image.save(out, format="PNG")
            send(event="done", seconds=round(time.perf_counter() - started, 1),
                 peak_gb=round(mx.get_peak_memory() / 1e9, 1))
        except Exception as e:  # noqa: BLE001
            send(event="error", message=f"{type(e).__name__}: {e}"[:500])
        model = image = None
        gc.collect()
        mx.clear_cache()


if __name__ == "__main__":
    main()
