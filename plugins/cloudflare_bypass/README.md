Managed Cloudflare solver (`flaresolverr.v1`) for Bazarr+ hosts that enable `BAZARR_MANAGED_CONTAINERS`. It runs the Brave browser pool of [CloudflareBypassForScraping](https://github.com/sarperavci/CloudflareBypassForScraping) behind the FlareSolverr `/v1` API, so every subtitle provider that can use FlareSolverr can use it unchanged. It also solves Turnstile checks for providers that ask for them with the `turnstile.solve` command, such as SubHD. FlareSolverr has no such command.

- Install it instead of FlareSolverr or next to it. With both installed, Bazarr+ uses this one.
- Bazarr+ only starts a managed solver while the FlareSolverr address setting and `FLARESOLVERR_URL` are both empty.
- It needs a 64-bit host (x86_64 or aarch64). On 32-bit hosts, use the FlareSolverr plugin.
- FlareSolverr sessions and per-request proxies are not supported.
