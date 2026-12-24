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
