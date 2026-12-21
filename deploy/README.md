# OPENLIQ — Oracle Cloud Always Free deployment

This guide runs the BTC-only collector and dashboard continuously on an Ubuntu 24.04 ARM VM, with SQLite stored outside the application directory and Caddy providing HTTPS.

## Why Oracle Cloud

Oracle currently documents Always Free compute equivalent to up to 2 OCPUs and 12 GB RAM on Ampere A1, plus 200 GB total Always Free block-volume storage in the tenancy's home region. The VM and storage must be created as Always Free-eligible resources and kept within those limits.

Oracle may reclaim idle Always Free compute instances. Its published idle policy considers a VM idle when, over a 7-day period, 95th-percentile CPU utilization is below 20%, network utilization is below 20%, and (for A1) memory utilization is below 20%. OPENLIQ is lightweight, so this is a material uptime risk: Always Free is not a guaranteed 24/7 production host.

Oracle account registration generally requires a mobile number and credit card for verification. Oracle says the card is not charged unless the account is upgraded. Do not upgrade the account or create paid resources if the budget must remain zero.

Official references:
- Always Free resources: https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
- Free Tier registration and billing: https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier.htm

## 1. Create the VM in Oracle Cloud

1. Create an OCI Free Tier account and carefully choose the home region. Always Free compute and block volumes must be created in that home region.
2. Create a Compute Instance and choose Ubuntu 24.04 LTS, ARM64 / Ampere A1 (VM.Standard.A1.Flex).
3. Keep the total A1 allocation at or below **2 OCPUs and 12 GB RAM**. Start with 1 OCPU and 6 GB RAM.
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

## 4. Verify operation

    sudo systemctl status openliq --no-pager
    sudo systemctl status caddy --no-pager
    curl -fsS http://127.0.0.1:8765/api/health

The health endpoint should show the four configured sources: Bybit, Binance, OKX and Hyperliquid. A service state of connected means the stream/session connected; it does not prove that an exchange has emitted liquidation events recently. Use the recorded frame timestamps and event counts to assess actual data flow.

## 5. Update after a GitHub push

    cd /opt/openliq
    sudo git pull --ff-only origin main
    cd liquidation-live-feed
    sudo .venv/bin/python -m pip install -r requirements.txt
    sudo .venv/bin/python -m pytest -q
    sudo systemctl restart openliq

## 6. Back up the SQLite archive

The database is persistent on the VM's boot volume but is not an off-site backup. Make periodic copies and store a backup somewhere separate. Do not commit data/liquidations.sqlite3 to GitHub.

## Public-access and research caveats

- The website and read-only API/CSV export are public to anyone who has the URL. The site has no login. Do not publish private operational data in it.
- Bybit, Binance and OKX are native exchange streams with different coverage limitations.
- Hyperliquid market-wide data uses the third-party Ironflow indexed stream, approximately 60 seconds delayed on its no-key tier. It is not a native Hyperliquid global liquidation feed.
- The database records only what each source reports. This is not a complete cross-exchange liquidation census or a liquidation-level heatmap.
- Oracle may reclaim idle Always Free VMs. Keep independent database backups and monitor instance state and Oracle's usage metrics.
