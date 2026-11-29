"""Checks the LOCAL model setup: endpoint is local, runtime reachable, model installed and loaded, one minimal generation works.
Never prints a key and never contacts anything but the configured local model server.
    python scripts/check_llm.py                      # the configured model (+ any local fallback models)
    python scripts/check_llm.py ollama:qwen3:4b      # only these specs (ollama[:model], openai_compatible[:model])
Exit code 0 only if every checked model answered."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import IGNORED_EXTERNAL_AI_SETTINGS, Config  # noqa: E402
from core import llm_engine, local_models  # noqa: E402


def main(specs):
    problems = llm_engine.validate_config()
    print(json.dumps({"runtime": Config.LLM_PROVIDER, "base_url_is_local": not any("not a local endpoint" in p for p in problems),
                      "model": Config.LLM_MODEL, "num_ctx": Config.LLM_NUM_CTX, "config_problems": problems,
                      "ignored_external_settings": IGNORED_EXTERNAL_AI_SETTINGS, "hardware": local_models.hardware()}), flush=True)
    if Config.LLM_PROVIDER == "ollama":
        try:
            print(json.dumps({"installed": local_models.installed_models(), "loaded": local_models.loaded_models()}), flush=True)
        except llm_engine.LLMError as exc:
            print(json.dumps({"runtime_reachable": False, "error": str(exc)}), flush=True)
    results = []
    for spec in specs or [llm_engine.primary_spec()] + llm_engine.fallback_specs():
        res = llm_engine.verify_connection(spec)
        res["spec"] = spec
        results.append(res)
        print(json.dumps(res), flush=True)
    ok = not problems and all(r.get("ok") for r in results)
    print(json.dumps({"all_ok": ok, "checked": len(results)}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
