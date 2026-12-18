# Evidence-based network outage triage

Interpret probes as observations, not diagnoses. If a gateway and multiple independent public IP targets fail in the same monitoring window, a local link, router, power, or upstream problem is possible; first verify the client adapter and local Wi-Fi or Ethernet state. If the gateway responds while multiple public targets fail, an upstream path issue becomes more plausible, but endpoint ICMP policies and shared routing can still explain the evidence. If IP targets respond and DNS fails, investigate the configured resolver and query. If only one target fails, keep the conclusion target-specific.

Corroborate ICMP results with an application-relevant check when appropriate. Compare multiple independently operated endpoints, inspect `tracert` output, and record timestamps. A traceroute hop that does not answer may still forward traffic. Do not label an incident ISP-caused without independent evidence and relevant service terms.

RouterGuard's observed availability is the ratio of successful recorded probes to all recorded probes. Missing observations are not successes; this ratio is not a contractual SLA calculation. Laptop sleep, monitor shutdown, and missing samples create coverage gaps.

Source: https://developers.cloudflare.com/1.1.1.1/troubleshooting/
ICMP reference: https://www.rfc-editor.org/rfc/rfc1122.html
