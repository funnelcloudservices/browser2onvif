"""LAN address helpers for Browser2ONVIF."""

import ipaddress
import os
import re
import socket
import struct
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


# ---------------------------------------------------------------- Linux runtime (Docker / headless Linux)
# No ifconfig / netsh / osascript here: the container never adds host IP aliases. Every camera shares the
# container's (or host network's) address on its own ports; B2O_ADVERTISE_IP is the address NVRs are told to use.
def _linux():
    return platform_compat.linux_runtime()


def linux_default_interface(route_file="/proc/net/route"):
    try:
        with open(route_file, encoding="ascii", errors="replace") as handle:
            rows = handle.read().splitlines()[1:]
    except OSError:
        return "eth0"
    for row in rows:
        fields = row.split()
        if len(fields) > 3 and fields[1] == "00000000":
            try:
                if int(fields[3], 16) & 0x2 and _is_iface(fields[0]):
                    return fields[0]
            except ValueError:
                continue
    return "eth0"


def linux_local_ip():
    """The address this container / host uses for its default route (no packet is sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))   # TEST-NET-1: only selects a route, nothing is transmitted
        ip = sock.getsockname()[0]
        return ip if _is_ipv4(ip) and not ip.startswith("127.") else None
    except OSError:
        return None
    finally:
        sock.close()


def advertise_ip():
    """B2O_ADVERTISE_IP when it is a valid IPv4 address (Linux runtime only), else None."""
    if not _linux():
        return None
    value = (os.environ.get("B2O_ADVERTISE_IP") or "").strip()
    return value if _is_ipv4(value) and value != "0.0.0.0" else None


def _linux_netmask(iface):
    try:
        import fcntl
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            packed = fcntl.ioctl(sock.fileno(), 0x891B, struct.pack("256s", iface.encode()[:15]))   # SIOCGIFNETMASK
        finally:
            sock.close()
        mask = socket.inet_ntoa(packed[20:24])
        return mask if _is_ipv4(mask) else "255.255.255.0"
    except (OSError, ImportError, ValueError):
        return "255.255.255.0"


def _linux_mac(iface):
    try:
        with open(f"/sys/class/net/{iface}/address", encoding="ascii") as handle:
            value = handle.read().strip()
    except OSError:
        return "00:00:00:00:00:00"
    return value if re.fullmatch(r"[0-9a-fA-F:]{17}", value) else "00:00:00:00:00:00"


def primary_interface():
    if _win():
        return _win().primary_interface()
    if _linux():
        return linux_default_interface(), linux_local_ip()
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
    if _linux():
        return _linux_netmask(iface) if _is_iface(iface or "") else "255.255.255.0"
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
    if _linux():
        return _linux_mac(iface) if _is_iface(iface or "") else "00:00:00:00:00:00"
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
    if _linux():
        return True   # never probe for or claim LAN addresses from a container
    if not _is_ipv4(ip):
        return True  # never hand an unvalidated string to a command; treat as unusable
    result = subprocess.run(
        [PING, "-c", "1", "-W", "300", ip],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def candidate_addresses(primary_ip, count, start_host=200, end_host=230):
    if _linux():
        return []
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
    if _linux():
        return False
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
    if _linux():
        return []
    return _ifconfig_addresses(iface) or []


def _ifconfig_addresses(iface):
    """IPv4 addresses ifconfig lists for iface, or None when they cannot be read."""
    if not _is_iface(iface):
        return None
    try:
        out = subprocess.check_output([IFCONFIG, iface], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return None
    found = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "inet" and _is_ipv4(parts[1]):
            found.append(parts[1])
    return found


def _linux_addresses(iface):
    """IPv4 addresses 'ip -4 -o addr show dev iface' lists (read only), or None when they cannot be read."""
    if not _is_iface(iface):
        return None
    try:
        out = subprocess.check_output(["ip", "-4", "-o", "addr", "show", "dev", iface], text=True,
                                      stderr=subprocess.DEVNULL, timeout=5)
    except (subprocess.SubprocessError, OSError):
        return None
    found = []
    for line in out.splitlines():
        parts = line.split()
        if "inet" in parts and parts.index("inet") + 1 < len(parts):
            ip = parts[parts.index("inet") + 1].split("/")[0]
            if _is_ipv4(ip):
                found.append(ip)
    return found


def current_addresses(iface):
    """Addresses really on iface right now, or None when that cannot be read (so callers never guess)."""
    try:
        if _win():
            return list(_win().interface_addresses(iface)) or None   # an adapter that lists nothing is unknown
        if _linux():
            return _linux_addresses(iface)
        return _ifconfig_addresses(iface)
    except Exception:
        return None


def missing_aliases(iface, addresses):
    """The addresses (in the given order) that are not on iface. Empty when the interface cannot be read:
    an unreadable interface is "unknown", never "everything is gone"."""
    present = current_addresses(iface)
    if present is None:
        return []
    return [ip for ip in addresses if ip not in present]


def _all_interfaces():
    if _win():
        return _win().all_interfaces()
    if _linux():
        return []
    try:
        out = subprocess.check_output([IFCONFIG, "-l"], text=True, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    return [name for name in out.split() if _is_iface(name)]


def reusable_addresses(iface, primary_ip, count, start_host=200, end_host=230):
    """Dedicated addresses already on this Mac that actually answer.

    A camera address may live on its own interface, not on the main LAN port.
    """
    if _linux():
        return []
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


def pinned_ip_valid(ip, primary_ip, start_host=200, end_host=230):
    """True when a camera's pinned address (assigned_ip in cameras.json) still fits this LAN:
    same /24 as the primary address, inside the camera range, and not the primary address itself."""
    if not _is_ipv4(ip) or not _is_ipv4(primary_ip) or ip == primary_ip:
        return False
    parts, primary = ip.split("."), primary_ip.split(".")
    return parts[:3] == primary[:3] and start_host <= int(parts[3]) <= end_host


def allocate_dedicated(iface, primary_ip, specs, reserved=(), log=print, start_host=200, end_host=230):
    """Give each camera spec its own address, keyed by camera id (never by position).

    A camera keeps its pinned assigned_ip when it is still valid for this subnet, not reserved by
    another camera, and either already on this machine or free on the LAN. Only cameras with no pin,
    a pin from another subnet, or a real conflict get a fresh address. reserved: addresses that must
    never be handed out (other cameras' pins, addresses owned by running cameras).
    Returns {camera_id: ip} for cameras that ended up with a working local address."""
    local = reusable_addresses(iface, primary_ip, end_host - start_host + 1)
    taken = set(ip for ip in reserved if ip)
    chosen, fresh = {}, []
    for spec in specs:
        pin = spec.get("assigned_ip") or ""
        name = spec.get("name", spec["id"])
        if pin and pinned_ip_valid(pin, primary_ip, start_host, end_host) and pin not in taken:
            if pin in local or not ip_in_use(pin):
                chosen[spec["id"]] = pin
                taken.add(pin)
                continue
            log(f"{name}: pinned address {pin} is in use by another device on the LAN; picking a new one.")
        elif pin and pin in taken:
            log(f"{name}: pinned address {pin} is already used by another camera; picking a new one.")
        elif pin:
            log(f"{name}: pinned address {pin} is not on this network ({primary_ip}); picking a new one.")
        fresh.append(spec)
    spare = [ip for ip in local if ip not in taken]
    candidates = None
    for spec in fresh:
        if spare:
            ip = spare.pop(0)
        else:
            if candidates is None:
                candidates = [ip for ip in candidate_addresses(primary_ip, len(fresh) + len(taken) + 4)
                              if ip not in taken and ip not in local]
            if not candidates:
                break
            ip = candidates.pop(0)
        chosen[spec["id"]] = ip
        taken.add(ip)
    queued = [ip for ip in chosen.values() if ip not in local]
    if queued:
        log(f"Adding dedicated addresses: {', '.join(queued)}")
        ok, message = add_aliases(iface, queued, subnet_mask(iface))
        added = [ip for ip in queued if address_is_local(ip)]
        if not ok and not added:
            log(f"Dedicated addresses were not added ({message}).")
        chosen = {cid: ip for cid, ip in chosen.items() if ip in local or ip in added}
    return chosen


def add_aliases(iface, addresses, netmask):
    """Add addresses with one administrator prompt. Returns (ok, message).

    Windows: netsh, only from an elevated process (no prompt; a clear hint otherwise).
    """
    if _win():
        return _win().add_aliases(iface, addresses, netmask)
    if _linux():
        return False, "Docker / headless Linux never adds host IP aliases (use macvlan for one IP per camera)"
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
    if _linux():
        return True, ""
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
