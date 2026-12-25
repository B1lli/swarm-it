---
name: Adapter / CLI Request
about: Request or propose a new agent CLI adapter (Cursor, Windsurf, Aider, Roo Code, Kimi, etc.)
labels: enhancement, adapter
---

## Target Tool / CLI
- Name:
- Install / binary name:
- Quota or usage command (if any, JSON/text):

## What Should Work
- [ ] `doctor` detection (binary & auth-presence only, zero secrets)
- [ ] `census` quota/reset parsing (optional)
- [ ] `skills/` directory install path
- [ ] Other:

## Sample Redacted Telemetry Output (No Keys or Paths)
```text
paste minimal redacted output here
```

## Contributing a PR?
- Keep pure Python 3.9+ stdlib (`tests/test_budget.py`)
- Zero personal paths, tokens, or private tools (`tests/test_public_sanitization.py`)
- [ ] I can help test or open a PR
