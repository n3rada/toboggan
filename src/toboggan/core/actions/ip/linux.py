# toboggan/core/actions/ip/linux.py

import re

# External library imports
from loguru import logger

# Local application/library specific imports
from toboggan.core.action import BaseAction
from toboggan.core.utils.table import format_table

INTERFACE_HEADERS = ("Interface", "State", "MTU", "MAC", "IPv4", "IPv6")
ROUTE_HEADERS = ("Destination", "Gateway", "Genmask", "Flags", "Metric", "Iface")


class IpInfoAction(BaseAction):
    """Display network interfaces and IP addresses from system files."""

    DESCRIPTION = (
        "Display network interfaces and IP addresses by reading /proc and /sys files (works without 'ip' command)."
    )

    def run(self) -> str:
        """Retrieve network interface information from Linux system files."""
        logger.info("Gathering network interface information from system files")

        ls_command = self._os_helper.get_command_location("ls")
        cat_command = self._os_helper.get_command_location("cat")

        ls_result = self._executor.remote_execute(f"{ls_command} -1 /sys/class/net", retry=False)
        if not ls_result:
            logger.error("Could not list network interfaces")
            return "Error: Unable to read /sys/class/net"

        interfaces = [iface.strip() for iface in ls_result.strip().split("\n") if iface.strip()]
        if not interfaces:
            logger.error("No network interface information found")
            return "Error: No interfaces found"

        logger.success(f"Found {len(interfaces)} interface(s): {', '.join(interfaces)}")

        logger.info("Resolving IPv4 addresses from /proc/net/fib_trie")
        ipv4_map = self._parse_fib_trie(cat_command)

        interface_rows = []
        total = len(interfaces)
        for idx, iface_name in enumerate(interfaces, 1):
            logger.info(f"Reading interface {idx}/{total}: {iface_name}")
            interface_rows.append(
                self._build_interface_row(cat_command, iface_name, ipv4_map.get(iface_name, []))
            )

        logger.info("Reading routing table from /proc/net/route")
        route_rows = self._collect_routes(cat_command)

        sections = [
            format_table(
                INTERFACE_HEADERS,
                interface_rows,
                title="Interfaces",
                empty_message="No interfaces found.",
            ),
            format_table(ROUTE_HEADERS, route_rows, title="Routes", empty_message="No routes found."),
        ]

        return "\n\n".join(sections)

    def _build_interface_row(
        self, cat_command: str, iface_name: str, ipv4_addresses: list[tuple[str, int]],
    ) -> tuple[str, str, str, str, str, str]:
        """Collect a single interface's attributes and addresses as a table row."""
        state_result = self._executor.remote_execute(
            f"{cat_command} /sys/class/net/{iface_name}/operstate 2>/dev/null || echo 'unknown'", retry=False,
        )
        state = state_result.strip().lower() if state_result else "unknown"

        mtu_result = self._executor.remote_execute(
            f"{cat_command} /sys/class/net/{iface_name}/mtu 2>/dev/null || echo '1500'", retry=False,
        )
        mtu = mtu_result.strip() if mtu_result else "1500"

        mac_result = self._executor.remote_execute(f"{cat_command} /sys/class/net/{iface_name}/address", retry=False)
        mac = mac_result.strip() if mac_result and mac_result.strip() else "-"

        ipv4 = ", ".join(f"{addr}/{prefix}" for addr, prefix in ipv4_addresses) or "-"
        ipv6 = ", ".join(self._collect_ipv6(iface_name)) or "-"

        return (iface_name, "UP" if state == "up" else "DOWN", mtu, mac, ipv4, ipv6)

    def _collect_ipv6(self, iface_name: str) -> list[str]:
        """Read the interface's IPv6 addresses from /proc/net/if_inet6."""
        ipv6_result = self._executor.remote_execute(f"grep '{iface_name}' /proc/net/if_inet6", retry=False)
        if not ipv6_result:
            return []

        addresses = []
        for line in ipv6_result.strip().split("\n"):
            parts = line.strip().split()
            if len(parts) >= 4:
                addr_hex = parts[0]
                addr_formatted = ":".join(addr_hex[i:i + 4] for i in range(0, len(addr_hex), 4))
                addresses.append(f"{addr_formatted}/{parts[2]}")

        return addresses

    def _collect_routes(self, cat_command: str) -> list[tuple[str, str, str, str, str, str]]:
        """Read and decode the kernel routing table from /proc/net/route."""
        proc_route = self._executor.remote_execute(f"{cat_command} /proc/net/route", retry=False)
        if not proc_route or not proc_route.strip():
            return []

        routes = []
        for line in proc_route.strip().split("\n")[1:]:
            parts = line.split()
            if len(parts) >= 8:
                flags = int(parts[3], 16)
                flag_str = ""
                if flags & 0x0001:
                    flag_str += "U"
                if flags & 0x0002:
                    flag_str += "G"
                if flags & 0x0004:
                    flag_str += "H"
                routes.append((
                    self._hex_to_ip(parts[1]),
                    self._hex_to_ip(parts[2]),
                    self._hex_to_ip(parts[7]),
                    flag_str,
                    parts[6],
                    parts[0],
                ))

        return routes

    def _parse_fib_trie(self, cat_command: str) -> dict[str, list[tuple[str, int]]]:
        """Parse /proc/net/fib_trie to extract IPv4 addresses per interface.

        Returns a dict mapping interface names to lists of (address, prefix_length).
        """
        result: dict[str, list[tuple[str, int]]] = {}
        raw = self._executor.remote_execute(f"{cat_command} /proc/net/fib_trie 2>/dev/null", retry=False)
        if not raw:
            return result

        # Also read /proc/net/fib_trie's companion: /proc/net/route for interface mapping.
        # Simpler approach: read /proc/net/fib_triestat is not useful.
        # Best approach: parse the "Local" table entries from fib_trie and correlate
        # with /proc/net/route destinations to map addresses to interfaces.
        #
        # However, the simplest reliable method is to read from
        # /sys/class/net/<iface>/.. but IPv4 isn't there.
        #
        # Alternative: use /proc/net/fib_trie + /proc/net/route.
        # The fib_trie lists addresses under "Local:" table.
        # We extract all /32 LOCAL entries, then use route table to map interface.

        # Collect all local addresses from fib_trie
        local_addrs = set()
        in_local_table = False
        current_prefix = None
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("Local:"):
                in_local_table = True
                continue
            if stripped.startswith("Main:"):
                in_local_table = False
                continue
            if not in_local_table:
                continue
            # Match lines like "  |-- 10.0.75.47"
            prefix_match = re.match(r".*\|--\s+(\d+\.\d+\.\d+\.\d+)", stripped)
            if prefix_match:
                current_prefix = prefix_match.group(1)
                continue
            # Match "/32 host LOCAL" lines — these are actual interface addresses
            if current_prefix and "/32 host LOCAL" in stripped:
                local_addrs.add(current_prefix)
                current_prefix = None

        if not local_addrs:
            return result

        # Map addresses to interfaces using /proc/net/route subnet matching
        route_raw = self._executor.remote_execute(f"{cat_command} /proc/net/route", retry=False)
        iface_subnets: list[tuple[str, int, int]] = []  # (iface, network_int, mask_int)
        if route_raw:
            for line in route_raw.strip().split("\n")[1:]:
                parts = line.split()
                if len(parts) >= 8:
                    iface = parts[0]
                    dest_int = int(parts[1], 16)
                    mask_int = int(parts[7], 16)
                    if mask_int != 0:  # skip default route
                        iface_subnets.append((iface, dest_int, mask_int))

        for addr in local_addrs:
            if addr == "127.0.0.1":
                result.setdefault("lo", []).append((addr, 8))
                continue
            # Convert to int for subnet matching
            octets = addr.split(".")
            addr_int = sum(int(o) << (24 - 8 * i) for i, o in enumerate(octets))
            # Swap byte order to match /proc/net/route's little-endian format
            addr_le = (
                ((addr_int & 0xFF) << 24)
                | ((addr_int & 0xFF00) << 8)
                | ((addr_int & 0xFF0000) >> 8)
                | ((addr_int & 0xFF000000) >> 24)
            )
            matched = False
            for iface, net_int, mask_int in iface_subnets:
                if (addr_le & mask_int) == net_int:
                    prefix = bin(mask_int).count("1")
                    result.setdefault(iface, []).append((addr, prefix))
                    matched = True
                    break
            if not matched:
                # Default route interface fallback
                for rline in (route_raw or "").strip().split("\n")[1:]:
                    rparts = rline.split()
                    if len(rparts) >= 8 and rparts[1] == "00000000":
                        result.setdefault(rparts[0], []).append((addr, 0))
                        break

        return result

    @staticmethod
    def _hex_to_ip(hex_str: str) -> str:
        if len(hex_str) == 8:
            return ".".join(str(int(hex_str[i:i + 2], 16)) for i in range(6, -1, -2))
        return "0.0.0.0"
