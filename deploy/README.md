# OPENLIQ — Oracle Cloud Always Free deployment

This guide runs the BTC-only collector and dashboard on an Ubuntu 24.04 VM (ARM64 Ampere A1 or AMD64 E2.1.Micro), with SQLite stored outside the application directory and Caddy providing HTTPS.

## Free unattended Discord relay on Deplexo

For a no-card, $0 hosting attempt, the repository also contains a lightweight Deplexo deployment profile. It runs only the collectors, Discord sender, and tiny HTTP health service; it does **not** run the full dashboard. The regular Codespaces/FastAPI dashboard remains available for development and inspection.

Deplexo currently lists a free plan with one app, 0.25 shared CPU, 128 MB RAM, 250 MB disk and 100 GB monthly transfer. Its free containers do not sleep, and the company says no payment card is required. The service is currently limited to one region (EU / France). See [Deplexo Free Hosting](https://deplexo.com/free-hosting) and [Deplexo pricing](https://deplexo.com/plans).

**Important reliability limits:** Deplexo's Free plan has no uptime guarantee. Its terms say apps can be slowed, stopped or removed when they exceed limits or repeatedly crash. The persistent `/data` volume is attached to one worker and is not replicated; deleting the app removes that volume. Keep an independent copy of important data. This is a zero-cost hobby-hosting option, not a production SLA. See [Deplexo terms](https://deplexo.com/terms) and [storage documentation](https://docs.deplexo.com/operations/storage/).

The hosted runtime uses only `aiohttp` and `websockets`, rather than the complete FastAPI dashboard stack, to fit the small free container. It writes SQLite at `/data/liquidations.sqlite3`, stores only liquidation-bearing raw frames, and prunes delivered records older than 14 days to control disk usage. **Discord is the long-term message history; local SQLite retention on this profile is 14 days.** Undelivered events are not pruned by this job. The HTTP endpoints are:
- `/live` — process liveness only.
- `/api/health` — detailed health JSON.
- `/api/uptime` — HTTP 200 only when SQLite, all four source connections, and Discord delivery are healthy; otherwise HTTP 503.

**Strict publishing gate:** if any source is disconnected, stale or still starting, OPENLIQ pauses all liquidation-report posts. It sends a `DATA UNAVAILABLE` warning and holds previously captured reports in SQLite; reports are forwarded only after all four source connections recover, with their original timestamps. When all four are healthy, Discord receives a `DATA RESTORED` notice and queued delivery resumes. A quiet market by itself is not considered a feed failure.

OPENLIQ is a market-data and alerting service. It does not place, change or cancel orders. Deplexo's acceptable-use policy expressly allows price alerts, signals and charts while prohibiting automated trade execution.

### Deploy the free relay

1. Create a Deplexo account at https://deplexo.com/ using GitHub or email. Select the **Free** plan; no card is required.
2. Connect the public GitHub repository `JTCan/openliq` and choose branch `main`.
3. The repository-root `deplexo.yaml` selects the lightweight Docker build in `liquidation-live-feed/Dockerfile.deplexo`. Keep the application type as **Web** so the health endpoints get a public HTTPS URL.
4. In the app's environment settings, add only the secret variable `OPENLIQ_DISCORD_WEBHOOK_URL` with your regenerated Discord webhook URL. Never put it in GitHub, YAML, the Dockerfile, or this chat. The Docker image already sets `LIQ_DB_PATH=/data/liquidations.sqlite3`, 14-day retention, and a 200 MiB database warning threshold.
5. Deploy. When it reports healthy, open the app's public URL followed by `/api/health`. Wait for all four sources and the Discord sender to report healthy. Then test `/api/uptime`; it should return HTTP 200.
6. Create a free UptimeRobot account at https://uptimerobot.com (no card required; the Free plan has 5-minute checks). In Discord, create a **second webhook in the same channel** named `OPENLIQ WATCHDOG` so external alerts have a separate secret from the OPENLIQ sender. In UptimeRobot, open **Integrations & API → Add → Discord**, paste that second webhook URL, and save it. Add an HTTP(s) monitor for `https://YOUR-APP-URL/api/uptime`, select the 5-minute interval, and attach the Discord integration for both Down and Up events. UptimeRobot's monitor runs independently from OPENLIQ, so it can still notify Discord when the entire hosted app or its own webhook sender stops responding.

At the 100 GB monthly transfer limit or if the container exceeds its hard resource limits, Deplexo can stop the app; do not configure a paid plan or upgrade. The 5-minute independent monitor is not instantaneous, and Deplexo does not provide an uptime guarantee on Free. If the platform has an outage or removes the free service, OPENLIQ cannot overcome that from inside the same host.

## Why Oracle Cloud

Oracle currently documents two Always Free compute options in the tenancy's home region: Ampere A1 with up to 2 OCPUs and 12 GB RAM total, or up to two AMD E2.1.Micro VMs, each with 1/8 OCPU and 1 GB RAM. The AMD shape is a much smaller fallback when A1 capacity is unavailable; it is suitable only for a light collector/dashboard workload and may feel slow. Oracle also includes up to 200 GB total Always Free block-volume storage. The selected VM and storage must be marked Always Free eligible and kept within their limits.

Oracle may reclaim idle Always Free compute instances. Its published idle policy considers a VM idle when, over a 7-day period, 95th-percentile CPU utilization is below 20%, network utilization is below 20%, and (for A1) memory utilization is below 20%. OPENLIQ is lightweight, so this is a material uptime risk: Always Free is not a guaranteed 24/7 production host.

Oracle account registration generally requires a mobile number and credit card for verification. Oracle says the card is not charged unless the account is upgraded. Do not upgrade the account or create paid resources if the budget must remain zero.

Official references:
- Always Free resources: https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
- Free Tier registration and billing: https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier.htm

## 1. Create the VM in Oracle Cloud

1. Create an OCI Free Tier account and carefully choose the home region. Always Free compute and block volumes must be created in that home region.
2. First try Ubuntu 24.04 LTS, ARM64 / Ampere A1 (`VM.Standard.A1.Flex`) with 1 OCPU and 6 GB RAM, while keeping the tenancy-wide A1 total at or below **2 OCPUs and 12 GB RAM**.
3. **Fallback when A1 reports `out of host capacity`:** choose Ubuntu 24.04 LTS, AMD64 / `VM.Standard.E2.1.Micro`. This shape provides only **1/8 OCPU and 1 GB RAM** and is available in only one availability domain. Select it only when the Console labels it Always Free eligible. Expect slower performance; the app and collector are lightweight, but this is not equivalent to the A1 VM.
4. Use an Always Free eligible boot volume and keep all boot/block volumes combined at or below **200 GB**.
5. Assign a public IPv4 address and add your SSH public key. Save the public IP and private key securely.
6. In the VCN Security List or Network Security Group, add ingress TCP rules for ports **22** (SSH), **80** (HTTP certificate validation), and **443** (HTTPS), restricted to your own IP for SSH where possible.
7. Do not open port 8765 publicly.

Avoid creating paid shapes, paid block volumes, load balancers, managed databases, or upgrading the account. Check that each resource is marked Always Free eligible before creating it.

## 2. Connect to Ubuntu

From your computer, connect with the private key you created:

    ssh -i /path/to/your-private-key ubuntu@YOUR_PUBLIC_IP

Do not upload or share the private key. Use the exact SSH command shown by OCI if it differs.

## 3. Install OPENLIQ

The repository is public, so the VM can clone it without a GitHub token. The installer:
- Installs Python, Git, UFW and Caddy.
- Clones or updates https://github.com/JTCan/openliq.git.
- Installs the Python requirements and runs the test suite.
- Creates a non-root systemd service.
- Stores SQLite at /var/lib/openliq/liquidations.sqlite3 on the VM's persistent boot volume.
- Binds the app to localhost only.
- Configures Caddy for HTTPS and opens only SSH/HTTP/HTTPS in Ubuntu's firewall.

Run these commands on the VM. The first downloads the installer; the installer then clones the public repository itself. It discovers the public IP and uses an nip.io hostname automatically:

    curl -fsSL https://raw.githubusercontent.com/JTCan/openliq/main/deploy/install-oracle-ubuntu.sh -o /tmp/install-openliq.sh
    sudo bash /tmp/install-openliq.sh

To supply the hostname explicitly instead, use:

    sudo bash /tmp/install-openliq.sh YOUR_PUBLIC_IP.nip.io

The script will print the public HTTPS URL after setup. Caddy may need a short time to obtain its TLS certificate. The hostname must resolve to the VM's public IPv4 address, and OCI ingress TCP 80/443 must be open.

## 4. Connect a Discord channel

This is a one-way **Discord incoming webhook**, not a full Discord bot. OPENLIQ posts new BTC reports to the channel; it does not provide slash commands or receive Discord messages.

1. In Discord, open the target server's **Server Settings → Integrations → Webhooks**.
2. Create a webhook, select the destination channel, and copy its webhook URL.
3. Treat that URL like a password. Do not paste it into this chat, GitHub, screenshots, or a committed project file.
4. On the Ubuntu VM, create a root-owned environment file that the `openliq` service can read:

       sudo install -d -o root -g openliq -m 0750 /etc/openliq
       sudo touch /etc/openliq/discord.env
       sudo chown root:openliq /etc/openliq/discord.env
       sudo chmod 0640 /etc/openliq/discord.env
       sudo nano /etc/openliq/discord.env

   Put this single line in the file, replacing the example with the URL copied from Discord:

       OPENLIQ_DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/WEBHOOK_ID/WEBHOOK_TOKEN

   Save and close the editor. Do not add quotes unless your URL contains shell-special characters (a normal Discord webhook URL does not need them).
5. Send a test message before enabling the live relay:

       sudo bash -c 'set -a; source /etc/openliq/discord.env; set +a; cd /opt/openliq/liquidation-live-feed; .venv/bin/python discord_webhook.py --test'

6. Restart OPENLIQ so systemd loads the secret:

       sudo systemctl restart openliq

7. Check the health response:

       curl -fsS http://127.0.0.1:8765/api/health

   Look for `discord_webhook.enabled: true`. Once delivery succeeds, `last_success_ts_ms` and `last_delivered_event_id` will be populated.

The relay is disabled when the environment variable is absent. On first activation it starts at the current end of the SQLite tape, so it does not flood the channel with old history. It then batches up to 10 newly stored BTC reports into each Discord message and resumes from its persisted cursor after restarts. A narrow crash window after Discord accepts a message but before SQLite records success can cause that batch to be repeated; each embed includes its OPENLIQ report ID so a repeat is identifiable.

The embed keeps source-specific fields separate: for example, a Bybit bankruptcy price is not labelled as an execution price, and Hyperliquid is labelled as Ironflow indexed fill data with its approximate 60-second delay. The relay forwards observed reports; it does not claim to be a complete liquidation census.

## 5. Set up an independent free outage monitor

The OPENLIQ process can send Discord alerts for exchange disconnects and recovery. However, if the entire VM or application stops, that same process cannot send its own crash alert. Use a separate UptimeRobot monitor for this case.

1. Create a free account at https://uptimerobot.com. Its Free plan currently includes 50 monitors, 5-minute checks and a Discord integration, with no credit card required.
2. Add a new **HTTP(s)** monitor.
3. Set its URL to:

       https://YOUR_OPENLIQ_HOST/api/uptime

4. Name it `OPENLIQ — DATA HEALTH` and select the 5-minute check interval.
5. Add UptimeRobot's **Discord integration** as a notification contact and select both **Down** and **Up** notifications.

The `/api/uptime` endpoint returns HTTP 200 only when the database, all four source connections, and the Discord sender heartbeat are healthy. It returns HTTP 503 when data is degraded, a source heartbeat is stale, the Discord sender is unhealthy, or the database is unavailable. If the VM itself stops, UptimeRobot cannot reach the endpoint and can alert independently.

The UptimeRobot Free plan checks every 5 minutes, so its independent outage alert is not instant. The OPENLIQ Discord relay sends source-specific transition alerts as soon as it detects an outage or recovery. Both mechanisms are useful; neither creates a guarantee against failures at the hosting provider.

## 6. Verify operation

    sudo systemctl status openliq --no-pager
    sudo systemctl status caddy --no-pager
    curl -fsS http://127.0.0.1:8765/api/health

The health endpoint should show the four configured sources: Bybit, Binance, OKX and Hyperliquid. A service state of connected means the stream/session connected; it does not prove that an exchange has emitted liquidation events recently. Use the recorded frame timestamps and event counts to assess actual data flow.

## 7. Update after a GitHub push

    cd /opt/openliq
    sudo git pull --ff-only origin main
    cd liquidation-live-feed
    sudo .venv/bin/python -m pip install -r requirements.txt
    sudo .venv/bin/python -m pytest -q
    sudo systemctl restart openliq

## 8. Back up the SQLite archive

The database is persistent on the VM's boot volume but is not an off-site backup. Make periodic copies and store a backup somewhere separate. Do not commit data/liquidations.sqlite3 to GitHub.

## Public-access and research caveats

- The website and read-only API/CSV export are public to anyone who has the URL. The site has no login. Do not publish private operational data in it.
- Bybit, Binance and OKX are native exchange streams with different coverage limitations.
- Hyperliquid market-wide data uses the third-party Ironflow indexed stream, approximately 60 seconds delayed on its no-key tier. It is not a native Hyperliquid global liquidation feed.
- The database records only what each source reports. This is not a complete cross-exchange liquidation census or a liquidation-level heatmap.
- Oracle may reclaim idle Always Free VMs. Keep independent database backups and monitor instance state and Oracle's usage metrics.
