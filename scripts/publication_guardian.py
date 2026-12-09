"""Run the native auxiliary reviewer without access to the bridge's write connection."""
import json
import sys
from pathlib import Path

sys.path[:0] = [sys.argv[1], str(Path(__file__).resolve().parents[1] / "src")]
if sys.platform == "darwin" and sys.version_info[:2] == (3, 14):
    sys.modules["_ruamel_yaml"] = None

from hermes_codex_learning.publication_guardian import MAX_INPUT_BYTES, native_verdict

payload = sys.stdin.buffer.read(MAX_INPUT_BYTES + 4097)
if len(payload) > MAX_INPUT_BYTES + 4096:
    raise ValueError("Sharing review input exceeds its byte limit")
request = json.loads(payload)
if request.get("mode") == "publication_discussion":
    from hermes_codex_learning.publication_discussion import native_reply
    print(json.dumps(native_reply(request)))
elif request.get("mode") == "memory_discussion":
    from hermes_codex_learning.memory_discussion import native_reply
    print(json.dumps(native_reply(request)))
elif request.get("mode") == "memory_housekeeping":
    from hermes_codex_learning.memory_review import PROMPT
    from hermes_codex_learning.review_discussion import native_reply
    print(json.dumps(native_reply(request, PROMPT)))
elif request.get("mode") == "project_memory_admission":
    from hermes_codex_learning.memory_admission import PROMPT
    from hermes_codex_learning.review_discussion import native_reply
    print(json.dumps(native_reply(request, PROMPT)))
elif request.get("mode") == "memory_compaction":
    from hermes_codex_learning.memory_compaction import native_plan
    print(json.dumps(native_plan(request)))
elif request.get("mode") in {"scope_audit", "scope_audit_check", "preference_evidence"}:
    from hermes_codex_learning.routing_audit import native_plan
    print(json.dumps(native_plan(request)))
else:
    print(json.dumps(native_verdict(request)))
