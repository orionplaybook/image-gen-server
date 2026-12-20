"""Stands in for the model process: same messages, no model. The prompt steers it."""
import json, os, sys, time
from PIL import Image

if "noload" in sys.argv[2]:
    print(json.dumps({"event": "error", "message": "could not load the model: boom"}), flush=True)
    sys.exit(1)
print(json.dumps({"event": "ready", "seconds": 0.1}), flush=True)
for line in sys.stdin:
    job = json.loads(line)
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({**job, "pid": os.getpid(), "family": sys.argv[1],
                            "sizes": [Image.open(p).size for p in job["images"]]}) + "\n")
    p = job["prompt"]
    if "crash" in p:
        sys.exit(3)
    if "refuse" in p:
        print(json.dumps({"event": "error", "message": "ValueError: no"}), flush=True)
        continue
    for s in range(job["steps"]):
        time.sleep(0.3 if "slow" in p else 0)
        print(json.dumps({"event": "step", "step": s + 1, "steps": job["steps"]}), flush=True)
    Image.effect_noise((job["width"], job["height"]), 60).convert("RGB").save(job["out"], format="PNG")
    print(json.dumps({"event": "done", "seconds": 0.5, "peak_gb": 1.0}), flush=True)
