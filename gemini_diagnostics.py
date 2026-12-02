"""Diagnose Gemini API access without changing the bot's runtime behavior.

Run from the repository root in an environment with the bot's Gemini environment
variables set:
    python gemini_diagnostics.py --probe

Without --probe, this only lists models visible to each configured key. With
--probe, it also sends a tiny harmless prompt to each selected model/key pair.
"""

import argparse
import os
from urllib.parse import urlparse

import google.generativeai as genai

KEY_NAMES = ("GEMINI_API_KEY", "GEMINI_KEY_1", "GEMINI_KEY_2")
DEFAULT_CHAT_MODELS = ("models/gemini-3.5-flash-lite",)
DEFAULT_SCANNER_MODELS = (
    "models/gemma-4-26b-a4b-it",
    "models/gemma-4-31b-it",
    "models/gemini-3.5-flash-lite",
)


def configured_keys():
    """Return unique keys paired with safe environment-variable labels."""
    found = []
    seen = set()
    for name in KEY_NAMES:
        value = os.getenv(name, "").strip()
        if value and value not in seen:
            found.append((name, value))
            seen.add(value)
    return found


def model_names():
    names = []
    configured_chat = [m.strip() for m in os.getenv("GEMINI_MODELS", "").split(",") if m.strip()]
    configured_scanner = [m.strip() for m in os.getenv("GEMMA_MODERATION_MODEL", "").split(",") if m.strip()]
    fallback = os.getenv("MODERATION_FALLBACK_MODEL", "models/gemini-3.5-flash-lite").strip()

    candidates = (configured_chat or list(DEFAULT_CHAT_MODELS)) + (
        configured_scanner or list(DEFAULT_SCANNER_MODELS[:2])
    )
    if fallback.lower() not in ("", "none", "off"):
        candidates.append(fallback)

    for name in candidates:
        normalized = name if name.startswith("models/") else f"models/{name}"
        if normalized not in names:
            names.append(normalized)
    return names


def configure(key):
    endpoint = os.getenv("GEMINI_API_ENDPOINT", "").strip().rstrip("/")
    if endpoint:
        genai.configure(
            api_key=key,
            transport="rest",
            client_options={"api_endpoint": endpoint},
        )
    else:
        genai.configure(api_key=key)


def endpoint_label():
    endpoint = os.getenv("GEMINI_API_ENDPOINT", "").strip()
    if not endpoint:
        return "Google default endpoint (GEMINI_API_ENDPOINT unset)"
    parsed = urlparse(endpoint if "://" in endpoint else f"https://{endpoint}")
    # Deliberately omit credentials, path, and query parameters.
    return f"custom endpoint host={parsed.hostname or '(unparseable)'}"


def error_details(exc, key):
    """Report useful API error fields without printing credentials."""
    message = str(exc)
    if key:
        message = message.replace(key, "[REDACTED]")
    code = getattr(exc, "code", None)
    if callable(code):
        try:
            code = code()
        except Exception:
            code = None
    details = getattr(exc, "details", None)
    if callable(details):
        try:
            details = details()
        except Exception:
            details = None
    safe_details = str(details) if details else "(not provided by SDK)"
    if key:
        safe_details = safe_details.replace(key, "[REDACTED]")
    return f"type={type(exc).__name__}; code={code or '(not exposed)'}; details={safe_details}; message={message}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--probe",
        action="store_true",
        help="also send a minimal generation request to each selected model for each key",
    )
    parser.add_argument(
        "--model",
        action="append",
        dest="models",
        help="model to inspect (repeatable); defaults to configured chat/scanner models",
    )
    args = parser.parse_args()

    keys = configured_keys()
    models = args.models or model_names()
    models = [m if m.startswith("models/") else f"models/{m}" for m in models]

    print("Gemini API diagnostics")
    print(f"Endpoint: {endpoint_label()}")
    print(f"Runtime region hint: {os.getenv('RENDER_REGION', '(not exposed in environment)')}")
    print(f"Gemini model candidates: {', '.join(models)}")
    print(f"Probe mode: {'ON (generation requests will be made)' if args.probe else 'OFF'}")
    if not keys:
        print("FAIL: no GEMINI_API_KEY, GEMINI_KEY_1, or GEMINI_KEY_2 is set.")
        raise SystemExit(2)

    for key_label, key in keys:
        print(f"\n--- Credential slot {key_label} (value hidden) ---")
        try:
            configure(key)
            available = list(genai.list_models())
            by_name = {getattr(model, "name", ""): model for model in available}
            for name in models:
                model = by_name.get(name)
                if model is None:
                    print(f"MODEL LIST: {name}: not returned by list_models()")
                else:
                    methods = getattr(model, "supported_generation_methods", None)
                    print(f"MODEL LIST: {name}: visible; supported_generation_methods={methods}")
        except Exception as exc:
            print(f"MODEL LIST ERROR: {error_details(exc, key)}")

        if not args.probe:
            continue

        for name in models:
            print(f"PROBE: key={key_label}; model={name}")
            try:
                configure(key)
                response = genai.GenerativeModel(model_name=name).generate_content(
                    "Reply with OK only.",
                    generation_config={"temperature": 0, "max_output_tokens": 8},
                    request_options={"timeout": 15},
                )
                try:
                    text = (response.text or "").strip().replace("\n", " ")[:80]
                except ValueError:
                    text = "(request returned no text; inspect response safety/finish metadata)"
                print(f"PROBE SUCCESS: {text or '(empty response)'}")
            except Exception as exc:
                print(f"PROBE ERROR: {error_details(exc, key)}")


if __name__ == "__main__":
    main()
