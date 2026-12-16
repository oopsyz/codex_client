# App Server schema baselines

Verified on 2026-12-16 with stable Codex 0.177.1 and the Desktop-bundled
0.178.0-alpha.5 Windows x64 executables.
Generated App Server schemas are specific to the CLI version that produced them.
[Official App Server documentation](https://learn.chatgpt.com/docs/app-server#message-schema)

## Exact source

- Stable npm package `@openai/codex-win32-x64` reports `codex-cli 0.177.1`.
  Executable SHA-256 is `ab1015a9ca50a0cb7cbc97a80b7d4f8f91472a5f9d66c44db25eb357b9d56f50`.
- Desktop package `OpenAI.Codex_26.1212.4238.0_x64__2p2nqsd0c76g0`
  ships `app/resources/codex.exe`, which reports `codex-cli 0.178.0-alpha.5`.
  Executable SHA-256 is `99abe8e68b162c0fea1b4ebd536bd71d15bfb573f5fd884bc1782c8b2cbc1a44`.

### Retained baselines

- Stable npm package `@openai/codex-win32-x64` reports `codex-cli 0.174.0`.
  Executable SHA-256 is `943ad74573ce3d54e8d052600ce1a43e2aeeba8b9622743915ec4505c94409c4`.
- Desktop package `OpenAI.Codex_26.1201.5006.0_x64__2p2nqsd0c76g0`
  ships `app/resources/codex.exe`, which reports `codex-cli 0.174.0-alpha.17`.
  Executable SHA-256 is `c1ef067ded4f73a84d01bef762949b2003e0d69a12d08397b362b343c199d20a`.
- Desktop `0.171.0-alpha.13.2` retains its previously verified pins.
  Executable SHA-256 is `6c5bb28fc2d290b649a060e4a88498511d0df9e51321781573b685ea20835a7e`.
- Schema hashes use SHA256 of parsed JSON serialized as UTF-8 with sorted keys
  and separators `(',', ':')`.

All schema-dependent tests read the absolute executable path from
`CODEX_APP_RUNTIME_CLI_PATH` and require one of the exact versions above.
Set the variable to the native `codex.exe` you want to exercise. The
17 standard pins are selected by version. The two experimental
`project/import` pins match across these baselines.

To regenerate the bundles in PowerShell:

```powershell
& $env:CODEX_APP_RUNTIME_CLI_PATH app-server generate-json-schema --out ./standard-schema
& $env:CODEX_APP_RUNTIME_CLI_PATH app-server generate-json-schema --experimental --out ./experimental-schema
```

## Schema changes

Stable 0.177.1 changed 11 standard pins relative to 0.174.0, including
the parameter schemas for thread start, thread resume, and turn start.
Desktop 0.178.0-alpha.5 differs from stable 0.177.1 in six standard pins.
Both current runtimes advertise `thread/sample/textDelta`. The bounded
client recognizes it and still requires admission by the caller's profile
and validator.
[Upstream stable release](https://github.com/openai/codex/releases/tag/rust-v0.177.1)

From Desktop 0.171.0-alpha.13.2 to 0.174.0, eight standard pins changed.
The changes affect the client request,
server request and server notification envelopes, plus the responses for
`thread/list`, `thread/read`, `thread/resume`, `thread/start`, and `turn/start`.
The pinned individual request parameter schemas and both experimental
`project/import` schemas are unchanged. All literal client RPC calls remain
available. The bounded client recognizes every standard notification method,
and the caller's profile and validator still control admission.
[Upstream release](https://github.com/openai/codex/releases/tag/rust-v0.174.0)

## KEEP decision and proof boundary

KEEP: import fills a distinct need to associate existing persisted server threads
with a project. project/create plus thread/start only supports new threads.
No role-launch preparer or Desktop attachment workaround is required.

The local WebSocket fixture exercises the real client request path and error
handling, not a replacement in-memory client method. It checks exact parameters,
experimental initialization, pre-response notifications, output JSON, explicit
repeated invocation retaining the key, and no automatic retry after rejection,
overload or connection loss. A narrow CLI guard rejects create/import ambiguity;
RpcError is handled before its RuntimeError base class so server failures produce
the existing structured error response instead of an uncaught exception.

Schema generation verifies the pinned executables' protocol contracts. The
WebSocket tests use synthetic peers. Live task search, durable server transactions,
project attachment in Desktop, and model calls were outside this verification.
