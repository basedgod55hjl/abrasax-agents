# Security policy

## Supported versions

| Version | Supported |
|---------|-----------|
| 0.1.x   | yes       |

## Reporting

Report vulnerabilities privately through GitHub: repository **Security → Report a vulnerability**.
Do not open a public issue. No credentials belong in issues, logs or role specs; if a key leaks, rotate it first,
then tell us which log or file leaked it so it can be removed.

This project is a local-first agent runtime: prompts and role specs are treated as untrusted input where they
cross a trust boundary (tool calls, shell commands, network fetches).
