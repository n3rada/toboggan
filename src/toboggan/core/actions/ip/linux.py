# toboggan/core/actions/ip/linux.py

import re

# External library imports
from loguru import logger

# Local application/library specific imports
from toboggan.core.action import BaseAction


class IpInfoAction(BaseAction):
    """Display network interfaces and IP addresses from system files."""

    DESCRIPTION = (
        "Display network interfaces and IP addresses by reading /proc and /sys files (works without 'ip' command)."
    )

    def run(self) -> str:
        """Retrieve network interface information from Linux system files."""
        logger.info("Gathering network interface information from system files")

        output_lines = []
        ls_command = self._os_helper.get_command_location("ls")
        cat_command = self._os_helper.get_command_location("cat")

        # List interfaces
        ls_result = self._executor.remote_execute(f"{ls_command} -1 /sys/class/net", retry=False)
        if not ls_result:
            logger.error("Could not list network interfaces")
            return "Error: Unable to read /sys/class/net"

        interfaces = [iface.strip() for iface in ls_result.strip().split("\n") if iface.strip()]
        logger.success(f"Found {len(interfaces)} interface(s): {', '.join(interfaces)}")

        # Parse IPv4 addresses from /proc/net/fib_trie
        ipv4_map = self._parse_fib_trie(cat_command)

        for iface_name in interfaces:
            idx_result = self._executor.remote_execute(
                f"{cat_command} /sys/class/net/{iface_name}/ifindex 2>/dev/null || echo '0'", retry=False,
            )
            idx = idx_result.strip() if idx_result else "0"

            state_result = self._executor.remote_execute(
                f"{cat_command} /sys/class/net/{iface_name}/operstate 2>/dev/null || echo 'unknown'", retry=False,
            )
            state = state_result.strip().lower() if state_result else "unknown"

            flags = "<UP," if state == "up" else "<DOWN,"
            flags += "BROADCAST,MULTICAST>"

            mtu_result = self._executor.remote_execute(
                f"{cat_command} /sys/class/net/{iface_name}/mtu 2>/dev/null || echo '1500'", retry=False,
            )
            mtu = mtu_result.strip() if mtu_result else "1500"

            output_lines.append(f"{idx}: {iface_name}: {flags} mtu {mtu}")

            mac_result = self._executor.remote_execute(
                f"{cat_command} /sys/class/net/{iface_name}/address", retry=False,
            )
            if mac_result and mac_result.strip():
                output_lines.append(f"    link/ether {mac_result.strip()} brd ff:ff:ff:ff:ff:ff")

            # IPv4 from fib_trie
            for addr, prefix in ipv4_map.get(iface_name, []):
                output_lines.append(f"    inet {addr}/{prefix} scope global")

            # IPv6 from /proc/net/if_inet6
            ipv6_result = self._executor.remote_execute(f"grep '{iface_name}' /proc/net/if_inet6", retry=False)
            if ipv6_result:
                for line in ipv6_result.strip().split("\n"):
                    parts = line.strip().split()
                    if len(parts) >= 4:
                        addr_hex = parts[0]
                        prefix_len = parts[2]
                        scope_hex = parts[3]
                        addr_formatted = ":".join([addr_hex[i:i + 4] for i in range(0, len(addr_hex), 4)])
                        scope_map = {"00": "global", "20": "link", "10": "host"}
                        output_lines.append(
                            f"    inet6 {addr_formatted}/{prefix_len} scope {scope_map.get(scope_hex, 'unknown')}"
                        )

            output_lines.append("")

        if not output_lines:
            logger.error("No network interface information found")
            return "Error: No interfaces found"

        # Routing table
        logger.info("Reading routing table from /proc/net/route")
        proc_route = self._executor.remote_execute(f"{cat_command} /proc/net/route", retry=False)
        if proc_route and proc_route.strip():
            routes = []
            for line in proc_route.strip().split("\n")[1:]:
                parts = line.split()
                if len(parts) >= 8:
                    dest = self._hex_to_ip(parts[1])
                    gw = self._hex_to_ip(parts[2])
                    mask = self._hex_to_ip(parts[7])
                    flags = int(parts[3], 16)
                    flag_str = ""
                    if flags & 0x0001:
                        flag_str += "U"
                    if flags & 0x0002:
                        flag_str += "G"
                    if flags & 0x0004:
                        flag_str += "H"
                    routes.append((dest, gw, mask, flag_str, parts[6], parts[0]))

            if routes:
                output_lines.append(
                    f"{'Destination':<16} {'Gateway':<16} {'Genmask':<16} {'Flags':<6} {'Metric':<7} {'Iface'}"
                )
                output_lines.append("-" * 80)
                for dest, gw, mask, flag_str, metric, iface in routes:
                    output_lines.append(f"{dest:<16} {gw:<16} {mask:<16} {flag_str:<6} {metric:<7} {iface}")

        return "\n".join(output_lines).strip()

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
