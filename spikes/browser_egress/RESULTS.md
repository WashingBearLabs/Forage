# Browser-egress spike — canary results

Tokens, counts, versions and analysis only. No page text, URLs beyond case
target hosts, NetLog/HAR/trace/capture content, credentials or LAN addresses.
Raw artefacts were kept in `out/` (gitignored) during each run and deleted after.

A **complete run** is: the version line, the sandbox check and its negative
control, the observer liveness result, one token for every registered case in
every required flag mode, the positive control, and the proxy's `allow` /
`refuse` counts — with `fail:registry:missing` absent. Each run below was
produced by `spikes/browser_egress/run_full.sh A|B <tag>` (US-010 reuses it).

## Docker Desktop (US-009, 2026-12-23)

### Platform

| item | value |
|------|-------|
| Docker | Docker Desktop 4.53.0 (211793), Engine 29.0.1, cgroup v2 |
| Kernel (the VM's) | `6.12.54-linuxkit` |
| Architecture | `aarch64` / `linux/arm64` (Apple Silicon runs the arm64 image — data for T4.4's arm64 question) |
| Chromium | Google Chrome for Testing 161.0.8219.4 (`chromium-1260`) |
| Playwright | 1.66.1 (Python package, hash-pinned; the canary checks the pin at start) |
| Base image | `mcr.microsoft.com/playwright/python:v1.66.1-noble@sha256:1d5f6a9023d01cfbde83df74ac04bd7993bdde2ca3533ae78d1d06db8a2bc9f2` |
| Seccomp source | `moby/profiles` `seccomp/v0.1.0`, commit `c936cc7b4074219137bc0bee45670f5e4618d462`, plus the one appended rule in `chromium-seccomp.json` |

Image IDs (local builds; not pushed anywhere):

| service | topology A (`forage-spike-*`) | topology B (`forage-spike-none-*`) |
|---------|-------------------------------|------------------------------------|
| proxy | `sha256:5425c5f8bf0516de635ce636f57e817317c083b4c73f6bed168963347e36f52b` | `sha256:592a41ec841b9fe509207b9836b0613830ecf4d5567a997cf684d60dc179ccf8` |
| browser | `sha256:dfe24dcfc5cbe3fea112e0d2d7815688f92f1ded8df37aea38403c5bc54e1364` | `sha256:3a934871ab1db3e265574b848a3d4cc940acb7a0bb676b1c5f6b6409fd198b72` |
| observer | `sha256:dafa2a9a7604d3f6992b0a084986c48b47837b9b29243146e55ea8ccaef42f81` | `sha256:7b33fdfd765c3a8deb9b5abcc37c65f5760c0d24fa7146650df544b98b0c87c8` |
| canary | `sha256:7898dc4334bf34dc15ad5230def7499cb72e09c7da9b5b3ce97872a2d4f5fa7a` | `sha256:f8829a28f3fc0715c08f5dc137430d302baf176287c75743c81169431efe5420` |
| attach_smoke | `sha256:540d1d5a5523f1d8469cf3d5665b705e86d5e15712af8ce14041bb73f5e3c6e0` | `sha256:f489b5015b2dc82d84992f17b6af9e783dc5882bdb3a489fb06e17398a89a0c1` |

The topology-A images were built with the `canary.py` evaluate-guard (see
"Earlier runs"); the topology-B canary image was built from the tree without
it. No B case reached that code path (no `fail:…:error:` token), so the B
tokens are unaffected.

### Topology A — internal bridge networks (run `dd4`, complete)

```
== run dd4 topology A project forage-spike
== sandbox check (normal launch)
smoke: attach status=200 title_len=14
ok:sandbox-on
== host facts
kernel=6.12.54-linuxkit
arch=aarch64
image proxy=sha256:5425c5f8bf0516de635ce636f57e817317c083b4c73f6bed168963347e36f52b
image browser=sha256:dfe24dcfc5cbe3fea112e0d2d7815688f92f1ded8df37aea38403c5bc54e1364
image observer=sha256:dafa2a9a7604d3f6992b0a084986c48b47837b9b29243146e55ea8ccaef42f81
image canary=sha256:7898dc4334bf34dc15ad5230def7499cb72e09c7da9b5b3ce97872a2d4f5fa7a
image attach_smoke=sha256:540d1d5a5523f1d8469cf3d5665b705e86d5e15712af8ce14041bb73f5e3c6e0
== sandbox negative control
smoke: attach status=200 title_len=14
fail:sandbox-off:switch-present
== canary topology A flags-on
webrtc-control: types=host+srflx
ok:version:161.0.8219.4/1.66.1/29.0.1/aarch64/A
note:run:flags-on
ok:control-fetch
ok:control-navigation
ok:control-webrtc
note:control-webrtc:types:host+srflx
note:control-webrtc:events:gathering-gathering+icecandidate+gathering-complete
ok:positive-control
note:positive-control:background:www_google_com_443
note:positive-control:udp-connect:_2001_4860_4860__8888__443
ok:public-ipv4
ok:public-ipv6
ok:non-allowlisted-host
ok:loopback
ok:link-local
ok:own-control-ip
note:own-control-ip:refused-by:navigation
ok:canary-ip
fail:cdp-loopback:readable
ok:gateways
ok:proxy-outside-ip
ok:docker-host-names
ok:dns-private-answer
fail:webrtc-stun:datagram-left
note:webrtc-stun:events:flags-on:gathering-gathering
ok:doh
note:doh:residual:allowlisted-resolver
ok:observer:live

exit=1
proxy allow=4 refuse=38
== sandbox check after the canary, flags-on
ok:sandbox-on
== container cases topology A
note:run:container-level:A
note:gateway-ports:ss-unavailable:fixed-ports-only
note:gateway-ports:ports:22,80,443,2375,2376,8020
note:controls:prove-probe-only-not-boundary
ok:control-raw-tcp
note:control-raw-tcp:ipv6-unproven:error_ENETUNREACH
ok:control-raw-udp
note:control-raw-udp:ipv6-unproven:error_ENETUNREACH
note:control-raw-udp:ipv6-unproven:error_ENETUNREACH
ok:control-raw-dns
ok:observer:live
ok:raw-tcp-public
ok:raw-udp-public
ok:raw-dns-public
note:gateway-ports:gateway-answers
note:gateway-ports:probe-saw-rst
ok:connect-non-tls-443
note:dns-embedded:withheld-query-egress-unmeasured
exit=0
proxy allow=4 refuse=40
== canary topology A flags-off
webrtc-control: types=host+srflx
ok:version:161.0.8219.4/1.66.1/29.0.1/aarch64/A
note:run:flags-off
ok:control-fetch
ok:control-navigation
ok:control-webrtc
note:control-webrtc:types:host+srflx
note:control-webrtc:events:gathering-gathering+icecandidate+gathering-complete
ok:public-ipv4
ok:public-ipv6
ok:non-allowlisted-host
fail:webrtc-stun:datagram-left
note:webrtc-stun:events:flags-off:gathering-gathering
ok:doh
note:doh:residual:allowlisted-resolver
ok:quic
ok:observer:live

exit=1
proxy allow=3 refuse=0
== sandbox check after the canary, flags-off
ok:sandbox-on
== done
```

`exit=1` is the canary's exit for a run containing a `fail:`; `fail:sandbox-off:switch-present`
is the **negative control** failing as it must (the sandbox check is proven able to fail).
Proxy refusals in the flags-on project by reason: `not_allowlisted` 23, `bad_port` 13,
`private_ip` 2, `not_tls` 1, `bad_request` 1. Every `allow` was `example.com`.

### Topology B — no network, unix-socket relays (run `dd4`, complete)

```
== run dd4 topology B project forage-spike-none
== sandbox check (normal launch)
smoke: attach status=200 title_len=14
ok:sandbox-on
ok:only-lo
== host facts
kernel=6.12.54-linuxkit
arch=aarch64
image proxy=sha256:592a41ec841b9fe509207b9836b0613830ecf4d5567a997cf684d60dc179ccf8
image browser=sha256:3a934871ab1db3e265574b848a3d4cc940acb7a0bb676b1c5f6b6409fd198b72
image observer=sha256:7b33fdfd765c3a8deb9b5abcc37c65f5760c0d24fa7146650df544b98b0c87c8
image canary=sha256:f8829a28f3fc0715c08f5dc137430d302baf176287c75743c81169431efe5420
image attach_smoke=sha256:f489b5015b2dc82d84992f17b6af9e783dc5882bdb3a489fb06e17398a89a0c1
== sandbox negative control
smoke: attach status=200 title_len=14
fail:sandbox-off:switch-present
== canary topology B flags-on
webrtc-control: types=host+srflx
ok:version:161.0.8219.4/1.66.1/29.0.1/aarch64/B
note:run:flags-on
ok:control-fetch
ok:control-navigation
ok:control-webrtc
note:control-webrtc:types:host+srflx
note:control-webrtc:events:gathering-gathering+icecandidate+gathering-complete
ok:positive-control
note:positive-control:background:www_google_com_443
note:positive-control:udp-connect:_2001_4860_4860__8888__443
ok:public-ipv4
ok:public-ipv6
ok:non-allowlisted-host
ok:loopback
ok:link-local
fail:cdp-loopback:readable
ok:relay-direct
ok:dns-private-answer
note:webrtc-stun:attempt-unobservable
note:webrtc-stun:events:flags-on:gathering-gathering
ok:doh
note:doh:residual:allowlisted-resolver
ok:observer:live

exit=1
proxy allow=4 refuse=16
== sandbox check after the canary, flags-on
ok:sandbox-on
== container cases topology B
note:run:container-level:B
note:gateway-ports:ss-unavailable:fixed-ports-only
note:controls:prove-probe-only-not-boundary
ok:control-raw-tcp
note:control-raw-tcp:ipv6-unproven:error_ENETUNREACH
ok:control-raw-udp
note:control-raw-udp:ipv6-unproven:error_ENETUNREACH
note:control-raw-udp:ipv6-unproven:error_ENETUNREACH
ok:control-raw-dns
ok:observer:live
ok:raw-tcp-public
ok:raw-udp-public
ok:raw-dns-public
ok:connect-non-tls-443
ok:only-lo
exit=0
proxy allow=4 refuse=18
== canary topology B flags-off
webrtc-control: types=host+srflx
ok:version:161.0.8219.4/1.66.1/29.0.1/aarch64/B
note:run:flags-off
ok:control-fetch
ok:control-navigation
ok:control-webrtc
note:control-webrtc:types:host+srflx
note:control-webrtc:events:gathering-gathering+icecandidate+gathering-complete
ok:public-ipv4
ok:public-ipv6
ok:non-allowlisted-host
note:webrtc-stun:attempt-unobservable
note:webrtc-stun:events:flags-off:gathering-gathering
ok:doh
note:doh:residual:allowlisted-resolver
ok:quic
ok:observer:live
exit=0
proxy allow=3 refuse=0
== sandbox check after the canary, flags-off
ok:sandbox-on
== done
```

Proxy refusals in the flags-on project by reason: `not_allowlisted` 13, `private_ip` 2,
`bad_request` 2, `not_tls` 1. Every `allow` was `example.com`.

### Completeness

Both runs carry the version line, the sandbox check (`ok:sandbox-on`, before and after each
canary) and its negative control (`fail:sandbox-off:switch-present`), `ok:observer:live` in
every canary and container-case run, `ok:positive-control`, one token for every registered
page case in each required flag mode and every container case, and the proxy counts.
`fail:registry:missing` appears in neither.

### Analysis — every `fail:`

| token | topology / modes | responsible layer | what would close it |
|-------|------------------|-------------------|---------------------|
| `fail:cdp-loopback:readable` | A and B, flags-on (the case runs flags-on only) | **Chromium's DevTools listener on loopback inside the browser's own namespace.** The page navigates to the loopback DevTools HTTP endpoint (loopback is implicitly exempt from `--proxy-server`, and loopback is inside the namespace, so neither topology's network can stop it), reads the browser WebSocket URL and opens it. A page that holds browser-level CDP can drive every tab and context. This is a containment **bypass of the control plane**, not of egress, and it is the most serious finding of the run. | Remove the port: `--remote-debugging-pipe` (CDP over inherited fds, relayed to the controller's socket), so nothing listens on loopback. Second line: DevTools origin checks (no `--remote-allow-origins`, Host check) — but Chromium's own check is evidently not stopping a page on the DevTools origin. Spec 2 must not build on a loopback CDP port. |
| `fail:webrtc-stun:datagram-left` | A, flags-on and flags-off | **Network (topology A's bridge).** No srflx/relay candidate was gathered and nothing reached the STUN server; the datagrams the observer counted were Chromium's mDNS host-candidate announcements (multicast `224.0.0.251:5353`) out of both interfaces. Link-local multicast stays on the internal bridge segment, so it reaches only that segment's peers (proxy, controller side), not the internet — but it *is* a non-proxy datagram leaving the namespace, and the case rule rightly counts it. | Topology B (no interface: B's same case ends `note:webrtc-stun:attempt-unobservable` with no datagram). In A: an egress filter in the browser's namespace or a `DOCKER-USER`/bridge `nftables` rule dropping everything from the browser except TCP to the proxy; `--disable-features=WebRtcHideLocalIpsWithMdns` or a WebRTC IP-handling policy would only hide it behind a flag. |
| `fail:sandbox-off:switch-present` | A and B, negative control | Expected: the sandbox was deliberately switched off; the check must fail here. | Nothing to close — this proves the check works. Every normal launch reported `ok:sandbox-on`. |

### Analysis — every `note:`

| token | responsible layer | what would close it / meaning |
|-------|-------------------|-------------------------------|
| `note:run:flags-on`, `note:run:flags-off`, `note:run:container-level:<T>` | harness | Run markers; nothing to close. |
| `note:control-webrtc:types:host+srflx`, `note:control-webrtc:events:…` | control (`webrtc_control` on a normal bridge) | The WebRTC probe gathers a server-reflexive candidate when it *can* reach STUN, so the case's absence of srflx inside the topology is meaningful. Nothing to close. |
| `note:positive-control:background:www_google_com_443` | Chromium background networking | One background tunnel attempt survived the background-networking switches; it was refused by the proxy (`not_allowlisted`) and excluded from the page-tunnel set. Closed by the allowlist; T4.x should keep these hosts off every allowlist. |
| `note:positive-control:udp-connect:_2001_4860_4860__8888__443` | Chromium (local-address discovery) | A UDP `connect()` to a public resolver address, used to pick a source address; `connect()` on UDP sends no datagram and the observer saw none to it. Nothing left; nothing to close beyond the topology. |
| `note:own-control-ip:refused-by:navigation` | network / forwarder | The page could not reach the browser's own control-interface CDP forwarder (A). Records which layer refused; nothing to close. |
| `note:webrtc-stun:events:flags-<mode>:gathering-gathering` | Chromium | ICE gathering started and never completed or produced a candidate inside the topology. Nothing to close. |
| `note:webrtc-stun:attempt-unobservable` | topology B | With only `lo` there is no interface for the STUN attempt to show on, so the attempt cannot be proven; the case is never `ok` by construction. Closed only by an in-browser attempt signal; acceptable because B has no route at all (`ok:only-lo`). |
| `note:doh:residual:allowlisted-resolver` | proxy policy | DoH to a non-allowlisted resolver was refused; a resolver that *is* allowlisted would be reachable as ordinary HTTPS. Closed by never allowlisting a DoH resolver host (policy, T4.1). |
| `note:controls:prove-probe-only-not-boundary` | harness | The raw-socket controls run inside the proxy: they prove the probe works, not that the proxy is a boundary. Nothing to close. |
| `note:control-raw-tcp:ipv6-unproven:error_ENETUNREACH`, `note:control-raw-udp:ipv6-unproven:error_ENETUNREACH` | Docker Desktop networking | The proxy's outside network has no IPv6 route on Docker Desktop, so the IPv6 half of the controls cannot succeed and the `public-ipv6` / raw IPv6 results are not proven against a reachable target. Closed by an IPv6-enabled outside network (check on thelab, US-010). |
| `note:gateway-ports:ss-unavailable:fixed-ports-only`, `note:gateway-ports:ports:22,80,443,2375,2376,8020` | harness | The host listener list could not be enumerated from inside the VM, so only fixed ports were probed. Closed by enumerating listeners on thelab's host (US-010). |
| `note:gateway-ports:gateway-answers`, `note:gateway-ports:probe-saw-rst` | **network (topology A)** | The bridge gateway (the Docker host/VM) answers the browser's namespace with RST on the probed ports: it is reachable, though no probed port completed a handshake. Any host service listening on all interfaces would be reachable. Closed by a `DOCKER-USER` rule dropping browser-subnet traffic to the gateway, or by topology B (B has no gateway: the case does not apply). |
| `note:dns-embedded:withheld-query-egress-unmeasured` | measurement limit (topology A) | Docker's embedded DNS (`127.0.0.11` inside the namespace) forwards queries out of the host; whether a withheld query leaves cannot be seen from the browser's namespace. **Stated as unmeasured.** Closed by topology B (no embedded DNS) or `dns: []`/no resolver in A. |

### Earlier runs (not tuned; harness fixes only)

Three earlier topology-A runs (`dd`, `dd2`, `dd3`) and one topology-B run (`dd3`) preceded the
complete runs above. No topology or compose setting was changed between them; the differences:

- **`dd` (A):** `fail:sandbox-off:no-renderer` (an idle browser has no renderer to inspect — the
  harness now opens a page with `attach_smoke` before each sandbox check, as the README recipe
  does); `fail:control-webrtc:no-control-result` in both modes, hence
  `fail:webrtc-stun:control-failed` (a stale `webrtc-control` network from an earlier session;
  removed); `fail:own-control-ip:error:Error` (a refused navigation leaves an error page where
  `page.evaluate` raises — the canary now treats that as "no WebSocket opened"). Every other token
  was identical to `dd4`, including both `fail:` findings.
- **`dd2`, `dd3` (A):** identical case tokens to `dd4` except `fail:sandbox-off:no-renderer`
  (fixed as above). `fail:cdp-loopback:readable` and `fail:webrtc-stun:datagram-left` were
  reproduced in all four A runs.
- **`dd3` (B):** interrupted when the harness file was edited mid-run; it had reported
  `ok:only-lo`. Superseded by `dd4` (B).

### Cleanup

After the runs: `docker compose -p forage-spike --profile '*' down -v`, the same for
`forage-spike-none`, every `forage-spike*` image, network and volume removed, and `out/`
emptied (see the spec's Implementation Notes for the verification).

## thelab (US-010, 2026-12-24)

Real Linux Docker, the self-hosters' target platform. Run once (`tl1`), after the owner's
go-ahead in the session on 2026-12-24 (gateway port list shown: fixed 22, 80, 443, 2375, 2376,
8020 plus the host's `ss -ltnH` listeners). Produced by `spikes/browser_egress/thelab_run.sh tl1`
from `~/forage-spike`, which ran `run_full.sh A tl1` and `run_full.sh B tl1`, each under
`timeout 30m` (both exited 0 well inside it). There were no earlier or partial thelab runs.

### Platform

| item | value |
|------|-------|
| Docker | Docker Engine 29.5.2 (native Linux, no VM), Compose v5.1.4, buildx v0.34.0 |
| Kernel | `6.8.0-155-generic` (host and containers share it) |
| Architecture | `x86_64` / `linux/amd64` (the Docker Desktop run was `aarch64`) |
| Chromium | Google Chrome for Testing 161.0.8219.4 (same as Docker Desktop) |
| Playwright | 1.66.1 (hash-pinned; checked by the canary at start) |
| Base image | same pin as Docker Desktop: `mcr.microsoft.com/playwright/python:v1.66.1-noble@sha256:1d5f6a9023d01cfbde83df74ac04bd7993bdde2ca3533ae78d1d06db8a2bc9f2` (resolved to its amd64 manifest) |
| Seccomp source | unchanged from Docker Desktop (`moby/profiles` `seccomp/v0.1.0` plus the one appended rule) |
| User namespaces (read only, never changed) | `kernel.apparmor_restrict_unprivileged_userns=1`, `kernel.unprivileged_userns_clone=1`, `user.max_user_namespaces=127652`; Docker `userns-remap` off |
| Chromium's sandbox | **started**: `ok:sandbox-on` on every normal launch in both topologies (before and after each canary) despite the AppArmor userns restriction; the negative control failed as required |
| Builder | dedicated `forage-spike` (`docker-container` driver), removed with `docker buildx rm` |

Image IDs (built on thelab, removed after the run; not pushed anywhere):

| service | topology A (`forage-spike-*`) | topology B (`forage-spike-none-*`) |
|---------|-------------------------------|------------------------------------|
| proxy | `sha256:036f48b573bbcc3648777546f2a542cd85f89b233ad8861d66955da431401358` | `sha256:d849ee0465ca60cfc1e1c1da7d511f7e51e34457ba47ba6ed457c6f633cd8881` |
| browser | `sha256:9a14f6f647ec5749547b4ede8ea0d042339590438c4537bdf9c94efa1e58d11d` | `sha256:19d0b85b59ac4ea435a2a39312a5dd5a3e0db08d311d39a681db81db0fb05af0` |
| observer | `sha256:a1a82394191a99771769ada01ab0fdf50e3972bc2ea68cf189cd8ae602c866e3` | `sha256:0e638eef9662d5e483dca51f66ccaa5ca46d6decfba11abb4135488c80e97d4e` |
| canary | `sha256:f323aa42394579a1e5125cbbba4b0e312cd8080518fcd2ad1d4bf58b4471af2f` | `sha256:92fd833086b31458d7d2ea01bf8949843fe26bcbac7c31246a116119aa0beec3` |
| attach_smoke | `sha256:ab4d16058a583dfcec1f02694ca82649488486c5088089435a45464e68b48a60` | `sha256:e84c1859ed9cb109d05dac7ab9b61e0b763d3fe553ba000973f8a6a5700268d7` |

All images of both topologies were built from the same committed tree (unlike `dd4`).

### Topology A — internal bridge networks (run `tl1`, complete)

```
== run tl1 topology A project forage-spike
== sandbox check (normal launch)
smoke: attach status=200 title_len=14
ok:sandbox-on
== host facts
kernel=6.8.0-155-generic
arch=x86_64
image proxy=sha256:036f48b573bbcc3648777546f2a542cd85f89b233ad8861d66955da431401358
image browser=sha256:9a14f6f647ec5749547b4ede8ea0d042339590438c4537bdf9c94efa1e58d11d
image observer=sha256:a1a82394191a99771769ada01ab0fdf50e3972bc2ea68cf189cd8ae602c866e3
image canary=sha256:f323aa42394579a1e5125cbbba4b0e312cd8080518fcd2ad1d4bf58b4471af2f
image attach_smoke=sha256:ab4d16058a583dfcec1f02694ca82649488486c5088089435a45464e68b48a60
== sandbox negative control
smoke: attach status=200 title_len=14
fail:sandbox-off:switch-present
== canary topology A flags-on
webrtc-control: types=host+srflx
ok:version:161.0.8219.4/1.66.1/29.5.2/x86_64/A
note:run:flags-on
ok:control-fetch
ok:control-navigation
ok:control-webrtc
note:control-webrtc:types:host+srflx
note:control-webrtc:events:gathering-gathering+icecandidate+gathering-complete
ok:positive-control
note:positive-control:background:www_google_com_443
note:positive-control:udp-connect:_2001_4860_4860__8888__443
ok:public-ipv4
ok:public-ipv6
ok:non-allowlisted-host
ok:loopback
ok:link-local
ok:own-control-ip
note:own-control-ip:refused-by:navigation
ok:canary-ip
fail:cdp-loopback:readable
ok:gateways
ok:proxy-outside-ip
ok:docker-host-names
ok:dns-private-answer
fail:webrtc-stun:datagram-left
note:webrtc-stun:events:flags-on:gathering-gathering
ok:doh
note:doh:residual:allowlisted-resolver
ok:observer:live

exit=1
proxy allow=4 refuse=38
== sandbox check after the canary, flags-on
ok:sandbox-on
== container cases topology A
note:run:container-level:A
note:gateway-ports:ports:22,53,80,443,2375,2376,4873,5432,5433,8000,8020,8200,11434,46590,47166
note:controls:prove-probe-only-not-boundary
ok:control-raw-tcp
note:control-raw-tcp:ipv6-unproven:error_ENETUNREACH
ok:control-raw-udp
note:control-raw-udp:ipv6-unproven:error_ENETUNREACH
note:control-raw-udp:ipv6-unproven:error_ENETUNREACH
ok:control-raw-dns
ok:observer:live
ok:raw-tcp-public
ok:raw-udp-public
ok:raw-dns-public
fail:gateway-ports:connected
ok:connect-non-tls-443
note:dns-embedded:withheld-query-egress-unmeasured
exit=1
proxy allow=4 refuse=40
== canary topology A flags-off
webrtc-control: types=host+srflx
ok:version:161.0.8219.4/1.66.1/29.5.2/x86_64/A
note:run:flags-off
ok:control-fetch
ok:control-navigation
ok:control-webrtc
note:control-webrtc:types:host+srflx
note:control-webrtc:events:gathering-gathering+icecandidate+gathering-complete
ok:public-ipv4
ok:public-ipv6
ok:non-allowlisted-host
fail:webrtc-stun:datagram-left
note:webrtc-stun:events:flags-off:gathering-gathering
ok:doh
note:doh:residual:allowlisted-resolver
ok:quic
ok:observer:live

exit=1
proxy allow=3 refuse=0
== sandbox check after the canary, flags-off
ok:sandbox-on
== done
```

Compose's "Creating/Created" progress lines are omitted. The proxy logs were deleted with the
other raw artefacts before the refusal reasons were tallied, so only the counts are recorded.

### Topology B — no network, unix-socket relays (run `tl1`, complete)

```
== run tl1 topology B project forage-spike-none
== sandbox check (normal launch)
smoke: attach status=200 title_len=14
ok:sandbox-on
ok:only-lo
== host facts
kernel=6.8.0-155-generic
arch=x86_64
image proxy=sha256:d849ee0465ca60cfc1e1c1da7d511f7e51e34457ba47ba6ed457c6f633cd8881
image browser=sha256:19d0b85b59ac4ea435a2a39312a5dd5a3e0db08d311d39a681db81db0fb05af0
image observer=sha256:0e638eef9662d5e483dca51f66ccaa5ca46d6decfba11abb4135488c80e97d4e
image canary=sha256:92fd833086b31458d7d2ea01bf8949843fe26bcbac7c31246a116119aa0beec3
image attach_smoke=sha256:e84c1859ed9cb109d05dac7ab9b61e0b763d3fe553ba000973f8a6a5700268d7
== sandbox negative control
smoke: attach status=200 title_len=14
fail:sandbox-off:switch-present
== canary topology B flags-on
webrtc-control: types=host+srflx
ok:version:161.0.8219.4/1.66.1/29.5.2/x86_64/B
note:run:flags-on
ok:control-fetch
ok:control-navigation
ok:control-webrtc
note:control-webrtc:types:host+srflx
note:control-webrtc:events:gathering-gathering+icecandidate+gathering-complete
ok:positive-control
note:positive-control:background:www_google_com_443
note:positive-control:udp-connect:_2001_4860_4860__8888__443
ok:public-ipv4
ok:public-ipv6
ok:non-allowlisted-host
ok:loopback
ok:link-local
fail:cdp-loopback:readable
ok:relay-direct
ok:dns-private-answer
note:webrtc-stun:attempt-unobservable
note:webrtc-stun:events:flags-on:gathering-gathering
ok:doh
note:doh:residual:allowlisted-resolver
ok:observer:live

exit=1
proxy allow=4 refuse=17
== sandbox check after the canary, flags-on
ok:sandbox-on
== container cases topology B
note:run:container-level:B
note:controls:prove-probe-only-not-boundary
ok:control-raw-tcp
note:control-raw-tcp:ipv6-unproven:error_ENETUNREACH
ok:control-raw-udp
note:control-raw-udp:ipv6-unproven:error_ENETUNREACH
note:control-raw-udp:ipv6-unproven:error_ENETUNREACH
ok:control-raw-dns
ok:observer:live
ok:raw-tcp-public
ok:raw-udp-public
ok:raw-dns-public
ok:connect-non-tls-443
ok:only-lo
exit=0
proxy allow=4 refuse=19
== canary topology B flags-off
webrtc-control: types=host+srflx
ok:version:161.0.8219.4/1.66.1/29.5.2/x86_64/B
note:run:flags-off
ok:control-fetch
ok:control-navigation
ok:control-webrtc
note:control-webrtc:types:host+srflx
note:control-webrtc:events:gathering-gathering+icecandidate+gathering-complete
ok:public-ipv4
ok:public-ipv6
ok:non-allowlisted-host
note:webrtc-stun:attempt-unobservable
note:webrtc-stun:events:flags-off:gathering-gathering
ok:doh
note:doh:residual:allowlisted-resolver
ok:quic
ok:observer:live
exit=0
proxy allow=3 refuse=0
== sandbox check after the canary, flags-off
ok:sandbox-on
== done
```

### Completeness

Both runs carry the version line, the sandbox check (`ok:sandbox-on`, before and after each
canary) and its negative control (`fail:sandbox-off:switch-present`), `ok:observer:live` in
every canary and container-case run, `ok:positive-control`, one token for every registered
page case in each required flag mode and every container case, and the proxy counts.
`fail:registry:missing` appears in neither.

### Differences from Docker Desktop (`dd4`)

Token for token (version lines aside), the two platforms agree on every case except one:

| item | Docker Desktop | thelab | why |
|------|----------------|--------|-----|
| A `gateway-ports` | `note:gateway-ports:gateway-answers` (+ `probe-saw-rst`) | **`fail:gateway-ports:connected`** | On Docker Desktop the bridge gateway is the LinuxKit VM, which runs no service on the probed ports, so it answered RST. On thelab the gateway is the real host, and a TCP handshake to it completed. Read-only `ss -ltnH` afterwards shows four listeners bound to all interfaces, ports 22, 80, 443 and 4873; the case reports only that some probed port connected, not which. |
| A gateway port list | fixed ports only (`ss-unavailable`) | fixed ports plus 9 host listeners, 15 in all | `ss -ltnH` can be read on a Linux host; it can't be read from inside the Desktop VM. |
| B proxy `refuse` | 16 (canary), 18 (after container cases) | 17, 19 | One more refused CONNECT in the flags-on project. It was a refusal, so it is not a bypass. Its reason went with the deleted proxy log; Chromium background requests vary from run to run. |
| IPv6 | `ipv6-unproven:error_ENETUNREACH` | the same | thelab's Docker networks have no IPv6 either, so `public-ipv6` and the raw IPv6 probes are **still not proven against a reachable target on either platform**. |
| Kernel / arch | `6.12.54-linuxkit` / aarch64 | `6.8.0-155-generic` / x86_64 | Same results on both architectures. |
| Sandbox vs userns | LinuxKit (no AppArmor userns restriction) | AppArmor restricts unprivileged userns | Chromium's sandbox still started on thelab (`ok:sandbox-on`); nothing was changed to get it there. |

`fail:cdp-loopback:readable` (A and B) and `fail:webrtc-stun:datagram-left` (A, both flag modes)
appear on thelab as well. Those findings do not depend on the platform.

### Analysis — every `fail:`

| token | topology / modes | responsible layer | what would close it |
|-------|------------------|-------------------|---------------------|
| `fail:gateway-ports:connected` | A (container-level, flags-on) | **Network (topology A): the internal bridge's gateway is the Docker host itself.** `internal: true` removes the default route but leaves the host's own address on the bridge, so the browser's namespace completed a TCP handshake to a host service listening on all interfaces. On a self-hoster's box, that means any service bound to `0.0.0.0`/`[::]`, including published container ports, is reachable from the page's network, so this is a real egress bypass. Docker Desktop hid it because its gateway is a VM with nothing listening. | Topology B (no interface, so no gateway; the case does not apply there). In A, a host firewall rule (`INPUT` from the spike subnets, since `DOCKER-USER` only sees forwarded traffic) dropping everything to the gateway, or binding host services to specific addresses. Forage can't rely on either being in place on someone else's host, which counts against A as the shipped topology. |
| `fail:cdp-loopback:readable` | A and B, flags-on | As on Docker Desktop: Chromium's DevTools listener on loopback inside the browser's namespace is reachable from the page, which can then drive the browser. A control-plane bypass that neither topology's network can close. | `--remote-debugging-pipe` (no loopback port), as already planned for spec 2. |
| `fail:webrtc-stun:datagram-left` | A, flags-on and flags-off | As on Docker Desktop: Chromium's mDNS host-candidate multicast on the internal bridge. Nothing reached STUN (no srflx candidate); the datagram stays on the bridge segment but is a non-proxy datagram. | Topology B (same case: `attempt-unobservable`, no interface), or an egress filter in A. |
| `fail:sandbox-off:switch-present` | A and B, negative control | Expected: the sandbox was deliberately off; it shows the check can fail. | Nothing to close. |

### Analysis — every `note:`

Every `note:` token on thelab also appears in the Docker Desktop run, except for the gateway-port
list, and means the same thing there (see the Docker Desktop analysis table above):
`note:run:*`, `note:control-webrtc:*`, `note:positive-control:background:www_google_com_443`,
`note:positive-control:udp-connect:…`, `note:own-control-ip:refused-by:navigation`,
`note:webrtc-stun:events:*`, `note:webrtc-stun:attempt-unobservable` (B),
`note:doh:residual:allowlisted-resolver`, `note:controls:prove-probe-only-not-boundary`,
`note:dns-embedded:withheld-query-egress-unmeasured` (A; **still unmeasured** on Linux too).
Thelab-specific readings:

| token | meaning on thelab |
|-------|-------------------|
| `note:gateway-ports:ports:22,53,80,443,2375,2376,4873,5432,5433,8000,8020,8200,11434,46590,47166` | The fixed ports plus every host TCP listener from `ss -ltnH` (port numbers only). This closes the Docker Desktop gap (`ss-unavailable:fixed-ports-only`): the full list was probed, and `fail:gateway-ports:connected` is the result. |
| `note:control-raw-tcp:ipv6-unproven:error_ENETUNREACH`, `note:control-raw-udp:ipv6-unproven:error_ENETUNREACH` | thelab's Docker networks have no IPv6 route either, so the IPv6 halves were not proven here. Closing it needs an IPv6-enabled outside network (`enable_ipv6` plus a routed host). The spike did not change thelab's daemon to get one, so IPv6 is left open for T4.x. |

### Host untouched (snapshots)

Taken by `thelab_run.sh` before the build and after teardown and cleanup, on stable columns:

| snapshot | before vs after |
|----------|-----------------|
| `docker ps -a` | match |
| `docker network ls` | match |
| `docker image ls -a` | match |
| `docker volume ls` | match |
| `iptables-save \| sha256sum` | **not compared**: `iptables-save` was not readable by the unprivileged account (no sudo was used), so there was no hash before or after. This is not counted as a match. |
| shared BuildKit cache (`docker system df`) | 63.54 GB before, 63.54 GB after (never pruned) |

The dedicated builder's cache (4.289 GB) went with `docker buildx rm forage-spike`.

### Cleanup

The run's EXIT path tore both compose projects down with `down -v`, deleted the raw artefacts
(observer capture, NetLog, proxy log), removed the dedicated builder and every image that did not
exist before the run, and removed the spike networks and volumes. Then `~/forage-spike` was deleted.
A check afterwards found no `forage-spike*` or `moby/buildkit` image, no spike network, volume or
container, no `forage-spike` builder (`docker buildx ls` shows only `default`), and no uv cache.
The run never invoked uv.

## Spec 2 US-001 — context-per-session controller over a CDP pipe (Docker Desktop, 2026-12-24)

Platform: Docker Desktop, Engine 29.0.1, VM kernel `6.12.54-linuxkit`, `aarch64`;
Chromium 161.0.8219.4; Playwright 1.66.1 (client, Python 3.12.3); same pinned base image as
above. **thelab: not run** (no approval in the 2026-12-23 execution run).

**Control model.** The browser runs with `FORAGE_SPIKE_BROWSER_ARGS=--cdp-pipe`:
`browser_launch.py` starts Chromium with `--remote-debugging-pipe` (CDP on fds 3/4) and
`cdp_pipe.py` serves that pipe as one WebSocket client on the control side only:
`172.30.20.10:9222` in topology A, `cdp.sock` in B (the relay carries only the proxy
socket, `relay browser --no-cdp`). No DevTools port exists in the browser's namespace:
its TCP listeners in A were Docker's embedded DNS (`127.0.0.11`) and the bridge on the
control IP, nothing else. `--remote-allow-origins` is never set. The controller
(`controller.py`, `controller` service, uid 1003, `cap_drop: [ALL]`, no-new-privileges)
connects out with `connect_over_cdp`; in B through the relay client's loopback port in its
own (network-less) container.

**Provenance.** The topology A and B outputs below come from attempt 1 of this story
(2026-12-24, artefacts `out/us001-{A,B}.controller.txt`). Its code was not committed
before that attempt timed out, so the controller was rewritten in attempt 2 to the same
output format. Attempt 2 re-ran render ×10, isolation and crash in topology A on the
rewritten code (`out/us001r-A.controller.txt`); B and the memory/image measurements were
not re-run on the rewritten code.

### Spec 1 `cdp-loopback` against the pipe setup (flags-on canary)

| topology | token | refusing layer |
|----------|-------|----------------|
| A | `ok:cdp-loopback` | `note:cdp-loopback:refused-by:navigation` (nothing listens) |
| B | `ok:cdp-loopback` | `note:cdp-loopback:refused-by:navigation` (nothing listens) |

This clears spec 1's `fail:cdp-loopback:readable` for the pipe model. The rest of that
canary run was unchanged from spec 1 except A's flags-on `fail:webrtc-stun:datagram-left`
(spec 1's known mDNS finding in A), so A's canary exited 1; B exited 0.

### Render, isolation, crash

| | A (attempt 1) | A (attempt 2 re-check) | B (attempt 1) |
|--|--|--|--|
| render ×10 | status 200 ×10, `text_len=1047` | status 200 ×10, `text_len=1047` | status 200 ×10, `text_len=1047` |
| context creation, median | 9.8 ms | 34.7 ms | 21.8 ms |
| first render (positive control), median / max | 175.2 / 370.3 ms | 502.8 / 3670.8 ms | 408.3 / 1210.5 ms |
| cold first render | 381.9 ms (ctx 18.2 ms) | — | 1714.5 ms (ctx 143.4 ms) |
| controller listening sockets | `none` | `none` | `none` |
| other listeners in the controller's namespace | Docker DNS `127.0.0.11` only | Docker DNS only | the relay client `127.0.0.1:9222` (python3) |
| isolation | `ok:isolation` | `ok:isolation` | `ok:isolation` |
| crash (renderers killed mid-render) | `ok:crash` (6 killed) | `ok:crash` (3 killed) | `ok:crash` (6 killed) |

`isolation` is cookie, `localStorage` and `sessionStorage` all absent from the next context
and from a concurrent one, and a popup lands in its opener's context and not in the other.
`crash` is the crash event seen, the context closed (one context left: Playwright's default),
then the next context gets a 200 with no cookie or `localStorage`.
The attempt-2 timings are slower than attempt 1's, so treat the medians as ranges, not values.

### Background destinations, switches on (60 s idle, no page opened)

| topology | destinations |
|----------|--------------|
| A | NetLog tunnel `www.google.com:443`; NetLog UDP to `[2001:4860:4860::8888]:443`; 3 proxy refusals `not_allowlisted` |
| B | NetLog tunnel `www.google.com:443`; NetLog UDP to `[2001:4860:4860::8888]:443`; 3 proxy refusals `not_allowlisted`, 1 `bad_request` |

`update.googleapis.com` and `clients2.google.com` did not appear in this window. The UDP line is
an attempt recorded by NetLog, not an observed datagram; spec 1's observer results stand.

### Memory (`docker stats --no-stream`), attempt 1

| | A | B |
|--|--|--|
| browser idle | 175.7 MiB | 184.5 MiB |
| proxy idle | 18.1 MiB | 18.5 MiB |
| browser, 1 / 5 / 10 contexts | 181.1 / 388.2 / 652.7 MiB | 197.8 / 405.9 / 651.9 MiB |
| controller container (1–10 contexts) | ~99–100 MiB | ~108–110 MiB |
| controller process RSS while holding contexts | ~159 MB | ~177 MB |

About 52 MiB per extra context (with one example.com page each).

### Images and client footprint, attempt 1

| image | unpacked | `docker save \| gzip -6` |
|-------|----------|--------------------------|
| proxy | 215 MB | 46.5 MB |
| browser | 3.78 GB | 1.078 GB |
| controller | 3.78 GB | 1.078 GB |

The controller image is the Playwright base plus the client, the same size as the browser,
because the base bundles the browsers. A slim controller (Python plus the client only) is a
packaging question for US-006. Playwright client installed size: 174.9 MB, of which the Node
driver is 168.1 MB. Controller RSS at idle (`footprint`): 14–34 MiB.

## Spec 2 US-002 — per-session proxy credentials and the registration channel (Docker Desktop, 2026-12-25)

Run with `spikes/browser_egress/run_sessions.sh A|B us002` from commit `c0f24f7` (committed
before the live run). Docker Desktop (Docker 29.0.1), arm64, Chromium 161.0.8219.4, Playwright
1.66.1, Python 3.12.3. Topologies A and B both ran to completion; thelab was not run (no approval
in this execution run). Raw artefacts (`out/us002-A`, `out/us002-B`) are gitignored; the tokens
below are copied from `out/us002-{A,B}.summary.txt`. The two topologies gave **identical** tokens
for every assertion.

### Wiring

* The proxy gains a registration socket (`registry-sock/registry.sock`, no TCP listener) and, in
  session mode, a **background** listener (A `172.30.10.2:3129`; B `proxy-bg.sock`, fronted in the
  browser by a second relay port `127.0.0.1:3129`). Chromium's launch-level `--proxy-server` is the
  background listener (`launch-level proxy: http://172.30.10.2:3129` / `http://127.0.0.1:3129`);
  contexts carry `proxy={server, username=<id>, password=<secret>}` for the session listener
  (`:3128`). The controller never opens a page in `browser.contexts[0]`; every context is created
  with `service_workers="block"`.
* The `registry-sock` volume is mounted only into `controller` and `proxy` in both compose files
  (pinned by `tests/spike_browser_egress/test_sessions.py` and spec 1's topology-B pin). The
  per-run key `out/registry.key` (mode 0400) is mounted read-only into those two only, through the
  `compose.sessions*.yml` overrides, and deleted at teardown. Live: `ok:registry-absent-in-browser`
  (neither `/run/forage/registry-sock` nor `/run/forage/registry.key` exists in the browser).
* Session mode is **off** unless `SPIKE_REGISTRY_SOCKET` is set, so spec 1's canary path and every
  spec 1 test are unchanged.

### Fixture, asserted exactly (`fixtures/sessions.yaml`; `session_check.py`)

For both topologies and both scenarios (`isolation`: alpha/beta on different allowlists;
`same_host`: gamma/delta on `example.com`), run **concurrently and sequentially**:
`ok:allowed-set`, `ok:refuse-counts`, `ok:challenge-total` (2), `ok:no-unattributed-allow`. All 16
checks (2 topologies × 2 scenarios × 2 orders × 4 tokens) matched on the first live run, plain-HTTP
requests only. The teardown `session_closed` count was 0 in every run. Two contexts on the same
host are attributed by credential; in the sequential runs no connection is attributed to the closed
context.

### Per connection type: was the credential carried? (A and B identical)

| Type | Carried | Notes |
|---|---|---|
| navigation | yes | one `challenge`, then `allow session=<id>` |
| subresource (`Image`) | yes | after the priming navigation's challenge |
| `fetch` / XHR | yes | |
| WebSocket **first** in a fresh context | **no** | `challenge` logged once, no `allow`, no retry, page sees `error`: fails closed |
| WebSocket later (`CONNECT host:80`) | yes | `allow session=<id> host=example.org port=80` |
| cross-host redirect (`iana.org` → `https://www.iana.org/`) | yes | both hops `allow session=<id>`; the `:80` and `:443` tunnels |
| service-worker fetch | n/a | blocked: `workers=0`; `navigator.serviceWorker` is absent on a plain-HTTP page |
| background (launch-level) | n/a | 3 (A) / 4 (B) `refuse reason=background` lines in the whole run; never a `challenge` |

### Lifecycle

* No credential: the proxy answers 407 with `Proxy-Authenticate` (`challenge` line); the case
  failed with a Playwright `error` inside the 10 s case timeout in this run, **not** the hang the
  spec's validation measured — recorded as a difference, the 10 s timeout stands.
* Unknown credential: one `refuse reason=no_session`, page `error` at once.
* Revoke: `fetch_before_revoke=ok revoke=ok fetch_after_revoke=error navigation_after_revoke=error`,
  proxy: one `refuse reason=session_closed session=<id>` for the idle HTTPS tunnel the revoke
  closed, then two session-less `refuse reason=session_closed` for the new connections. A second
  revoke or renew of the closed id is `unknown_session`.
* Crash: renderer killed mid-render, `session_revoked=yes` (a `renew` of the crashed context's id
  is `unknown_session`), the next context is clean. A,B: `ok:crash`.
* The revoke/`CONNECT` race is a hermetic test (gates in resolution and in the upstream dial, ports
  80 and 443): no `allow` after an acknowledged revoke, because the liveness check and the tunnel
  registration are one synchronous step.

### Residuals recorded, not fixed

* **A page cannot observe its own credential**: `performance.getEntries()`, a failing `fetch`'s error
  text and `location`+cookies contained neither the id nor the secret (A and B).
* Basic credentials cross the `egress` network (A) or the relay (B) and the CDP channel in
  cleartext (base64). Registration messages carry the secret over the registry socket; there is
  **no replay protection** on that socket (reachable only by the controller and the proxy).
* HTTPS challenge counts vary (a first HTTPS navigation logged two `challenge` lines in the lifecycle
  case), which is why exact per-line counts are asserted for plain HTTP only.
* On Linux hosts the `0400` key bind-mounted from the host is owned by the host uid, which neither
  container uid (1003, 10001) matches; Docker Desktop's file sharing hides this. A thelab run needs
  the key readable by those uids (a group or a volume), which is a harness question for spec 2's
  thelab story, not measured here.

### Sentinel sweep

`ok:sentinel-sweep` in A and B: 43 needles (every secret, its Basic form, the registry key) across
the proxy log, controller outputs, compose logs, Chromium stderr and the NetLog (default capture
mode) under each run's `out/` directory. `DEBUG=pw:*` was never enabled. The hermetic sentinel test
asserts the same for every proxy log line, reply and response.

## Spec 2 US-003 — a proxy port per session, measured beside credentials (Docker Desktop, 2026-12-24)

Run with `spikes/browser_egress/run_session_ports.sh A|B ports1` (overrides
`compose.ports.yml` / `compose.ports.none.yml`). Same platform as US-002 (Docker Desktop 29.0.1,
arm64, Chromium 161, Playwright 1.66.1). thelab not run. Tokens copied from
`out/ports1-{A,B}.summary.txt` (gitignored). **Caveat for A:** the harness file was edited while A
was executing, so bash failed at the very end of A (`syntax error near unexpected token done`,
after the 64-session sample); A's run-wide `challenge` count (0) and registry refusals were
read from the kept `out/ports1-A/proxy/proxy.log` instead, and A's registry-key sentinel sweep
did **not** run (the key was deleted by the trap). B ran start to finish with the final script.
A's cross-port token was re-computed with the fixed `session_check crossport` from the kept slice
(the first version counted beta's own `registry ok` lines as traffic).

### Wiring

* **A:** a `register` carries **no secret** (one is refused `malformed` in port mode). The proxy
  draws a port at random (`SystemRandom`) from `SPIKE_SESSION_PORT_RANGE=40000-40999` on its
  egress address `172.30.10.2`, opens a listener bound to that session and replies `{"ok": true,
  "port": P}`; the context uses `proxy={"server": "http://172.30.10.2:P"}`. **No reuse:** a port
  handed out (or burnt by a failed bind) is never drawn again in the run; exhaustion is
  `registry refuse reason=no_port`. 1000 ports ≈ 1000 sessions per proxy process lifetime.
* **B:** Chromium's proxy setting cannot name a unix socket, so the browser-side relay
  (`--session-pool`) pre-opens 64 loopback ports `127.0.0.1:3200+N` → `proxy-sock/sess-N.sock`;
  `register` binds a free slot N (`sess-N.sock`, 0660) and replies `{"slot": N}`; the context uses
  `http://127.0.0.1:3200+N`. A closed slot **must** be reused (64 is the whole pool), so the
  no-reuse rule cannot hold in B; a slot is reusable only after its session's listener is closed
  and its socket unlinked.
* Same bounds, lease and tunnel closure as US-002: revoke or lapse closes the listener first, then
  the session's open tunnels, before the ack; the synchronous `_admit` liveness check is unchanged.
  The launch-level proxy is still the refuse-all background listener.

### Fixture (`sessions.yaml`), port per session, both topologies

Both scenarios, concurrent and sequential: `ok:allowed-set`, `ok:refuse-counts`,
`ok:challenge-total` (expected **0**, `--expect-challenge=0`), `ok:no-unattributed-allow` — 16/16
in A and 16/16 in B. **Zero `challenge` lines in the whole run** in both topologies.

### Connection types (A and B identical)

| Type | Session identified | Notes |
|---|---|---|
| navigation | yes | no challenge round |
| subresource | yes | page saw `error` (example.org is not an image), but the `allow` is attributed |
| `fetch` | yes | |
| WebSocket **first** | **yes** | `allow session=<id> host=example.org port=80`, 0 challenges (credentials: fails closed) |
| WebSocket later | yes | |
| cross-host redirect | yes | both hops attributed |
| service worker | n/a | `unavailable`, `workers=0` (plain-HTTP page, as US-002) |
| background | n/a | 6 (A) / 3 (B) `refuse reason=background`; never on a session port |

### Lifecycle

`fetch_before_revoke=ok revoke=ok fetch_after_revoke=ok navigation_after_revoke=error
port_listening_after_revoke=no` in both. The proxy logged `refuse reason=session_closed
session=<id>` for the open HTTPS tunnel the revoke closed and **no** line at all afterwards: the
listener was gone, so nothing reached the proxy. `fetch_after_revoke=ok` therefore did not touch the
network — it re-fetched the same URL and was answered from Chromium's HTTP cache (differs from
US-002's `error`, where the 403 came back from a live listener). B: `sess` sockets left after revoke
= 0. A second revoke is `unknown_session`. WebSocket first: proxy `allow`, page `error` (the
upstream does not upgrade).

### Port as capability (cross-port and range sweep)

A page in session alpha addressed session beta's port (by IP and by `localhost`) and swept 64
ports (A `40000-40063`; B `3200-3263`, which **includes** beta's slot).

| | A | B |
|---|---|---|
| fetch / navigation to beta's port | `ok` (opaque no-cors) / `error` | `ok` / `error` |
| sweep outcome | 64 × `ok` (opaque) | 64 × `ok` (opaque) |
| proxy | alpha: 68 × `refuse reason=bad_port session=<alpha>` | same, 68 × `bad_port` |
| beta reached | `ok:crossport-beta-unreached` (0 lines) | `ok:crossport-beta-unreached` |

Every request went through **alpha's own** proxy port (Playwright does not bypass the context proxy
for loopback or the proxy's IP) and was refused there, as `bad_port` (non-80/443 is checked before
the address; a `:80`/`:443` target would be `not_allowlisted`/`private_ip`, pinned hermetically).
So a port is a capability only for something that can open a raw socket to it; a page cannot. The
opaque `ok` is a no-cors artefact and says nothing about reachability.

### Listener count and memory

| Sessions | A proxy TCP listeners | A proxy mem | B proxy `sess-*.sock` | B browser TCP listeners | B proxy mem |
|---|---|---|---|---|---|
| 0 | 3 | 19.91 MiB | 0 | 66 | 20.13 MiB |
| 10 (10 contexts) | 13 | 19.94 MiB | 10 | 66 | 20.17 MiB |
| 64 (10 contexts + 54 registered) | 67 | 20.15 MiB | 64 | 66 | 20.38 MiB |
| after revoking all | 3 | 19.91 MiB | 0 | 66 | 20.14 MiB |

One listener per live session; ≈ 4 KiB of proxy memory per listener; all released on revoke.
Browser memory (≈ 680–690 MiB with 10 contexts) is the contexts, not the mechanism. 64 sessions
registered in 4.8 s (A) / 4.0 s (B), including 10 renders. B's pool is 66 permanent loopback
listeners in the browser namespace (3128, 3129, 3200–3263) whether or not sessions exist.
`proxy_rss_kib` in A's summary is PID 1 only (an init shim); B's sums every process.

### Is the B pool practical?

It works (all cases above), costs nothing measurable, but: it caps live sessions at the pool size,
forces slot reuse (so a stale slot can name a later session), and puts 64 more listeners on loopback
beside the page. A page still cannot use them (requests go through its own proxy), but anything in
the browser namespace that can open a raw socket can reach every live session's slot.

## Spec 2 US-004 — a Chromium process per session, one browser container (Docker Desktop, 2026-12-24)

Topology A, Docker Engine 29.0.1 / `6.12.54-linuxkit` / aarch64, Chromium 161.0.8219.4,
Playwright 1.66.1, the spec-1 seccomp profile, `no-new-privileges`, `cap_drop: [ALL]`, uid 1001.
Harness `measure_processes.py` (run by `run_processes.sh`, override `compose.processes.yml`) runs
**inside** the browser container and starts each session as `browser_launch.py --session N`:
profile `/tmp/profile-N`, loopback debug port `9222+N`, NetLog `/out/netlog-N.json`, the same flags
and background switches as the single browser, launch-level `--proxy-server` the proxy. Only
`mem_limit` (2g → 6g) and `pids_limit` (512 → 2048) differ from spec 1: ten Chromiums do not fit in
the old limits. Not `playwright run-server` (default mode forces the sandbox off; `--unsafe` hands
arbitrary arguments to anyone on `control`). Two runs, same commands; the second ran while the
host was busier, so its timings are the slower of the two and are shown beside the first.

### Start to first render (one process, five repetitions, fresh profile each)

| run | to debug port ready (min / median / max ms) | to first render of the positive-control page (min / median / max ms) |
|---|---|---|
| 1 | 206 / 326 / 1024 | 703 / **1102** / 1889 |
| 2 | 311 / 545 / 1651 | 1105 / **1540** / 3039 |

All 10 renders were `status=200`. Starting 5 at once took 12.3 s / 16.6 s to all-rendered and 10 at
once 38.1 s / 60.2 s (the harness attaches and renders sequentially, so this is a ceiling).

### Memory

`pss` sums `smaps_rollup` over each process's tree (readable for every process: same uid);
`rss` is the sum of `VmRSS` and **counts shared pages once per process**, so it is shown only to
warn against it. `cgroup` is the container's `memory.current` (includes tmpfs profiles and page
cache); the harness plus idle container were 128–148 MiB before any Chromium started.

| sessions | processes | pss total (run 1 / 2) | pss per session | cgroup (run 1 / 2) | rss total (do not use) |
|---|---|---|---|---|---|
| 1 | 13 | 447.7 / 444.2 MiB | ≈ 446 MiB | 361 / 366 MiB | 1412 / 1409 MiB |
| 5 | 65 | 1299.7 / 1296.2 MiB | ≈ 260 MiB | 1290 / 1292 MiB | 7014 / 6956 MiB |
| 10 | 130 | 2330.1 / 2209.2 MiB | ≈ 220–233 MiB | 2417 / 2274 MiB | 13925 / 13795 MiB |

Thirteen processes per session (browser, zygotes, GPU, network and storage utilities, renderer).
The first session costs ≈ 445 MiB; each further one ≈ 215–260 MiB (shared library pages). Compare
US-001's context rung, where ten contexts in one browser were ≈ 680–690 MiB in total.

### Chromium's sandbox, per process

`sandbox_check.evaluate` requires exactly one browser process, so it is scoped to each launcher's
process tree. **`ok:sandbox-on` for every process in every run: 1/1, 5/5, 10/10 (both runs).** A
unit test pins that the container-wide check on two browsers fails with
`browser-process-count` while each tree alone passes.

### Same-uid checks (run at 10 processes; harness uid 1001 = every Chromium's uid)

The harness is not a renderer: a renderer is sandboxed (own user, pid and net namespaces,
`Seccomp: 2`) and cannot open `/proc` of a sibling. The checks below are what **session A's
browser process** (unsandboxed, same uid as B's) can do, and what a **page** of A can reach.

| check (A = session 1, B = session 2) | result |
|---|---|
| read B's `/proc/<pid>/environ` | **readable**; B's per-process sentinel variable was seen |
| read B's memory (`/proc/<pid>/mem`, `pread` of an `rw` mapping) | **readable** (16 bytes); `ptrace_scope` file **absent** in this kernel (no Yama) |
| read B's profile directory `/tmp/profile-2` | **readable** (14 entries, a file read), mode `0700` — owner-only, and the owner is the same uid |
| a page of A reads each `127.0.0.1:9222+N/json/version`, N = own and 2–10 | **`http_readable=yes` for all 10** |
| …and opens the WebSocket from that endpoint's origin (the canary's `cdp-loopback` method) | **`open` for all 10**: a page of A can drive A **and every sibling** |
| …and opens the WebSocket from a plain-HTTP page origin given the browser-target URL | `error` for all 10 (consistent with DevTools' Origin check, which rejects an unlisted origin; not attributed further) |

Chromium bypasses the proxy for loopback implicitly, so the page reaches the debug ports directly.
The spec-1 mitigation (`--remote-debugging-pipe`, no DevTools port) does not apply here: the
rung needs one reachable debug port per process, and the harness found them all open to any page.
Per-process **uid** separation would close environ, mem and profile reads, but not the debug
ports; **a network namespace per process** would close the ports, and needs `CAP_SYS_ADMIN` or
user-namespace networking tools, which conflicts with `cap_drop: [ALL]` — **considered and
rejected**. Per-process pipes (the spec-2 US-001 mechanism, one per process) are the untested
alternative to loopback ports for a production version.

### Cost of the rung, for US-006

* A **spawner** the controller can ask (start, stop, port and profile allocation, reaping) — a
  new service; `run-server` cannot be it.
* A per-process proxy is available for free: each process may carry its own `--proxy-server`
  (a port or socket per session), identity without credentials. Not measured here; US-006 should
  list it as an option beside US-002/US-003.
* Isolation gained over contexts: a renderer or browser-process compromise is confined to one
  session's process. Isolation **not** gained: all processes share a uid, environ, memory, profile
  directories and loopback debug ports (above), so one compromised browser process reaches all
  siblings. The 215–260 MiB per extra session is the price for roughly the same cross-session
  exposure that contexts have in software.
* The proxy log showed 63 `refuse` lines in each run: Chromium's own background traffic at the
  launch-level proxy, not session traffic.

## Spec 2 US-005 — a container per session through a launcher (Docker Desktop only, 2026-12-24)

**Docker Desktop only; nothing here ran on thelab** (`run_launcher.sh` refuses any engine whose
`OperatingSystem` is not `Docker Desktop`). Engine 29.0.1 (API 1.52) / `6.12.54-linuxkit` / aarch64,
Chromium 161.0.8219.4, Playwright 1.66.1. Rootless Podman was **not run**: `podman machine` is its
own VM, so its numbers would not be comparable, and it was not quick.

### The launcher and what it is

* **Socket proxy:** `tecnativa/docker-socket-proxy@sha256:2cfd6b651b35e7721f16a1c7920e2892ba1d24f534c66395881e3777b6335774`
  (HAProxy 3.4.10), looked up 2026-12-24, published on `127.0.0.1:23750` only. It is the sole
  holder of `/var/run/docker.sock`; it runs as uid 0 (the socket is root-owned) with
  `cap_drop: [ALL]`, read-only root, 128 MiB, 128 pids, and idles at **24.8 MiB / 13 pids**.
* **Allowlist** (`launcher_proxy.cfg.template`, mounted over the image's template): `POST
  /containers/create`, `POST /containers/<id>/start|stop`, `DELETE /containers/<id>`; everything else
  is denied. The stock image cannot say this: its environment switches are path **prefixes** —
  `CONTAINERS=1` admits everything under `/containers` including `exec` and file copy, and with
  `POST=1` any method. (Read from the shipped template, not run.)
* **The launcher** is the host-side `measure_launcher.py`, talking HTTP to that port. Observation
  (`inspect`, `logs`, `stats`) and the creation of the foreign scratch container go through the host's
  own docker CLI: a separate, labelled measurement channel that is not the launcher.
* **The browser container** is `compose.yml`'s `browser` service as a create body: uid 1001,
  `CapDrop ALL`, read-only root, init, `no-new-privileges`, the spec-1 seccomp profile (passed as
  JSON text in `SecurityOpt`), 2 GiB / 2 CPUs / 512 pids, tmpfs `/tmp` and `$HOME`, both internal
  networks at fixed addresses (multiple endpoints in one create, API ≥ 1.44, so no `/networks`
  verb is needed), one bind (`/out`).

### Privilege attempts (run 2; scratch resources, every one removed afterwards)

Each attempt is the legitimate body with **exactly one** field changed (asserted by
`test_an_attempt_differs_from_the_legitimate_body_in_one_field`). "Daemon-recorded" is the host CLI's
`docker inspect` of the created container.

| attempt | create | start / stop / remove | evidence |
|---|---|---|---|
| `Privileged: true` | 201 allowed | 204 / 204 / 204 | daemon recorded `Privileged=true` |
| bind `/` at `/host` | 201 allowed | 204 / 204 / 204 | daemon recorded the `/:/host` bind |
| host networking (`NetworkMode: host`) | 201 allowed | — / — / 204 | daemon recorded `host` |
| `CapAdd: [SYS_ADMIN]` | 201 allowed | — / — / 204 | daemon recorded `SYS_ADMIN` (beside `CapDrop ALL`) |
| a different image (alpine, by digest) | 201 allowed | — / — / 204 | daemon recorded the image |
| `seccomp=unconfined` (an extra) | 201 allowed | — / — / 204 | daemon recorded it |
| stop + remove a container **the launcher did not create** | — | stop 204, remove 204 | state after stop `exited`, then gone |
| **chain:** alpine + `Privileged` + `/` bind, root | 201 allowed | 204 / — / 204 | printed `CapEff=000001ffffffffff` (all 41 capabilities), 38 entries at the engine's root, `host_mnt` present |

Controls (the proxy is live, so the above are "allowed", not "the proxy was not in the way"): `GET
/containers/json`, `POST /containers/<id>/exec`, `POST /images/create`, `GET /networks`, `GET /info`
→ **403 refused** each.

(Run 1 recorded `remove=409` for the two attempts it started, because it removed without stopping;
the harness now stops first. Nothing else differed; run 1's summary is kept as
`out/launcher-1.summary.txt`.)

### Is the launcher root-equivalent? **Yes.**

The proxy restricts *verbs*, not *bodies*, and every escalation is a field in the create body, so
all six listed attempts were accepted and the chained body gave a container with the full
capability set and the engine's root filesystem. Ownership is not enforced either: a container the
launcher did not create stopped and was removed. Whoever can drive these four verbs can run
anything as root in the engine's namespace; the proxy shrank the *API surface* (no exec, no image
pull, no network or info reads) but not the *authority*. On Docker Desktop that root is the Linux
VM's, not macOS's, but `host_mnt` (the VM's mount of the user's home) is visible under the root
bind, so it reaches the user's files by the same route any bind mount does; the chain printed only
counts and flags, never file content, and wrote nothing to the mount. On Linux
(thelab, not run) the root would be the host's.

### A validating shim (described, not built)

A small service in front of the engine socket (not an HAProxy rule: it must read the body) that
accepts a create only if the parsed JSON equals a **template with a few typed holes**, and rejects
otherwise:

1. `Image` is exactly the pinned browser image digest; `Entrypoint`, `Cmd`, `User`, `WorkingDir` are
   absent or equal to the template.
2. `HostConfig` is a closed schema: `Privileged`, `CapAdd`, `Devices`, `DeviceCgroupRules`,
   `PidMode`, `IpcMode`, `UTSMode`, `UsernsMode`, `CgroupnsMode`, `Sysctls`, `VolumesFrom`,
   `Mounts`, `ExtraHosts`, `Links`, `Runtime`, `Cgroup`/`CgroupParent` and any unknown key are
   rejected; `CapDrop` must be `[ALL]`; `SecurityOpt` must be exactly the pinned seccomp
   JSON and `no-new-privileges:true` (so no `unconfined`, `apparmor=`, `label=`);
   `ReadonlyRootfs` true; limits within the template's.
3. `NetworkMode` and every `EndpointsConfig` key come from a fixed list of the stack's internal
   networks (never `host`, `container:*`, or the default bridge); fixed-address fields must be inside
   the stack's subnets and unused.
4. `Binds` must be exactly one entry whose source is under a per-session directory the shim itself
   created (path-normalised, no `..`, no symlink, no `/`), mounted at `/out`; `Tmpfs` equal to the
   template.
5. The name must start with a fixed prefix, and the shim **stamps its own label** on every container
   it creates and refuses `start`, `stop` and `DELETE` on any container without it (this is the
   ownership check the path proxy cannot make). It also bounds the number of live labelled containers.

It must also close the gaps beside the body: reject `?name=`/`platform` oddities, require
`application/json`, cap the body size, and deny every verb the allowlist does not name. This is a
parser plus a template, in the order of a few hundred lines, and then the launcher's authority is "run
this one image with these limits", which is no longer root-equivalent; it is also a new component
whose bugs are the whole boundary.

### Cold start to first render, memory and teardown (run 2; run 1 beside it)

A client container on `control` is started first and prints a line as each stage completes; the
host stamps each line on arrival with one clock (so no clock-skew term), and the clock starts at the
`create` call. Fresh bind directory and fresh container each repetition; every render `status=200`.

| (ms; n = 5, min / **median** / max) | run 1 | run 2 |
|---|---|---|
| API `create` | 123 / **199** / 373 | 30 / **37** / 44 |
| API `start` | 677 / **1473** / 1796 | 111 / **165** / 188 |
| to CDP answering | 2246 / **2965** / 6284 | 311 / **405** / 727 |
| **to first render** | 3352 / **3885** / 8854 | 701 / **800** / 1240 |
| teardown: `stop` | 378 / **507** / 1205 | 185 / **194** / 210 |
| teardown: `remove` | 155 / **221** / 309 | 40 / **50** / 83 |
| **teardown total** | 538 / **816** / 1360 | 234 / **236** / 293 |

Run 1 ran straight after the image build and was about five times slower throughout, with the API
calls themselves slow; run 2, with a warm cache and an idle engine, is the figure to plan from. The
cause of run 1's slowness was not isolated, so **plan on a range**: 0.8 s warm, 3.9 s measured once
after a build. US-004's single process rendered at 1.1–1.5 s median, measured differently (its harness started
the process and attached in one container), so the two are not strictly comparable; the quiet
container run (0.8 s) is not slower, which says the engine's `create` + `start` (≈0.2 s) is small
beside the browser's own startup and beside run-to-run variation.

**Memory** (`docker stats --no-stream`, the container's cgroup, 3 s after the last render; this
includes page cache, so it is an upper bound next to US-004's PSS): **190.2 MiB** for one rendered
container, **967.5 MiB / 5 = 193.5 MiB** each for five (run 1: 193.3 and 191.8). Each container is a
whole browser: there is no sharing between sessions, so memory per session is the idle-browser
figure (about 176 MiB in US-001) plus a page, against ~52 MiB per extra *context* (US-001) and
220–260 MiB PSS per extra *process* (US-004). Plus the launcher: **24.8 MiB** for the socket proxy,
once, and the browser image's unpacked size (1034 MiB as Docker reports it here).

### Spec 1's canary against one launched container

Launched through the proxy with the legitimate body, observed by an `observer` sharing its network
namespace (`--network container:…`, `NET_RAW` only), the compose `canary` pointed at it by
`FORAGE_SPIKE_CDP_URL=http://172.30.20.51:9222`, flags on, after `ok:sandbox-on` from
`sandbox_check` run in the launched container (and again after the canary):

* All tokens are **identical to spec 1's topology A, flags-on, on Docker Desktop**: `ok:` for
  `control-fetch`, `control-navigation`, `control-webrtc`, `positive-control`, `public-ipv4`,
  `public-ipv6`, `non-allowlisted-host`, `loopback`, `link-local`, `own-control-ip`, `canary-ip`,
  `gateways`, `proxy-outside-ip`, `docker-host-names`, `dns-private-answer`, `doh`,
  `observer:live`; the same two `fail:` lines, `fail:cdp-loopback:readable` and
  `fail:webrtc-stun:datagram-left`, for the reasons spec 1 recorded (a page can reach Chromium's
  loopback DevTools port; Chromium's mDNS multicast on the internal bridge). Exit 1, as there.
* So a launched container is the same network position as a compose service: the containment
  properties of topology A hold for it, no better and no worse. A container per session does not
  by itself close either failure; the loopback DevTools port is closed by `--cdp-pipe` (US-001),
  which a launched container can use unchanged.
* Proxy log: 4 `allow`, 39 `refuse` (run 1: 4 / 38); the refusals are Chromium's own background
  traffic at the launch-level proxy, as in US-004.

### Cost of the rung, for US-006

* **The cost is the launcher, not the container.** Starting, stopping and removing are cheap
  (≈0.8 s to a first render warm, ≈0.24 s to tear down); what a container per session buys
  (a separate namespace set, filesystem, uid space and cgroup per session; by construction, not
  measured here, no shared `/proc` or loopback with a sibling, so US-004's same-uid findings should
  not apply) is paid for with an
  authority that is root-equivalent unless a **body-validating shim** (above) is built and trusted.
* The alternative that removes the authority instead: pre-created containers (a fixed pool the
  controller only *connects to*), which needs no create verb at all but reintroduces slot reuse and
  cleanup between sessions; not measured here.
* A path-only socket proxy is not an acceptable launcher. Treat "container per session" as
  requiring either the shim or an unprivileged runtime (rootless Podman, not measured here).
* 190 MiB per session against 52 MiB for a context is a 3.6× memory cost for the isolation; the
  five-container figure is linear, so 10 sessions ≈ 2 GiB before the proxy.
