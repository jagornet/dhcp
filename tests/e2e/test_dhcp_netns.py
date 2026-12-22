"""End-to-end DHCPv4/DHCPv6 tests using Linux network namespaces and bridges.

Topology:
  br-srv   (10.10.0.0/24, fd00:10::/64): ns-dhcp (.2), ns-relay (.1), ns-local (client)
  br-sub20 (10.20.0.0/24, fd00:20::/64): ns-relay (.1), ns-remote20 (client)
  br-sub30 (10.30.0.0/24, fd00:30::/64): ns-relay (.1), ns-remote30 (client)

Requires root privileges on Linux (e.g., `sudo -E pytest -v tests/e2e/test_dhcp_netns.py`).
"""

import ipaddress
import json
import os
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = Path(__file__).resolve().parent / "dhcpserver-e2e.yaml"

NAMESPACES = ["ns-dhcp", "ns-relay", "ns-local", "ns-remote20", "ns-remote30"]
BRIDGES = ["br-srv", "br-sub20", "br-sub30"]
VETHS = ["v-dhcp", "v-local", "v-r-srv", "v-r-20", "v-c-20", "v-r-30", "v-c-30"]
CLIENT_IFACE = "cli0"
DOCKER_NET_CONTAINER = "jagornet-e2e-net"
DOCKER_SRV_CONTAINER = "jagornet-e2e-srv"
DHCLIENT_HOOKS = (
    # Runs before Ubuntu's `resolved-enter` hook so DNS vars are cleared first
    Path("/etc/dhcp/dhclient-enter-hooks.d/00-jagornet-e2e-no-resolv"),
    # Runs last to override any hook that redefines make_resolv_conf()
    Path("/etc/dhcp/dhclient-enter-hooks.d/zzz-jagornet-e2e-no-resolv"),
)
DHCLIENT_HOOK_BODY = (
    "make_resolv_conf() { :; }\n"
    "unset new_domain_name_servers new_domain_name new_domain_search "
    "new_dhcp6_name_servers new_dhcp6_domain_search\n"
)


def run(cmd, ns=None, check=True, timeout=60):
    full_cmd = ["ip", "netns", "exec", ns, *cmd] if ns else cmd
    try:
        result = subprocess.run(
            full_cmd,
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        raise RuntimeError(
            f"Command timed out after {timeout}s: {' '.join(full_cmd)}\n"
            f"STDOUT:\n{stdout}\n"
            f"STDERR:\n{stderr}"
        ) from exc
    if check and result.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={result.returncode}): {' '.join(full_cmd)}\n"
            f"STDOUT:\n{result.stdout}\n"
            f"STDERR:\n{result.stderr}"
        )
    return result


def spawn(cmd, ns, log_path, env=None):
    log_file = open(log_path, "w")
    proc = subprocess.Popen(
        ["ip", "netns", "exec", ns, *cmd],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    return proc, log_file


def add_veth(host_end, peer_end, ns, bridge):
    run(["ip", "link", "add", host_end, "type", "veth", "peer", "name", peer_end, "netns", ns])
    run(["ip", "link", "set", host_end, "master", bridge, "up"])
    run(["ip", "link", "set", peer_end, "up"], ns=ns)


def get_ips(ns, iface="eth0", family="inet"):
    out = run(["ip", "-j", "addr", "show", "dev", iface], ns=ns).stdout
    data = json.loads(out)
    addrs = []
    for info in data[0].get("addr_info", []):
        if info.get("family") == family and info.get("scope") == "global":
            addrs.append(ipaddress.ip_address(info["local"]))
    return addrs


def resolve_jagornet_home(tmp_path_factory):
    """Return a writable JAGORNET_DHCP_HOME directory containing bin/dhcpserver."""
    env_home = os.environ.get("JAGORNET_DHCP_HOME")
    if env_home:
        home = Path(env_home).resolve()
        if not (home / "bin" / "dhcpserver").is_file():
            raise FileNotFoundError(f"JAGORNET_DHCP_HOME={home} does not contain bin/dhcpserver")
        return home

    dist_dir = REPO_ROOT / "Jagornet-DHCP" / "dhcp-dist" / "target"
    tarballs = sorted(dist_dir.glob("jagornet-dhcp-*.tar.gz"), key=lambda p: p.stat().st_mtime)
    if not tarballs:
        raise FileNotFoundError(
            f"No jagornet-dhcp-*.tar.gz found in {dist_dir}. "
            "Build first with `mvn -B package` in Jagornet-DHCP/ or set JAGORNET_DHCP_HOME."
        )

    extract_root = tmp_path_factory.mktemp("jagornet_dist")
    with tarfile.open(tarballs[-1], "r:gz") as tf:
        tf.extractall(extract_root)

    subdirs = [p for p in extract_root.iterdir() if p.is_dir()]
    if len(subdirs) == 1 and (subdirs[0] / "bin" / "dhcpserver").is_file():
        return subdirs[0]
    if (extract_root / "bin" / "dhcpserver").is_file():
        return extract_root
    raise FileNotFoundError(f"Could not locate bin/dhcpserver after extracting {tarballs[-1]}")


def wait_for_udp_ports(ns, ports, is_alive, timeout=25):
    """Wait until all specified UDP ports are bound inside `ns` or server exits."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_alive():
            raise RuntimeError("Jagornet DHCP exited prematurely before binding UDP ports")
        out = run(["ss", "-uln"], ns=ns).stdout
        if all(f":{port} " in out or f":{port}\n" in out for port in ports):
            return
        time.sleep(0.5)
    raise TimeoutError(f"Timed out waiting for UDP ports {ports} in {ns}")


def docker_container_running(name):
    res = run(["docker", "inspect", "-f", "{{.State.Running}}", name], check=False)
    return res.returncode == 0 and res.stdout.strip() == "true"


def cleanup():
    if shutil.which("docker"):
        run(["docker", "rm", "-f", DOCKER_SRV_CONTAINER, DOCKER_NET_CONTAINER], check=False)

    # Kill any backgrounded dhclient daemons so old namespaces & veth pairs are released
    for client_ns in ("ns-local", "ns-remote20", "ns-remote30"):
        for proto in ("4", "6"):
            pid_path = Path(f"/run/dhclient{proto}-{client_ns}.pid")
            if pid_path.is_file():
                try:
                    pid = int(pid_path.read_text().strip())
                    os.kill(pid, 9)
                except (ValueError, ProcessLookupError, PermissionError):
                    pass
                pid_path.unlink(missing_ok=True)
            Path(f"/var/lib/dhcp/dhclient{proto}-{client_ns}.leases").unlink(missing_ok=True)

    # Also catch any lingering dhclient processes from an earlier run whose pidfile was removed
    run(["pkill", "-9", "-f", "dhclient[46]-ns-"], check=False)

    for ns in NAMESPACES:
        ns_path = Path("/var/run/netns") / ns
        if ns_path.is_symlink():
            ns_path.unlink(missing_ok=True)
            continue
        pids_out = run(["ip", "netns", "pids", ns], check=False).stdout
        for line in pids_out.splitlines():
            if line.strip().isdigit():
                try:
                    os.kill(int(line.strip()), 9)
                except (ProcessLookupError, PermissionError):
                    pass
        run(["ip", "netns", "del", ns], check=False)

    for veth in VETHS:
        run(["ip", "link", "del", veth], check=False)
    for br in BRIDGES:
        run(["ip", "link", "del", br], check=False)
    for hook in DHCLIENT_HOOKS:
        hook.unlink(missing_ok=True)


@pytest.fixture(scope="module")
def dhcp_lab(tmp_path_factory):
    """Build the 3-bridge netns topology and start Jagornet DHCP + DHCPv4/v6 relays.

    Runs Jagornet from the built distribution tarball by default, or from a Docker
    image when JAGORNET_DOCKER_IMAGE is set.
    """
    log_dir = Path(os.environ.get("E2E_LOG_DIR", tmp_path_factory.mktemp("dhcp_logs")))
    log_dir.mkdir(parents=True, exist_ok=True)
    docker_image = os.environ.get("JAGORNET_DOCKER_IMAGE", "").strip()
    jagornet_home = None if docker_image else resolve_jagornet_home(tmp_path_factory)

    cleanup()
    procs = []

    try:
        # Prevent dhclient-script and Ubuntu's resolved hooks inside namespaces from
        # mutating the host's /etc/resolv.conf or systemd-resolved via D-Bus.
        for hook in DHCLIENT_HOOKS:
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text(DHCLIENT_HOOK_BODY)

        # 1. Create bridges (virtual L2 switches) & network namespaces
        for br in BRIDGES:
            run(["ip", "link", "add", br, "type", "bridge"])
            run(["ip", "link", "set", br, "up"])

        if docker_image:
            # Anchor container provides the network namespace that Jagornet will share
            # via --network=container:..., allowing us to configure eth0 before startup.
            run(
                [
                    "docker", "run", "-d",
                    "--name", DOCKER_NET_CONTAINER,
                    "--network", "none",
                    "busybox:stable", "sleep", "3600",
                ],
                timeout=300,
            )
            anchor_pid = run(
                ["docker", "inspect", "-f", "{{.State.Pid}}", DOCKER_NET_CONTAINER]
            ).stdout.strip()
            netns_dir = Path("/var/run/netns")
            netns_dir.mkdir(parents=True, exist_ok=True)
            (netns_dir / "ns-dhcp").symlink_to(f"/proc/{anchor_pid}/ns/net")

        for ns in NAMESPACES:
            if not (docker_image and ns == "ns-dhcp"):
                run(["ip", "netns", "add", ns])
            # Disable IPv6 DAD so link-local and global addresses are usable immediately
            run(
                [
                    "sysctl", "-qw",
                    "net.ipv6.conf.all.accept_dad=0",
                    "net.ipv6.conf.default.accept_dad=0",
                ],
                ns=ns,
            )
            run(["ip", "link", "set", "lo", "up"], ns=ns)

        # 2. Wire up veth patch cables
        # Client namespaces use CLIENT_IFACE ("cli0") rather than "eth0" so they never
        # collide with the host runner's primary "eth0" in systemd-resolved.
        add_veth("v-dhcp", "eth0", "ns-dhcp", "br-srv")
        add_veth("v-local", CLIENT_IFACE, "ns-local", "br-srv")
        add_veth("v-r-srv", "eth-srv", "ns-relay", "br-srv")

        add_veth("v-r-20", "eth-20", "ns-relay", "br-sub20")
        add_veth("v-c-20", CLIENT_IFACE, "ns-remote20", "br-sub20")

        add_veth("v-r-30", "eth-30", "ns-relay", "br-sub30")
        add_veth("v-c-30", CLIENT_IFACE, "ns-remote30", "br-sub30")

        # 3. Assign static IPs on Jagornet DHCP server + return routes to relayed subnets
        run(["ip", "addr", "add", "10.10.0.2/24", "dev", "eth0"], ns="ns-dhcp")
        run(["ip", "-6", "addr", "add", "fd00:10::2/64", "dev", "eth0", "nodad"], ns="ns-dhcp")

        for net4 in ("10.20.0.0/24", "10.30.0.0/24"):
            run(["ip", "route", "add", net4, "via", "10.10.0.1"], ns="ns-dhcp")
        for net6 in ("fd00:20::/64", "fd00:30::/64"):
            run(["ip", "-6", "route", "add", net6, "via", "fd00:10::1"], ns="ns-dhcp")

        # 4. Configure router/relay interfaces and enable IP forwarding
        run(
            ["sysctl", "-qw", "net.ipv4.ip_forward=1", "net.ipv6.conf.all.forwarding=1"],
            ns="ns-relay",
        )
        for iface, ip4, ip6 in (
            ("eth-srv", "10.10.0.1/24", "fd00:10::1/64"),
            ("eth-20", "10.20.0.1/24", "fd00:20::1/64"),
            ("eth-30", "10.30.0.1/24", "fd00:30::1/64"),
        ):
            run(["ip", "addr", "add", ip4, "dev", iface], ns="ns-relay")
            run(["ip", "-6", "addr", "add", ip6, "dev", iface, "nodad"], ns="ns-relay")

        # 5. Start Jagornet DHCP inside ns-dhcp (Docker container or local distribution)
        if docker_image:
            run(
                [
                    "docker", "run", "-d",
                    "--name", DOCKER_SRV_CONTAINER,
                    "--network", f"container:{DOCKER_NET_CONTAINER}",
                    "-v", f"{CONFIG_PATH}:/app/config/dhcpserver-e2e.yaml:ro",
                    "-v", f"{log_dir}:/app/log",
                    docker_image,
                    "-c", "/app/config/dhcpserver-e2e.yaml",
                    "-4b", "eth0",
                    "-6m", "eth0",
                    "-ga", "none",
                    "-ha", "none",
                ],
                timeout=300,
            )
            wait_for_udp_ports(
                "ns-dhcp", (67, 547), lambda: docker_container_running(DOCKER_SRV_CONTAINER)
            )
        else:
            jagornet_env = os.environ.copy()
            jagornet_env["JAGORNET_DHCP_HOME"] = str(jagornet_home)
            jagornet_cmd = [
                str(jagornet_home / "bin" / "dhcpserver"),
                "-c", str(CONFIG_PATH),
                "-4b", "eth0",
                "-6m", "eth0",
                "-ga", "none",
                "-ha", "none",
            ]
            jagornet_proc, jagornet_out = spawn(
                jagornet_cmd, "ns-dhcp", log_dir / "jagornet-stdout.log", env=jagornet_env
            )
            procs.append((jagornet_proc, jagornet_out))
            wait_for_udp_ports("ns-dhcp", (67, 547), lambda: jagornet_proc.poll() is None)

        # 6. Start DHCPv4 and DHCPv6 relays inside ns-relay
        # Use -iu (upstream) on eth-srv and -id (downstream) on eth-20/eth-30 so
        # dhcrelay does NOT also relay local broadcasts from br-srv back to Jagornet.
        procs.append(
            spawn(
                [
                    "dhcrelay", "-d", "-4",
                    "-iu", "eth-srv",
                    "-id", "eth-20",
                    "-id", "eth-30",
                    "10.10.0.2",
                ],
                "ns-relay",
                log_dir / "dhcrelay4.log",
            )
        )
        procs.append(
            spawn(
                ["dhcrelay", "-d", "-6", "-l", "eth-20", "-l", "eth-30", "-u", "fd00:10::2%eth-srv"],
                "ns-relay",
                log_dir / "dhcrelay6.log",
            )
        )

        # Brief settle time for dhcrelay sockets
        time.sleep(1)
        yield log_dir

    finally:
        for proc, log_file in procs:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            log_file.close()

        if docker_image:
            docker_logs = run(["docker", "logs", DOCKER_SRV_CONTAINER], check=False)
            (log_dir / "jagornet-stdout.log").write_text(docker_logs.stdout + docker_logs.stderr)
        elif jagornet_home:
            # Copy Jagornet's log4j2 file into E2E_LOG_DIR so CI uploads it on failure
            server_log = jagornet_home / "log" / "dhcpserver.log"
            if server_log.is_file():
                shutil.copy2(server_log, log_dir / "dhcpserver.log")

        cleanup()


@pytest.mark.parametrize(
    "client_ns, expected_v4_cidr, expected_v6_cidr",
    [
        ("ns-local", "10.10.0.0/24", "fd00:10::/64"),      # Local broadcast / multicast
        ("ns-remote20", "10.20.0.0/24", "fd00:20::/64"),   # Relayed subnet 20
        ("ns-remote30", "10.30.0.0/24", "fd00:30::/64"),   # Relayed subnet 30
    ],
)
def test_client_leases(dhcp_lab, client_ns, expected_v4_cidr, expected_v6_cidr):
    # Ensure /var/lib/dhcp exists (AppArmor allows dhclient writes here on Ubuntu)
    Path("/var/lib/dhcp").mkdir(parents=True, exist_ok=True)

    # DHCPv4 one-shot request (-1 exits non-zero if no lease is obtained)
    run(
        [
            "dhclient", "-4", "-1", "-v",
            "-lf", f"/var/lib/dhcp/dhclient4-{client_ns}.leases",
            "-pf", f"/run/dhclient4-{client_ns}.pid",
            CLIENT_IFACE,
        ],
        ns=client_ns,
    )
    v4_ips = get_ips(client_ns, CLIENT_IFACE, family="inet")
    assert any(ip in ipaddress.ip_network(expected_v4_cidr) for ip in v4_ips), (
        f"{client_ns}: expected IPv4 in {expected_v4_cidr}, got {v4_ips}"
    )

    # DHCPv6 one-shot request
    run(
        [
            "dhclient", "-6", "-1", "-v",
            "-lf", f"/var/lib/dhcp/dhclient6-{client_ns}.leases",
            "-pf", f"/run/dhclient6-{client_ns}.pid",
            CLIENT_IFACE,
        ],
        ns=client_ns,
    )
    v6_ips = get_ips(client_ns, CLIENT_IFACE, family="inet6")
    assert any(ip in ipaddress.ip_network(expected_v6_cidr) for ip in v6_ips), (
        f"{client_ns}: expected IPv6 in {expected_v6_cidr}, got {v6_ips}"
    )
