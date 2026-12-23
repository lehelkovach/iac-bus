#!/usr/bin/env python3
"""Launch an OCI VM that runs iac-bus from a git branch, using only the OCI API.

No SSH is needed. The VM's cloud-init clones the branch, builds a venv,
writes /etc/iac-bus/iac-bus.env (with a fresh BUS_API_TOKEN), installs the
systemd unit, opens the port in the image's iptables and starts the bus. The
script then waits for the bootstrap markers on the serial console and prints
the VM's own health check.

Placement (availability domain, subnet, image, compartment) is copied from a
reference instance, by default the existing bus VM (IAC_BUS_INSTANCE_OCID).

  python scripts/oci_launch_bus_vm.py --branch dev --name iac-bus-dev-2
  python scripts/oci_launch_bus_vm.py --branch dev --https --nsg-id ocid1.networksecuritygroup...
  python scripts/oci_launch_bus_vm.py --branch dev --https --ci --reserved-ip iac-bus-dev --nsg-id ...

--ci also runs CI and CD on the VM (scripts/oci_ci.py, docs/CI-ON-OCI.md):
an unprivileged `ci` user tests dev, master and same-repo pull requests and
publishes results at /ci/; root posts them to the bus channel `ci` and
deploys dev to this bus when its head passes.

--reserved-ip NAME gives the VM a reserved public IP with that display name,
created on first use and moved to each new VM, so the URL stays the same
across relaunches. The VM launches without an ephemeral IP and waits for the
reserved one before it bootstraps. Moving it takes the old VM off the
internet; stop or terminate the old VM afterwards.

--https puts Caddy in front with a Let's Encrypt certificate for
<ip-with-dashes>.sslip.io and binds the bus to 127.0.0.1. Let's Encrypt must
reach the VM on ports 80 and 443, so the subnet's security list or the NSG
given with --nsg-id has to allow them. This script never changes network
security rules itself.

OCI credentials come from the environment, under either naming scheme:
  OCI_TENANCY_OCID | OCI_TENANCY_ID, OCI_USER_OCID | OCI_USER_ID,
  OCI_FINGERPRINT | OCI_SSH_FINGERPRINT, OCI_REGION | OCI_REGION_ID,
  OCI_PRIVATE_KEY | OCI_SSH_PRIVATE_KEY (PEM content; the OCI API signing key)

Secrets are never printed. The bus token and the VM's SSH key are written
with 0600 permissions to --secrets-dir (default ./.oci-vm/<name>/).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Dict, List

REPO_URL = "https://github.com/lehelkovach/iac-bus.git"


def _env(*names: str) -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise SystemExit(f"Missing environment variable: one of {', '.join(names)}")


def _oci():
    try:
        import oci
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("Needs: pip install oci cryptography") from exc
    return oci


def oci_config() -> Dict[str, str]:
    oci = _oci()
    cfg = {
        "tenancy": _env("OCI_TENANCY_OCID", "OCI_TENANCY_ID"),
        "user": _env("OCI_USER_OCID", "OCI_USER_ID"),
        "fingerprint": _env("OCI_FINGERPRINT", "OCI_SSH_FINGERPRINT"),
        "region": _env("OCI_REGION", "OCI_REGION_ID"),
        "key_content": _env("OCI_PRIVATE_KEY", "OCI_SSH_PRIVATE_KEY").replace("\\n", "\n"),
    }
    oci.config.validate_config(cfg)
    return cfg


CI_SETUP = r"""
useradd --system --create-home --home-dir /var/lib/iac-bus-ci --shell /usr/sbin/nologin ci || true
chmod 755 /var/lib/iac-bus-ci
install -d -o ci -g ci -m 755 /var/lib/iac-bus-ci/public
install -d -m 755 /opt/iac-bus-ci
install -m 0755 $APP/scripts/oci_ci.py /opt/iac-bus-ci/oci_ci.py
install -m 0644 $APP/systemd/iac-bus-ci.service $APP/systemd/iac-bus-ci-publish.service $APP/systemd/iac-bus-ci-publish.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now iac-bus-ci.service iac-bus-ci-publish.timer
say "ci started"
"""


def cloud_init(branch: str, port: int, token: str, https: bool, store: str = "sqlite", ci: bool = False,
               reserved_ip: str = "") -> str:
    bind = "127.0.0.1" if https else "0.0.0.0"
    site = ("    handle_path /ci/* {\n        root * /var/lib/iac-bus-ci/public\n        file_server\n"
            "        header Cache-Control no-store\n    }\n    redir /ci /ci/\n"
            "    handle {\n        reverse_proxy 127.0.0.1:__PORT__\n    }") if ci else \
        "    reverse_proxy 127.0.0.1:__PORT__"
    caddy = ""
    if https:
        caddy = r"""
apt-get install -y debian-keyring debian-archive-keyring apt-transport-https gnupg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
apt-get update -y && apt-get install -y caddy
cat > /etc/caddy/Caddyfile <<CADDY
$HOST {
__SITE__
}
CADDY
iptables -I INPUT 1 -p tcp --dport 80 -j ACCEPT
iptables -I INPUT 1 -p tcp --dport 443 -j ACCEPT
netfilter-persistent save
systemctl restart caddy
for i in $(seq 1 60); do curl -fsS "https://$HOST/health" >/dev/null && break; sleep 3; done
say "https https://$HOST $(curl -sS -m 5 https://$HOST/health || echo NOT-YET)"
""".replace("__SITE__", site).replace("__PORT__", str(port))
    open_port = "" if https else f"iptables -I INPUT 1 -p tcp --dport {port} -j ACCEPT\nnetfilter-persistent save\n"
    # With --https the public URL (for the A2A Agent Card) is known before the env file is written.
    discover = ("PUBLIC_IP=$(curl -fsS -m 10 https://api.ipify.org || curl -fsS -m 10 https://ifconfig.me)\n"
                'HOST="$(echo "$PUBLIC_IP" | tr . -).sslip.io"\n'
                'PUBLIC_URL="https://$HOST"\n') if https else 'PUBLIC_URL=""\n'
    if https and reserved_ip:
        discover = (f'PUBLIC_IP={reserved_ip}\n'
                    f'HOST={reserved_ip.replace(".", "-")}.sslip.io\n'
                    'PUBLIC_URL="https://$HOST"\n')
    # With a reserved IP the VM has no internet until the launcher attaches it.
    wait_egress = ("" if not reserved_ip else
                   f'for i in $(seq 1 120); do [ "$(curl -fsS -m 5 https://api.ipify.org || true)" = "{reserved_ip}" ] && break; sleep 5; done\n'
                   f'say "egress $(curl -fsS -m 5 https://api.ipify.org || echo NONE)"\n')

    return f"""#!/bin/bash
set -euxo pipefail
exec > >(tee /var/log/iac-bus-bootstrap.log) 2>&1
say() {{ echo "IAC_BUS_BOOTSTRAP $*" > /dev/console; }}
say "start $(date -u +%FT%TZ)"
{wait_egress}export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3-venv python3-pip git curl netfilter-persistent
APP=/opt/iac-bus
git clone --branch {branch} --depth 1 {REPO_URL} $APP
SHA=$(git -C $APP rev-parse HEAD)
say "git $SHA"
{discover}python3 -m venv $APP/venv
$APP/venv/bin/pip install --upgrade pip
$APP/venv/bin/pip install -r $APP/requirements.txt
mkdir -p /etc/iac-bus /var/lib/iac-bus
chmod 700 /var/lib/iac-bus
umask 077
cat > /etc/iac-bus/iac-bus.env <<ENVFILE
BUS_HOST={bind}
BUS_PORT={port}
BUS_LOG_LEVEL=INFO
BUS_MAX_MESSAGES=2000
BUS_RETENTION_SECONDS=7200
BUS_QUEUE_LEASE_SECONDS=60
BUS_VERSION=$(cat $APP/VERSION)
BUS_GIT_SHA=$SHA
BUS_API_TOKEN={token}
BUS_PUBLIC_URL=$PUBLIC_URL
IAC_BUS_STORE={store}
IAC_BUS_DB=/var/lib/iac-bus/iac-bus.db
ENVFILE
umask 022
install -m 0644 $APP/systemd/iac-bus.service /etc/systemd/system/iac-bus.service
{open_port}systemctl daemon-reload
systemctl enable --now iac-bus.service
for i in $(seq 1 30); do curl -fsS http://127.0.0.1:{port}/health && break; sleep 1; done
say "health $(curl -sS -m 5 http://127.0.0.1:{port}/health || echo FAIL)"
{caddy}{CI_SETUP if ci else ""}
say "done $(date -u +%FT%TZ)"
"""


def reserved_public_ip(net, compartment_id: str, name: str):
    """The region's reserved public IP with this display name, created if there is none."""
    oci = _oci()
    for ip in oci.pagination.list_call_get_all_results(net.list_public_ips, scope="REGION",
                                                       compartment_id=compartment_id, lifetime="RESERVED").data:
        if ip.display_name == name and ip.lifecycle_state not in ("TERMINATING", "TERMINATED"):
            return ip
    return net.create_public_ip(oci.core.models.CreatePublicIpDetails(
        compartment_id=compartment_id, lifetime="RESERVED", display_name=name,
        freeform_tags={"created-by": "oci_launch_bus_vm.py"})).data


def console_markers(compute, instance_id: str) -> List[str]:
    oci = _oci()
    hist = compute.capture_console_history(oci.core.models.CaptureConsoleHistoryDetails(instance_id=instance_id)).data
    for _ in range(20):
        if compute.get_console_history(hist.id).data.lifecycle_state == "SUCCEEDED":
            break
        time.sleep(3)
    text = compute.get_console_history_content(hist.id, length=1048576).data
    text = text if isinstance(text, str) else text.decode(errors="replace")
    return [line.strip() for line in text.splitlines() if line.startswith("IAC_BUS_BOOTSTRAP")]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--branch", default="dev")
    ap.add_argument("--name", default="iac-bus-dev")
    ap.add_argument("--ref-instance", default=os.environ.get("IAC_BUS_INSTANCE_OCID", ""),
                    help="instance to copy AD, subnet, image and compartment from")
    ap.add_argument("--shape", default="VM.Standard.A1.Flex")
    ap.add_argument("--ocpus", type=float, default=1.0)
    ap.add_argument("--memory-gbs", type=float, default=6.0)
    ap.add_argument("--port", type=int, default=8101)
    ap.add_argument("--https", action="store_true", help="Caddy + Let's Encrypt on <ip>.sslip.io; needs 80/443 ingress")
    ap.add_argument("--nsg-id", action="append", default=[], help="NSG(s) to attach to the VNIC")
    ap.add_argument("--store", choices=["sqlite", "memory"], default="sqlite",
                    help="bus store; sqlite keeps messages, locks, runs and A2A tasks across restarts")
    ap.add_argument("--ci", action="store_true", help="also run CI and CD on the VM (needs --https)")
    ap.add_argument("--reserved-ip", default="", metavar="NAME",
                    help="attach the reserved public IP with this display name (created if missing)")
    ap.add_argument("--secrets-dir", default="")
    ap.add_argument("--wait", type=int, default=600, help="seconds to wait for the bootstrap to finish")
    args = ap.parse_args()
    if not args.ref_instance:
        raise SystemExit("--ref-instance (or IAC_BUS_INSTANCE_OCID) is required")
    if args.ci and not args.https:
        raise SystemExit("--ci publishes results through Caddy; add --https")
    oci = _oci()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    cfg = oci_config()
    compute = oci.core.ComputeClient(cfg)
    net = oci.core.VirtualNetworkClient(cfg)
    ref = compute.get_instance(args.ref_instance).data
    att = compute.list_vnic_attachments(compartment_id=ref.compartment_id, instance_id=ref.id).data[0]
    subnet_id = net.get_vnic(att.vnic_id).data.subnet_id

    reserved = None
    if args.reserved_ip:
        reserved = reserved_public_ip(net, ref.compartment_id, args.reserved_ip)
        print(f"reserved public IP {args.reserved_ip}: {reserved.ip_address}", flush=True)

    out = Path(args.secrets_dir or f".oci-vm/{args.name}")
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    token = secrets.token_urlsafe(32)
    key = ed25519.Ed25519PrivateKey.generate()
    for fname, data in (("bus_token", token.encode()),
                        ("ssh_key", key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                                      serialization.NoEncryption()))):
        (out / fname).write_bytes(data)
        os.chmod(out / fname, 0o600)
    pub = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()

    details = oci.core.models.LaunchInstanceDetails(
        availability_domain=ref.availability_domain, compartment_id=ref.compartment_id, display_name=args.name,
        shape=args.shape,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=args.ocpus, memory_in_gbs=args.memory_gbs)
        if args.shape.endswith(".Flex") else None,
        source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=ref.source_details.image_id),
        create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet_id, assign_public_ip=reserved is None,
                                                              nsg_ids=args.nsg_id or None),
        metadata={"ssh_authorized_keys": f"{pub} {args.name}",
                  "user_data": base64.b64encode(cloud_init(
                      args.branch, args.port, token, args.https, args.store, ci=args.ci,
                      reserved_ip=reserved.ip_address if reserved else "").encode()).decode()},
        freeform_tags={"created-by": "oci_launch_bus_vm.py", "branch": args.branch},
    )
    inst = compute.launch_instance(details).data
    print(f"launched {args.name}; waiting for RUNNING", flush=True)
    inst = oci.wait_until(compute, compute.get_instance(inst.id), "lifecycle_state", "RUNNING", max_wait_seconds=600).data
    vnic_id = None
    for _ in range(60):
        atts = compute.list_vnic_attachments(compartment_id=inst.compartment_id, instance_id=inst.id).data
        if atts and atts[0].lifecycle_state == "ATTACHED":
            vnic_id = atts[0].vnic_id
            break
        time.sleep(5)
    if reserved is not None:
        private = net.list_private_ips(vnic_id=vnic_id).data
        primary = next(p for p in private if p.is_primary)
        net.update_public_ip(reserved.id, oci.core.models.UpdatePublicIpDetails(private_ip_id=primary.id))
        for _ in range(30):
            if net.get_public_ip(reserved.id).data.lifecycle_state == "ASSIGNED":
                break
            time.sleep(2)
        print(f"attached {reserved.ip_address} to {args.name}", flush=True)
    vnic = net.get_vnic(vnic_id).data
    info = {"instance_id": inst.id, "name": args.name, "public_ip": vnic.public_ip, "private_ip": vnic.private_ip,
            "branch": args.branch, "port": args.port, "https": args.https, "ci": args.ci,
            "reserved_ip": args.reserved_ip}
    (out / "instance.json").write_text(json.dumps(info, indent=2))
    print(f"running: public {vnic.public_ip}, private {vnic.private_ip}; waiting for bootstrap", flush=True)

    deadline = time.time() + args.wait
    markers: List[str] = []
    while time.time() < deadline:
        markers = console_markers(compute, inst.id)
        if any(re.search(r" done ", m) for m in markers):
            break
        time.sleep(30)
    for marker in markers:
        print(marker.replace(token, "<token>"))
    url = f"http://{vnic.public_ip}:{args.port}"
    for marker in markers:
        if marker.startswith("IAC_BUS_BOOTSTRAP https "):
            url = marker.split()[2]
    print(f"\nBUS_URL={url}\nBUS_API_TOKEN: in {out / 'bus_token'} (0600)\nSSH key: {out / 'ssh_key'} (user ubuntu)")
    return 0 if any(" done " in m for m in markers) else 1


if __name__ == "__main__":
    sys.exit(main())
