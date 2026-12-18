# DNS resolution troubleshooting

DNS maps names to records through a resolver. A failed local name lookup can reflect a local resolver configuration problem, an unreachable resolver, a negative or stale cache, a nonexistent name, or an authoritative-data issue. A successful lookup for one name does not establish that every DNS name or record type is available.

Separate DNS from IP reachability: compare the monitor's configured hostname lookup with recorded checks to independent IP targets. If both IP targets work while hostname lookups fail, DNS is a plausible lead, not a confirmed root cause. Inspect the configured resolver using `ipconfig /all`; use Windows `nslookup example.com` for an additional diagnostic. A different resolver may have different cache or policy, so comparisons need to record which resolver was queried.

Negative DNS answers may be cached. For a record under your control, verify the authoritative data and wait for applicable cache lifetimes before concluding that a resolver is broken. Do not infer the ISP is responsible from one failed lookup.

Source: https://www.rfc-editor.org/rfc/rfc1035.html
Troubleshooting reference: https://developers.cloudflare.com/dns/troubleshooting/dns-issues/
