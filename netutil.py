"""LAN address helpers for Browser2ONVIF."""

import ipaddress
import re
import socket
import subprocess
import threading

import platform_compat


def _win():
    """platform_win when running on Windows (netsh / PowerShell), else None (macOS code below)."""
    if platform_compat.is_windows():
        import platform_win
        return platform_win
    return None

# Absolute paths: nothing here (especially the commands run as administrator)
# should ever depend on PATH.
ROUTE = "/sbin/route"
IFCONFIG = "/sbin/ifconfig"
IPCONFIG = "/usr/sbin/ipconfig"
NETSTAT = "/usr/sbin/netstat"
ARP = "/usr/sbin/arp"
PING = "/sbin/ping"
GREP = "/usr/bin/grep"


def primary_interface():
    if _win():
        return _win().primary_interface()
    try:
        out = subprocess.check_output([ROUTE, "-n", "get", "default"], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "en0", _ip_of("en0")
    iface = "en0"
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "interface:":
            iface = parts[1]
    return iface, _ip_of(iface)


def _ip_of(iface):
    if not iface or not _is_iface(iface):
        return None
    try:
        out = subprocess.check_output([IPCONFIG, "getifaddr", iface], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    ip = out.strip()
    return ip or None


def subnet_mask(iface):
    if _win():
        return _win().subnet_mask(iface)
    if not _is_iface(iface or ""):
        return "255.255.255.0"
    try:
        out = subprocess.check_output([IPCONFIG, "getpacket", iface], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "255.255.255.0"
    match = re.search(r"subnet_mask \(ip\): (\d+\.\d+\.\d+\.\d+)", out)
    return match.group(1) if match else "255.255.255.0"


def mac_address(iface):
    if _win():
        return _win().mac_address(iface)
    if not _is_iface(iface or ""):
        return "00:00:00:00:00:00"
    try:
        out = subprocess.check_output([IFCONFIG, iface], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "00:00:00:00:00:00"
    match = re.search(r"ether ([0-9a-f:]{17})", out, re.I)
    return match.group(1) if match else "00:00:00:00:00:00"


def _is_ipv4(value):
    """Strict dotted-quad check (ASCII digits only, no leading zeros, 0-255)."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){3}", value):
        return False
    try:
        ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return True


def _is_iface(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,15}", value))


def prefix_length(mask):
    if not _is_ipv4(mask):
        return 24
    bits = 0
    for part in mask.split("."):
        bits += bin(int(part)).count("1")
    return bits


def ip_in_use(ip):
    if _win():
        return _win().ip_in_use(ip)
    if not _is_ipv4(ip):
        return True  # never hand an unvalidated string to a command; treat as unusable
    result = subprocess.run(
        [PING, "-c", "1", "-W", "300", ip],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def candidate_addresses(primary_ip, count, start_host=200, end_host=230):
    octets = primary_ip.split(".")
    if len(octets) != 4:
        return []
    found = []
    for host in range(start_host, end_host + 1):
        ip = ".".join(octets[:3] + [str(host)])
        if ip == primary_ip or ip_in_use(ip):
            continue
        found.append(ip)
        if len(found) >= count:
            break
    return found


def address_is_local(ip):
    """True when this Mac owns the address on a /32 interface route."""
    if _win():
        return _win().address_is_local(ip)
    if not _is_ipv4(ip):
        return False
    try:
        out = subprocess.check_output([NETSTAT, "-rn", "-f", "inet"], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
    prefix = ip + "/32"
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0] == prefix:
            return True
    return False


def interface_addresses(iface):
    if _win():
        return _win().interface_addresses(iface)
    if not _is_iface(iface):
        return []
    try:
        out = subprocess.check_output([IFCONFIG, iface], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    found = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "inet" and _is_ipv4(parts[1]):
            found.append(parts[1])
    return found


def _all_interfaces():
    if _win():
        return _win().all_interfaces()
    try:
        out = subprocess.check_output([IFCONFIG, "-l"], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    return [name for name in out.split() if _is_iface(name)]


def reusable_addresses(iface, primary_ip, count, start_host=200, end_host=230):
    """Dedicated addresses already on this Mac that actually answer.

    A camera address may live on its own interface, not on the main LAN port.
    """
    if _win():
        snap = _win().network_snapshot()
        octets = (primary_ip or "").split(".")
        found = []
        for row in snap["addresses"]:
            parts = row["ip"].split(".")
            if (len(octets) == 4 and parts[:3] == octets[:3] and start_host <= int(parts[3]) <= end_host
                    and row["ip"] != primary_ip and row["ip"] not in found):
                found.append(row["ip"])
        return found[:count]
    octets = (primary_ip or "").split(".")
    if len(octets) != 4:
        return []
    names = []
    for name in [iface, *_all_interfaces()]:
        if name and name not in names:
            names.append(name)
    found = []
    for name in names:
        for ip in interface_addresses(name):
            parts = ip.split(".")
            if parts[:3] != octets[:3]:
                continue
            host = int(parts[3])
            if host < start_host or host > end_host or ip == primary_ip:
                continue
            if not address_is_local(ip) or ip in found:
                continue
            found.append(ip)
            if len(found) >= count:
                return found
    return found


def add_aliases(iface, addresses, netmask):
    """Add addresses with one administrator prompt. Returns (ok, message).

    Windows: netsh, only from an elevated process (no prompt; a clear hint otherwise).
    """
    if _win():
        return _win().add_aliases(iface, addresses, netmask)
    if not addresses:
        return True, ""
    if not _is_iface(iface) or not _is_ipv4(netmask) or not all(_is_ipv4(ip) for ip in addresses):
        return False, "refusing to change an unexpected network address"
    # A free-address ping leaves a cloned ARP route. ifconfig then lists the
    # address while the kernel still asks the LAN who owns it, so nobody can connect.
    commands = " && ".join(_install_alias(iface, ip, netmask) for ip in addresses)
    return _admin(commands, f"Browser2ONVIF needs permission to publish the camera address {', '.join(addresses)}.")


def _install_alias(iface, ip, netmask):
    # A handmade lo0 route is STATIC and does not answer ARP on the LAN.
    # Remove that leftover, then add the address so the kernel creates the local route.
    return (
        f"{ROUTE} -n delete -host {ip} >/dev/null 2>&1 || true; "
        f"{IFCONFIG} {iface} -alias {ip} >/dev/null 2>&1 || true; "
        f"{ROUTE} -n delete -host {ip} >/dev/null 2>&1 || true; "
        f"{ARP} -d {ip} >/dev/null 2>&1 || true; "
        # The LAN mask does not create a local route for a second address.
        # A /32 does, and that is what makes the address answer ARP.
        f"{IFCONFIG} {iface} inet {ip} netmask 255.255.255.255 alias; "
        f"{NETSTAT} -rn -f inet | {GREP} -q '^{ip}/32'"
    )


def remove_alias(iface, ip):
    return remove_aliases(iface, [ip])


def remove_aliases(iface, addresses):
    """Remove addresses with one administrator prompt. Returns (ok, message)."""
    if _win():
        return _win().remove_aliases(iface, addresses)
    # Leave an address that is not on this interface alone. Camera addresses
    # on their own interfaces should stay published when the window closes.
    present = set(interface_addresses(iface))
    addresses = [ip for ip in addresses if ip in present]
    if not addresses:
        return True, ""
    commands = " && ".join(f"{IFCONFIG} {iface} -alias {ip}" for ip in addresses)
    return _admin(commands, f"Browser2ONVIF needs permission to remove the camera address {', '.join(addresses)}.")


def _applescript_quote(text):
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _admin(command, prompt="Browser2ONVIF needs permission to publish the camera address."):
    escaped = _applescript_quote(command)
    prompt = _applescript_quote(prompt)
    script = (
        f'do shell script "{escaped}" '
        f'with prompt "{prompt}" '
        "with administrator privileges"
    )
    result = subprocess.run(
        ["/usr/bin/osascript", "-e", script],
        text=True,
        capture_output=True,
    )
    if result.returncode == 0:
        return True, ""
    message = (result.stderr or result.stdout or "administrator approval failed").strip()
    return False, message


_reserved_ports = set()
_port_lock = threading.Lock()


def free_port(start, attempts=200):
    with _port_lock:
        for port in range(start, start + attempts):
            if port in _reserved_ports:
                continue
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("0.0.0.0", port))
            except OSError:
                continue
            finally:
                sock.close()
            _reserved_ports.add(port)
            return port
    raise OSError(f"no free TCP port from {start}")
