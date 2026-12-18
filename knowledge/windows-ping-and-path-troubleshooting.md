# Windows ping and path troubleshooting

Use a bounded ping such as `ping /n 1 /w 2000 1.1.1.1`. A successful ICMP echo shows that the target replied at that time; it does not prove application health or a particular route quality. A missing echo can result from a failed path, host policy, firewall, or ICMP filtering. Compare the configured gateway, at least two independent public IP targets, and a DNS lookup before assigning a cause.

On Windows, `ipconfig /all` shows interface addressing and configured DNS servers. `route print -4` displays IPv4 routes. `tracert 1.1.1.1` can show responding hops, but routers may suppress or rate-limit traceroute replies. Treat missing hops as inconclusive, not proof of a break.

First checks: confirm the active adapter and gateway with `ipconfig`; check whether the gateway responds; compare independent external targets; then test DNS separately. If only one external address fails, consider target-specific filtering or endpoint availability.

Source: https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/ping
Protocol reference: https://www.rfc-editor.org/rfc/rfc1122.html#section-3.2.2.6
