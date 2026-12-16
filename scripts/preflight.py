"""Preflight check against your real .env: python -m scripts.preflight

Prints PASS / WARN / FAIL per check. Never prints secret values.
Writes only index definitions to MongoDB (ensure_indexes). Creates no documents.
Exit code 1 if any FAIL. WARN never blocks the agent."""
import json
import os
import stat
import sys
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urlparse

results: list[tuple[str, str, str]] = []


def report(status: str, name: str, detail: str = "") -> None:
    results.append((status, name, detail))
    print(f"[{status:4}] {name}" + (f"  - {detail}" if detail else ""))


def check_config():
    from src.config import LIVE_WRITE_PHRASE, get_infra_cfg, get_security_cfg, shell_overrides
    clashes = shell_overrides()
    if clashes:
        report("WARN", "shell variables differ from .env",
               ", ".join(clashes) + " (.env is used; check your shell profile)")
    try:
        cfg, infra = get_security_cfg(), get_infra_cfg()
    except Exception as e:  # pydantic errors name the field, never the secret value
        report("FAIL", "config validates", type(e).__name__ + ": " + str(e).splitlines()[0][:200])
        return None, None
    report("PASS", "config validates",
           f"env={cfg.env} dry_run={cfg.dry_run_mode} calendar_write={cfg.enable_calendar_write} "
           f"email_draft={cfg.enable_email_draft} tz={cfg.user_timezone}")
    if cfg.prod_live_write_confirm and cfg.prod_live_write_confirm != LIVE_WRITE_PHRASE:
        report("WARN", "AGENT_PROD_LIVE_WRITE_CONFIRM",
               f"set but not equal to {LIVE_WRITE_PHRASE}; leave it empty until you go live")
    return cfg, infra


def check_google_files(cfg, infra):
    p = Path(infra.google_credentials_path)
    if not p.is_file():
        report("FAIL", "Google client file", f"missing: {p}")
    else:
        mode = stat.S_IMODE(p.stat().st_mode)
        kind = next(iter(json.loads(p.read_text())), "?")
        ok = kind == "installed" and mode & 0o077 == 0
        report("PASS" if ok else "FAIL", "Google client file",
               f"type={kind} mode={oct(mode)} (need installed and 0600)")
    from src.google_auth import required_scopes
    t = Path(infra.google_token_path)
    if not t.is_file():
        report("WARN", "Google token", "not created yet: run python -m src.bootstrap_auth")
        return
    have = set(json.loads(t.read_text()).get("scopes") or [])
    need = set(required_scopes(cfg))
    report("PASS" if have == need else "WARN", "Google token scopes",
           "match" if have == need else "mismatch: re-run python -m src.bootstrap_auth")


def check_mongo(infra):
    uri = infra.mongodb_uri.get_secret_value()
    u = urlparse(uri)
    if u.username and u.password and unquote(u.username) == unquote(u.password):
        report("WARN", "MongoDB password", "equals the username; rotation recommended")
    tls_on = u.scheme == "mongodb+srv" or "tls=true" in uri.lower() or "ssl=true" in uri.lower()
    if not tls_on and u.hostname not in {"localhost", "127.0.0.1"}:
        report("WARN", "MongoDB TLS", "remote URI without TLS")
    if (u.hostname or "").endswith(".mongodb.net"):
        report("WARN", "Atlas tier", "reminder: M0 has no backups; plan the M10 upgrade")
    from src import store
    try:
        store.client().admin.command("ping")
        store.ensure_indexes()
        report("PASS", "MongoDB ping + indexes", f"db={infra.mongodb_db_name}")
    except Exception as e:
        report("FAIL", "MongoDB ping + indexes",
               f"{type(e).__name__} (check IP access list, user, password URL-encoding)")


def check_models(infra):
    try:
        with urllib.request.urlopen("https://openrouter.ai/api/v1/models", timeout=20) as r:
            catalogue = {m["id"]: m for m in json.load(r)["data"]}
    except Exception as e:
        report("FAIL", "OpenRouter model list", type(e).__name__)
        return
    for label, mid in (("PRIMARY_MODEL", infra.primary_model), ("FALLBACK_MODEL", infra.fallback_model)):
        m = catalogue.get(mid)
        if not m:
            report("FAIL", f"{label} exists", f"{mid} not found on OpenRouter")
        elif "tools" not in (m.get("supported_parameters") or []):
            report("FAIL", f"{label} tool support", f"{mid} does not list 'tools'")
        else:
            report("PASS", f"{label} exists with tool support", mid)


def check_tool_calls(infra):
    from langchain_core.tools import tool
    from src.agent import _llm

    @tool
    def ping(word: str) -> str:
        """Echo a word back. Call this when asked to ping."""
        return word

    for label, mid in (("PRIMARY_MODEL", infra.primary_model), ("FALLBACK_MODEL", infra.fallback_model)):
        try:
            llm = _llm(mid, infra.llm_base_url, infra.llm_api_key, [ping], infra.llm_deny_data_collection)
            msg = llm.invoke("Call the ping tool with word='hello'. Do not reply with text.")
            ok = bool(getattr(msg, "tool_calls", None))
            report("PASS" if ok else "FAIL", f"{label} tool call", mid if ok else "model replied without a tool call")
        except Exception as e:
            hint = ""
            if infra.llm_deny_data_collection:
                hint = " (free models may need LLM_DENY_DATA_COLLECTION=false)"
            report("FAIL", f"{label} tool call", type(e).__name__ + hint)


def main() -> int:
    os.chdir(Path(__file__).resolve().parent.parent)
    for var in ("LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING", "LANGSMITH_TRACING"):
        os.environ[var] = "false"
    cfg, infra = check_config()
    if cfg is not None:
        check_google_files(cfg, infra)
        check_mongo(infra)
        check_models(infra)
        check_tool_calls(infra)
    fails = sum(1 for s, *_ in results if s == "FAIL")
    warns = sum(1 for s, *_ in results if s == "WARN")
    print(f"\n{fails} FAIL, {warns} WARN")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
