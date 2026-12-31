# Review a support report

The Maintenance panel can show a limited summary of the server. It never submits the report. Before sharing, consider whether the number of clients, active features and network settings are appropriate for the audience.

1. Open **Maintenance** and choose **Review support report**.
2. Read the suggested actions. Expand **Preview exact JSON** to see every field.
3. Copy or download the snapshot. Reopen the report to refresh its contents.

The report leaves out client names, addresses, routes, logs, file paths, credentials, certificates and rendered configuration. The rest of the panel still shows private details. Avoid screenshots of the panel, full status dumps and client profiles when asking for help.

## Reading a report

The following example uses synthetic data. It shows one online client and a certificate revocation list (CRL) due for review. The command-line report has no supervisor connection, so both runtime flags are unknown.

```json
{
  "schema": 1,
  "health": "warn",
  "checks": {
    "crl": "warn"
  },
  "next_steps": [
    "Review the revocation list in the panel and rebuild it if needed."
  ],
  "runtime": {
    "running": null,
    "has_restarted": null
  },
  "network": {
    "protocol": "udp",
    "forwarding": true,
    "nat": null,
    "lan_access": true,
    "redirect_gateway": null,
    "pushed_routes": 1
  },
  "crl": "due_soon",
  "clients": {
    "total": 2,
    "online": 1,
    "revoked": 1
  }
}
```

- `schema` identifies the report format. Version 1 includes only explicitly supported fields.
- `checks` lists recognized health checks. If a check runs several times, the most severe result wins. The overall health can include checks that have no entry in this list.
- `next_steps` contains generic local actions. The report never runs them.
- A `null` flag means that the value is unavailable. Treat it separately from `false`.
- `pushed_routes` is a count. `crl` is one of `current`, `due_soon`, `expired` or `unknown`.

## Updating existing workflows

| Surface | Contents |
| --- | --- |
| `openvpn-addon support-report` | JSON on standard output. A failure returns a nonzero exit code and a generic message on standard error. |
| `GET api/support` | A fresh JSON report from the authenticated panel. |
| `GET api/diagnostics` | A text attachment with a report under the existing status heading. The raw configuration and log sections have been removed. |
| `openvpn-addon status` and `GET api/status` | Detailed data for private local use. |

**Older downloads still contain the original information.** Regenerate a report before sharing. Scripts that read raw diagnostics sections should switch to the versioned JSON format for support or use the local status interface for administration.
