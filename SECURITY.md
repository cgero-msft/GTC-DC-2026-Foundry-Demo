# Security and privacy

Use only synthetic demo data. The manuals are invented fixtures, not instructions
for working on real equipment. Do not speak or enter customer or production data.

Cloud credentials come from your own Azure CLI sign-in and managed identities.
MCP authentication material belongs in your Azure Key Vault, not a local .env,
command argument, README, test fixture, screenshot or commit. Application Insights
connection strings are resolved into process memory only. Do not use shell
transcripts or verbose HTTP/debug logging during authenticated operations.

The browser server binds loopback and enforces Host/Origin checks. Do not expose
port 8765 through a tunnel, reverse proxy or public listener. Microphone capture
is opt-in, server-side, bounded and starts only on an explicit push-to-talk action.
Its WAV files stay in ignored local runtime state; transcription text is sent to
the selected agent only after review and Ask. Do not publish recordings, traces,
capture files, .azure state, model caches or credentials.

Run `python scripts\demo.py verify` before publishing. The source-only release
builder excludes private state rather than trusting a broad directory upload.
Its pattern checks are an additional safeguard, not a complete secrets detector.
Review `git diff --cached` and use GitHub secret scanning before any real push.
If a credential is ever exposed, revoke/rotate it in its issuer; deleting a file
or rewriting a README does not revoke a credential or remove it from history.

For a suspected vulnerability, use the repository's private vulnerability report
feature if enabled. Do not put credentials, private recordings or customer data
in a public issue. The demo has no production support or safety certification.
