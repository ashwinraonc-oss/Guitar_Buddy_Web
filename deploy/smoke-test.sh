#!/usr/bin/env bash
# Sends a real recording through a running stack: ./smoke-test.sh http://127.0.0.1:8325
set -euo pipefail
url="$1"
clip="$(mktemp)"
trap 'rm -f "$clip"' EXIT

python3 - "$clip" <<'PY'
import math, struct, sys, wave
rate, samples = 22050, []
for midi in (52, 52, 56, 59):
    freq = 440 * 2 ** ((midi - 69) / 12)
    for i in range(int(0.8 * rate)):
        t = i / rate
        tone = sum(math.sin(2 * math.pi * freq * h * t) / h for h in range(1, 5))
        samples.append(int(7000 * math.exp(-3 * t) * tone))
with wave.open(sys.argv[1], "wb") as out:
    out.setnchannels(1)
    out.setsampwidth(2)
    out.setframerate(rate)
    out.writeframes(struct.pack(f"<{len(samples)}h", *samples))
PY

curl -fsS "$url/" | grep -q '<div id="root">'
curl -fsS "$url/api/health" | grep -q '"ok"'
curl -fsS -F "file=@$clip" "$url/api/detect" | grep -q '"chord":"EMajor"'
echo "smoke test passed"
