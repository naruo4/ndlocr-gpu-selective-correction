def redact_api_key(value, key: str):
    """Remove a reflected API key before storing or displaying API diagnostics."""
    if not key:
        return value
    if isinstance(value, str):
        return value.replace(key, "[redacted]")
    if isinstance(value, list):
        return [redact_api_key(item, key) for item in value]
    if isinstance(value, dict):
        return {redact_api_key(name, key): redact_api_key(item, key) for name, item in value.items()}
    return value
