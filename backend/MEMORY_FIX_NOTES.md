# Render Memory Issue — Investigation & Fix Notes

This file is intentionally left untracked/uncommitted. It's a working log of the
out-of-memory investigation on the Render-hosted backend, kept for future
reference (and as a record of the actual troubleshooting process).

## What happened

The `/detect` endpoint, hosted on Render, started crashing with out-of-memory
errors. Render's memory graphs showed a consistent pattern:

- A fresh instance idles at roughly 80 MB.
- After the **first** chord-detection request, memory jumps to roughly
  440–480 MB and stays there — it does not come back down, even after the
  request finishes and even across many subsequent requests.
- That plateau sits at ~90% of the 512 MB instance limit while otherwise idle.
- A crash eventually hit directly from that idle plateau, with no visible
  climb beforehand — consistent with one additional request (a longer
  recording, or two requests overlapping) pushing the process over the edge.

## Initial diagnosis (external, without repo access)

A first pass at diagnosing this (run without access to the actual code) listed
several generic possible causes for a Python audio-processing service: loading
audio at full sample rate/channels, heavy library imports on first request,
multiple worker processes multiplying memory use, and holding the full upload
in memory. It recommended, in rough order of impact: downsampling audio on
load, running a single worker with periodic recycling, streaming uploads to
disk, and logging memory at each processing stage to find the real culprit.

## What was actually true once the code was checked

Reading the real code changed the diagnosis in a few important ways:

- **The "resample to 22050 Hz mono" fix was already in effect.** `librosa.load(file_path)`
  is called with no arguments anywhere in this codebase, and librosa's own
  defaults are `sr=22050, mono=True, dtype=np.float32` — so the single
  highest-ranked suggested fix would have been a no-op.
- **No TensorFlow/PyTorch** is used anywhere — ruling out a chunk of the
  generic "heavy library" explanation.
- **A single uvicorn worker** is configured (no `--workers` flag), ruling out
  the "multiple workers multiplying memory" theory for this deployment.
- **The "never comes back down" pattern is best explained by two combined,
  mostly-benign effects, not a classic leak:**
  1. `numba` (used internally by librosa's onset detection and `pyin`) does
     JIT compilation the first time those functions actually run in a fresh
     process. The compiled code and `llvmlite`'s own overhead stay resident
     for the life of the process by design — this is the same mechanism
     behind an earlier, separate cold-start *latency* issue diagnosed on this
     same service.
  2. CPython's and NumPy's memory allocators generally don't return freed
     heap pages back to the OS after a large temporary allocation, so a
     single big request can permanently raise the process's reported RSS
     even with nothing resembling a growing leak.
  
  A real leak should keep climbing with *each additional* request — the
  observed graphs didn't show that, they showed one jump followed by a flat
  line, which points at a one-time cost (JIT compilation + allocator
  behavior) rather than ongoing accumulation.

## Fixes applied

1. **Freed the raw upload bytes early.** `contents = await file.read()` in
   `app.py` was being held in scope for the entire request — through onset
   detection, pitch estimation, chord matching, and voicing lookup — even
   though it was only needed up until the temp file was written. Added
   `del contents` immediately after `tmp.write(contents)` so that memory is
   released as soon as possible instead of sitting unused for the whole
   request.

2. **Added an upload size cap.** Added a `Content-Length` header check in the
   `/detect` endpoint, evaluated *before* `await file.read()` is ever called,
   rejecting anything over `MAX_BYTES` (currently 2 MiB — a placeholder,
   not yet derived from the app's actual recording format/duration target)
   with a `413 Payload Too Large`. This bounds the worst-case peak memory per
   request instead of leaving it open-ended, given the app's actual UX
   (short, individual-note recordings) doesn't need long uploads at all.

3. **Added a guard against empty audio.** `get_onset_times` now returns early
   (`if len(y) == 0: return ([], 0)`) if trimming leaves no audio at all,
   instead of crashing later on an empty array.

4. **Added memory logging to get real data instead of continuing to guess.**
   Added a `log_mem()` helper (using `psutil`, chosen over the stdlib
   `resource` module specifically because `resource` is Unix-only and would
   silently fail to even exist when testing locally on Windows, while
   `psutil` works identically in both environments) with checkpoints after
   reading the upload, after onset detection, and after chord identification.

## Challenges hit along the way

- **The first diagnosis was a reasonable guess made blind.** Without repo
  access, several of its "likely causes" and its top-ranked fix didn't
  actually apply to this specific codebase — a reminder that generic
  memory-leak advice needs to be checked against the real code before acting
  on it, not applied on faith.
- **Distinguishing a real leak from expected allocator/JIT behavior.** The
  "memory never drops" symptom looks alarming on its own, but turned out to
  be consistent with normal, bounded, one-time costs rather than unbounded
  growth. The actual risk wasn't a leak — it was a single request's peak
  usage sitting too close to the instance's hard limit.
- **A `Content-Length`-check bug almost shipped.** An early version of the
  size-cap check called `int(content_length)` before confirming
  `content_length` wasn't `None`, which would have thrown an unhandled
  `TypeError` (crashing the endpoint) on any request missing that header,
  rather than the intended graceful 413 rejection.
- **A new dependency almost shipped broken.** `psutil` was used in `app.py`
  before being added to `requirements.txt`. If pushed as-is, the next Render
  deploy would have failed outright with a `ModuleNotFoundError` — a worse
  outcome than the original memory issue.
- **An accidental commit baked in the missing-dependency bug**, requiring a
  follow-up fix. Since the commit hadn't been pushed yet, this was low-stakes
  to resolve (a new commit on top, no history rewriting needed).
- **A forgotten `git pull` led to a merge conflict**, and the conflict
  resolution itself introduced a second, more subtle bug: a parallel change
  on the remote branch had altered `identify_chord`'s signature to require a
  new `detected_bass` argument, while the local branch's call site in
  `app.py` was never updated to match. Git's line-based conflict detection
  couldn't catch this, since the function definition and its call site live
  in two different files — it would have crashed every `/detect` request
  with a `TypeError` had it gone unnoticed in review.
- **The diagnostic tooling itself didn't initially show results.** After
  deploying the `log_mem` checkpoints, a successful request produced no
  visible `[MEM]` lines in Render's logs — traced to Python's stdout being
  buffered by default in a non-interactive process, meaning `print()` output
  can sit unflushed rather than reaching Render's captured log stream
  immediately. Fix: set `PYTHONUNBUFFERED=1` as an environment variable on
  the Render service.

## Confirmed root cause (from real `log_mem` data)

After fixing the stdout-buffering issue, a request against a freshly
restarted instance produced:

```
[MEM] after file.read(): 70.9 MB
[MEM] after get_onset_times: 429.9 MB
[MEM] after identify_chord: 492.6 MB
```

This pins down the jump precisely:

- **~359 MB** of the total jump happens inside `get_onset_times` — the first
  call to `librosa.load`, `librosa.effects.trim`, and specifically
  `librosa.onset.onset_detect`, which is numba-compiled and had never run in
  this process before.
- **~63 MB** more happens between that checkpoint and `after identify_chord`
  — this window also covers the entire `detect_midi` loop (one `pyin` call
  per detected note) which runs *before* `identify_chord` is ever invoked.
  Since `pyin` is a separate numba-compiled function from `onset_detect`,
  and `identify_chord` itself is pure Python set operations with no
  plausible path to costing tens of MB, this second jump is almost
  certainly `pyin` JIT-compiling for the first time too.

A follow-up request against the *same, already-warmed* instance showed
486.5 → 486.5 → 486.6 MB — i.e. essentially zero additional cost once the
JIT compilation has already happened once. Given the app's real usage
pattern (multiple chord detections per session), this is good news: the
plateau is a one-time cost per process, not a per-request leak, and repeated
detections within a session shouldn't keep climbing further.

## Follow-up crash found in production (sibling edge case to fix #3)

A real user hit an unhandled `500` on `/detect`. Render's traceback pointed to
`detect_chord.py`, inside `get_onset_times`, at:

```python
note_array.append(y[sample_array[-1]:])
```

This is the same function the empty-audio guard (fix #3 above) was added to,
but it's a different edge case that guard didn't cover:

- Fix #3's `if len(y) == 0: return ([], 0)` only catches audio that's empty
  *after trimming*.
- It does **not** catch the case where `y` has real audio, but
  `librosa.onset.onset_detect` finds **zero onsets** in it — e.g. a very
  short recording, a sustained tone with no sharp attack, or audio that's
  just quiet/noisy enough that nothing reads as a transient.
- In that case `sample_array` stays `[]`, and `sample_array[-1]` on the final
  line throws `IndexError: list index out of range`, crashing the whole
  request instead of degrading gracefully.

**Fix applied:** added a second guard, right after `sample_array` is built,
mirroring the existing style:

```python
if not sample_array:
    return ([], 0)
```

This routes the no-onsets-detected case into the same graceful
"Unknown Chord Voicing" path in `app.py` that empty audio already takes,
instead of a 500.

**Takeaway:** an empty-input guard doesn't automatically cover every
downstream-empty-list case — `len(y) == 0` and `len(sample_array) == 0` are
independent conditions that both needed their own check.

## Open items (not yet resolved as of this writing)

- The ~490 MB plateau itself can't be reduced by fixing anything in this
  code — it's the fixed cost of `numba` compiling `onset_detect` and `pyin`,
  and that compilation has to happen exactly once per process regardless of
  when it's triggered. The two remaining levers are:
  1. Add the `lifespan` startup warm-up hook (discussed earlier, not yet
     implemented) to move this cost to boot time instead of a real user's
     first request — doesn't shrink the plateau, but makes the timing
     predictable instead of landing on an unlucky user.
  2. Upgrade to a larger-RAM Render instance if ~490 MB doesn't leave
     comfortable headroom under the plan's hard limit.
- `MAX_BYTES` (2 MiB) is still a placeholder value, not derived from the
  app's actual recording sample rate/channel/bit-depth settings and intended
  max duration — worth recalculating properly.
