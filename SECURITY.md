# Security

## What is protected, and from whom

| Asset | Threat | Control |
|---|---|---|
| Accounts | Guessing, credential stuffing | scrypt with a per-user salt; sign-in limited per address and per account; equal timing for unknown users; sign-up limited per address |
| Sessions | Theft, fixation, cross-site use | 256-bit random tokens, only a hash stored; `HttpOnly`, `Secure` on https, `SameSite=Lax`; a new token on every sign-in; 30-day expiry, swept hourly |
| State-changing requests | Cross-site request forgery | Origin check on every POST/PUT/PATCH/DELETE (must match the host or `LEPENSEUR_ALLOWED_ORIGINS`), plus `SameSite` |
| The page | Script injection | No inline script; CSP `default-src 'self'; script-src 'self'`; all scripts, styles and fonts (including KaTeX) are served from the app; model and user text is inserted with `textContent`, never as HTML |
| API keys | Leakage | Read from the environment, never stored, logged or sent to the browser; the check sandbox runs with a scrubbed environment |
| Model quota | Exhaustion by one user | Per-address API limit, per-user request and lesson quotas, a site-wide daily lesson cap, a bound on concurrent model calls, a bounded queue |
| Other users' data | Cross-user access | Every read of personal data is keyed by the authenticated user id; the lesson library is shared by design and holds no personal data; covered by tests |
| The host | Code execution through model-written scripts | See below |

Other headers sent: `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
`Permissions-Policy` (no camera, microphone, geolocation, payment), `Cross-Origin-Opener-Policy`,
`Strict-Transport-Security` over https. Request bodies over 64 KB are refused.

## The check sandbox

To verify a derivation step the system runs a Python script written by a model. The model has been
shown text a user typed (the topic, and statements derived from it), so a script is untrusted
code and prompt injection is a real route to it.

Layers, in `lepenseur/tools/python_sandbox.py`:

1. A static check: allowlisted imports only (`sympy`, `numpy`, `math`, ...), no `eval`/`exec`/`open`,
   no private or dunder attributes, no attribute that reaches the OS or a file (`os`, `sys`,
   `load`, `fromfile`, `lambdify`, `import_module`, ...), no string with a double underscore.
   `numpy.testing` is limited to its `assert_*` functions. On 264 scripts written in earlier runs,
   one was refused (a `lambdify`).
2. A separate interpreter (`-I`) in an empty directory with an environment holding only the
   system path: no API keys, no home directory.
3. A runtime guard on SymPy's string evaluation, which is otherwise an `eval()` reachable from
   `simplify("...")`: only SymPy's own names, no attributes, no builtins.
4. Timeout, memory cap, CPU limit and file-size limit (POSIX), memory cap through a job object
   (Windows).
5. An empty network namespace (`unshare -rn`) when the host allows it. Not assumed: the Docker
   image installs `util-linux`, but many hosts forbid unprivileged namespaces. Whether it was
   possible is decided once at start-up.

**This is not a security boundary.** Layers 1 and 3 are filters over a very large language
surface, and a determined script may find a way past them. On Linux a same-user process can read
its parent's memory and environment through `/proc`, so an escape could reach the API keys.

What that means for deployment:

- If you will not accept that risk, set `LEPENSEUR_CHECKS=0`. No model-written script runs; every
  derivation step is then shown as "not checked". Lessons, the graph and the tutor still work.
- If you will, the strongest practical step is to run checks in their own container with no secrets
  and no database, reached over a socket. That is not built.
- Do not run the public service as a user that can touch anything else.

## Privacy

Stored per user: username, password hash, the concepts they added, their requests (text and
outcome), tutoring sessions and messages, a record of steps they mastered. **My data** shows all
of it and **delete my account** removes it. Shared lessons stay; the link to the user who asked
for them is cleared. Request records older than 30 days are deleted. Backups contain everything
including password hashes, which is why the backup store must be private and why the application
refuses to upload to a public Hugging Face repository.

Text a user types is sent to the model providers to scope and write lessons. Do not paste anything
confidential into a request.

## Reporting a problem

Open an issue without exploit details, or contact the maintainer directly.
