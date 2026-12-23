Service Monitor 1.0.0

Set TASKDOCK_SERVICE_MONITOR_TARGETS on the TaskDock process to a JSON object
mapping each approved URL to one numeric destination address. Example:
{"https://nas.example.test:8443/health":"192.168.1.10"}

The allowlist is empty by default and is read on plugin startup. Restrict
deployment configuration access to trusted operators. Apply changes through
the deployment process and restart the plugin with the new environment.
Use lowercase hostnames and include the path (at least /). Only simple
ASCII paths are supported. HTTPS uses the system trust store and verifies
the URL hostname. Keep endpoint paths free of secrets.

Save each target before checking it. Automatic checks and email are opt-in.
Changing a target's fixed IP resets its current status and check schedule.
Its previous check history remains available.
The monitor sends HEAD and treats only HTTP 2xx as available. It records
certificate expiry when the handshake verifies, and reports certificate
verification failures as expired or invalid. The plugin does not follow
redirects, resolve names, or use proxies.

Optional email uses notification.mail.v1 and its configured default
recipients. Initial unhealthy results and subsequent status transitions
trigger mail. The body omits target URLs, IPs, and upstream content.
Only one mail attempt can run at a time. A skipped alert is not queued or
retried. Stopping the monitor leaves any unresolved attempt marked uncertain:
the provider may still finish sending it. An active attempt defers updates
while the monitor is running.
